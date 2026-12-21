import json
import re
from pathlib import Path

import pytest
from ics import Calendar, Event

from parse_schedule import VTIMEZONE_NEW_YORK, _fixup_ics, _parse_time, parse_schedule

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SNAPSHOT_HTML = FIXTURES_DIR / "website_snapshot_20261220.html"
EXPECTED_JSON = FIXTURES_DIR / "website_snapshot_20261220_expected.json"
LEGACY_SNAPSHOT_HTML = FIXTURES_DIR / "website_snapshot_20260123.html"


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

    def test_with_periods(self) -> None:
        assert _parse_time("4 p.m.") == (16, 0)
        assert _parse_time("12 a.m.") == (0, 0)
        assert _parse_time("5:30 p.m.") == (17, 30)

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
    """End-to-end snapshot tests against point-in-time captures of carync.gov."""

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

    def test_legacy_pre_2026_format_exits_nonzero(self, tmp_path: Path) -> None:
        """Unrecognized legacy prose/table layout (2026-01-23) must fail loudly."""
        out = tmp_path / "out.ics"
        with pytest.raises(SystemExit) as exc_info:
            parse_schedule(LEGACY_SNAPSHOT_HTML, out)
        assert exc_info.value.code != 0
        assert not out.exists()


class TestParserResilience:
    """Format variations observed in historical carync.gov edits."""

    def test_single_digit_dates_and_course_closed_status(self, tmp_path: Path) -> None:
        html = tmp_path / "single_digit.html"
        html.write_text(
            "<html><body><h3>2027 Schedule</h3><div>"
            "<div>1/4 | Open Flex | Winter Singles</div>"
            "<div>5/7 | Course Closed | (4 p.m. - 10 p.m.) Summer Doubles | Middle Creek</div>"
            "</div></body></html>",
            encoding="utf-8",
        )
        ics_path = tmp_path / "out.ics"
        parse_schedule(html, ics_path)
        cal = Calendar(ics_path.read_text(encoding="utf-8"))
        events = sorted(cal.events, key=lambda e: str(e.begin))
        assert len(events) == 2

        assert events[0].all_day
        assert events[0].begin is not None and events[0].begin.date().isoformat() == "2027-01-04"
        assert events[0].summary == "Diavolo at New Hope: Open Flex"

        assert not events[1].all_day
        assert events[1].begin is not None and events[1].begin.isoformat() == "2027-05-07T16:00:00-04:00"
        assert events[1].end is not None and events[1].end.isoformat() == "2027-05-07T22:00:00-04:00"
        assert events[1].summary == "Middle Creek: Course Closed"
        assert events[1].description == "Summer Doubles"

    def test_date_ranges_expand_to_daily_events(self, tmp_path: Path) -> None:
        html = tmp_path / "ranges.html"
        html.write_text(
            "<html><body><h3>2027 Schedule</h3><div>"
            "<div>03/21-03/22 | Closed Course | NC State Tournament</div>"
            "<div>7/25-27 | Closed Course | Greater Raleigh Open</div>"
            "<div>02/28\u201303/01 | Closed Course | Cross-Month Event</div>"
            "</div></body></html>",
            encoding="utf-8",
        )
        ics_path = tmp_path / "out.ics"
        parse_schedule(html, ics_path)
        cal = Calendar(ics_path.read_text(encoding="utf-8"))
        dates = sorted(e.begin.date().isoformat() for e in cal.events if e.begin)
        assert dates == [
            "2027-02-28",
            "2027-03-01",
            "2027-03-21",
            "2027-03-22",
            "2027-07-25",
            "2027-07-26",
            "2027-07-27",
        ]

    def test_leading_december_date_resolves_to_previous_year(self, tmp_path: Path) -> None:
        html = tmp_path / "cross_year.html"
        html.write_text(
            "<html><body><h3>2027 Schedule</h3><div>"
            "<div>12/27 | Open Flex | Winter Singles Opener</div>"
            "<div>01/03 | Open Flex | Winter Singles Week 2</div>"
            "<div>12/18 | Closed Course | Members Championship</div>"
            "</div></body></html>",
            encoding="utf-8",
        )
        ics_path = tmp_path / "out.ics"
        parse_schedule(html, ics_path)
        cal = Calendar(ics_path.read_text(encoding="utf-8"))
        dates = sorted(e.begin.date().isoformat() for e in cal.events if e.begin)
        assert dates == ["2026-12-27", "2027-01-03", "2027-12-18"]


class TestDropGuardAndDiff:
    def _write_schedule(self, path: Path, year: int, dates: list[str]) -> None:
        rows = "".join(f"<div>{d} | Closed Course | Event {d}</div>" for d in dates)
        path.write_text(f"<html><body><h3>{year} Schedule</h3><div>{rows}</div></body></html>", encoding="utf-8")

    def test_small_drop_within_threshold_succeeds_and_prints_diff(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        old_html = tmp_path / "old.html"
        new_html = tmp_path / "new.html"
        ics_path = tmp_path / "schedule.ics"

        self._write_schedule(old_html, 2026, ["01/01", "01/02", "01/03", "01/04", "01/05"])
        parse_schedule(old_html, ics_path)

        # Drop 1 of 5 (20.0% — right at the limit, should pass) and add 1 new event.
        self._write_schedule(new_html, 2026, ["01/01", "01/02", "01/03", "01/04", "01/06"])
        parse_schedule(new_html, ics_path)

        out = capsys.readouterr().out
        assert "+1 added, -1 removed" in out
        assert "- 2026-01-05" in out
        assert "+ 2026-01-06" in out
        cal = Calendar(ics_path.read_text(encoding="utf-8"))
        assert len(cal.events) == 5

    def test_drop_over_20_pct_aborts_without_overwriting(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        old_html = tmp_path / "old.html"
        new_html = tmp_path / "new.html"
        ics_path = tmp_path / "schedule.ics"

        self._write_schedule(old_html, 2026, ["01/01", "01/02", "01/03", "01/04", "01/05"])
        parse_schedule(old_html, ics_path)
        original_bytes = ics_path.read_bytes()

        # Drop 2 of 5 (40% > 20%) -> must fail and preserve original ICS.
        self._write_schedule(new_html, 2026, ["01/01", "01/02", "01/03"])
        with pytest.raises(SystemExit) as exc_info:
            parse_schedule(new_html, ics_path)

        assert exc_info.value.code != 0
        assert ics_path.read_bytes() == original_bytes
        out = capsys.readouterr().out
        assert "40.0%" in out
        assert "--force" in out

    def test_year_cutover_requires_force_even_with_same_event_count(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        old_html = tmp_path / "2026.html"
        new_html = tmp_path / "2027.html"
        ics_path = tmp_path / "schedule.ics"

        self._write_schedule(old_html, 2026, ["01/01", "02/01", "03/01"])
        self._write_schedule(new_html, 2027, ["01/01", "02/01", "03/01"])
        parse_schedule(old_html, ics_path)

        # Without --force: 100% of 2026 UIDs are dropped -> blocked.
        with pytest.raises(SystemExit) as exc_info:
            parse_schedule(new_html, ics_path)
        assert exc_info.value.code != 0

        # With --force: bypasses guard and writes 2027 schedule.
        parse_schedule(new_html, ics_path, force=True)
        out = capsys.readouterr().out
        assert "WARNING: --force set" in out
        cal = Calendar(ics_path.read_text(encoding="utf-8"))
        assert sorted(e.begin.date().isoformat() for e in cal.events if e.begin) == [
            "2027-01-01",
            "2027-02-01",
            "2027-03-01",
        ]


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
