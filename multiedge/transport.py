"""Bounded retries for idempotent market-data GETs; callers validate the payload."""
from datetime import datetime, timezone
import errno
from email.utils import parsedate_to_datetime
from http.client import HTTPException, IncompleteRead, RemoteDisconnected
import socket
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
import urllib.request


_RETRY_STATUS = {408, 429, 500, 502, 503, 504}
_RETRY_ERRNO = {errno.ECONNABORTED, errno.ECONNREFUSED, errno.ECONNRESET,
                errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EPIPE, errno.ETIMEDOUT}


def _transient(error):
    if isinstance(error, HTTPError):
        return error.code in _RETRY_STATUS
    if isinstance(error, URLError):
        error = error.reason
    return (isinstance(error, (TimeoutError, ConnectionError, IncompleteRead, RemoteDisconnected))
            or isinstance(error, socket.gaierror) and error.errno == socket.EAI_AGAIN
            or isinstance(error, OSError) and error.errno in _RETRY_ERRNO)


def _retry_after(error):
    value = error.headers.get("Retry-After") if isinstance(error, HTTPError) and error.headers else None
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        try:
            stamp = parsedate_to_datetime(value)
            return max(0, (stamp.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()) if stamp.tzinfo else 0
        except (ValueError, TypeError, OverflowError):
            return 0


def read_url(request, *, timeout=8, budget=24, deadline=None):
    """Read a response, retrying at most twice within the available time budget.

    The timeout bounds socket inactivity, not DNS lookup or total streaming time.
    No retry is initiated if the provider's requested pause will not fit.
    """
    stop = monotonic() + budget
    if deadline is not None:
        stop = min(stop, deadline)
    for attempt in range(3):
        remaining = stop - monotonic()
        if remaining <= 0:
            raise TimeoutError("market data request budget exhausted")
        try:
            with urllib.request.urlopen(request, timeout=min(timeout, remaining)) as response:
                body = response.read()  # IncompleteRead can be raised after headers arrived.
            return body
        except (OSError, HTTPException) as error:
            pause = max(.5 * 2 ** attempt, _retry_after(error))
            retry = attempt < 2 and _transient(error) and pause < stop - monotonic()
            if isinstance(error, HTTPError):
                error.close()
            if not retry:
                if isinstance(error, IncompleteRead):
                    raise OSError("market data response body was truncated") from error
                if isinstance(error, HTTPException) and not isinstance(error, OSError):
                    raise OSError(f"invalid market data HTTP response: {error}") from error
                raise
            sleep(pause)
