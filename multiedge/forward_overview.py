"""Bounded dashboard view of one independent Paper experiment."""
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile

from .paper_mra import CATEGORIES


MAX_BYTES = 64 * 1024
MAX_WEEKS = 12
STALE_AFTER = timedelta(minutes=10)
ARMS = ("control", "candidate")
SCAN_COUNTS = ("BUY", "WATCH", "NO", "ERROR", "MISSING")
ACCOUNT_COUNTS = ("pending", "skipped", "positions", "trades", "reservations")
OBSERVATION_DATES = ("reference_observation_dates", "complete_reference_close_dates", "qualified_paired_session_dates")
CYCLE_STATUSES = frozenset(("completed", "partial", "failed", "market_closed"))
MONITOR_STATUSES = frozenset(("checked", "data_error", "trailing_error", "superseded", "no_active_orders", "market_closed", "disabled"))
ACCOUNT_ID = re.compile(r"forward-[a-z0-9-]{1,80}")
CONTENT_ID = re.compile(r"[0-9a-f]{64}")


def _stamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def _date(value):
    try:
        parsed = date.fromisoformat(value)
        return parsed if parsed.isoformat() == value else None
    except (TypeError, ValueError):
        return None


def _count(value):
    return type(value) is int and 0 <= value <= 10 ** 9


def _number(value):
    return type(value) in (int, float) and abs(value) <= 10 ** 18 and math.isfinite(value)


def _hash(value):
    return isinstance(value, str) and CONTENT_ID.fullmatch(value) is not None


def _account_id(value):
    return isinstance(value, str) and ACCOUNT_ID.fullmatch(value) is not None


def _one_of(*choices):
    return lambda value: isinstance(value, str) and value in choices


def _draft_text(value):
    return isinstance(value, str) and 0 < len(value) <= 240 and value.isprintable()


def _shape(value, schema):
    """Validate the same closed public shape at both ends of the file boundary."""
    if value is None:
        return True
    if isinstance(schema, dict):
        return (isinstance(value, dict) and value.keys() == schema.keys()
                and all(_shape(value[key], field) for key, field in schema.items()))
    if isinstance(schema, tuple):
        limit, item = schema
        return isinstance(value, list) and len(value) <= limit and all(_shape(entry, item) for entry in value)
    return bool(schema(value))


_WEEK_ACCOUNT = {
    "account_id": _account_id, "report_id": _hash, "closed_count": _count, "net_pnl_usd": _number, "expectancy_r": _number,
    "win_rate": _number, "profit_factor": _number, "fully_followed_count": _count, "assessed_count": _count,
    "positions_at_cutoff": _count, "pending_at_cutoff": _count, "candidates_observed": _count, "opened_count": _count,
    "period_scope": _one_of("account_started_midweek", "full_week"), "closed_trade_evidence_status": _one_of("complete", "partial"),
    "max_drawdown": _number, "category_counts": {key: _count for key in CATEGORIES},
    "adjustments": (8, {"category": _one_of(*CATEGORIES), "issue": _draft_text, "proposal": _draft_text,
                        "validation": _draft_text, "sample_size": _count}),
}
_WEEK = {
    "report_id": _hash,
    "period": {"week_start": _date, "week_end_exclusive": _date, "timezone": _one_of("America/New_York"),
               "start_at": _stamp, "end_at_exclusive": _stamp},
    "observation": {key: (7, _date) for key in OBSERVATION_DATES}, "accounts": {arm: _WEEK_ACCOUNT for arm in ARMS},
}
_ACCOUNT = {"account_id": _account_id, "snapshot_id": _hash, "observed_at": _stamp,
            "monitor_status": _one_of(*MONITOR_STATUSES), "counts": {key: _count for key in ACCOUNT_COUNTS}}
_SCHEMA = {
    "schema_version": lambda value: type(value) is int and value == 1,
    "status": _one_of("available"), "generated_at": _stamp, "experiment_id": _hash,
    "scheduler": {"checked_at": _stamp, "status": _one_of("idle", *CYCLE_STATUSES), "action": _one_of("scan", "monitor")},
    "scan": {"status": _one_of(*CYCLE_STATUSES), "observed_at": _stamp, "as_of": _date,
             "counts": {key: _count for key in SCAN_COUNTS}, "error_count": _count},
    "monitor": {"status": _one_of(*CYCLE_STATUSES), "observed_at": _stamp, "latest_completed_at": _stamp,
                "session_date": _date, "session_complete": lambda value: type(value) is bool, "error_count": _count},
    "accounts": {arm: _ACCOUNT for arm in ARMS},
    "weekly": {"status": _one_of("published", "pending", "unavailable"), "next_due_at": _stamp, "reports": (MAX_WEEKS, _WEEK)},
}


def _valid_overview(payload):
    return (isinstance(payload, dict) and payload.get("schema_version") == 1 and payload.get("status") == "available"
            and _hash(payload.get("experiment_id")) and _stamp(payload.get("generated_at")) and _shape(payload, _SCHEMA)
            and all(isinstance(payload[key], dict) for key in ("scheduler", "accounts", "weekly")))


def _unavailable(reason):
    return {"status": "unavailable", "reason": reason}


def read_overview(path, *, now=None):
    """Read only the configured publication. The web process has no study-store dependency."""
    if path is None:
        return _unavailable("not_configured")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                return _unavailable("invalid_snapshot")
            data = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return _unavailable("snapshot_missing")
    except OSError:
        return _unavailable("snapshot_unreadable")
    if len(data) > MAX_BYTES:
        return _unavailable("invalid_snapshot")
    try:
        payload = json.loads(data)
        if not _valid_overview(payload):
            return _unavailable("invalid_snapshot")
        current = now or datetime.now(timezone.utc)
        if current.utcoffset() is None:
            return _unavailable("invalid_snapshot")
        age = current - _stamp(payload["generated_at"])
        if age < -timedelta(minutes=1):
            return _unavailable("invalid_snapshot")
        if age > STALE_AFTER:
            payload["status"] = "stale"
        return payload
    except (ValueError, UnicodeError, RecursionError):
        return _unavailable("invalid_snapshot")


def _latest_cycle(db, manifest, action, now):
    from .research import digest

    row = db.execute("SELECT id, payload FROM records WHERE kind='forward_cycle' "
                     "AND json_extract(payload, '$.experiment_id')=? AND json_extract(payload, '$.action')=? "
                     "ORDER BY created_at DESC, id DESC LIMIT 1", (manifest["experiment_id"], action)).fetchone()
    if row:
        identifier, raw = row
        item = json.loads(raw)
        observed = _stamp(item.get("observed_at"))
        scan = item.get("scan")
        if (observed is not None and observed <= now and item.get("evidence_kind") == "prospective_paper"
                and (scan is None or scan.get("cohort_hash") == digest(manifest["cohort"]))
                and item.get("cycle_id") == identifier == digest({key: value for key, value in item.items() if key != "cycle_id"})):
            return item
    return None


def _valid_arm(db, cycle, arm, expected):
    from .dashboard import _intraday_config
    from .research import digest

    entry = (cycle.get("arms") or {}).get(arm) if cycle else None
    if not entry or entry.get("account_id") != expected["account_id"] or not _hash(entry.get("snapshot_id")):
        return None
    row = db.execute("SELECT payload, created_at FROM records WHERE kind='agent_snapshot' AND id=?",
                     (entry["snapshot_id"],)).fetchone()
    if row is None:
        return None
    index, created = json.loads(row[0]), _stamp(row[1])
    if (created is None or created > _stamp(cycle["observed_at"]) or index.get("source", {}).get("account_id") != expected["account_id"]
            or digest(index) != entry["snapshot_id"]):
        return None
    version = index.get("rule_version")
    row = db.execute("SELECT payload FROM records WHERE kind='agent_rules' AND id=?", (version,)).fetchone()
    if row:
        rules = json.loads(row[0])
        if (rules.get("version") == version == digest({key: value for key, value in rules.items() if key != "version"})
                and rules.get("paper_config") == _intraday_config(expected["config"])):
            return entry
    return None


def _account_view(db, arm, expected, scan, monitor):
    scanned, monitored = (_valid_arm(db, cycle, arm, expected) for cycle in (scan, monitor))
    candidates = [(cycle["observed_at"], entry) for cycle, entry in ((scan, scanned), (monitor, monitored)) if entry]
    observed, latest = max(candidates, key=lambda pair: _stamp(pair[0])) if candidates else (None, {})
    return {"account_id": expected["account_id"], "snapshot_id": latest.get("snapshot_id"), "observed_at": observed,
            "monitor_status": monitored.get("monitor_status") if monitored else None,
            "counts": {key: (latest.get("counts") or {}).get(key) for key in ACCOUNT_COUNTS}}


def _scan_view(cycle):
    if not cycle:
        return None
    scan = cycle.get("scan") or {}
    return {"status": cycle.get("status"), "observed_at": cycle["observed_at"], "as_of": scan.get("as_of"),
            "counts": {key: (scan.get("counts") or {}).get(key) for key in SCAN_COUNTS},
            "error_count": len(cycle.get("errors") or {})}


def _monitor_view(cycle):
    if not cycle:
        return None
    benchmark = cycle.get("benchmark") or {}
    return {"status": cycle.get("status"), "observed_at": cycle["observed_at"],
            "latest_completed_at": benchmark.get("latest_completed_at"), "session_date": cycle.get("session_date"),
            "session_complete": benchmark.get("session_complete"), "error_count": len(cycle.get("errors") or {})}


def _week_account(report):
    from .paper_mra import FOLLOWUPS
    from .rule_acceptance import R_BASIS

    activity, coverage, mra = report["activity"], report["coverage"], report["mra"]
    measure = mra["measure"]
    categories = mra["review"]["category_counts"]
    adjustments = []
    for draft in mra["adjust"]["drafts"]:
        category = draft.get("category")
        if (draft.get("status") == "draft" and draft.get("effect") == "research_only" and category in FOLLOWUPS
                and tuple(draft.get(key) for key in ("issue", "proposal", "validation")) == FOLLOWUPS[category]
                and _count(draft.get("sample_size"))):
            adjustments.append({key: draft[key] for key in ("category", "issue", "proposal", "validation", "sample_size")})
        if len(adjustments) == 8:
            break
    return {"account_id": report["scope"]["account_id"], "report_id": report["report_id"],
            **{key: measure[key] for key in ("closed_count", "net_pnl_usd", "win_rate", "profit_factor")},
            "expectancy_r": measure["r_by_basis"].get(R_BASIS, {}).get("expectancy_r"),
            **{key: measure["adherence"][key] for key in ("fully_followed_count", "assessed_count")},
            **{key: activity[key] for key in ("positions_at_cutoff", "pending_at_cutoff", "candidates_observed")},
            "opened_count": activity["event_counts"]["entry"],
            "max_drawdown": measure["drawdown"]["max_drawdown"], "category_counts": {key: categories.get(key) for key in CATEGORIES},
            "adjustments": adjustments,
            **{key: coverage[key] for key in ("period_scope", "closed_trade_evidence_status")}}


def _weekly_view(store, manifest, now):
    from .forward_weekly import _first_period, _read_report
    from .weekly_mra import _period

    try:
        first, _ = _first_period(store, manifest)
    except KeyError:
        return {"status": "pending", "next_due_at": None, "reports": []}
    paths = {}
    for path in (store.root / "weekly-mra").glob("week-*.json"):
        day = _date(path.stem.removeprefix("week-"))
        if day and day >= first and day.weekday() == 0:
            paths[day] = path
    dates = sorted(paths, reverse=True)
    if len(dates) > MAX_WEEKS:
        dates = [*dates[:MAX_WEEKS - 1], dates[-1]]
    reports, failures = [], set()
    for day in dates:
        try:
            _, end, period = _period(day.isoformat())
            pair = _read_report(store, paths[day], manifest, day)
            if pair["period"] != period or end > now:
                raise ValueError("未结束的周报")
            reports.append({"report_id": pair["report_id"], "period": period,
                            "observation": {key: pair["observation"][key] for key in OBSERVATION_DATES},
                            "accounts": {arm: _week_account(pair["accounts"][arm]) for arm in ARMS}})
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            failures.add(day)
    pending = first
    while pending in paths and pending not in failures:
        pending += timedelta(days=7)
    _, next_due, _ = _period(pending.isoformat())
    status = "unavailable" if failures else "published" if reports else "pending"
    return {"status": status, "next_due_at": next_due.isoformat(), "reports": reports}


def publish_overview(store, experiment_id, path, *, scheduler_receipt, now=None):
    """Export only allowlisted evidence from the manifest, immutable receipts and reviewed weeks."""
    from .agent_forward import get_manifest
    from .research import digest, encoded

    current = now or datetime.now(timezone.utc)
    manifest = get_manifest(store, experiment_id)
    if (current.utcoffset() is None or scheduler_receipt.get("experiment_id") != experiment_id
            or manifest.get("evidence_kind") != "prospective_paper"
            or manifest.get("experiment_id") != experiment_id
            or experiment_id != digest({key: value for key, value in manifest.items() if key != "experiment_id"})):
        raise ValueError("独立 Paper 总览试验或发布时间无效")
    with store._db() as db:
        scan, monitor = (_latest_cycle(db, manifest, action, current) for action in ("scan", "monitor"))
        accounts = {arm: _account_view(db, arm, manifest["arms"][arm], scan, monitor) for arm in ARMS}
    payload = {"schema_version": 1, "status": "available", "generated_at": current.astimezone(timezone.utc).isoformat(),
               "experiment_id": experiment_id, "scheduler": {key: scheduler_receipt.get(key) for key in ("checked_at", "status", "action")},
               "scan": _scan_view(scan), "monitor": _monitor_view(monitor), "accounts": accounts,
               "weekly": _weekly_view(store, manifest, current)}
    if not _valid_overview(payload):
        raise ValueError("独立 Paper 总览包含不支持的字段或数值")
    data = (encoded(payload) + "\n").encode("utf-8")
    if len(data) > MAX_BYTES:
        raise ValueError("独立 Paper 总览超出文件大小限制")
    target = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".forward-overview-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), 0o640)
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return payload
