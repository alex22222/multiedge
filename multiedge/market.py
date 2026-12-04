"""Yahoo chart snapshots in an explicitly separate source directory.

The caller must pass a dedicated directory (for example data/yahoo), never the
original MarketWatch cache. OHLC Close is used as provided; Adj Close is not
substituted. Operational requests publish to a separate, atomic exact-key
namespace only after verifying the requested session and history.
"""
from datetime import date, datetime, time, timedelta, timezone
import fcntl
import hashlib
import json
import math
from pathlib import Path
import re
import tempfile
import urllib.parse
import urllib.request

import pandas as pd

from .cache_files import atomic_write
from .forward_calendar import NY, SCAN_READY, calendar_verified, session_close, session_dates
from .transport import read_url


PROVIDER = "Yahoo Finance chart"
PRICE_BASIS = "Yahoo chart OHLC Close; Adj Close unused"
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,11}$")
HASH = re.compile(r"^[0-9a-f]{64}$")
REQUEST_DATES = re.compile(r"\d{4}-\d{2}-\d{2}_\d{4}-\d{2}-\d{2}")


class DailyCoverageError(ValueError):
    """Verified bytes do not cover the operational daily window."""


def _sha(payload):
    return hashlib.sha256(payload).hexdigest()


def _json(payload):
    def invalid_constant(value):
        raise ValueError(f"non-finite JSON number: {value}")
    return json.loads(payload, parse_constant=invalid_constant)


def _finite(value, field, positive=False):
    try:
        valid = type(value) in (int, float) and math.isfinite(value) and (not positive or value > 0)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"Yahoo invalid {field}")
    return float(value)


def _session(timestamp):
    if type(timestamp) is not int:
        raise ValueError("Yahoo timestamp must be an integer")
    try:
        return datetime.fromtimestamp(timestamp, timezone.utc).astimezone(NY).date().isoformat()
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError("Yahoo timestamp is outside the supported range") from error


def _events(raw, start, end):
    if not isinstance(raw, dict):
        raise ValueError("Yahoo events must be an object")
    result = {"dividends": [], "splits": []}
    for kind in result:
        entries = raw.get(kind, {})
        if not isinstance(entries, dict):
            raise ValueError(f"Yahoo {kind} must be an object")
        for entry in entries.values():
            if not isinstance(entry, dict) or "date" not in entry:
                raise ValueError(f"Yahoo invalid {kind} event")
            day = _session(entry["date"])
            if not start <= day <= end:
                continue
            item = {"date": day, "timestamp": entry["date"]}
            if kind == "dividends":
                amount = _finite(entry.get("amount"), "dividend amount")
                if amount < 0:
                    raise ValueError("Yahoo dividend amount must be non-negative")
                item["amount"] = amount
            else:
                numerator = _finite(entry.get("numerator"), "split numerator", positive=True)
                denominator = _finite(entry.get("denominator"), "split denominator", positive=True)
                item.update({"numerator": numerator, "denominator": denominator,
                             "split_ratio": entry.get("splitRatio", f"{numerator}:{denominator}")})
                if not isinstance(item["split_ratio"], str):
                    raise ValueError("Yahoo split ratio must be text")
            result[kind].append(item)
        result[kind].sort(key=lambda item: (item["date"], item["timestamp"]))
    return result


def _parse(payload, provider_symbol, start, end):
    try:
        value = _json(payload)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError("Yahoo response is not valid JSON") from error
    chart = value.get("chart") if isinstance(value, dict) else None
    if not isinstance(chart, dict):
        raise ValueError("Yahoo response is missing chart")
    if chart.get("error") is not None:
        raise RuntimeError(f"Yahoo chart error: {chart['error']}")
    results = chart.get("result")
    if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict):
        raise ValueError("Yahoo response must contain one result")
    item = results[0]
    meta = item.get("meta")
    if not isinstance(meta, dict) or meta.get("symbol") != provider_symbol:
        raise ValueError("Yahoo response symbol does not match request")
    if meta.get("exchangeTimezoneName") not in ("America/New_York", "US/Eastern"):
        raise ValueError("Yahoo response does not identify the New York exchange timezone")
    if meta.get("dataGranularity", "1d") != "1d":
        raise ValueError("Yahoo response is not a daily interval")
    currency = meta.get("currency")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Yahoo response is missing a valid currency")
    stamps = item.get("timestamp")
    indicators = item.get("indicators")
    quotes = indicators.get("quote") if isinstance(indicators, dict) else None
    if (not isinstance(stamps, list) or not isinstance(quotes, list)
            or len(quotes) != 1 or not isinstance(quotes[0], dict)):
        raise ValueError("Yahoo response is missing timestamp/OHLCV arrays")
    quote = quotes[0]
    columns = ("open", "high", "low", "close", "volume")
    if any(not isinstance(quote.get(key), list) or len(quote[key]) != len(stamps) for key in columns):
        raise ValueError("Yahoo OHLCV arrays do not align with timestamps")
    rows, seen = [], set()
    missing, outside = 0, 0
    for i, stamp in enumerate(stamps):
        day = _session(stamp)
        if not start <= day <= end:
            outside += 1
            continue
        if day in seen:
            raise ValueError("Yahoo response contains duplicate session dates")
        seen.add(day)
        values = [quote[key][i] for key in columns]
        if any(value is None for value in values):
            missing += 1
            continue
        o, h, low, close = [_finite(value, field, positive=True) for value, field in zip(values[:4], columns[:4])]
        volume = _finite(values[4], "volume")
        if volume < 0 or not volume.is_integer() or h < max(o, close) or low > min(o, close):
            raise ValueError("Yahoo invalid OHLCV price range or volume")
        rows.append({"Date": day, "Open": o, "High": h, "Low": low, "Close": close, "Volume": int(volume)})
    if not rows:
        raise ValueError("Yahoo returned no valid OHLCV rows in requested range")
    frame = pd.DataFrame(rows).set_index("Date").sort_index()
    frame.index = pd.DatetimeIndex(frame.index, name="Date").astype("datetime64[ns]")
    first_trade = meta.get("firstTradeDate")
    frame.attrs["first_trade_date"] = _session(first_trade) if first_trade is not None else None
    details = {"exchange_timezone": "America/New_York", "currency": currency,
               "actual_start": str(frame.index[0].date()), "actual_end": str(frame.index[-1].date()),
               "rows": len(frame), "raw_rows": len(stamps), "missing_rows": missing,
               "out_of_range_rows": outside, "events": _events(item.get("events", {}), start, end)}
    return frame, details


def _csv(frame):
    return frame.to_csv(index_label="Date", date_format="%Y-%m-%d").encode("utf-8")


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def _read_cache(csv_path, meta_path, cache_dir, ticker, provider_symbol, start, end):
    try:
        meta = _json(meta_path.read_bytes())
        expected = {"schema_version": 1, "provider": PROVIDER, "price_basis": PRICE_BASIS,
                    "ticker": ticker, "provider_symbol": provider_symbol, "request_start": start, "request_end": end}
        if not isinstance(meta, dict) or any(meta.get(key) != value for key, value in expected.items()):
            raise ValueError("source/request metadata mismatch")
        if not all(isinstance(meta.get(key), str) and HASH.fullmatch(meta[key]) for key in ("raw_sha256", "csv_sha256")):
            raise ValueError("missing content hashes")
        retrieved = datetime.fromisoformat(meta["retrieved_at"])
        if retrieved.tzinfo is None or retrieved.utcoffset() is None:
            raise ValueError("retrieval timestamp must have a timezone")
        raw = (cache_dir / "raw" / f"{meta['raw_sha256']}.json").read_bytes()
        if _sha(raw) != meta["raw_sha256"] or _sha(csv_path.read_bytes()) != meta["csv_sha256"]:
            raise ValueError("content hash mismatch")
        frame, details = _parse(raw, provider_symbol, start, end)
        if _sha(_csv(frame)) != meta["csv_sha256"] or any(meta.get(key) != value for key, value in details.items()):
            raise ValueError("CSV/range/events do not match immutable source")
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        raise ValueError(f"Yahoo cache verification failed: {error}") from error
    frame.attrs = {**meta, **frame.attrs, "source_path": str(csv_path)}
    return frame


def _provider_symbol(ticker):
    return "^GSPC" if ticker == "SPX" else ticker.replace(".", "-")


def _ticker(ticker):
    if not isinstance(ticker, str):
        raise ValueError("ticker must be text")
    ticker = ticker.strip().upper()
    if not SYMBOL.fullmatch(ticker):
        raise ValueError("invalid ticker")
    return ticker


def _existing(cache_dir, key, *, prefer_accepted):
    accepted = cache_dir / "accepted" / key
    flat = cache_dir / f"{key}.csv", cache_dir / f"{key}.meta.json"
    if prefer_accepted and accepted.exists():
        return accepted / "prices.csv", accepted / "manifest.json"
    if any(path.exists() for path in flat):
        if not all(path.exists() for path in flat):
            raise ValueError("Yahoo cache is incomplete (CSV and metadata are both required)")
        return flat
    if accepted.exists():
        return accepted / "prices.csv", accepted / "manifest.json"
    return None


def is_yahoo_cache(cache_dir):
    root = Path(cache_dir)
    return (root.name == "yahoo" or (root / "accepted").is_dir() or (root / "raw").is_dir()
            or any(root.glob("*.meta.json")))


def cached_yahoo_daily(ticker, cache_dir, *, preferred=None, min_end=None):
    """Read published snapshots (legacy or accepted) without a provider request."""
    root = Path(cache_dir)
    ticker = _ticker(ticker)
    dates = set()
    for folder, suffix in ((root, ".csv"), (root, ".meta.json"), (root / "accepted", "")):
        for path in folder.glob(f"{ticker}_*{suffix}"):
            key = path.name.removeprefix(f"{ticker}_")
            bounds = key.removesuffix(suffix) if suffix else key
            if REQUEST_DATES.fullmatch(bounds):
                dates.add(tuple(bounds.split("_")))
    for start, end in sorted(dates, key=lambda pair: (pair != preferred, pair)):
        if min_end and end < min_end:
            continue
        key = f"{ticker}_{start}_{end}"
        with (root / f"{key}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            existing = _existing(root, key, prefer_accepted=True)
            if existing is None:
                continue
            frame = _read_cache(*existing, root, ticker, _provider_symbol(ticker), start, end)
        yield frame


def _require_coverage(frame, ticker, begin, finish, reference):
    days = {stamp.date() for stamp in frame.index}
    actual_end = frame.index[-1].date()
    if actual_end != finish:
        raise DailyCoverageError(f"{ticker} 请求截至 {finish}，可核验日线截至 {actual_end}")
    if datetime.fromisoformat(frame.attrs["retrieved_at"]) < datetime.combine(finish, SCAN_READY, NY):
        raise DailyCoverageError(f"{ticker} {finish} 日线取得时间早于纽约 16:30 完整日线门槛")
    closed = sorted(day for day in days if session_close(day) is None)
    if closed:
        raise DailyCoverageError(f"{ticker} 返回非交易日行情 {closed[0]}")

    if ticker == "SPX":
        missing = set(session_dates(begin, finish, verified_only=True)) - days
        if frame.attrs["missing_rows"] and not missing:
            raise DailyCoverageError(f"SPX 有 {frame.attrs['missing_rows']} 根空值日线")
        if not calendar_verified(begin) and frame.index[0].date() > begin + timedelta(days=7):
            raise DailyCoverageError(f"SPX 日线起点过晚，无法覆盖 {begin} 起的指标窗口")
    else:
        first_trade = frame.attrs["first_trade_date"]
        listed = max(begin, date.fromisoformat(first_trade)) if first_trade else begin
        expected = {stamp.date() for stamp in reference if listed <= stamp.date() <= finish}
        extra = days - expected
        if extra:
            raise DailyCoverageError(f"{ticker} 在 {min(extra)} 的日线不在 SPX / 上市区间内")
        missing = expected - days
    if missing:
        raise DailyCoverageError(f"{ticker} 缺少 {len(missing)} 个交易日日线（首个 {min(missing)}）")


def _retain_raw(cache_dir, raw):
    raw_hash = _sha(raw)
    atomic_write(cache_dir / "raw" / f"{raw_hash}.json", raw, write_once=True)
    return raw_hash


def _record_rejection(cache_dir, key, raw_hash, retrieved_at, error):
    path = cache_dir / "rejected" / key / f"{raw_hash}.json"
    if not path.exists():
        atomic_write(path, _json_bytes({"request": key, "status": "rejected", "raw_sha256": raw_hash,
                                       "retrieved_at": retrieved_at, "error": str(error)}))


def _publish_accepted(target, csv_bytes, meta):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".snapshot-") as stage:
        staging = Path(stage)
        (staging / "prices.csv").write_bytes(csv_bytes)
        (staging / "manifest.json").write_bytes(_json_bytes(meta))
        staging.rename(target)


def fetch_yahoo_daily(ticker, start, end, cache_dir, *, require_complete=False, reference=None,
                      deadline=None) -> pd.DataFrame:
    """Fetch or verify one exact request in a dedicated Yahoo cache directory.

    Historical callers can read the original null-filtered immutable CSV. For a
    complete request, a stock requires the already validated SPX session index.
    Legacy coverage failures may be refreshed without mutating their artifacts;
    hash/schema corruption is never treated as a coverage failure.
    """
    ticker = _ticker(ticker)
    try:
        begin, finish = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError) as error:
        raise ValueError("start/end must be ISO dates") from error
    if begin > finish:
        raise ValueError("start must not exceed end")
    start, end = begin.isoformat(), finish.isoformat()
    if require_complete and session_close(finish) is None:
        raise DailyCoverageError(f"{end} 不是计划交易日")
    if require_complete and ticker != "SPX" and reference is None:
        raise ValueError("完整个股日线核验需要 SPX 交易日")
    provider_symbol = _provider_symbol(ticker)
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = f"{ticker}_{start}_{end}"
    accepted = cache_dir / "accepted" / key
    with (cache_dir / f"{key}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = _existing(cache_dir, key, prefer_accepted=require_complete)
        if existing:
            frame = _read_cache(*existing, cache_dir, ticker, provider_symbol, start, end)
            if not require_complete:
                return frame
            try:
                _require_coverage(frame, ticker, begin, finish, reference)
            except DailyCoverageError as error:
                if existing[0].parent == accepted:
                    raise
                _record_rejection(cache_dir, key, frame.attrs["raw_sha256"], frame.attrs["retrieved_at"], error)
            else:
                return frame
        period1 = int(datetime.combine(begin, time(), timezone.utc).timestamp())
        period2 = int(datetime.combine(finish + timedelta(days=1), time(), timezone.utc).timestamp())
        query = urllib.parse.urlencode({"period1": period1, "period2": period2, "interval": "1d", "events": "div,splits"})
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(provider_symbol, safe='')}?{query}"
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        raw = read_url(request, deadline=deadline)
        retrieved_at = datetime.now(timezone.utc).isoformat()
        raw_hash = _retain_raw(cache_dir, raw) if require_complete else None
        try:
            frame, details = _parse(raw, provider_symbol, start, end)
            if require_complete:
                frame.attrs.update(details, retrieved_at=retrieved_at)
                _require_coverage(frame, ticker, begin, finish, reference)
        except (ValueError, RuntimeError) as error:
            if raw_hash:
                _record_rejection(cache_dir, key, raw_hash, retrieved_at, error)
            raise
        csv_bytes = _csv(frame)
        raw_hash = raw_hash or _retain_raw(cache_dir, raw)
        meta = {"schema_version": 1, "provider": PROVIDER, "price_basis": PRICE_BASIS,
                "ticker": ticker, "provider_symbol": provider_symbol, "request_start": start, "request_end": end,
                "retrieved_at": retrieved_at, "raw_sha256": raw_hash,
                "csv_sha256": _sha(csv_bytes), "raw_artifact": f"raw/{raw_hash}.json", **details}
        if require_complete:
            _publish_accepted(accepted, csv_bytes, meta)
            csv_path = accepted / "prices.csv"
        else:
            csv_path = cache_dir / f"{key}.csv"
            atomic_write(csv_path, csv_bytes)
            atomic_write(csv_path.with_suffix(".meta.json"), _json_bytes(meta))
        frame.attrs = {**frame.attrs, **meta, "source_path": str(csv_path)}
        return frame
