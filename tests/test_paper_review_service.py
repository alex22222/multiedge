"""Historical GOOGL fixture exercises review with an unchanged v2 execution engine."""
from datetime import datetime, timedelta

import pytest

from multiedge.agent import record_account
from multiedge.dashboard import STRUCTURAL_V2
from multiedge.research import ResearchStore
from tests.test_monitor import bar, quotes
from tests.test_v2_service import service_run


REVIEW = {"version": "paper_review_v1", "followup_sessions": 1, "minimum_progress_r": .75}


def step(service, account_id, monkeypatch, timestamp, *bars):
    monkeypatch.setattr("multiedge.intraday.fetch_yahoo_intraday", lambda *a, **k: quotes(*bars))
    receipt = service.monitor_paper(now=datetime.fromisoformat(timestamp), account_id=account_id)
    assert [result["account_id"] for result in receipt["accounts"]] == [account_id]
    return service.store.get_paper(account_id)


def complete_day(day, minute="13:30"):
    start = datetime.fromisoformat(f"{day}T{minute}:00+00:00")
    end = datetime.fromisoformat(f"{day}T20:00:00+00:00")
    return [bar(day=day, minute=(start + timedelta(minutes=5 * i)).strftime("%H:%M"),
                low=187, high=188, close=187.6) | {"open": 187.4}
            for i in range((end - start) // timedelta(minutes=5))]


@pytest.mark.parametrize("outcome", ["stop", "target_gap"])
def test_review_account_preserves_v2_and_reviews_real_sample_lifecycle(service_run, monkeypatch, outcome):
    service, run = service_run
    run = {**run, "run_id": "googl-paper-review-fixture", "source": "GOOGL v2 缓存日线和合成5分钟K线"}
    service.store.save_run(run)
    options = {"mode": "forward", "strategy_version": STRUCTURAL_V2}
    original = service.paper(run["run_id"], **options)
    account = service.paper(run["run_id"], **options, review_policy=REVIEW)
    identifier = account["account_id"]
    assert identifier != original["account_id"] and not account["automatic"]
    assert account["state"]["config"]["review_policy"] == REVIEW
    assert "mra" not in record_account(service.store, original["account_id"])
    monkeypatch.setattr(service, "_trailing_frames", lambda *a: ({}, {}))

    series = [
        bar(low=185.6, high=187.2, close=186.9) | {"open": 186},
        bar(minute="13:35", low=186.7, high=188, close=187.5) | {"open": 187},
        bar(minute="13:40", low=187, high=188, close=187.6) | {"open": 187.2},
    ]
    step(service, identifier, monkeypatch, "2025-08-04T13:35:10+00:00", series[0])
    step(service, identifier, monkeypatch, "2025-08-04T13:45:10+00:00", *series)
    open_snapshot = record_account(service.store, identifier)
    assert open_snapshot["trade_cards"][0]["diagnosis"]["state"] == "Still Working"
    assert open_snapshot["trade_cards"][0]["exit"] is None

    if outcome == "stop":
        closing = bar(minute="13:45", low=184, high=187, close=185) | {"open": 185}
        ledger = step(service, identifier, monkeypatch, "2025-08-04T13:50:10+00:00", *series, closing)
        baseline = step(service, original["account_id"], monkeypatch, "2025-08-04T13:35:10+00:00", series[0])
        baseline = step(service, original["account_id"], monkeypatch, "2025-08-04T13:45:10+00:00", *series)
        baseline = step(service, original["account_id"], monkeypatch, "2025-08-04T13:50:10+00:00", *series, closing)
        assert baseline["trades"] == ledger["trades"] and baseline["equity"] == ledger["equity"]
        expected = "Wrong"
    else:
        series.extend(complete_day("2025-08-04", "13:45"))
        step(service, identifier, monkeypatch, "2025-08-04T20:00:10+00:00", *series)
        series.extend(complete_day("2025-08-05"))
        waiting = step(service, identifier, monkeypatch, "2025-08-05T20:00:10+00:00", *series)
        review = record_account(service.store, identifier)
        assert review["trade_cards"][0]["diagnosis"]["state"] == "Not Working"
        assert len(waiting["positions"]) == 1 and waiting["trades"] == []
        closing = bar(day="2025-08-06", low=206, high=208, close=207.4) | {"open": 207.5}
        ledger = step(service, identifier, monkeypatch, "2025-08-06T13:35:10+00:00", *series, closing)
        baseline = original
        expected = "Finished"

    snapshot = record_account(service.store, identifier)
    card, = snapshot["trade_cards"]
    assert card["status"] == "closed" and card["diagnosis"]["state"] == expected
    assert card["exit"]["exit_reason"] == outcome and card["exit"]["classification"]["exit_reason"] == outcome
    assert card["review"]["rule_adherence"] == "fully_followed"
    assert ledger["trades"][0]["net_pnl"] == card["exit"]["net_pnl"]
    assert card["exit"]["net_pnl"] == pytest.approx(ledger["cash"] - account["cash"])
    assert {d["kind"] for d in snapshot["decisions"]} >= {"exit", "execution_review"}
    assert snapshot["mra"]["scope"]["account_id"] == identifier
    assert {"measure", "review", "adjust"} <= snapshot["mra"].keys()
    assert ResearchStore(service.store.root).get_agent_snapshot(snapshot["snapshot_id"]) == snapshot
    assert record_account(service.store, identifier) == snapshot
    assert service.store.get_paper(identifier) == ledger
    assert service.store.get_paper(original["account_id"]) == baseline
