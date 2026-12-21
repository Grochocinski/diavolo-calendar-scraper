import json
import re
from pathlib import Path

import pytest
from ics import Calendar, Event

from parse_schedule import VTIMEZONE_NEW_YORK, _fixup_ics, _parse_time, parse_schedule

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SNAPSHOT_HTML = FIXTURES_DIR / "website_snapshot_20261220.html"
EXPECTED_JSON = FIXTURES_DIR / "website_snapshot_20261220_expected.json"


def _serialize_event(event: Event) -> dict[str, object]:
    assert event.begin is not None
    assert event.end is not None
    if event.all_day:
        begin = event.begin.date().isoformat()
        end = event.end.date().isoformat()
    else:
        begin = event.begin.isoformat()
        end = event.end.isoformat()
    return {
        "begin": begin,
        "end": end,
        "all_day": event.all_day,
        "summary": event.summary,
        "description": event.description,
        "location": event.location,
    }


def _strip_dtstamp(ics_text: str) -> str:
    return "\r\n".join(
        line for line in ics_text.split("\r\n") if not line.startswith("DTSTAMP:")
    )


class TestParseTime:
    def test_simple_pm(self) -> None:
        assert _parse_time("4pm") == (16, 0)

    def test_simple_am(self) -> None:
        assert _parse_time("4am") == (4, 0)

    def test_noon(self) -> None:
        """12pm is noon, not midnight."""
        assert _parse_time("12pm") == (12, 0)

    def test_midnight(self) -> None:
        """12am is midnight (hour 0), not noon."""
        assert _parse_time("12am") == (0, 0)

    def test_with_minutes_pm(self) -> None:
        assert _parse_time("4:30pm") == (16, 30)

    def test_with_minutes_am(self) -> None:
        assert _parse_time("12:30am") == (0, 30)

    def test_uppercase(self) -> None:
        assert _parse_time("4PM") == (16, 0)

    def test_strips_whitespace(self) -> None:
        assert _parse_time("  4pm  ") == (16, 0)

    def test_invalid_returns_none(self) -> None:
        assert _parse_time("not a time") is None

    def test_empty_returns_none(self) -> None:
        assert _parse_time("") is None

    def test_no_period_returns_none(self) -> None:
        """A bare number without am/pm is not a valid time."""
        assert _parse_time("4") is None


class TestFixupIcs:
    def _minimal_ics(self, vtimezone: str = "", extra_body: str = "") -> str:
        return (
            "BEGIN:VCALENDAR\r\n"
            "PRODID:-//test//test//EN\r\n"
            "VERSION:2.0\r\n"
            f"{vtimezone}"
            f"{extra_body}"
            "END:VCALENDAR\r\n"
        )

    def test_tzid_leading_slash_removed(self) -> None:
        vtimezone = "BEGIN:VTIMEZONE\r\nTZID:America/New_York\r\nEND:VTIMEZONE\r\n"
        ics = self._minimal_ics(
            vtimezone=vtimezone,
            extra_body=(
                "BEGIN:VEVENT\r\n"
                "DTSTART;TZID=/America/New_York:20260115T160000\r\n"
                "DTEND;TZID=/America/New_York:20260115T220000\r\n"
                "END:VEVENT\r\n"
            ),
        )
        result = _fixup_ics(ics)
        assert "TZID=/America/New_York" not in result
        assert "TZID=America/New_York" in result

    def test_vtimezone_replaced_with_standard_block(self) -> None:
        vtimezone = (
            "BEGIN:VTIMEZONE\r\n"
            "TZID:America/New_York\r\n"
            "BEGIN:STANDARD\r\n"
            "TZOFFSETFROM:-0400\r\n"
            "TZOFFSETTO:-0500\r\n"
            "END:STANDARD\r\n"
            "END:VTIMEZONE\r\n"
        )
        result = _fixup_ics(self._minimal_ics(vtimezone=vtimezone))
        assert VTIMEZONE_NEW_YORK in result
        assert "BEGIN:STANDARD\r\nTZOFFSETFROM" not in result

    def test_xwr_properties_moved_after_prodid(self) -> None:
        vtimezone = "BEGIN:VTIMEZONE\r\nTZID:America/New_York\r\nEND:VTIMEZONE\r\n"
        extra = (
            "X-WR-CALNAME:Diavolo Disc Golf\r\n"
            "X-WR-TIMEZONE:America/New_York\r\n"
        )
        result = _fixup_ics(self._minimal_ics(vtimezone=vtimezone, extra_body=extra))
        prodid_pos = result.index("PRODID:")
        xwr_pos = result.index("X-WR-")
        version_pos = result.index("VERSION:")
        assert prodid_pos < xwr_pos < version_pos

    def test_no_xwr_properties_leaves_no_blank_line(self) -> None:
        result = _fixup_ics(self._minimal_ics())
        assert "\r\n\r\n" not in result


class TestWebsiteSnapshot:
    """End-to-end snapshot tests against a point-in-time capture of carync.gov (2026-12-20)."""

    def test_all_events_match_expected_manifest(self, tmp_path: Path) -> None:
        ics_path = tmp_path / "diavolo_schedule.ics"
        parse_schedule(SNAPSHOT_HTML, ics_path)

        cal = Calendar(ics_path.read_text(encoding="utf-8"))
        actual = sorted(
            (_serialize_event(e) for e in cal.events),
            key=lambda e: (str(e["begin"]), str(e["summary"])),
        )
        expected = json.loads(EXPECTED_JSON.read_text(encoding="utf-8"))

        assert len(actual) == len(expected) == 51
        assert actual == expected

    def test_rfc5545_structure_and_metadata(self, tmp_path: Path) -> None:
        ics_path = tmp_path / "diavolo_schedule.ics"
        parse_schedule(SNAPSHOT_HTML, ics_path)
        raw_bytes = ics_path.read_bytes()
        text = raw_bytes.decode("utf-8")

        # RFC 5545 requires CRLF line endings everywhere (no bare LF).
        assert b"\r\n" in raw_bytes
        assert b"\n" not in raw_bytes.replace(b"\r\n", b"")

        assert "X-WR-CALNAME:Diavolo Disc Golf\r\n" in text
        assert "X-WR-TIMEZONE:America/New_York\r\n" in text
        assert VTIMEZONE_NEW_YORK in text
        assert "TZID=/America/" not in text
        # Footer "Updated on 01/22/2021" must not be picked up as a schedule event.
        assert "20210122" not in text

    def test_uids_are_unique_and_deterministic(self, tmp_path: Path) -> None:
        first_path = tmp_path / "first.ics"
        second_path = tmp_path / "second.ics"
        parse_schedule(SNAPSHOT_HTML, first_path)
        parse_schedule(SNAPSHOT_HTML, second_path)

        first_text = first_path.read_text(encoding="utf-8")
        second_text = second_path.read_text(encoding="utf-8")
        assert _strip_dtstamp(first_text) == _strip_dtstamp(second_text)

        cal = Calendar(first_text)
        uids = [e.uid for e in cal.events]
        assert len(uids) == len(set(uids)) == 51
        for uid in uids:
            assert uid is not None
            assert re.fullmatch(r"[0-9a-f]{16}@diavolo-calendar-scraper", uid)


class TestEdgeCases:
    def test_no_events_exits_nonzero(self, tmp_path: Path) -> None:
        empty_html = tmp_path / "empty.html"
        empty_html.write_text("<html><body><p>No schedule here.</p></body></html>", encoding="utf-8")
        with pytest.raises(SystemExit) as exc_info:
            parse_schedule(empty_html, tmp_path / "out.ics")
        assert exc_info.value.code != 0

    def test_same_day_same_course_events_get_distinct_uids(self, tmp_path: Path) -> None:
        html = tmp_path / "dup.html"
        html.write_text(
            "<html><body><h3>2026 Schedule</h3><div>"
            "<div>06/10 | Closed Course | (8am-12pm) Morning Session</div>"
            "<div>06/10 | Open Flex | (1pm-5pm) Afternoon Session</div>"
            "</div></body></html>",
            encoding="utf-8",
        )
        ics_path = tmp_path / "out.ics"
        parse_schedule(html, ics_path)
        cal = Calendar(ics_path.read_text(encoding="utf-8"))
        assert len(cal.events) == 2
        assert len({e.uid for e in cal.events}) == 2

    def test_invalid_date_is_skipped(self, tmp_path: Path) -> None:
        html = tmp_path / "bad_date.html"
        html.write_text(
            "<html><body><h3>2026 Schedule</h3><div>"
            "<div>02/30 | Closed Course | Impossible Date</div>"
            "<div>03/01 | Open Flex | Valid Event</div>"
            "</div></body></html>",
            encoding="utf-8",
        )
        ics_path = tmp_path / "out.ics"
        parse_schedule(html, ics_path)
        cal = Calendar(ics_path.read_text(encoding="utf-8"))
        assert len(cal.events) == 1
        assert cal.events[0].description == "Valid Event"

    def test_mid_description_time_range_collapses_whitespace(self, tmp_path: Path) -> None:
        html = tmp_path / "mid_time.html"
        html.write_text(
            "<html><body><h3>2026 Schedule</h3><div>"
            "<div>05/01 | Closed Course | League 4:30pm-9:15pm Night Round</div>"
            "</div></body></html>",
            encoding="utf-8",
        )
        ics_path = tmp_path / "out.ics"
        parse_schedule(html, ics_path)
        cal = Calendar(ics_path.read_text(encoding="utf-8"))
        assert len(cal.events) == 1
        event = cal.events[0]
        assert event.begin is not None and event.begin.isoformat() == "2026-05-01T16:30:00-04:00"
        assert event.end is not None and event.end.isoformat() == "2026-05-01T21:15:00-04:00"
        assert event.description == "League Night Round"
