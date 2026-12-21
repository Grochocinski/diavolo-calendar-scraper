import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from ics import Calendar, Event
from ics.contentline import ContentLine

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

DATE_TOKEN_PAT = r"\d{1,2}/\d{1,2}(?:\s*[-\u2013]\s*(?:\d{1,2}/)?\d{1,2})?"
DATE_TOKEN_RE = re.compile(
    r"^(\d{1,2})/(\d{1,2})(?:\s*[-\u2013]\s*(?:(\d{1,2})/)?(\d{1,2}))?$"
)
DATE_DIV_RE = re.compile(rf"\s*{DATE_TOKEN_PAT}\s*\|")
ROW_SPLIT_RE = re.compile(rf"(?:^|\|)(?={DATE_TOKEN_PAT}\|)")
STATUS_RE = re.compile(r"(?:Open|Closed|Course\s+Closed)", re.IGNORECASE)
TIME_PAT = r"\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)"
TIME_RANGE_RE = re.compile(
    rf"\(?\s*({TIME_PAT})\s*[-\u2013]\s*({TIME_PAT})\s*\)?",
    re.IGNORECASE,
)

DEFAULT_MAX_DROP_PCT = 20.0
MAX_RANGE_DAYS = 31

VTIMEZONE_NEW_YORK = (
    "BEGIN:VTIMEZONE\r\n"
    "TZID:America/New_York\r\n"
    "BEGIN:STANDARD\r\n"
    "DTSTART:19701101T020000\r\n"
    "TZOFFSETFROM:-0400\r\n"
    "TZOFFSETTO:-0500\r\n"
    "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU\r\n"
    "TZNAME:EST\r\n"
    "END:STANDARD\r\n"
    "BEGIN:DAYLIGHT\r\n"
    "DTSTART:19700308T020000\r\n"
    "TZOFFSETFROM:-0500\r\n"
    "TZOFFSETTO:-0400\r\n"
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU\r\n"
    "TZNAME:EDT\r\n"
    "END:DAYLIGHT\r\n"
    "END:VTIMEZONE\r\n"
)


@dataclass(frozen=True)
class ScheduleEntry:
    date_str: str
    status: str
    description: str
    course_key: str


def _parse_time(raw: str) -> tuple[int, int] | None:
    """Parse '4pm', '12:30am', '4 p.m.', etc. into (hour, minute)."""
    raw = raw.strip().lower()
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)$", raw)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    period = m.group(3).replace(".", "")
    if period == "am" and hour == 12:
        hour = 0
    elif period == "pm" and hour != 12:
        hour += 12
    return (hour, minute)


def _fixup_ics(output: str) -> str:
    """Clean up ics library output for RFC 5545 compliance."""
    # Normalize non-standard TZID prefixes on DTSTART/DTEND.
    output = re.sub(r"TZID=/?[^:]*?/(America/[^:\r\n]+)", r"TZID=\1", output)
    # Replace the library-generated VTIMEZONE with a clean one.
    output = re.sub(
        r"BEGIN:VTIMEZONE\r\n.*?END:VTIMEZONE\r\n",
        VTIMEZONE_NEW_YORK,
        output,
        flags=re.DOTALL,
    )
    # Move X-WR-* properties to just after PRODID.
    xwr_lines = re.findall(r"X-WR-[^\r\n]+", output)
    if xwr_lines:
        for line in xwr_lines:
            output = output.replace(line + "\r\n", "")
        xwr_block = "\r\n".join(xwr_lines) + "\r\n"
        prodid_end = output.index("\r\n", output.index("PRODID:")) + 2
        output = output[:prodid_end] + xwr_block + output[prodid_end:]
    return output


def _extract_year(soup: BeautifulSoup) -> int:
    page_text = soup.get_text()
    year_match = re.search(r"(20\d{2})\s+Schedule", page_text, re.IGNORECASE)
    if not year_match:
        year_match = re.search(r"(20\d{2})", page_text)
    return int(year_match.group(1)) if year_match else datetime.now().year


def _extract_entries(
    soup: BeautifulSoup, courses: dict[str, dict[str, str]], default_course: str
) -> list[ScheduleEntry]:
    # Each schedule row lives in a <div> whose text starts with "MM/DD |".
    # The parent div groups several rows; extracting text with "|" as a
    # separator gives us pipe-delimited fields we can split on date
    # boundaries to recover individual entries.
    date_divs = soup.find_all(string=DATE_DIV_RE)

    seen_parents: set[int] = set()
    raw_rows: list[str] = []
    for text_node in date_divs:
        if text_node.parent is None or text_node.parent.parent is None:
            continue
        parent = text_node.parent.parent
        pid = id(parent)
        if pid in seen_parents:
            continue
        seen_parents.add(pid)
        row_text = parent.get_text(separator="|")
        row_text = re.sub(r"\s+", " ", row_text)
        row_text = re.sub(r"\s*\|\s*", "|", row_text)
        row_text = row_text.strip("|").strip()
        raw_rows.append(row_text)

    course_keys = {k for k in courses if k != default_course}
    entries: list[ScheduleEntry] = []
    for row in raw_rows:
        for chunk in ROW_SPLIT_RE.split(row):
            fields = [f.strip() for f in chunk.split("|") if f.strip()]
            if len(fields) < 2 or not DATE_TOKEN_RE.match(fields[0]):
                continue
            date_str = fields[0]
            status = fields[1].replace("\xa0", " ").strip()
            if not STATUS_RE.match(status):
                continue
            desc_fields = fields[2:]
            course_key = default_course
            if desc_fields and desc_fields[-1].lower() in course_keys:
                course_key = desc_fields.pop().lower()
            description = " ".join(desc_fields).replace("\xa0", " ").strip()
            entries.append(
                ScheduleEntry(
                    date_str=date_str,
                    status=status,
                    description=description,
                    course_key=course_key,
                )
            )
    return entries


def _start_month(date_str: str) -> int | None:
    m = DATE_TOKEN_RE.match(date_str)
    return int(m.group(1)) if m else None


def _expand_date_token(date_str: str, year: int) -> list[date]:
    m = DATE_TOKEN_RE.match(date_str)
    if not m:
        return []
    start_m, start_d = int(m.group(1)), int(m.group(2))
    try:
        start = date(year, start_m, start_d)
    except ValueError:
        return []

    if m.group(4) is None:
        return [start]

    end_m = int(m.group(3)) if m.group(3) is not None else start_m
    end_d = int(m.group(4))
    end_year = year + 1 if end_m < start_m else year
    try:
        end = date(end_year, end_m, end_d)
    except ValueError:
        return []

    span = (end - start).days
    if span < 0 or span > MAX_RANGE_DAYS:
        return []
    return [start + timedelta(days=offset) for offset in range(span + 1)]


def _build_event_for_date(
    day: date,
    entry: ScheduleEntry,
    course: dict[str, str],
    tz: ZoneInfo,
    uid_counts: dict[str, int],
) -> Event:
    date_obj = datetime(day.year, day.month, day.day)
    base_key = f"{day.strftime('%Y-%m-%d')}|{entry.course_key}"
    idx = uid_counts.get(base_key, 0)
    uid_counts[base_key] = idx + 1
    uid = hashlib.sha256(f"{base_key}|{idx}".encode()).hexdigest()[:16]

    event = Event()
    event.uid = f"{uid}@diavolo-calendar-scraper"
    event.summary = f"{course['name']}: {entry.status}"
    event.location = f"{course['name']}, {course['address']}"

    description = entry.description
    time_match = TIME_RANGE_RE.search(description)
    if time_match:
        start_time = _parse_time(time_match.group(1))
        end_time = _parse_time(time_match.group(2))
        if start_time is not None and end_time is not None:
            start_dt = date_obj.replace(hour=start_time[0], minute=start_time[1], tzinfo=tz)
            end_dt = date_obj.replace(hour=end_time[0], minute=end_time[1], tzinfo=tz)
            if end_dt <= start_dt:
                end_dt += timedelta(days=1)
            event.begin = start_dt
            event.end = end_dt
            description = re.sub(r"\s+", " ", TIME_RANGE_RE.sub(" ", description, count=1)).strip()
        else:
            event.begin = date_obj.replace(hour=8)
            event.make_all_day()
    else:
        event.begin = date_obj.replace(hour=8)
        event.make_all_day()

    if description:
        event.description = description
    return event


def _event_signature(event: Event) -> tuple[str, str, bool, str | None, str | None, str | None]:
    if event.all_day:
        begin = event.begin.date().isoformat() if event.begin else ""
        end = event.end.date().isoformat() if event.end else ""
    else:
        begin = event.begin.isoformat() if event.begin else ""
        end = event.end.isoformat() if event.end else ""
    return (begin, end, event.all_day, event.summary, event.description, event.location)


def _format_event(event: Event) -> str:
    if event.all_day:
        when = f"{event.begin.date().isoformat()} (all-day)" if event.begin else "(all-day)"
    elif event.begin and event.end:
        when = f"{event.begin.strftime('%Y-%m-%d %H:%M')}-{event.end.strftime('%H:%M')}"
    else:
        when = str(event.begin)
    parts = [when, event.summary or ""]
    if event.description:
        parts.append(event.description)
    return " | ".join(parts)


def _diff_calendars(
    old_cal: Calendar, new_cal: Calendar
) -> tuple[list[Event], list[Event], list[tuple[Event, Event]]]:
    old_by_uid = {e.uid: e for e in old_cal.events if e.uid}
    new_by_uid = {e.uid: e for e in new_cal.events if e.uid}

    added = [new_by_uid[uid] for uid in new_by_uid if uid not in old_by_uid]
    removed = [old_by_uid[uid] for uid in old_by_uid if uid not in new_by_uid]
    modified = [
        (old_by_uid[uid], new_by_uid[uid])
        for uid in new_by_uid
        if uid in old_by_uid and _event_signature(old_by_uid[uid]) != _event_signature(new_by_uid[uid])
    ]

    sort_key = lambda e: (str(e.begin), e.summary or "", e.description or "")  # noqa: E731
    added.sort(key=sort_key)
    removed.sort(key=sort_key)
    modified.sort(key=lambda pair: sort_key(pair[1]))
    return added, removed, modified


def _check_diff_and_guard(
    ics_path: Path,
    new_cal: Calendar,
    *,
    force: bool,
    max_drop_pct: float,
) -> None:
    if not ics_path.exists():
        return

    old_cal = Calendar(ics_path.read_text(encoding="utf-8"))
    old_count = len(old_cal.events)
    new_count = len(new_cal.events)
    added, removed, modified = _diff_calendars(old_cal, new_cal)

    if not added and not removed and not modified:
        print(f"No event changes vs existing {ics_path} ({new_count} events)")
        return

    print(
        f"Diff vs existing {ics_path}: "
        f"+{len(added)} added, -{len(removed)} removed, ~{len(modified)} modified "
        f"(old={old_count}, new={new_count})"
    )
    for event in removed:
        print(f"  - {_format_event(event)}")
    for event in added:
        print(f"  + {_format_event(event)}")
    for old_ev, new_ev in modified:
        print(f"  ~ {_format_event(old_ev)}  ->  {_format_event(new_ev)}")

    if old_count > 0:
        drop_pct = (len(removed) / old_count) * 100.0
        if drop_pct > max_drop_pct:
            msg = (
                f"{len(removed)}/{old_count} existing events ({drop_pct:.1f}%) "
                f"would be dropped (limit: {max_drop_pct:.1f}%)."
            )
            if force:
                print(f"WARNING: --force set; bypassing dropped-events guard ({msg})")
            else:
                print(
                    f"ERROR: Refusing to overwrite {ics_path}: {msg} "
                    "Review the diff above and re-run with --force if this change is expected."
                )
                sys.exit(1)


def parse_schedule(
    html_path: Path = ROOT / CONFIG["html_file"],
    ics_path: Path = ROOT / CONFIG["ics_file"],
    *,
    force: bool = False,
    max_drop_pct: float = DEFAULT_MAX_DROP_PCT,
) -> None:
    soup = BeautifulSoup(html_path.read_text(encoding="utf-8"), "html.parser")
    year = _extract_year(soup)
    courses = CONFIG["courses"]
    entries = _extract_entries(soup, courses, CONFIG["default_course"])

    if not entries:
        print("Could not find any scheduled events matching the expected format.")
        sys.exit(1)

    cal = Calendar()
    cal.extra.append(ContentLine(name="X-WR-CALNAME", value=CONFIG["calendar_name"]))
    cal.extra.append(ContentLine(name="X-WR-TIMEZONE", value=CONFIG["timezone"]))

    tz = ZoneInfo(CONFIG["timezone"])
    uid_counts: dict[str, int] = {}

    months = [_start_month(e.date_str) for e in entries]
    seen_first_half = False
    for idx, entry in enumerate(entries):
        month = months[idx]
        if month is not None and 1 <= month <= 6:
            seen_first_half = True
        has_later_first_half = any(m is not None and 1 <= m <= 6 for m in months[idx + 1 :])
        entry_year = year - 1 if (month == 12 and not seen_first_half and has_later_first_half) else year

        for day in _expand_date_token(entry.date_str, entry_year):
            cal.events.append(_build_event_for_date(day, entry, courses[entry.course_key], tz, uid_counts))

    if not cal.events:
        print("Could not build any valid events from matched schedule entries.")
        sys.exit(1)

    output = _fixup_ics(cal.serialize())
    parsed_new = Calendar(output)
    _check_diff_and_guard(ics_path, parsed_new, force=force, max_drop_pct=max_drop_pct)

    ics_path.write_bytes(output.encode("utf-8"))
    print(f"Success! Wrote {len(cal.events)} events to {ics_path}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Parse Diavolo disc golf schedule HTML into an ICS file.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass the dropped-events safety guard (use after reviewing year cutovers or format changes).",
    )
    parser.add_argument(
        "--max-drop-pct",
        type=float,
        default=DEFAULT_MAX_DROP_PCT,
        help=f"Maximum percentage of existing events allowed to be dropped without --force (default: {DEFAULT_MAX_DROP_PCT}).",
    )
    args = parser.parse_args(argv)
    parse_schedule(force=args.force, max_drop_pct=args.max_drop_pct)


if __name__ == "__main__":
    main()
