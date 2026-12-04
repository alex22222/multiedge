"""MarketWatch 历史日线：切块下载，验证 OHLC(V) 和实际区间后才缓存。"""
import csv
from datetime import date, datetime, timedelta
import io
from pathlib import Path
import re
import time
import urllib.request

import numpy as np
import pandas as pd

from .cache_files import atomic_write
from .forward_calendar import session_close, session_dates
from .transport import read_url

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

_INDEX_SYMBOLS = {"SPX", "SP500", "COMP", "DJIA"}
_OHLC = ("Open", "High", "Low", "Close")
_MAX_CHUNK_OFFSET = 349  # 350 inclusive calendar days have at most 250 weekdays.


def _symbol(value):
    if not isinstance(value, str):
        raise ValueError("MarketWatch 股票代码无效")
    safe = value.upper().removeprefix("^")
    if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,11}", safe):
        raise ValueError("MarketWatch 股票代码无效")
    return safe


def _is_index(symbol):
    return symbol.split(".")[0] in _INDEX_SYMBOLS


def _dates(start, end):
    begin, finish = date.fromisoformat(start), date.fromisoformat(end)
    if begin > finish:
        raise ValueError("行情起点晚于截止日")
    return begin, finish


def mw_url(symbol: str, start: str, end: str) -> str:
    symbol = _symbol(symbol)
    kind = "index" if _is_index(symbol) else "stock"
    sym = symbol.lower()
    s = datetime.strptime(start, "%Y-%m-%d").strftime("%m/%d/%Y")
    e = datetime.strptime(end, "%Y-%m-%d").strftime("%m/%d/%Y")
    return (f"https://www.marketwatch.com/investing/{kind}/{sym}/downloaddatapartial"
            f"?startdate={s}%2000:00:00&enddate={e}%2000:00:00"
            f"&daterange=d30&frequency=p1d&csvdownload=true&downloadpartial=false&newdates=false")


def fetch_daily(symbol: str, start: str, end: str, cache_dir: str = "data",
                sleep: float = 2.0) -> pd.DataFrame:
    """兼容单只下载入口；长区间同样切块以免服务端截断。"""
    return fetch_daily_chunked(symbol, start, end, cache_dir, pause=sleep)


def fetch_daily_chunked(symbol: str, start: str, end: str, cache_dir: str = "data",
                        chunk_days: int = 360, *, deadline=None, pause=2.0) -> pd.DataFrame:
    """分块获取长历史；坏响应不覆盖旧文件，已验证的块可在重试时复用。"""
    symbol = _symbol(symbol)
    begin, finish = _dates(start, end)
    if type(chunk_days) is not int or chunk_days < 0:
        raise ValueError("chunk_days 必须为非负整数")
    root = Path(cache_dir)
    cached = load_cached_daily(symbol, start, end, root)
    if cached is not None:
        return cached
    parts = []
    cur = begin
    while cur <= finish:
        nxt = min(cur + timedelta(days=min(chunk_days, _MAX_CHUNK_OFFSET)), finish)
        if next(session_dates(cur, nxt), None) is not None:
            a, b = cur.isoformat(), nxt.isoformat()
            part = None if (cur, nxt) == (begin, finish) else load_cached_daily(symbol, a, b, root)
            if part is None:
                req = urllib.request.Request(mw_url(symbol, a, b), headers={"User-Agent": UA})
                payload = read_url(req, timeout=12, budget=30, deadline=deadline)
                try:
                    frame = _read_csv(io.StringIO(payload.decode("utf-8-sig"), newline=""))
                except (UnicodeError, ValueError) as error:
                    raise ValueError(f"MarketWatch {symbol} CSV 无效: {error}") from error
                part = _checked_slice(frame.loc[a:b], symbol, cur, nxt)
                path = root / f"{symbol}_{a}_{b}.csv"
                atomic_write(path, _to_csv(part).encode("utf-8"))
                part.attrs["source_path"] = str(path)
                if pause and (deadline is None or time.monotonic() + pause < deadline):
                    time.sleep(pause)
            parts.append(part)
        cur = nxt + timedelta(days=1)
    if not parts:
        raise ValueError("MarketWatch 请求区间没有交易日")
    if len(parts) == 1:
        return parts[0]
    out = _checked_slice(pd.concat(parts).sort_index(), symbol, begin, finish)
    path = root / f"{symbol}_{begin}_{finish}.csv"
    atomic_write(path, _to_csv(out).encode("utf-8"))
    out.attrs["source_path"] = str(path)
    return out


def _checked_slice(frame, symbol, begin, finish):
    expected = list(session_dates(begin, finish))
    if (frame.empty or not expected or frame.index[0].date() > expected[0]
            or frame.index[-1].date() < expected[-1]):
        raise ValueError(f"MarketWatch {symbol} 未覆盖请求区间 {begin} 至 {finish}")
    if "Volume" not in frame.columns and not _is_index(symbol):
        raise ValueError(f"MarketWatch {symbol} 缺少成交量列")
    sliced = frame.loc[begin.isoformat():finish.isoformat()].copy()
    if sliced.empty:
        raise ValueError(f"MarketWatch {symbol} 请求区间没有行情")
    days = {stamp.date() for stamp in sliced.index}
    missing = set(session_dates(begin, finish, verified_only=True)) - days
    if missing:
        raise ValueError(f"MarketWatch {symbol} 缺少交易日 {min(missing)}")
    if any(session_close(day) is None for day in days):
        raise ValueError(f"MarketWatch {symbol} 包含非交易日行情")
    return sliced


def load_cached_daily(symbol: str, start: str, end: str, cache_dir: str = "data"):
    """复用实际覆盖请求区间的有效缓存，不按文件名推断覆盖。"""
    symbol = _symbol(symbol)
    begin, finish = _dates(start, end)
    candidates = []
    for path in sorted(Path(cache_dir).glob(f"{symbol}_*.csv")):
        try:
            sliced = _checked_slice(load_daily(path), symbol, begin, finish)
        except (ValueError, OSError):
            continue
        sliced.attrs["source_path"] = str(path)
        candidates.append(sliced)
    return max(candidates, key=len) if candidates else None


def _to_csv(df: pd.DataFrame) -> str:
    d = df.reset_index()
    if "Date" not in d.columns:
        d = d.rename(columns={d.columns[0]: "Date"})
    d["Date"] = pd.to_datetime(d["Date"]).dt.strftime("%Y-%m-%d")
    cols = [c for c in ("Date", "Open", "High", "Low", "Close", "Volume") if c in d.columns]
    return d[cols].to_csv(index=False)


def _read_csv(stream):
    try:
        rows = csv.reader(stream, strict=True)
        header = next(rows, [])
        if not {"Date", *_OHLC} <= set(header) or "" in header or len(header) != len(set(header)):
            raise ValueError("需要 Date、Open、High、Low、Close 列且列名唯一")
        values = [row for row in rows if row]
        if not values or any(len(row) != len(header) for row in values):
            raise ValueError("交易日记录为空或与 CSV 列数不符")
    except csv.Error as error:
        raise ValueError(f"CSV 格式错误: {error}") from error
    frame = pd.DataFrame(values, columns=header)
    dates = frame.pop("Date")
    if not dates.str.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}").all():
        raise ValueError("交易日期格式无效")
    frame.index = pd.DatetimeIndex(pd.to_datetime(dates, format="mixed"), name="Date").astype("datetime64[ns]")
    if not frame.index.is_unique:
        raise ValueError("存在重复交易日期")
    for column in (*_OHLC, "Volume"):
        if column in frame:
            frame[column] = pd.to_numeric(frame[column].str.replace(",", "", regex=False), errors="raise")
            if not np.isfinite(frame[column]).all():
                raise ValueError(f"{column} 包含空值或非有限数字")
    if ((frame.loc[:, list(_OHLC)] <= 0).any().any()
            or (frame["High"] < frame[["Open", "Close"]].max(axis=1)).any()
            or (frame["Low"] > frame[["Open", "Close"]].min(axis=1)).any()):
        raise ValueError("OHLC 价格范围无效")
    if "Volume" in frame and ((frame["Volume"] < 0) | (frame["Volume"] % 1 != 0)).any():
        raise ValueError("成交量须为非负整数")
    return frame.sort_index()


def load_daily(path) -> pd.DataFrame:
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        return _read_csv(stream)
