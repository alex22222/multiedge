"""Run a frozen pair of independent Paper accounts against one market observation."""
import argparse
from collections import Counter
from datetime import date, datetime, timedelta
import fcntl
import json
from pathlib import Path
from time import sleep

from .agent import record_account
from .dashboard import STRUCTURAL_V2, ResearchService, _paper_account_id, latest_complete_date
from .forward_calendar import NY, REGULAR_OPEN, session_close
from .holding_review import normalize_review_policy
from .portfolio_risk import normalize_policy
from .research import BASELINE_REVISION, ResearchStore, attach_sector_context, build_local_run, digest, utc_now, validate_ticker


ARMS = ("control", "candidate")
PAPER = {"mode": "forward", "initial_cash": 100000, "risk_fraction": .0035, "fee_bps": 5, "slippage_bps": 5,
         "profile_id": None, "exit_mode": "structural", "execution_model": "intraday_5m", "strategy_version": STRUCTURAL_V2}


def _time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _save(store, kind, id_key, body):
    identifier = digest(body)
    return store._save(kind, identifier, {id_key: identifier, **body})


def get_manifest(store, experiment_id):
    return store._get("forward_manifest", experiment_id)


def get_cycle(store, cycle_id):
    return store._get("forward_cycle", cycle_id)


def freeze_forward(store, spec):
    """Preregister one paired study in a dedicated previously empty research directory."""
    if not isinstance(spec, dict) or set(spec) != {"cohort", "cohort_source", "arms"}:
        raise ValueError("前向配置需要 cohort、cohort_source 和 arms")
    cohort, source, arms_input = spec["cohort"], spec["cohort_source"], spec["arms"]
    if not isinstance(cohort, dict) or not cohort or "SPX" in cohort or not isinstance(source, str) or not source.strip():
        raise ValueError("前向验证需要明确来源的冻结股票池，基准 SPX 由检查器补充")
    for ticker, group in cohort.items():
        validate_ticker(ticker)
        if not isinstance(group, str) or not group or group != group.strip():
            raise ValueError("冻结股票池每个标的都需要分组")
    if not isinstance(arms_input, dict) or set(arms_input) != set(ARMS):
        raise ValueError("需要独立的 control 和 candidate 两个账户")
    arms = {}
    for arm in ARMS:
        settings = arms_input[arm]
        if not isinstance(settings, dict) or set(settings) - {"portfolio_policy", "review_policy"}:
            raise ValueError("前向账户只接受已实现的复盘与组合风险政策")
        config = {**PAPER, "review_policy": normalize_review_policy(settings.get("review_policy"))}
        if settings.get("portfolio_policy") is not None:
            policy = settings["portfolio_policy"]
            if not isinstance(policy, dict) or policy.get("groups", cohort) != cohort:
                raise ValueError("组合分组必须与冻结研究池一致")
            config["portfolio_policy"] = normalize_policy({**policy, "groups": cohort})
        arms[arm] = {"account_id": _paper_account_id(config, "yahoo", BASELINE_REVISION), "config": config}
    if arms["control"]["account_id"] == arms["candidate"]["account_id"] or not arms["candidate"]["config"].get("portfolio_policy"):
        raise ValueError("实验账户须有组合风控且与对照账户的冻结配置不同")
    body = {"schema_version": 1, "evidence_kind": "prospective_paper", "provider": "yahoo",
            "engine_revision": BASELINE_REVISION, "cohort": cohort, "cohort_source": source, "arms": arms}
    with (store.root / "forward.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = store._list("forward_manifest")
        if saved:
            if {key: saved[0][key] for key in body} != body:
                raise ValueError("前向政策和股票池已冻结，变更请使用新的独立目录")
            return saved[0]
        if store.papers() or store.runs():
            raise ValueError("前向研究需要新的独立目录，不能复用已有研究账本")
        return _save(store, "forward_manifest", "experiment_id", {**body, "frozen_at": utc_now()})


def _paper_status(account, snapshot, status=None):
    counts = Counter(order["status"] for order in account["orders"])
    return {"account_id": account["account_id"], "snapshot_id": snapshot["snapshot_id"], "monitor_status": status,
            "counts": {"pending": counts["pending"], "skipped": counts["skipped"], "positions": len(account["positions"]),
                       "trades": len(account["trades"]), "reservations": len(account["state"].get("risk_reservations", {}))}}


def _cycle(store, manifest, action, status, *, scan=None, arms=None, benchmark=None, errors=None):
    observed = utc_now()
    return _save(store, "forward_cycle", "cycle_id", {
        "experiment_id": manifest["experiment_id"], "action": action, "status": status,
        "evidence_kind": manifest["evidence_kind"], "observed_at": observed,
        "session_date": _time(observed).astimezone(NY).date().isoformat(), "scan": scan, "arms": arms or {},
        "benchmark": benchmark, "errors": errors or {},
    })


def _run_scan(service, manifest, scan_as_of=None):
    store, cohort = service.store, manifest["cohort"]
    cutoff = latest_complete_date()
    if scan_as_of is not None and (type(scan_as_of) is not date or scan_as_of.isoformat() > cutoff):
        raise ValueError("扫描日期必须是已结束的交易日")
    requested = scan_as_of.isoformat() if scan_as_of is not None else cutoff
    try:
        run = build_local_run(sorted(cohort), requested, service.data_dir, allow_download=True,
                              source="Multi-Edge 独立前向 Paper · 冻结输入", provider=manifest["provider"])
    except (OSError, ValueError, RuntimeError) as error:
        return _cycle(store, manifest, "scan", "failed", scan={"requested_as_of": requested, "complete": False},
                      errors={"scan": str(error)})
    run["universe"] = {"name": manifest["cohort_source"], "members": sorted(cohort)}
    for row in run["results"]:
        row["sector"] = cohort[row["ticker"]]
    attach_sector_context(run)
    run["notes"][0] = "冻结规则的前向输入日线，模拟成交以独立账户后续收到的盘中证据为准。"
    run["run_id"] = "forward-" + digest({key: value for key, value in run.items() if key not in ("run_id", "imported_at")})[:20]
    run = store.save_run(run)
    errors = {row["ticker"]: row["error"] or row["verdict"] for row in run["results"] if row["verdict"] in ("ERROR", "MISSING")}
    if run["as_of"] != requested:
        errors["SPX"] = f"请求截至 {requested}，可核验日线截至 {run['as_of']}"
    scan = {"run_id": run["run_id"], "as_of": run["as_of"], "requested_as_of": requested,
            "complete": not errors, "counts": run["counts"], "cohort_hash": digest(cohort)}
    existing = {account["account_id"]: account for account in store.papers()}
    enrollment_id = digest([manifest["experiment_id"], run["run_id"]])
    try:
        enrollment = store._get("forward_enrollment", enrollment_id)
    except KeyError:
        enrollment = store._save("forward_enrollment", enrollment_id, {"registration_at": utc_now()})
    registration = enrollment["registration_at"]
    scan["registration_at"] = registration
    arms = {}
    for arm, spec in manifest["arms"].items():
        account_id = spec["account_id"]
        account = existing.get(account_id)
        if account is None or (scan["complete"] and account["run_id"] != run["run_id"]):
            account = service.paper(run["run_id"], **spec["config"], enroll_new=scan["complete"], registration_at=_time(registration))
        if account["account_id"] != account_id or account["config"] != spec["config"]:
            raise ValueError("Paper 账户与前向冻结政策不一致")
        arms[arm] = _paper_status(account, record_account(store, account_id))
    return _cycle(store, manifest, "scan", "partial" if errors else "completed", scan=scan, arms=arms, errors=errors)


def _benchmark(receipt):
    source = receipt.get("reference_source")
    if not source:
        return None
    evidence = {key: source.get(key) for key in ("raw_sha256", "latest_completed_at", "regular_start", "regular_end",
                                                "received_at", "stale", "corporate_events_available", "raw_response_retained")}
    start, end, latest, received = (evidence[key] for key in ("regular_start", "regular_end", "latest_completed_at", "received_at"))
    evidence["session_complete"] = False
    evidence["previous_session_date"] = None
    if all((start, end, latest, received, evidence["raw_sha256"])) and evidence["stale"] is False:
        opening, closing, last, observed = map(_time, (start, end, latest, received))
        if opening <= last <= closing and last <= observed and last.astimezone(NY).date() == observed.astimezone(NY).date():
            starts = {_time(bar["timestamp"]) for bar in receipt["reference_bars"] if bar["session_start"] == start}
            expected = {opening + timedelta(minutes=5 * offset) for offset in range((closing - opening) // timedelta(minutes=5))}
            evidence["session_complete"] = bool(expected) and last == closing and expected <= starts
            earlier_closes = [_time(bar["end"]) for bar in receipt["reference_bars"]
                              if bar.get("end") and bar["end"] == bar["session_end"] and _time(bar["end"]) < opening]
            if earlier_closes:
                evidence["previous_session_date"] = max(earlier_closes).astimezone(NY).date().isoformat()
            return evidence
    evidence["stale"] = True
    return evidence


def _run_monitor(service, manifest):
    store = service.store
    existing = {account["account_id"]: account for account in store.papers()}
    ids = {arm["account_id"] for arm in manifest["arms"].values()}
    if not ids <= existing.keys():
        raise ValueError("先运行独立日线扫描以初始化两个账户")
    scans = [cycle["scan"] for cycle in store._list("forward_cycle")
             if cycle["experiment_id"] == manifest["experiment_id"] and cycle["action"] == "scan"]
    latest_scan = scans[0] if scans else None
    enrolled_runs = {existing[account_id]["run_id"] for account_id in ids}
    enrolled_scan = next((scan for scan in scans if scan and scan["complete"]), None)
    if enrolled_scan is None:
        enrolled_scan = next((scan for scan in scans if scan and {scan.get("run_id")} == enrolled_runs), None)
    if enrolled_scan is None or enrolled_runs != {enrolled_scan["run_id"]}:
        return _cycle(store, manifest, "monitor", "partial", scan=latest_scan,
                      errors={"paired_enrollment": "扫描登记未在两臂完成，请重试独立扫描"})
    receipt = service.monitor_paper(account_ids=ids, observe_reference=True, reconcile=True)
    benchmark = _benchmark(receipt)
    statuses = {account["account_id"]: account["status"] for account in receipt["accounts"]}
    arms = {}
    errors = dict(receipt["errors"])
    for arm, spec in manifest["arms"].items():
        account_id = spec["account_id"]
        account = store.get_paper(account_id)
        status = statuses.get(account_id, "market_closed" if receipt["status"] == "market_closed" else "no_active_orders")
        if account.get("automation_disabled"):
            status = "disabled"
        arms[arm] = _paper_status(account, record_account(store, account_id), status)
        errors.update({f"{arm}/{ticker}": error for ticker, error in (account.get("monitor") or {}).get("trailing_errors", {}).items()
                       if status == "trailing_error"})
    healthy = benchmark and not benchmark["stale"] and not errors and all(
        arm["monitor_status"] in ("checked", "no_active_orders") for arm in arms.values())
    status = "completed" if healthy else "market_closed" if receipt["status"] == "market_closed" else "partial"
    return _cycle(store, manifest, "monitor", status, scan=enrolled_scan, arms=arms, benchmark=benchmark, errors=errors)


def run_forward(store, experiment_id, action, *, scan_as_of=None):
    """Run the daily enrollment or one shared regular-session monitor tick."""
    if action not in ("scan", "monitor") or (scan_as_of is not None and action != "scan"):
        raise ValueError("前向运行仅支持 scan 或 monitor")
    with (store.root / "forward.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        manifest = get_manifest(store, experiment_id)
        allowed = {arm["account_id"] for arm in manifest["arms"].values()}
        if any(account["account_id"] not in allowed for account in store.papers()):
            raise ValueError("独立前向库含其他 Paper 账户，停止写入")
        service = ResearchService(store.root / "data", store.root)
        if action == "scan":
            return _run_scan(service, manifest, scan_as_of)
        return _run_monitor(service, manifest)


def forward_status(store, experiment_id):
    manifest = get_manifest(store, experiment_id)
    cycles = [cycle for cycle in store._list("forward_cycle") if cycle["experiment_id"] == experiment_id]
    return {"manifest": manifest, **{action: next((c for c in cycles if c["action"] == action), None)
                                   for action in ("scan", "monitor")}}


def run_session(store, experiment_id):
    """Observe one regular session in the foreground, with no installed timer."""
    now = _time(utc_now()).astimezone(NY)
    close = session_close(now.date())
    opening = datetime.combine(now.date(), REGULAR_OPEN, NY)
    deadline = datetime.combine(now.date(), close, NY) + timedelta(minutes=10) if close is not None else None
    if deadline is None or not opening <= now <= deadline:
        raise ValueError("请在纽约常规盘中启动 session；提早或收盘后请使用 scan 或单次 monitor")
    checks = 0
    while True:
        cycle = run_forward(store, experiment_id, "monitor")
        checks += 1
        benchmark = cycle.get("benchmark") or {}
        if benchmark.get("regular_end"):
            deadline = min(deadline, _time(benchmark["regular_end"]) + timedelta(minutes=10))
        now = _time(utc_now())
        completed = cycle["status"] == "completed" and benchmark.get("session_complete") is True
        if completed or now >= deadline or cycle["status"] == "market_closed":
            return {"status": "close_observed" if completed else "session_incomplete",
                    "monitor_checks": checks, "last_cycle": cycle}
        next_check = now.replace(second=10, microsecond=0) + timedelta(minutes=5 - now.minute % 5)
        while now < min(next_check, deadline):
            sleep(min(60, (min(next_check, deadline) - now).total_seconds()))
            now = _time(utc_now())


def main():
    from . import rule_acceptance, weekly_mra

    parser = argparse.ArgumentParser(prog="python -m multiedge.agent_forward", description="独立前向 Paper、周度 MRA 与规则验收")
    parser.add_argument("--state-dir", required=True, help="此实验专属的研究库目录")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("freeze").add_argument("--spec", type=Path, required=True)
    for command in ("scan", "monitor", "session", "status", "weekly"):
        run = commands.add_parser(command)
        run.add_argument("--experiment-id", required=True)
        if command == "weekly":
            run.add_argument("--week-start", required=True)
    commands.add_parser("show-week").add_argument("--report-id", required=True)
    commands.add_parser("show-cycle").add_argument("--cycle-id", required=True)
    commands.add_parser("propose").add_argument("--spec", type=Path, required=True)
    commands.add_parser("show-proposal").add_argument("--proposal-id", required=True)
    accept = commands.add_parser("accept")
    accept.add_argument("--proposal-id", required=True)
    accept.add_argument("--evidence", type=Path)
    commands.add_parser("show-acceptance").add_argument("--acceptance-id", required=True)
    commands.add_parser("import-snapshot").add_argument("--path", type=Path, required=True)
    args = parser.parse_args()

    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    try:
        store = ResearchStore(args.state_dir)
        if args.command == "freeze":
            result = freeze_forward(store, read(args.spec))
        else:
            if not store._list("forward_manifest"):
                raise ValueError("请指定已冻结协议的独立前向库")
            command = args.command
            if command in ("scan", "monitor"):
                result = run_forward(store, args.experiment_id, command)
            elif command == "session":
                result = run_session(store, args.experiment_id)
            elif command == "status":
                result = forward_status(store, args.experiment_id)
            elif command == "weekly":
                manifest = get_manifest(store, args.experiment_id)
                result = {arm: weekly_mra.record_week(store, settings["account_id"], args.week_start)
                          for arm, settings in manifest["arms"].items()}
            elif command == "show-week":
                result = weekly_mra.get_week(store, args.report_id)
            elif command == "show-cycle":
                result = get_cycle(store, args.cycle_id)
            elif command == "propose":
                result = rule_acceptance.register_proposal(store, read(args.spec))
            elif command == "show-proposal":
                result = rule_acceptance.get_proposal(store, args.proposal_id)
            elif command == "accept":
                result = rule_acceptance.evaluate_proposal(store, args.proposal_id, read(args.evidence) if args.evidence else {})
            elif command == "show-acceptance":
                result = rule_acceptance.get_acceptance(store, args.acceptance_id)
            else:
                result = rule_acceptance.archive_source_snapshot(store, read(args.path))
    except (ValueError, KeyError, OSError, RuntimeError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    if args.command in ("scan", "monitor", "session") and result["status"] in ("failed", "partial", "session_incomplete"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
