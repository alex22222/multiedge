"""One bad symbol or account cannot starve independent Paper checks."""
import copy
import json
from pathlib import Path

import pytest

from multiedge.dashboard import ResearchService
from multiedge.jobs import DailyScanError, daily, main
from multiedge.research import build_local_run
from tests.test_paper_history import history


DATA = Path(__file__).resolve().parent.parent / "data"


def clock(monkeypatch, day):
    stamp = day + "T22:00:00+00:00"
    monkeypatch.setattr("multiedge.jobs.latest_complete_date", lambda: day)
    monkeypatch.setattr("multiedge.dashboard.latest_complete_date", lambda now=None: day)
    for module in ("jobs", "dashboard", "research"):
        monkeypatch.setattr(f"multiedge.{module}.utc_now", lambda: stamp)


def test_partial_pool_enrolls_valid_buy_preserves_history_and_runs_monitor(tmp_path, monkeypatch):
    clock(monkeypatch, "2025-08-01")
    checked = []
    monkeypatch.setattr(ResearchService, "monitor_paper", lambda *a, **k: checked.append(k["reconcile"]) or {"status": "no_active_orders"})
    service = ResearchService(DATA, tmp_path)
    original = service.store.save_paper(history())
    universe = tmp_path / "universe.json"
    universe.write_text('["GOOGL","MISSING"]')
    result = daily(DATA, tmp_path, universe, provider="marketwatch")
    assert result["status"] == "partial" and result["counts"]["ERROR"] == 1
    assert result["errors"][0]["ticker"] == "MISSING" and checked == [True]
    account = next(p for p in service.store.papers() if p.get("strategy_version") == "structural_retest_v2")
    assert [o["ticker"] for o in account["orders"]] == ["GOOGL"]
    assert account["positions"] == [] and account["trades"] == []
    assert service.store.get_paper(original["account_id"]) == original


def test_partial_pool_still_advances_an_existing_healthy_daily_order(tmp_path, monkeypatch):
    clock(monkeypatch, "2025-08-01")
    monkeypatch.setattr(ResearchService, "monitor_paper", lambda *a, **k: {"status": "no_active_orders"})
    service = ResearchService(DATA, tmp_path)
    source = service.store.save_run(build_local_run(["GOOGL"], "2025-08-01", DATA))
    account = service.paper(source["run_id"], mode="forward", execution_model="daily_ohlc")
    clock(monkeypatch, "2025-08-04")
    universe = tmp_path / "universe.json"
    universe.write_text('["GOOGL","MISSING"]')
    result = daily(DATA, tmp_path, universe, provider="marketwatch")
    advanced = service.store.get_paper(account["account_id"])
    assert result["status"] == "partial" and advanced["orders"][0]["status"] == "filled"
    assert len(advanced["orders"]) == 1 and advanced["as_of"] == "2025-08-04"


def test_failed_held_symbol_pauses_its_daily_account_without_skipping_a_session(tmp_path, monkeypatch):
    clock(monkeypatch, "2025-08-01")
    service = ResearchService(DATA, tmp_path)
    first = service.store.save_run(build_local_run(["GOOGL"], "2025-08-01", DATA))
    account = service.paper(first["run_id"], mode="forward", execution_model="daily_ohlc")
    clock(monkeypatch, "2025-08-04")
    next_run = build_local_run(["GOOGL"], "2025-08-04", DATA)
    next_run["results"][0].update(verdict="ERROR", report=None, error="invalid provider range")
    next_run["run_id"] = "partial-held-symbol"
    service.store.save_run(next_run)
    with pytest.raises(ValueError, match="GOOGL.*暂停"):
        service.paper(next_run["run_id"], mode="forward", execution_model="daily_ohlc", enroll_new=False)
    assert service.store.get_paper(account["account_id"]) == account


def test_one_account_error_does_not_block_other_accounts_or_monitor(tmp_path, monkeypatch):
    clock(monkeypatch, "2025-08-01")
    service = ResearchService(DATA, tmp_path)
    first = service.store.save_run(build_local_run(["GOOGL"], "2025-08-01", DATA))
    blocked = service.paper(first["run_id"], mode="forward", execution_model="daily_ohlc", initial_cash=200000)
    healthy = service.paper(first["run_id"], mode="forward", execution_model="daily_ohlc", initial_cash=300000)
    clock(monkeypatch, "2025-08-04")
    original_paper = ResearchService.paper
    def process(self, *args, **kwargs):
        if kwargs.get("initial_cash") == 200000:
            raise ValueError("account data unavailable")
        return original_paper(self, *args, **kwargs)
    monkeypatch.setattr(ResearchService, "paper", process)
    checked = []
    monkeypatch.setattr(ResearchService, "monitor_paper", lambda *a, **k: checked.append(True) or {"status": "no_active_orders"})
    universe = tmp_path / "universe.json"
    universe.write_text('["GOOGL"]')
    result = daily(DATA, tmp_path, universe, provider="marketwatch")
    assert result["status"] == "partial" and blocked["account_id"] in result["paper_errors"]
    assert checked == [True] and service.store.get_paper(blocked["account_id"]) == blocked
    assert service.store.get_paper(healthy["account_id"])["orders"][0]["status"] == "filled"


def test_partial_receipt_is_not_a_false_completed_or_global_failure(tmp_path, monkeypatch):
    run = build_local_run(["GOOGL", "MISSING"], "2025-08-01", DATA)
    run.update(as_of="2026-11-30", requested_as_of="2026-11-30")
    monkeypatch.setattr("multiedge.jobs.utc_now", lambda: "2026-11-30T23:30:00+00:00")
    monkeypatch.setattr("multiedge.jobs.build_local_run", lambda *a, **k: copy.deepcopy(run))
    monkeypatch.setattr(ResearchService, "paper", lambda *a, **k: {"account_id": "v2-test"})
    monkeypatch.setattr(ResearchService, "monitor_paper", lambda *a, **k: {"status": "no_active_orders"})
    universe = tmp_path / "universe.json"
    universe.write_text('["GOOGL","MISSING"]')
    monkeypatch.setattr("sys.argv", ["multiedge.jobs", "daily", "--state-dir", str(tmp_path), "--universe", str(universe)])
    main()
    receipt = json.loads((tmp_path / "last-scan.json").read_text())
    assert receipt["status"] == "partial" and receipt["errors"][0]["ticker"] == "MISSING"
    assert receipt["result"]["counts"]["ERROR"] == 1


def test_all_invalid_symbols_remain_failed_but_still_check_existing_protection(tmp_path, monkeypatch):
    clock(monkeypatch, "2025-08-01")
    calls = []
    monkeypatch.setattr(ResearchService, "monitor_paper", lambda *a, **k: calls.append(True) or {"status": "no_active_orders"})
    monkeypatch.setattr(ResearchService, "paper", lambda *a, **k: pytest.fail("no valid stock may enroll"))
    universe = tmp_path / "universe.json"
    universe.write_text('["MISSING"]')
    with pytest.raises(DailyScanError):
        daily(DATA, tmp_path, universe, provider="marketwatch")
    assert calls == [True]


def test_monitor_error_is_reported_as_partial_not_a_silent_success(tmp_path, monkeypatch):
    clock(monkeypatch, "2025-08-01")
    def unavailable(*a, **k):
        raise OSError("quote provider unavailable")
    monkeypatch.setattr(ResearchService, "monitor_paper", unavailable)
    universe = tmp_path / "universe.json"
    universe.write_text('["GOOGL"]')
    result = daily(DATA, tmp_path, universe, provider="marketwatch")
    assert result["status"] == "partial" and result["counts"]["ERROR"] == 0
    assert result["monitor_errors"]["monitor"] == "quote provider unavailable"
