"""Agent records can be checked against the original v2 ledger."""
import json
from datetime import datetime

import pytest

from multiedge.agent import record_account
from multiedge.dashboard import STRUCTURAL_V2
from multiedge.research import ResearchStore, build_local_run
from tests.test_intraday_v2 import filled
from tests.test_monitor import bar, quotes
from tests.test_v2_service import service_run


@pytest.fixture
def v2_sample(service_run):
    service, run = service_run
    # Use the existing GOOGL integration case. The intraday bars below are fixtures.
    run = {**run, "run_id": "agent-sample-googl-2025-08-01",
           "source": "v2 历史验收样例：缓存日线，合成5分钟K线"}
    service.store.save_run(run)
    account = service.paper(run["run_id"], mode="forward", strategy_version=STRUCTURAL_V2)
    return service, run, account


def step(service, monkeypatch, timestamp, *bars):
    monkeypatch.setattr("multiedge.intraday.fetch_yahoo_intraday", lambda *a, **k: quotes(*bars))
    service.monitor_paper(now=datetime.fromisoformat(timestamp))


def test_v2_sample_records_candidate_confirmation_entry_and_close(v2_sample, monkeypatch):
    service, run, account = v2_sample
    store, account_id = service.store, account["account_id"]
    first = record_account(store, account_id)
    assert store.get_paper(account_id) == account
    assert {r["rule_id"] for r in first["rule_set"]["rules"]} == {
        "E1", "E2", "E3", "E4", "P1", "P2", "P3", "P4", "P5", "X1", "X2", "X3", "X4", "R1", "R2", "R3",
    }
    planned = first["trade_cards"][0]
    assert planned["status"] == "candidate" and planned["entry"] is None and planned["exit"] is None
    assert planned["definition"]["expected_holding_sessions"] is None
    scan = next(d for d in first["decisions"] if d["kind"] == "scan")
    assert scan["evidence"]["baseline_verdict"] == "BUY"
    assert next(c for c in scan["checks"] if c["key"] == "catalyst")["status"] == "pass"
    assert next(c for c in scan["checks"] if c["key"] == "verified_catalyst")["status"] == "unknown"

    retest = {**bar(low=185.6, high=187.2, close=186.9), "open": 186}
    step(service, monkeypatch, "2025-08-04T13:35:10+00:00", retest)
    confirmed = record_account(store, account_id)
    assert confirmed["trade_cards"][0]["status"] == "candidate"
    assert confirmed["trade_cards"][0]["plan_state"] == "confirmed"
    confirmation = next(d for d in confirmed["decisions"] if d["kind"] == "entry_confirmation")
    assert confirmation["source_as_of"] == "2025-08-04T13:35:00+00:00"
    assert confirmation["observed_at"] == "2025-08-04T13:35:10+00:00"

    following = {**bar(minute="13:35", low=186.7, high=188, close=187.5), "open": 187}
    step(service, monkeypatch, "2025-08-04T13:40:10+00:00", retest, following)
    assert service.store.get_paper(account_id)["positions"] == []
    executable = {**bar(minute="13:40", low=187, high=188, close=187.6), "open": 187.2}
    step(service, monkeypatch, "2025-08-04T13:45:10+00:00", retest, following, executable)
    held = record_account(store, account_id)["trade_cards"][0]
    assert held["trade_id"] == planned["trade_id"] and held["status"] == "open"
    assert held["diagnosis"]["state"] == "Still Working"
    assert held["entry"]["entry_timestamp"] == "2025-08-04T13:40:00+00:00"
    assert held["entry"]["risk"]["net_amount"] <= held["entry"]["risk"]["budget_amount"] == 350
    assert held["entry"]["risk"]["fraction_of_equity"] < .0035

    monkeypatch.setattr(service, "_trailing_frames", lambda *a: ({}, {}))
    closing = {**bar(minute="13:45", low=184, high=187, close=185), "open": 185}
    step(service, monkeypatch, "2025-08-04T13:50:10+00:00", retest, following, executable, closing)
    ledger = store.get_paper(account_id)
    last = record_account(store, account_id)
    card = last["trade_cards"][0]
    trade = ledger["trades"][0]
    assert card["trade_id"] == planned["trade_id"] and card["status"] == "closed"
    assert card["exit"]["exit_reason"] == "stop" and card["diagnosis"]["state"] == "Wrong"
    assert card["exit"]["net_pnl"] == trade["net_pnl"] and card["exit"]["realized_r"] == trade["realized_r"]
    assert card["exit"]["net_pnl"] == pytest.approx(ledger["cash"] - account["cash"])
    assert card["review"]["rule_adherence"] == "unassessable"
    entry = next(d for d in last["decisions"] if d["kind"] == "entry")
    assert entry["source_as_of"] < entry["observed_at"]
    assert {"open", "timestamp"} <= entry["evidence"]["price_bar"].keys()
    assert not {"high", "low", "close"} & entry["evidence"]["price_bar"].keys()

    reopened = ResearchStore(store.root)
    assert reopened.get_agent_snapshot(first["snapshot_id"]) == first
    assert reopened.get_agent_snapshot(last["snapshot_id"]) == last == record_account(reopened, account_id)
    assert last["rule_set"] == first["rule_set"]
    earlier = {d["decision_id"] for d in confirmed["decisions"]}
    assert earlier <= {d["decision_id"] for d in last["decisions"]}
    assert reopened.get_paper(account_id) == ledger


def test_missing_target_is_a_recorded_rejection_and_no_trade(service_run):
    service, run = service_run
    store = service.store
    run = json.loads(json.dumps(run))
    run["run_id"] += "-no-target"
    run["results"][0]["report"]["target"] = None
    store.save_run(run)
    account = service.paper(run["run_id"], mode="forward", strategy_version=STRUCTURAL_V2)
    report = record_account(store, account["account_id"])
    assert report["trade_cards"][0]["status"] == "rejected"
    assert report["trade_cards"][0]["entry"] is None and report["trade_cards"][0]["exit"] is None
    skipped = next(d for d in report["decisions"] if d["kind"] == "skipped")
    assert skipped["reason"] == "missing_target" and skipped["checks"][0]["status"] == "fail"
    assert not any(d["kind"] == "entry" for d in report["decisions"])


def test_later_evidence_cannot_rewrite_an_archived_decision_and_legacy_is_separate(v2_sample):
    service, run, account = v2_sample
    store = service.store
    original = record_account(store, account["account_id"])
    store.save_evidence(run["run_id"], "GOOGL", "cognitive", {
        "summary": "later observation", "source_url": "https://example.com/event", "event_date": "2025-08-01",
    })
    assert record_account(store, account["account_id"]) == original
    legacy = service.paper(run["run_id"], mode="replay")
    with pytest.raises(ValueError, match="v2"):
        record_account(store, legacy["account_id"])


def test_scan_keeps_no_signal_separate_from_v2_orders(v2_sample):
    service, _, _ = v2_sample
    run = build_local_run(["GOOGL"], "2025-06-30", service.data_dir)
    run["imported_at"] = "2025-06-30T22:00:00+00:00"
    service.store.save_run(run)
    account = service.paper(run["run_id"], mode="forward", strategy_version=STRUCTURAL_V2)
    report = record_account(service.store, account["account_id"])
    scan = next(d for d in report["decisions"] if d["run_id"] == run["run_id"])
    assert scan["kind"] == "scan" and scan["evidence"]["baseline_verdict"] == "NO"
    assert scan["signal_id"] is None
    assert not any(c["signal_date"] == "2025-06-30" for c in report["trade_cards"])


def test_older_ledger_with_missing_inputs_keeps_risk_fraction_and_thesis_unknown(tmp_path):
    account = {**filled(), "account_id": "archived-v2", "monitor": {"errors": {"ABC": "行情缺失"}}}
    state = account["state"]
    for record in [*state["orders"], *state["positions"], *state["events"]]:
        if "entry_checks" in record:
            record["entry_checks"].pop("position_sizing", None)
    store = ResearchStore(tmp_path)
    store.save_paper(account)
    report = record_account(store, account["account_id"])
    card = report["trade_cards"][0]
    assert card["status"] == "open"
    assert card["diagnosis"]["state"] is None and card["diagnosis"]["data_health"] == "stale"
    risk = card["entry"]["risk"]
    assert risk["net_amount"] > 0 and risk["budget_fraction"] == .0035
    assert risk["equity_before"] is None and risk["fraction_of_equity"] is None
    entry = next(d for d in report["decisions"] if d["kind"] == "entry")
    assert next(c for c in entry["checks"] if c["key"] == "single_trade_budget")["status"] == "unknown"
