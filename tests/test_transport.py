from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.client import IncompleteRead
import io
import ssl
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest

from multiedge import transport


REQUEST = Request("https://example.test/quotes")


def rate_limit(wait):
    return HTTPError(REQUEST.full_url, 429, "rate limited", {"Retry-After": wait}, None)


@pytest.fixture
def clock(monkeypatch):
    now, pauses = [100], []

    def sleep(seconds):
        pauses.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(transport, "monotonic", lambda: now[0])
    monkeypatch.setattr(transport, "sleep", sleep)
    return pauses


@pytest.mark.parametrize("as_date", [False, True])
def test_retry_after_then_truncated_body_then_success(clock, monkeypatch, as_date):
    class Truncated(io.BytesIO):
        def read(self):
            raise IncompleteRead(b"partial", 70)

    instant = datetime(2026, 12, 4, tzinfo=timezone.utc)

    class WallClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    monkeypatch.setattr(transport, "datetime", WallClock)
    retry_after = format_datetime(instant + timedelta(seconds=2), usegmt=True) if as_date else "2"
    provider = Mock(side_effect=[rate_limit(retry_after), Truncated(), io.BytesIO(b"complete")])
    monkeypatch.setattr(transport.urllib.request, "urlopen", provider)

    assert transport.read_url(REQUEST, budget=5, timeout=9) == b"complete"
    assert clock == [2, 1]
    assert [call.kwargs["timeout"] for call in provider.call_args_list] == [5, 3, 2]


@pytest.mark.parametrize("failure", [
    HTTPError(REQUEST.full_url, 403, "forbidden", {}, None),
    rate_limit("60"),
    URLError(ssl.SSLCertVerificationError("invalid certificate")),
])
def test_permanent_or_long_provider_wait_does_not_retry(clock, monkeypatch, failure):
    provider = Mock(side_effect=failure)
    monkeypatch.setattr(transport.urllib.request, "urlopen", provider)
    with pytest.raises(type(failure)) as caught:
        transport.read_url(REQUEST, budget=5)
    assert caught.value is failure
    assert provider.call_count == 1 and not clock


def test_expired_batch_deadline_does_not_contact_provider(clock, monkeypatch):
    provider = Mock()
    monkeypatch.setattr(transport.urllib.request, "urlopen", provider)
    with pytest.raises(TimeoutError, match="budget"):
        transport.read_url(REQUEST, deadline=100)
    provider.assert_not_called()


def test_repeated_truncation_is_an_isolatable_transport_error(clock, monkeypatch):
    provider = Mock(side_effect=IncompleteRead(b"partial", 70))
    monkeypatch.setattr(transport.urllib.request, "urlopen", provider)
    with pytest.raises(OSError, match="truncated"):
        transport.read_url(REQUEST)
    assert provider.call_count == 3 and clock == [.5, 1]
