"""日任务推进全部已登记账户，保留各自的资金与费用配置。"""
import json
from pathlib import Path

import pytest

from multiedge.dashboard import ResearchService
from multiedge.jobs import daily, main
from multiedge.research import build_local_run


DATA = Path(__file__).resolve().parent.parent / "data"


def test_daily_advances_nondefault_baseline_paper_account(tmp_path, monkeypatch):
    monkeypatch.setattr(ResearchService, "monitor_paper", lambda *a, **k: {"status": "no_active_orders"})
    service = ResearchService(DATA, tmp_path)
    source = build_local_run(["GOOGL"], "2025-08-01", DATA)
    source["imported_at"] = "2025-08-01T22:00:00+00:00"
    service.store.save_run(source)
    monkeypatch.setattr("multiedge.dashboard.latest_complete_date", lambda: "2025-08-01")
    monkeypatch.setattr("multiedge.dashboard.utc_now", lambda: "2025-08-01T22:00:00+00:00")
    account = service.paper(source["run_id"], mode="forward", initial_cash=200000, execution_model="daily_ohlc")
    assert account["orders"][0]["status"] == "pending"
    universe = tmp_path / "universe.json"
    universe.write_text(json.dumps(["GOOGL"]))
    monkeypatch.setattr("multiedge.jobs.latest_complete_date", lambda: "2025-08-04")
    monkeypatch.setattr("multiedge.dashboard.latest_complete_date", lambda: "2025-08-04")
    monkeypatch.setattr("multiedge.dashboard.utc_now", lambda: "2025-08-04T22:00:00+00:00")
    monkeypatch.setattr("multiedge.research.utc_now", lambda: "2025-08-04T22:00:00+00:00")
    daily(DATA, tmp_path, universe, provider="marketwatch")
    advanced = service.store.get_paper(account["account_id"])
    assert advanced["as_of"] == "2025-08-04"
    assert advanced["orders"][0]["status"] == "filled"
    assert advanced["state"]["config"]["initial_cash"] == 200000


def test_daily_automatically_enrolls_buy_in_structure_and_never_reactivates_retired_examples(tmp_path, monkeypatch):
    reconciled = []
    def monitor(*args, **kwargs):
        reconciled.append(kwargs["reconcile"])
        return {"status": "completed"}
    monkeypatch.setattr(ResearchService, "monitor_paper", monitor)
    day = "2025-08-01"
    monkeypatch.setattr("multiedge.jobs.latest_complete_date", lambda: day)
    monkeypatch.setattr("multiedge.dashboard.latest_complete_date", lambda: day)
    monkeypatch.setattr("multiedge.dashboard.utc_now", lambda: "2025-08-01T22:00:00+00:00")
    monkeypatch.setattr("multiedge.research.utc_now", lambda: "2025-08-01T22:00:00+00:00")
    universe = tmp_path / "universe.json"
    universe.write_text(json.dumps(["GOOGL"]))
    service = ResearchService(DATA, tmp_path)
    source = service.store.save_run(build_local_run(["GOOGL"], day, DATA))
    example = service.paper(source["run_id"], mode="forward", exit_mode="fixed_percent", stop_loss_pct=.03, take_profit_pct=.25)
    example.update(automation_disabled=True, legacy_reason="旧百分比示例")
    service.store.save_paper(example)
    daily(DATA, tmp_path, universe, provider="marketwatch")
    accounts = service.store.papers()
    assert len(accounts) == 2
    active = [a for a in accounts if not a.get("automation_disabled")]
    assert len(active) == 1
    assert active[0]["exit_mode"] == "structural" and active[0]["execution_model"] == "intraday_5m"
    assert active[0]["strategy_version"] == "structural_retest_v2"
    assert active[0]["entry_policy"]["minimum_net_rr"] == 3
    assert active[0]["orders"][0]["risk_plan"]["anchor_date"] == "2025-08-01"
    assert active[0]["orders"][0]["stop"] == 184.91
    assert active[0]["orders"][0]["target"] == 207.05
    assert service.store.get_paper(example["account_id"])["state"] == example["state"]
    daily(DATA, tmp_path, universe, provider="marketwatch")
    assert len(service.store.papers()) == 2
    assert all(len(a["orders"]) == 1 for a in service.store.papers())
    assert reconciled == [True, True]


def test_daily_enrolls_new_version_without_rewriting_legacy_intraday_account(tmp_path, monkeypatch):
    monkeypatch.setattr(ResearchService, "monitor_paper", lambda *a, **k: {"status": "no_active_orders"})
    monkeypatch.setattr("multiedge.dashboard.latest_complete_date", lambda now=None: "2025-08-01")
    monkeypatch.setattr("multiedge.dashboard.utc_now", lambda: "2025-08-01T22:00:00+00:00")
    service = ResearchService(DATA, tmp_path)
    source = build_local_run(["GOOGL"], "2025-08-01", DATA)
    source["imported_at"] = "2025-08-01T22:00:00+00:00"
    service.store.save_run(source)
    legacy = service.paper(source["run_id"], mode="forward")
    universe = tmp_path / "universe.json"
    universe.write_text(json.dumps(["GOOGL"]))
    monkeypatch.setattr("multiedge.jobs.latest_complete_date", lambda: "2025-08-04")
    monkeypatch.setattr("multiedge.dashboard.latest_complete_date", lambda now=None: "2025-08-04")
    monkeypatch.setattr("multiedge.dashboard.utc_now", lambda: "2025-08-04T22:00:00+00:00")
    monkeypatch.setattr("multiedge.research.utc_now", lambda: "2025-08-04T22:00:00+00:00")
    daily(DATA, tmp_path, universe, provider="marketwatch")
    assert service.store.get_paper(legacy["account_id"]) == legacy
    v2 = next(account for account in service.store.papers() if account.get("strategy_version") == "structural_retest_v2")
    assert v2["account_id"] != legacy["account_id"]
    assert v2["started_at"] == "2025-08-04T22:00:00+00:00"


def test_legacy_default_daily_account_finishes_existing_orders_without_new_buy_enrollment(tmp_path, monkeypatch):
    monkeypatch.setattr(ResearchService, "monitor_paper", lambda *a, **k: {"status": "no_active_orders"})
    monkeypatch.setattr("multiedge.dashboard.latest_complete_date", lambda now=None: "2025-08-01")
    monkeypatch.setattr("multiedge.dashboard.utc_now", lambda: "2025-08-01T22:00:00+00:00")
    service = ResearchService(DATA, tmp_path)
    source = build_local_run(["GOOGL"], "2025-08-01", DATA)
    source["imported_at"] = "2025-08-01T22:00:00+00:00"
    service.store.save_run(source)
    legacy = service.paper(source["run_id"], mode="forward", execution_model="daily_ohlc")
    original_signal = legacy["orders"][0]["signal_id"]
    universe = tmp_path / "universe.json"
    universe.write_text(json.dumps(["GOOGL"]))
    monkeypatch.setattr("multiedge.jobs.latest_complete_date", lambda: "2025-08-04")
    monkeypatch.setattr("multiedge.dashboard.latest_complete_date", lambda now=None: "2025-08-04")
    monkeypatch.setattr("multiedge.dashboard.utc_now", lambda: "2025-08-04T22:00:00+00:00")
    monkeypatch.setattr("multiedge.research.utc_now", lambda: "2025-08-04T22:00:00+00:00")
    next_run = build_local_run(["GOOGL"], "2025-08-04", DATA)
    next_run["results"][0]["verdict"] = "BUY"
    next_run["results"][0]["report"]["verdict"] = "BUY"
    monkeypatch.setattr("multiedge.jobs.build_local_run", lambda *a, **k: next_run)
    daily(DATA, tmp_path, universe, provider="marketwatch")
    advanced = service.store.get_paper(legacy["account_id"])
    assert advanced["as_of"] == "2025-08-04"
    assert advanced["orders"][0]["status"] == "filled"
    assert [order["signal_id"] for order in advanced["orders"]] == [original_signal]


def test_monitor_cli_preserves_partial_status_in_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(ResearchService, "monitor_paper", lambda *a, **k: {"status": "partial", "errors": {"SPX": "offline"}, "last_checked_at": "2026-11-17T15:00:00+00:00"})
    monkeypatch.setattr("sys.argv", ["multiedge.jobs", "monitor", "--state-dir", str(tmp_path)])
    main()
    receipt = json.loads((tmp_path / "last-paper-monitor.json").read_text())
    assert receipt["status"] == "partial" and receipt["errors"]["SPX"] == "offline"
    assert receipt["command"] == "monitor"


@pytest.mark.parametrize("when,status", [("2026-11-26T23:30:00+00:00", "market_closed"),
                                         ("2026-11-27T17:59:00+00:00", "waiting_scan")])
def test_yahoo_holiday_and_unfinished_session_never_scan_or_touch_paper(tmp_path, monkeypatch, when, status):
    monkeypatch.setattr("multiedge.jobs.utc_now", lambda: when)
    monkeypatch.setattr("multiedge.jobs.build_local_run", lambda *a, **k: pytest.fail("must not fetch unfinished/closed data"))
    monkeypatch.setattr(ResearchService, "paper", lambda *a, **k: pytest.fail("must preserve Paper"))
    universe = tmp_path / "universe.json"
    universe.write_text('["SNDK"]')
    result = daily(DATA, tmp_path, universe)
    assert result["status"] == status
    assert ResearchService(DATA, tmp_path).store.runs() == []


def test_daily_rejects_a_stale_index_instead_of_replaying_the_prior_scan(tmp_path, monkeypatch):
    monkeypatch.setattr("multiedge.jobs.utc_now", lambda: "2026-11-27T23:30:00+00:00")
    run = build_local_run(["GOOGL"], "2025-08-01", DATA)
    run.update(as_of="2026-11-25", requested_as_of="2026-11-27")
    monkeypatch.setattr("multiedge.jobs.build_local_run", lambda *a, **k: run)
    monkeypatch.setattr(ResearchService, "paper", lambda *a, **k: pytest.fail("stale index must not enroll"))
    universe = tmp_path / "universe.json"
    universe.write_text('["GOOGL"]')
    with pytest.raises(ValueError, match="指数.*2026-11-25.*2026-11-27"):
        daily(DATA, tmp_path, universe)
    assert ResearchService(DATA, tmp_path).store.runs() == []


def test_daily_failure_receipt_has_ticker_reason_and_preserves_closed_history(tmp_path, monkeypatch):
    from tests.test_paper_history import history
    service = ResearchService(DATA, tmp_path)
    original = service.store.save_paper(history())
    run = build_local_run(["MISSING"], "2025-08-01", DATA)
    run.update(as_of="2026-11-27", requested_as_of="2026-11-27")
    run["results"][0].update(ticker="SNDK", error="个股2026-11-19与指数2026-11-27不一致")
    monkeypatch.setattr("multiedge.jobs.utc_now", lambda: "2026-11-27T23:30:00+00:00")
    monkeypatch.setattr("multiedge.jobs.build_local_run", lambda *a, **k: run)
    monkeypatch.setattr(ResearchService, "paper", lambda *a, **k: pytest.fail("failed rows must not enroll"))
    universe = tmp_path / "universe.json"
    universe.write_text('["SNDK"]')
    monkeypatch.setattr("sys.argv", ["multiedge.jobs", "daily", "--state-dir", str(tmp_path), "--universe", str(universe)])
    with pytest.raises(SystemExit) as failure:
        main()
    assert failure.value.code == 1
    receipt = json.loads((tmp_path / "last-scan.json").read_text())
    assert receipt["status"] == "failed" and receipt["run_id"]
    assert receipt["errors"] == [{"ticker": "SNDK", "error": run["results"][0]["error"]}]
    assert receipt["session_date"] == "2026-11-27"
    assert service.store.get_paper(original["account_id"]) == original


def test_seed_preserves_the_legacy_daily_receipt_in_the_durable_scan_file(tmp_path, monkeypatch):
    original = {"command": "daily", "status": "failed", "observed_at": "2026-11-26T23:30:57+00:00", "error": "SNDK日期不一致"}
    (tmp_path / "last-job.json").write_text(json.dumps(original))
    monkeypatch.setattr("multiedge.jobs.seed", lambda *a: {"runs": 0})
    monkeypatch.setattr("sys.argv", ["multiedge.jobs", "seed", "--state-dir", str(tmp_path)])
    main()
    assert json.loads((tmp_path / "last-scan.json").read_text()) == original
    assert json.loads((tmp_path / "last-job.json").read_text())["command"] == "seed"


def test_closed_day_cli_receipt_is_a_skip_without_fabricated_results(tmp_path, monkeypatch):
    monkeypatch.setattr("multiedge.jobs.utc_now", lambda: "2026-11-26T23:30:00+00:00")
    monkeypatch.setattr("multiedge.jobs.build_local_run", lambda *a, **k: pytest.fail("holiday must not scan"))
    monkeypatch.setattr("sys.argv", ["multiedge.jobs", "daily", "--state-dir", str(tmp_path)])
    main()
    receipt = json.loads((tmp_path / "last-scan.json").read_text())
    assert receipt["status"] == "market_closed"
    assert receipt["result"]["reason"] == "感恩节" and "counts" not in receipt["result"]
    assert ResearchService(DATA, tmp_path).store.papers() == []
