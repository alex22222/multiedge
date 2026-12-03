"""Strict forward daily requests only publish data for the requested session."""
import hashlib
import json
from unittest.mock import patch

import pytest

from multiedge import market
from tests.test_market import payload, response


REQUEST = ("GOOGL", "2025-01-02", "2025-01-03")
CSV_NAME = "GOOGL_2025-01-02_2025-01-03.csv"


def _short():
    value = payload()
    value["chart"]["result"][0]["indicators"]["quote"][0]["low"][1] = None
    return value


def test_legacy_cache_reuses_its_historical_short_end_and_exact_bytes(tmp_path):
    with patch("urllib.request.urlopen", return_value=response(_short())):
        assert market.fetch_yahoo_daily(*REQUEST, tmp_path).attrs["actual_end"] == "2025-01-02"
    csv = tmp_path / CSV_NAME
    meta = csv.with_suffix(".meta.json")
    saved = csv.read_bytes(), meta.read_bytes()
    with patch("urllib.request.urlopen", side_effect=AssertionError("legacy exact cache must be reused")):
        assert market.fetch_yahoo_daily(*REQUEST, tmp_path).attrs["actual_end"] == "2025-01-02"
    assert saved == (csv.read_bytes(), meta.read_bytes())
    assert not (tmp_path / "superseded").exists()


def test_strict_retry_supersedes_only_verified_cache_and_retains_exact_prior_sources(tmp_path):
    with patch("urllib.request.urlopen", return_value=response(_short())):
        partial = market.fetch_yahoo_daily(*REQUEST, tmp_path)
    csv = tmp_path / CSV_NAME
    meta = csv.with_suffix(".meta.json")
    prior_csv, prior_meta = csv.read_bytes(), meta.read_bytes()
    raw = tmp_path / partial.attrs["raw_artifact"]
    prior_raw = raw.read_bytes()
    with patch("urllib.request.urlopen", return_value=response(payload())):
        complete = market.fetch_yahoo_daily(*REQUEST, tmp_path, require_end=True)
    assert complete.attrs["actual_end"] == REQUEST[-1] and len(complete) == 2
    archive = tmp_path / "superseded" / hashlib.sha256(prior_meta).hexdigest()
    assert (archive / csv.name).read_bytes() == prior_csv
    assert (archive / meta.name).read_bytes() == prior_meta
    assert raw.read_bytes() == prior_raw
    assert csv.read_bytes() != prior_csv and meta.read_bytes() != prior_meta
    with patch("urllib.request.urlopen", side_effect=AssertionError("complete cache must be reused")):
        cached = market.fetch_yahoo_daily(*REQUEST, tmp_path, require_end=True)
    assert cached.attrs == complete.attrs


@pytest.mark.parametrize("existing", [False, True])
def test_strict_short_response_keeps_raw_receipts_and_does_not_install_stale_bytes(existing, tmp_path):
    csv = tmp_path / CSV_NAME
    meta = csv.with_suffix(".meta.json")
    if existing:
        with patch("urllib.request.urlopen", return_value=response(_short())):
            market.fetch_yahoo_daily(*REQUEST, tmp_path)
        saved = csv.read_bytes(), meta.read_bytes()
    with patch("urllib.request.urlopen", side_effect=lambda *a, **k: response(_short())):
        with pytest.raises(ValueError, match="2025-01-03"):
            market.fetch_yahoo_daily(*REQUEST, tmp_path, require_end=True)
    if existing:
        assert saved == (csv.read_bytes(), meta.read_bytes())
    else:
        assert not csv.exists() and not meta.exists()
    rejected = [json.loads(path.read_text()) for path in (tmp_path / "rejected").glob("*.json")]
    assert rejected
    for item in rejected:
        assert json.loads((tmp_path / item["raw_artifact"]).read_text()) == _short()
    with patch("urllib.request.urlopen", return_value=response(payload())):
        assert market.fetch_yahoo_daily(*REQUEST, tmp_path, require_end=True).attrs["actual_end"] == REQUEST[-1]


@pytest.mark.parametrize("existing", [False, True])
def test_interrupted_pair_promotion_recovers_without_redownloading(existing, tmp_path, monkeypatch):
    csv = tmp_path / CSV_NAME
    meta = csv.with_suffix(".meta.json")
    if existing:
        with patch("urllib.request.urlopen", return_value=response(_short())):
            market.fetch_yahoo_daily(*REQUEST, tmp_path)
    atomic = market._atomic

    def interrupt(path, data):
        if path == meta:
            raise OSError("interrupted publication")
        atomic(path, data)

    monkeypatch.setattr(market, "_atomic", interrupt)
    with patch("urllib.request.urlopen", return_value=response(payload())):
        with pytest.raises(OSError, match="interrupted publication"):
            market.fetch_yahoo_daily(*REQUEST, tmp_path, require_end=True)
    monkeypatch.setattr(market, "_atomic", atomic)
    with patch("urllib.request.urlopen", side_effect=AssertionError("must recover the staged source")):
        restored = market.fetch_yahoo_daily(*REQUEST, tmp_path, require_end=True)
    assert restored.attrs["actual_end"] == REQUEST[-1]
    assert restored.attrs["source_path"] == str(csv)
    assert hashlib.sha256(csv.read_bytes()).hexdigest() == json.loads(meta.read_bytes())["csv_sha256"]


def test_strict_retry_does_not_hide_corrupt_canonical_bytes(tmp_path):
    with patch("urllib.request.urlopen", return_value=response(_short())):
        market.fetch_yahoo_daily(*REQUEST, tmp_path)
    csv = tmp_path / CSV_NAME
    csv.write_bytes(csv.read_bytes() + b"tampered")
    with patch("urllib.request.urlopen", side_effect=AssertionError("must not replace corrupted cache")):
        with pytest.raises(ValueError, match="cache verification failed"):
            market.fetch_yahoo_daily(*REQUEST, tmp_path, require_end=True)
    assert not (tmp_path / "superseded").exists()
