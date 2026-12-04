"""Shared NYSE cash-equity schedule; provider evidence confirms actual bars."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


NY = ZoneInfo("America/New_York")
REGULAR_OPEN = time(9, 30)
SCAN_READY = time(16, 30)

# NYSE Holidays & Trading Hours, checked December 2, 2026.
# https://www.nyse.com/trade/hours-calendars
# Provider observations are still required to confirm actual sessions and data.
_CLOSED = frozenset(map(date.fromisoformat, (
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19",
    "2028-07-04", "2028-09-04", "2028-11-23", "2028-12-25",
)))
_EARLY_CLOSE = frozenset(map(date.fromisoformat, (
    "2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24",
)))


def calendar_verified(day: date) -> bool:
    """Whether the published schedule covers the given New York date."""
    return 2026 <= day.year <= 2028


def session_close(day: date) -> time | None:
    """Scheduled cash-equity close in NY wall time, with a weekday fallback."""
    if day.weekday() >= 5 or day in _CLOSED:
        return None
    return time(13) if day in _EARLY_CLOSE else time(16)


def session_dates(start: date, end: date, *, verified_only: bool = False):
    """Yield inclusive session dates, optionally excluding unverified years."""
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        if (not verified_only or calendar_verified(day)) and session_close(day) is not None:
            yield day


def session_on_or_before(day: date) -> date:
    while session_close(day) is None:
        day -= timedelta(days=1)
    return day


def scan_cutoff(now: datetime) -> date:
    """Latest scheduled session eligible for daily scanning at 16:30 NY time."""
    if now.utcoffset() is None:
        raise ValueError("日线扫描时间必须带时区")
    local = now.astimezone(NY)
    day = local.date()
    if local.time() < SCAN_READY:
        day -= timedelta(days=1)
    return session_on_or_before(day)
