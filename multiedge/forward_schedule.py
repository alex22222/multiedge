"""One scheduled tick for a single dedicated forward Paper experiment."""
import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
from shutil import disk_usage
import tempfile

from .agent_forward import get_manifest, run_forward
from .forward_calendar import NY, REGULAR_OPEN, calendar_verified, scan_cutoff, session_close
from .forward_overview import publish_overview
from .forward_weekly import publish_due_week
from .research import ResearchStore, encoded


SCAN_RETRY = timedelta(minutes=20)
MONITOR_RETRY = timedelta(seconds=45)
MIN_DISK_FREE = 1024 ** 3


def _latest_cycle(store, experiment_id, action, *, complete=False):
    with store._db() as db:
        row = db.execute(
            "SELECT payload FROM records WHERE kind='forward_cycle' "
            "AND json_extract(payload, '$.experiment_id')=? AND json_extract(payload, '$.action')=? "
            "AND (?=0 OR (json_extract(payload, '$.status')='completed' "
            "AND json_extract(payload, '$.scan.complete')=1)) ORDER BY created_at DESC, id DESC LIMIT 1",
            (experiment_id, action, complete),
        ).fetchone()
    return json.loads(row[0]) if row else None


def _stamp(value):
    return datetime.fromisoformat(value) if value else None


def _action(store, experiment_id, now):
    close_at = session_close(now.date())
    opening = datetime.combine(now.date(), REGULAR_OPEN, NY)
    if close_at is not None:
        closing = datetime.combine(now.date(), close_at, NY)
        if opening <= now <= closing + timedelta(minutes=10):
            if now < opening + timedelta(minutes=5):
                return None, None
            expected = min(closing, now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0))
            previous = _latest_cycle(store, experiment_id, "monitor") or {}
            reference = previous.get("benchmark") or {}
            last_bar = _stamp(reference.get("latest_completed_at"))
            if (previous.get("status") == "completed" and last_bar and last_bar >= expected
                    and (expected < closing or reference.get("session_complete") is True)):
                return None, None
            last_attempt = _stamp(previous.get("observed_at"))
            if last_attempt and now - last_attempt < MONITOR_RETRY:
                return None, None
            return "monitor", None

    cutoff = scan_cutoff(now)
    last_good = _latest_cycle(store, experiment_id, "scan", complete=True) or {}
    if (last_good.get("scan") or {}).get("as_of", "") >= cutoff.isoformat():
        return None, None
    previous = _latest_cycle(store, experiment_id, "scan") or {}
    requested = (previous.get("scan") or {}).get("requested_as_of")
    last_attempt = _stamp(previous.get("observed_at"))
    if requested == cutoff.isoformat() and last_attempt and now - last_attempt < SCAN_RETRY:
        return None, None
    return "scan", cutoff


def _write_status(root, receipt):
    target = root / "scheduler-status.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, prefix=".schedule-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(encoded(receipt) + "\n")
            stream.close()
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)


def tick(store, experiment_id, *, now=None, overview_file=None):
    manifest = get_manifest(store, experiment_id)
    expected = {arm["account_id"] for arm in manifest["arms"].values()}
    if not {account["account_id"] for account in store.papers()} <= expected:
        raise ValueError("独立试验库含其他 Paper 账户")
    now = now or datetime.now(timezone.utc)
    if now.utcoffset() is None:
        raise ValueError("调度时间必须带时区")
    local = now.astimezone(NY)
    with (store.root / "scheduler.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "already_running"}
        action, cutoff = _action(store, experiment_id, local)
        receipt = {"experiment_id": experiment_id, "checked_at": now.isoformat(),
                   "ny_session_date": local.date().isoformat(), "calendar_verified": calendar_verified(local.date()),
                   "action": action, "status": "idle", "errors": {}}
        if action:
            try:
                if disk_usage(store.root).free < MIN_DISK_FREE:
                    raise RuntimeError("独立 Paper 所在磁盘剩余不足 1 GiB，暂缓行情归档")
                cycle = (run_forward(store, experiment_id, action, scan_as_of=cutoff) if cutoff
                         else run_forward(store, experiment_id, action))
                receipt.update(status=cycle["status"], cycle_id=cycle["cycle_id"], finished_at=cycle["observed_at"])
                receipt["errors"].update(cycle["errors"])
            except (ValueError, KeyError, OSError, RuntimeError) as error:
                receipt.update(status="failed", errors={action: str(error)})
        # Reserve the live window for quotes. Weekly publication can resume after a missed tick.
        close_at = session_close(local.date())
        if close_at is None or local.time() < REGULAR_OPEN or local > datetime.combine(local.date(), close_at, NY) + timedelta(minutes=10):
            try:
                report = publish_due_week(store, experiment_id, store.root / "weekly-mra", now=now)
                if report:
                    receipt["published_report_id"] = report["report_id"]
            except (ValueError, KeyError, OSError, RuntimeError) as error:
                receipt["errors"]["weekly"] = str(error)
        if overview_file:
            try:
                publish_overview(store, experiment_id, overview_file, scheduler_receipt=receipt)
            except (ValueError, KeyError, OSError, RuntimeError) as error:
                receipt["errors"]["overview"] = str(error)
        _write_status(store.root, receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser(prog="python -m multiedge.forward_schedule", description="推进专属 Paper 的一次调度检查")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--experiment-id", required=True)
    args = parser.parse_args()
    if not (args.state_dir / "research.sqlite3").is_file():
        parser.error("请指定已有前向试验的独立库")
    result = tick(ResearchStore(args.state_dir), args.experiment_id,
                  overview_file=os.environ.get("MULTIEDGE_FORWARD_OVERVIEW_FILE"))
    if result.get("action") or result.get("errors") or result.get("published_report_id"):
        print(encoded(result), flush=True)
    if result.get("errors") or result["status"] in ("partial", "failed"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
