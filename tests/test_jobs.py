"""日任务推进全部已登记账户，保留各自的资金与费用配置。"""
from collections import Counter
import json
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from multiedge.dashboard import ResearchService
from multiedge.jobs import daily, main
from multiedge.research import build_local_run, load_prices
from tests.test_market import daily_payload, response


DATA = Path(__file__).resolve().parent.parent / "data"


def archived_yahoo_prices(day):
    benchmark = load_prices("SPX", day, DATA)
    stock = load_prices("GOOGL", day, DATA).loc[benchmark.index]
    return {"^GSPC": benchmark.assign(Volume=0), "GOOGL": stock, "ZZZ": stock}


def yahoo_response_for(frame, symbol):
    value = daily_payload(frame.index.strftime("%Y-%m-%d"), symbol=symbol)
    value["chart"]["result"][0]["indicators"]["quote"] = [
        {column.lower(): frame[column].tolist() for column in ("Open", "High", "Low", "Close", "Volume")}
    ]
    return response(value)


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


def test_daily_cli_recovers_stale_benchmark_then_partial_stock_without_enrolling(tmp_path, monkeypatch):
    day = "2025-08-01"
    data, state = tmp_path / "prices", tmp_path / "state"
    universe = tmp_path / "universe.json"
    universe.write_text(json.dumps(["GOOGL", "ZZZ"]))
    args = ["multiedge.jobs", "daily", "--state-dir", str(state), "--data-dir", str(data),
            "--universe", str(universe)]
    monkeypatch.setattr("sys.argv", args)
    monkeypatch.setattr("multiedge.jobs.latest_complete_date", lambda: day)
    monkeypatch.setattr("multiedge.dashboard.latest_complete_date", lambda: day)
    monkeypatch.setattr(ResearchService, "monitor_paper", lambda *a, **k: {"status": "no_active_orders"})

    frames, attempts = archived_yahoo_prices(day), Counter()

    def provider(request, **kwargs):
        symbol = unquote(urlsplit(request.full_url).path.rsplit("/", 1)[-1])
        attempts[symbol] += 1
        frame = frames[symbol]
        if attempts[symbol] == 1 and symbol == "^GSPC":
            frame = frame.iloc[:-1]
        if attempts[symbol] == 1 and symbol == "GOOGL":
            frame = frame.drop("2025-07-30")
        return yahoo_response_for(frame, symbol)

    monkeypatch.setattr("urllib.request.urlopen", provider)
    service = ResearchService(data, state)
    receipt = state / "last-job.json"

    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 1
    result = json.loads(receipt.read_text())
    assert result["status"] == "failed" and "2025-07-31" in result["error"]
    assert not service.store.runs() and not service.store.papers()
    assert attempts == {"^GSPC": 1}

    with pytest.raises(SystemExit):
        main()
    assert json.loads(receipt.read_text())["status"] == "failed"
    partial, = service.store.runs()
    assert partial["status"] == partial["coverage"] == "partial"
    assert partial["counts"]["ERROR"] == partial["counts"]["BUY"] == partial["result_count"] == 1
    bad = service.stock(partial["run_id"], "GOOGL")
    assert bad["report"] is None and "2025-07-30" in bad["error"]
    assert not service.store.papers()
    with pytest.raises(ValueError, match="扫描不完整"):
        service.paper(partial["run_id"], mode="forward")

    main()
    result = json.loads(receipt.read_text())
    assert result["status"] == "completed" and result["result"]["as_of"] == day
    assert attempts == {"^GSPC": 2, "GOOGL": 2, "ZZZ": 1}
    account, = service.store.papers()
    assert {order["ticker"] for order in account["orders"]} == {"GOOGL", "ZZZ"}
    for order in account["orders"]:
        plan = order["risk_plan"]
        row = service.stock(account["run_id"], order["ticker"])
        assert plan["eligible"] and plan["source_price_hash"] == row["source_hash"]
    assert len(list((data / "yahoo" / "rejected").rglob("*.json"))) == 2
