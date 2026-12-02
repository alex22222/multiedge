"""确定性研究任务入口。定时器运行数据与Paper流程，不自动调参。"""
import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from .dashboard import STRUCTURAL_V2, ResearchService, latest_complete_date
from .research import ResearchStore, attach_sector_context, build_local_run, build_multica_run, clean, digest, utc_now
from .scan_status import NY, session_info


class DailyScanError(RuntimeError):
    def __init__(self, run):
        errors = [{"ticker": r["ticker"], "error": r.get("error")} for r in run["results"] if r["verdict"] in ("ERROR", "MISSING")]
        super().__init__(f"扫描包含 {len(errors)} 个失败标的，见快照 {run['run_id']}")
        self.details = {"run_id": run["run_id"], "session_date": run.get("requested_as_of") or run["as_of"],
                        "errors": errors}


def _write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(clean(value), ensure_ascii=False, allow_nan=False))
    os.replace(temporary, path)


def _save_receipt(state_dir, receipt):
    root = Path(state_dir)
    if receipt["command"] == "monitor":
        _write_json(root / "last-paper-monitor.json", receipt)
        return
    scan_file, job_file = root / "last-scan.json", root / "last-job.json"
    if receipt["command"] == "daily":
        _write_json(scan_file, receipt)
    elif not scan_file.exists() and job_file.exists():
        previous = json.loads(job_file.read_text())
        if previous.get("command") == "daily":
            _write_json(scan_file, previous)
    _write_json(job_file, receipt)


def seed(data_dir, state_dir):
    store = ResearchStore(state_dir)
    for ticker, day in (("GOOGL", "2025-08-01"), ("GOOGL", "2025-06-30"), ("NVDA", "2025-11-14")):
        store.save_run(build_local_run([ticker], day, data_dir, source="历史验收案例"))
    if not store.profiles():
        store.save_profile({"name": "原始策略 · 无附加过滤器"})
        store.save_profile({"name": "RSI 40–70 + MACD 线上实验", "rsi_enabled": True, "macd_enabled": True})
    # 历史回放是独立样例，不记入前向Paper绩效。
    service = ResearchService(data_dir, state_dir)
    googl = next(r for r in store.runs() if r["as_of"] == "2025-08-01")
    service.paper(googl["run_id"], mode="replay")
    return {"runs": len(store.runs()), "profiles": len(store.profiles()), "paper_accounts": len(store.papers())}


def daily(data_dir, state_dir, universe_path=None, provider="yahoo"):
    if provider == "yahoo":
        now = datetime.fromisoformat(utc_now()).astimezone(NY)
        session = session_info(now.date())
        if not session["is_session"]:
            return {"status": "market_closed", "session_date": session["market_date"], "reason": session["reason"]}
        if (now.hour, now.minute) < (16, 30):
            return {"status": "waiting_scan", "session_date": session["market_date"],
                    "reason": "等待纽约16:30日线校验截止，日任务计划18:30执行"}
        as_of = session["market_date"]
    else:
        as_of = latest_complete_date()
    service = ResearchService(data_dir, state_dir)
    store = service.store
    if universe_path:
        universe = json.loads(Path(universe_path).read_text())
        members = universe.get("tickers", universe.get("members", [])) if isinstance(universe, dict) else universe
    else:
        snapshots = [r for r in store.runs() if r.get("expected_count", 0) >= 100]
        if not snapshots:
            raise ValueError("没有冻结股票池，请先导入任务产物或指定 --universe")
        members = snapshots[0]["universe"]["members"]
    tickers = [m[0] if isinstance(m, list) else m for m in members]
    # 网络或数据错误向调度器报告失败，不将空结果伪装成成功。
    run = build_local_run(tickers, as_of, data_dir, allow_download=True, source="服务器日线扫描 · 冻结规则", provider=provider)
    if provider == "yahoo" and run["as_of"] != as_of:
        raise ValueError(f"指数最新交易日 {run['as_of']} 未到本次应扫描交易日 {as_of}，暂停扫描与Paper更新")
    names = {m[0]: m for m in members if isinstance(m, list) and len(m) == 3}
    for row in run["results"]:
        if row["ticker"] in names:
            _, row["company"], row["sector"] = names[row["ticker"]]
    if names:
        run["universe"] = {"name": "S&P 100 冻结名单", "members": members}
    attach_sector_context(run)
    errors = [{"ticker": r["ticker"], "error": r.get("error")} for r in run["results"] if r["verdict"] in ("ERROR", "MISSING")]
    if errors:
        run["status"] = "partial"
    run["run_id"] = "daily-" + digest({k: v for k, v in run.items() if k not in ("run_id", "imported_at")})[:16]
    run = store.save_run(run)
    valid = sum(run["counts"].get(kind, 0) for kind in ("BUY", "WATCH", "NO"))
    paper_errors = {}
    automatic_id = None
    if valid:
        try:
            account = service.paper(run["run_id"], mode="forward", exit_mode="structural", strategy_version=STRUCTURAL_V2)
            automatic_id = account["account_id"]
        except (ValueError, RuntimeError, OSError) as error:
            paper_errors["默认v2"] = str(error)
    for account in store.papers():
        if (valid and account["mode"] == "forward" and account["account_id"] != automatic_id and not account.get("automation_disabled")
                and not any((account.get("config") or {}).get(key) for key in ("portfolio_policy", "review_policy"))
                and account.get("provider_id") == run["data_snapshot"]["provider_id"]
                and account.get("engine_revision") == run.get("engine_revision")):
            # Legacy automatic structural accounts finish their already saved
            # orders/positions under their own policy; only v2 enrolls new BUYs.
            if (account.get("execution_model") == "intraday_5m" and account.get("exit_mode") == "structural"
                    and not account.get("profile_id") and account.get("strategy_version") != STRUCTURAL_V2):
                continue
            cfg = {**account["config"], "execution_model": account.get("execution_model", "daily_ohlc")}
            legacy_default_daily = (not account.get("profile_id") and cfg["execution_model"] == "daily_ohlc"
                                    and account.get("exit_mode", "structural") == "structural"
                                    and all(cfg.get(key) == value for key, value in
                                            (("initial_cash", 100000), ("risk_fraction", .0035), ("fee_bps", 5), ("slippage_bps", 5))))
            try:
                service.paper(run["run_id"], **cfg, enroll_new=not legacy_default_daily)
            except (ValueError, RuntimeError, OSError) as error:
                paper_errors[account["account_id"]] = str(error)
    try:
        monitor = service.monitor_paper(reconcile=True)
    except (ValueError, RuntimeError, OSError) as error:
        monitor = {"status": "failed", "errors": {"monitor": str(error)}}
    path = Path(state_dir) / "last-paper-monitor.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(clean(monitor), ensure_ascii=False, allow_nan=False))
    os.replace(temporary, path)
    if not valid:
        raise DailyScanError(run)
    return {"run_id": run["run_id"], "as_of": run["as_of"], "session_date": as_of, "counts": run["counts"],
            "status": "partial" if errors or paper_errors or monitor["status"] in ("partial", "failed") else "completed",
            "errors": errors, "paper_errors": paper_errors, "monitor_status": monitor["status"],
            "monitor_errors": monitor.get("errors", {}),
            "recovered_quotes": list(run.get("data_snapshot", {}).get("recovered_quotes", {}))}


def main():
    parser = argparse.ArgumentParser(prog="multiedge.jobs")
    parser.add_argument("command", choices=("seed", "import-multica", "import-run", "daily", "monitor", "status"))
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--state-dir", default="state")
    parser.add_argument("--path")
    parser.add_argument("--universe")
    parser.add_argument("--provider", choices=("yahoo", "marketwatch"), default="yahoo")
    args = parser.parse_args()
    store = ResearchStore(args.state_dir)
    try:
        if args.command == "seed":
            result = seed(args.data_dir, args.state_dir)
        elif args.command in ("import-multica", "import-run"):
            if not args.path:
                raise ValueError("导入必须指定 --path")
            run = build_multica_run(args.path) if args.command == "import-multica" else json.loads(Path(args.path).read_text())
            run = store.save_run(run)
            result = {"run_id": run["run_id"], "coverage": run["coverage"], "result_count": run["result_count"], "expected_count": run["expected_count"]}
        elif args.command == "daily":
            result = daily(args.data_dir, args.state_dir, args.universe, args.provider)
        elif args.command == "monitor":
            result = ResearchService(args.data_dir, args.state_dir).monitor_paper()
        else:
            result = ResearchService(args.data_dir, args.state_dir).state()
        if args.command != "status":
            receipt = ({**result, "command": args.command, "observed_at": utc_now()} if args.command == "monitor"
                       else {"status": result.get("status", "completed"), "command": args.command, "observed_at": utc_now(), "result": result})
            if args.command == "daily":
                receipt.update({k: result[k] for k in ("run_id", "session_date", "errors", "paper_errors", "monitor_errors", "recovered_quotes") if k in result})
            _save_receipt(args.state_dir, receipt)
        print(json.dumps(clean(result), ensure_ascii=False, allow_nan=False))
    except (ValueError, RuntimeError, OSError) as error:
        failure = {"status": "failed", "command": args.command, "observed_at": utc_now(), "error": str(error)}
        if isinstance(error, DailyScanError):
            failure.update(error.details)
        _save_receipt(args.state_dir, failure)
        print(json.dumps(failure, ensure_ascii=False))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
