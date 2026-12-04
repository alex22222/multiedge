"""The isolated scheduler follows the published NYSE cash-equity calendar."""
from datetime import date, datetime, time

import pytest

from multiedge.forward_calendar import calendar_verified, scan_cutoff, session_close


@pytest.mark.parametrize("day, close", [
    ("2026-12-24", time(13)),
    ("2026-12-25", None),
    ("2026-12-26", None),
    ("2027-01-01", None),
    ("2027-11-25", None),
    ("2027-11-26", time(13)),
    ("2027-12-24", None),
    ("2027-12-31", time(16)),
    ("2028-01-03", time(16)),
    ("2028-03-01", time(16)),
    ("2028-04-14", None),
    ("2028-07-03", time(13)),
    ("2028-07-04", None),
])
def test_verified_exchange_sessions(day, close):
    day = date.fromisoformat(day)
    assert calendar_verified(day)
    assert session_close(day) == close


@pytest.mark.parametrize("observed_at, expected", [
    ("2026-12-24T18:31:00+00:00", "2026-12-23"),
    ("2026-12-24T21:30:00+00:00", "2026-12-24"),
    ("2026-12-25T21:30:00+00:00", "2026-12-24"),
    ("2026-12-28T14:25:00+00:00", "2026-12-24"),
    ("2027-01-04T14:25:00+00:00", "2026-12-31"),
    ("2026-03-06T21:29:59+00:00", "2026-03-05"),
    ("2026-03-06T21:30:00+00:00", "2026-03-06"),
    ("2026-03-09T20:29:59+00:00", "2026-03-06"),
    ("2026-03-09T20:30:00+00:00", "2026-03-09"),
    ("2026-10-30T20:30:00+00:00", "2026-10-30"),
    ("2026-11-02T20:30:00+00:00", "2026-10-30"),
    ("2026-11-02T21:30:00+00:00", "2026-11-02"),
])
def test_scan_date_uses_new_york_cutoff_and_skips_nontrading_days(observed_at, expected):
    assert scan_cutoff(datetime.fromisoformat(observed_at)).isoformat() == expected


def test_unpublished_year_uses_unverified_weekday_fallback():
    weekday, weekend = date(2029, 1, 1), date(2029, 1, 6)
    assert not calendar_verified(weekday)
    assert session_close(weekday) == time(16)
    assert not calendar_verified(weekend)
    assert session_close(weekend) is None


def test_scan_rejects_local_timestamps_without_timezone():
    with pytest.raises(ValueError, match="时区"):
        scan_cutoff(datetime(2026, 12, 24, 16, 30))
