"""Scheduled NYSE cash-equity sessions for the isolated Paper runner."""
from datetime import date, datetime, time, timedelta
from .scan_status import EARLY_CLOSE, HOLIDAYS, NY


REGULAR_OPEN = time(9, 30)
SCAN_READY = time(16, 30)


def calendar_verified(day: date) -> bool:
    """Whether the published schedule covers the given New York date."""
    return day.year in HOLIDAYS


def session_close(day: date) -> time | None:
    """Scheduled cash-equity close in NY wall time, with a weekday fallback."""
    if day.weekday() >= 5 or day.strftime("%m-%d") in HOLIDAYS.get(day.year, {}):
        return None
    return time(13) if day.isoformat() in EARLY_CLOSE else time(16)


def scan_cutoff(now: datetime) -> date:
    """Latest scheduled session eligible for daily scanning at 16:30 NY time."""
    if now.utcoffset() is None:
        raise ValueError("日线扫描时间必须带时区")
    local = now.astimezone(NY)
    day = local.date()
    if local.time() < SCAN_READY:
        day -= timedelta(days=1)
    while session_close(day) is None:
        day -= timedelta(days=1)
    return day
