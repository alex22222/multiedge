"""日期范围缓存必须能复用，并按截止日截断。"""
from datetime import date, datetime
import io
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import pytest

from multiedge.data import fetch_daily, fetch_daily_chunked
from multiedge.dashboard import cached_frames
from multiedge.forward_calendar import session_dates


DATA = Path(__file__).resolve().parent.parent / "data"


def test_long_cache_reused_without_network_or_future_rows():
    with patch("urllib.request.urlopen", side_effect=AssertionError("不应联网")):
        df = fetch_daily_chunked("GOOGL", "2023-06-01", "2025-08-01", str(DATA))
    assert len(df) >= 330
    assert str(df.index[-1].date()) == "2025-08-01"
    assert df.index.is_unique


def test_new_short_cache_does_not_hide_older_replay_history(tmp_path):
    (tmp_path / "ABC_2025-01-01_2025-01-02.csv").write_text("Date,Open,High,Low,Close,Volume\n2025-01-01,100,102,99,101,10\n2025-01-02,101,103,100,102,11\n")
    (tmp_path / "ABC_2026-01-01_2026-01-02.csv").write_text("Date,Open,High,Low,Close,Volume\n2026-01-01,110,112,109,111,12\n2026-01-02,111,113,110,112,13\n")
    frames = cached_frames(["ABC"], tmp_path)
    assert len(frames["ABC"]) == 4
    assert "2025-01-01" in frames["ABC"].index


def mw_csv(days, *, index=False):
    header = "Date,Open,High,Low,Close" + ("" if index else ",Volume")
    values = '100,103,99,102' + ("" if index else ',"1,234"')
    return (header + "\n" + "".join(f"{day},{values}\n" for day in days)).encode()


@pytest.mark.parametrize("broken, message", [
    (b"Date,Open,High,Low,Close,Volume\n2026-11-27,bad,103,99,102,100\n", "CSV 无效"),
    (mw_csv(["2026-11-27"]), "未覆盖"),
    (mw_csv(["2026-11-23", "2026-11-25", "2026-11-27"]), "缺少交易日 2026-11-24"),
    (mw_csv(["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27"]).replace(b",99,", b",inf,"), "非有限"),
    (mw_csv(["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27"], index=True), "成交量列"),
    (b"<html>not csv</html>", "CSV 无效"),
])
def test_bad_marketwatch_response_never_occupies_exact_cache(tmp_path, broken, message):
    args = ("ABC", "2026-11-23", "2026-11-27", tmp_path)
    with patch("urllib.request.urlopen", return_value=io.BytesIO(broken)) as request:
        with pytest.raises(ValueError, match=message):
            fetch_daily(*args, sleep=0)
    assert request.call_count == 1
    assert not list(tmp_path.glob("*.csv"))
    valid = mw_csv(["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27"])
    with patch("urllib.request.urlopen", return_value=io.BytesIO(valid)):
        df = fetch_daily(*args, sleep=0)
    assert df.Volume.tolist() == [1234] * 4
    with patch("urllib.request.urlopen", side_effect=AssertionError("validated cache should be reused")):
        assert fetch_daily(*args, sleep=0).equals(df)


def test_invalid_legacy_marketwatch_csv_is_only_replaced_by_a_valid_window(tmp_path):
    path = tmp_path / "SPX_2026-11-23_2026-11-29.csv"
    bad = b"Date,Open,High,Low,Close\n2026-11-27,bad,102,98,101\n"
    path.write_bytes(bad)
    args = ("SPX", "2026-11-23", "2026-11-29", tmp_path)
    with patch("urllib.request.urlopen", return_value=io.BytesIO(mw_csv(["2026-11-27"], index=True))):
        with pytest.raises(ValueError, match="未覆盖"):
            fetch_daily_chunked(*args, pause=0)
    assert path.read_bytes() == bad
    valid = mw_csv(["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27"], index=True)
    with patch("urllib.request.urlopen", return_value=io.BytesIO(valid)):
        df = fetch_daily_chunked(*args, pause=0)
    assert len(df) == 4 and str(df.index[-1].date()) == "2026-11-27"
    assert "Volume" not in df and path.read_bytes() == valid


def test_long_marketwatch_fetch_resumes_verified_chunks_after_truncated_window(tmp_path):
    seen = []

    def provider(request, **kwargs):
        params = parse_qs(urlsplit(request.full_url).query)
        a, b = [datetime.strptime(params[key][0].split()[0], "%m/%d/%Y").date()
                for key in ("startdate", "enddate")]
        seen.append((a, b))
        sessions = list(session_dates(a, b))
        assert len(sessions) <= 250
        if len(seen) == 2:
            sessions = sessions[-1:]
        return io.BytesIO(mw_csv(sessions))

    start, end = "2026-01-02", "2027-07-30"
    with patch("urllib.request.urlopen", side_effect=provider):
        with pytest.raises(ValueError, match="未覆盖"):
            fetch_daily_chunked("ABC", start, end, tmp_path, chunk_days=1000, pause=0)
        assert len(list(tmp_path.glob("ABC_*.csv"))) == 1
        complete = fetch_daily_chunked("ABC", start, end, tmp_path, chunk_days=1000, pause=0)
    assert len(seen) == 3 and seen[1] == seen[2]
    assert list(complete.index.date) == list(session_dates(date.fromisoformat(start), date.fromisoformat(end)))
