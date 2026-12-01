"""Reject malformed quotes, retain the evidence, and retry only fresh OHLCV failures."""
import hashlib
import json
from unittest.mock import patch

import pytest

from multiedge.market import fetch_yahoo_daily
from tests.test_market import payload, response


def invalid_quote():
    value = payload()
    value["chart"]["result"][0]["indicators"]["quote"][0]["high"][0] = 99
    return value


def test_invalid_first_quote_retries_and_accepts_only_a_valid_second_response(tmp_path):
    bad, good = invalid_quote(), payload()
    with patch("urllib.request.urlopen", side_effect=[response(bad), response(good)]) as request:
        frame = fetch_yahoo_daily("GOOGL", "2025-01-02", "2025-01-03", tmp_path)
    assert request.call_count == 2 and frame.iloc[0].High == 104 and frame.iloc[0].Close == 103
    rejected = frame.attrs["rejected_attempts"]
    assert len(rejected) == 1 and "2025-01-02" in rejected[0]["error"]
    assert json.loads((tmp_path / "raw" / f"{rejected[0]['raw_sha256']}.json").read_bytes()) == bad
    accepted = json.loads((tmp_path / "raw" / f"{frame.attrs['raw_sha256']}.json").read_bytes())
    assert accepted == good
    with patch("urllib.request.urlopen", side_effect=AssertionError("verified cache must not refetch")):
        cached = fetch_yahoo_daily("GOOGL", "2025-01-02", "2025-01-03", tmp_path)
    assert cached.attrs == frame.attrs


def test_persistent_invalid_quotes_are_quarantined_without_a_price_cache(tmp_path):
    with patch("urllib.request.urlopen", side_effect=lambda *a, **k: response(invalid_quote())) as request:
        with pytest.raises(ValueError, match="OHLCV"):
            fetch_yahoo_daily("GOOGL", "2025-01-02", "2025-01-03", tmp_path)
    assert request.call_count == 2
    assert not list(tmp_path.glob("*.csv")) and not list(tmp_path.glob("*.meta.json"))
    failures = [json.loads(p.read_text()) for p in (tmp_path / "rejected").glob("*.json")]
    assert len(failures) == 2
    assert all("2025-01-02" in x["error"] and x["ticker"] == "GOOGL" for x in failures)
    for failure in failures:
        raw = (tmp_path / "raw" / f"{failure['raw_sha256']}.json").read_bytes()
        assert hashlib.sha256(raw).hexdigest() == failure["raw_sha256"]


def test_even_a_tiny_invalid_range_is_not_silently_normalized(tmp_path):
    value = payload()
    value["chart"]["result"][0]["indicators"]["quote"][0]["high"][0] = 103 - 1e-8
    with patch("urllib.request.urlopen", side_effect=lambda *a, **k: response(value)):
        with pytest.raises(ValueError, match="OHLCV"):
            fetch_yahoo_daily("GOOGL", "2025-01-02", "2025-01-03", tmp_path)
    assert not list(tmp_path.glob("*.csv"))


def test_wrong_symbol_is_archived_but_not_retried_or_accepted(tmp_path):
    with patch("urllib.request.urlopen", return_value=response(payload("NVDA"))) as request:
        with pytest.raises(ValueError, match="symbol"):
            fetch_yahoo_daily("GOOGL", "2025-01-02", "2025-01-03", tmp_path)
    assert request.call_count == 1 and len(list((tmp_path / "rejected").glob("*.json"))) == 1
    assert not list(tmp_path.glob("*.csv"))


def test_tampered_rejected_evidence_blocks_cache_without_refetch(tmp_path):
    with patch("urllib.request.urlopen", side_effect=[response(invalid_quote()), response(payload())]):
        frame = fetch_yahoo_daily("GOOGL", "2025-01-02", "2025-01-03", tmp_path)
    rejected = frame.attrs["rejected_attempts"][0]
    (tmp_path / "raw" / f"{rejected['raw_sha256']}.json").write_text("tampered")
    with patch("urllib.request.urlopen", side_effect=AssertionError("cache corruption must not refetch")):
        with pytest.raises(ValueError, match="cache"):
            fetch_yahoo_daily("GOOGL", "2025-01-02", "2025-01-03", tmp_path)
