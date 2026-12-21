import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from ics import Calendar, Event
from ics.contentline import ContentLine

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

TIME_RANGE_RE = re.compile(
    r"\(?\s*(\d{1,2}(?::\d{2})?\s*(?:am|pm))\s*[-\u2013]\s*(\d{1,2}(?::\d{2})?\s*(?:am|pm))\s*\)?",
    re.IGNORECASE,
)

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
    """Parse '4pm', '12:30am', etc. into (hour, minute)."""
    raw = raw.strip().lower()
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)$", raw)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    period = m.group(3)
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


def _extract_year(soup: BeautifulSoup) -> str:
    page_text = soup.get_text()
    year_match = re.search(r"(20\d{2})\s+Schedule", page_text, re.IGNORECASE)
    if not year_match:
        year_match = re.search(r"(20\d{2})", page_text)
    return year_match.group(1) if year_match else str(datetime.now().year)


def _extract_entries(soup: BeautifulSoup, courses: dict[str, dict[str, str]], default_course: str) -> list[ScheduleEntry]:
    # Each schedule row lives in a <div> whose text starts with "MM/DD |".
    # The parent div groups several rows; extracting text with "|" as a
    # separator gives us pipe-delimited fields we can split on date
    # boundaries to recover individual entries.
    date_divs = soup.find_all(string=re.compile(r"\s*\d{2}/\d{2}\s*\|"))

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
        for chunk in re.split(r"(?=\d{2}/\d{2}\|)", row):
            fields = [f.strip() for f in chunk.split("|") if f.strip()]
            if len(fields) < 2 or not re.match(r"^\d{2}/\d{2}$", fields[0]):
                continue
            date_str = fields[0]
            status = fields[1].replace("\xa0", " ").strip()
            if not re.match(r"(?:Open|Closed)", status, re.IGNORECASE):
                continue
            desc_fields = fields[2:]
            course_key = default_course
            if desc_fields and desc_fields[-1].lower() in course_keys:
                course_key = desc_fields.pop().lower()
            description = " ".join(desc_fields).replace("\xa0", " ").strip()
            entries.append(ScheduleEntry(date_str=date_str, status=status, description=description, course_key=course_key))
    return entries


def _build_event(
    entry: ScheduleEntry,
    year: str,
    course: dict[str, str],
    tz: ZoneInfo,
    uid_counts: dict[str, int],
) -> Event | None:
    try:
        date_obj = datetime.strptime(f"{entry.date_str}/{year}", "%m/%d/%Y")
    except ValueError:
        return None

    base_key = f"{date_obj.strftime('%Y-%m-%d')}|{entry.course_key}"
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


def parse_schedule(
    html_path: Path = ROOT / CONFIG["html_file"],
    ics_path: Path = ROOT / CONFIG["ics_file"],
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
    for entry in entries:
        event = _build_event(entry, year, courses[entry.course_key], tz, uid_counts)
        if event is not None:
            cal.events.append(event)

    output = _fixup_ics(cal.serialize())
    ics_path.write_bytes(output.encode("utf-8"))
    print(f"Success! Wrote {len(cal.events)} events to {ics_path}")


if __name__ == "__main__":
    parse_schedule()
