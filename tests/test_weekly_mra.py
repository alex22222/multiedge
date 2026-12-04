"""Week-specific review keeps archived evidence separate from later events."""
from copy import deepcopy

import pytest

from multiedge.dashboard import STRUCTURAL_V2
from multiedge.research import ResearchStore
from multiedge.weekly_mra import get_week, record_week
from tests.test_monitor import bar
from tests.test_paper_review_service import REVIEW, step
from tests.test_v2_service import service_run


WEEK = "2025-08-04"
CUTOFF = "2025-08-11T04:00:00+00:00"


@pytest.fixture
def closed_account(service_run, monkeypatch):
    service, run = service_run
    account = service.paper(run["run_id"], mode="forward", strategy_version=STRUCTURAL_V2, review_policy=REVIEW)
    account_id = account["account_id"]
    monkeypatch.setattr(service, "_trailing_frames", lambda *a: ({}, {}))
    bars = [bar(low=185.6, high=187.2, close=186.9) | {"open": 186},
            bar(minute="13:35", low=186.7, high=188, close=187.5) | {"open": 187},
            bar(minute="13:40", low=187, high=188, close=187.6) | {"open": 187.2},
            bar(minute="13:45", low=184, high=187, close=185) | {"open": 185}]
    step(service, account_id, monkeypatch, "2025-08-04T13:35:10+00:00", bars[0])
    step(service, account_id, monkeypatch, "2025-08-04T13:45:10+00:00", *bars[:3])
    return service.store, step(service, account_id, monkeypatch, "2025-08-04T13:50:10+00:00", *bars)


def test_weekly_close_cohort_and_immutable_evidence(closed_account):
    store, ledger = closed_account
    account_id = ledger["account_id"]
    report = record_week(store, account_id, WEEK, now=CUTOFF)
    assert report["period"] == {"week_start": WEEK, "week_end_exclusive": "2025-08-11",
                                "start_at": "2025-08-04T04:00:00+00:00", "end_at_exclusive": CUTOFF,
                                "timezone": "America/New_York"}
    measure = report["mra"]["measure"]
    trade, = ledger["trades"]
    assert measure["net_pnl_usd"] == trade["net_pnl"] and measure["closed_count"] == 1
    assert report["mra"]["review"]["category_counts"]["followed_loss"] == 1
    assert report["coverage"]["closed_trade_evidence_status"] == "complete"
    (evidence,) = report["evidence"]["closed_trades"]
    assert evidence["recorded_at"] == trade["recorded_at"] and evidence["exit_event_hash"]
    assert report["activity"]["candidates_observed"] == 0  # Friday registration was in the previous week.
    assert report["activity"]["event_counts"]["entry"] == report["activity"]["event_counts"]["exit"] == 1
    assert store.get_paper(account_id) == ledger

    # Timestamp at the next week's midnight must never join this report.
    state = deepcopy(ledger["state"])
    state["last_checked_at"] = CUTOFF
    state["equity_curve"].append({"date": CUTOFF, "recorded_at": CUTOFF, "price_data_as_of": CUTOFF,
                                  "equity": 200000, "stale_positions": 0})
    store.save_paper({**ledger, "state": state})
    assert get_week(ResearchStore(store.root), report["report_id"]) == report
    assert record_week(store, account_id, WEEK, now=CUTOFF) == report


def test_receipt_at_cutoff_is_late_and_cannot_change_previous_week_metrics(closed_account, tmp_path):
    _, ledger = closed_account
    copy_store = ResearchStore(tmp_path / "late")
    state = ledger["state"]
    state["trades"][0]["recorded_at"] = CUTOFF
    exit_event = next(event for event in state["events"] if event["kind"] == "exit")
    exit_event["recorded_at"] = CUTOFF
    mark = state["equity_curve"][-1]
    mark["recorded_at"] = CUTOFF
    copy_store.save_paper(ledger)
    report = record_week(copy_store, ledger["account_id"], WEEK, now="2025-08-12T15:00:00+00:00")
    assert report["coverage"]["omitted_late_closures"] == 1
    assert report["coverage"]["omitted_equity_marks"] == 1
    assert report["coverage"]["closed_trade_evidence_status"] == "partial"
    assert report["mra"]["measure"]["closed_count"] == 0
    assert report["mra"]["measure"]["net_pnl_usd"] is None
    assert report["activity"]["positions_at_cutoff"] == 1
    assert report["evidence"]["closed_trades"] == []


def test_partial_initial_week_and_empty_dst_week_are_explicit(closed_account):
    store, ledger = closed_account
    account_id = ledger["account_id"]
    start_week = record_week(store, account_id, "2025-07-28", now="2025-08-04T04:00:00+00:00")
    assert start_week["coverage"]["period_scope"] == "account_started_midweek"
    assert start_week["activity"]["pending_at_cutoff"] == 1
    assert start_week["mra"]["measure"]["profit_factor_status"] == "no_closed_trades"
    assert start_week["mra"]["measure"]["win_rate"] is None
    assert start_week["coverage"]["equity_mark_coverage"] is None

    dst_week = record_week(store, account_id, "2025-10-27", now="2025-11-03T05:00:00+00:00")
    assert dst_week["period"]["start_at"] == "2025-10-27T04:00:00+00:00"
    assert dst_week["period"]["end_at_exclusive"] == "2025-11-03T05:00:00+00:00"
    assert dst_week["mra"]["measure"]["drawdown"]["max_drawdown"] is None
    with pytest.raises(ValueError, match="已结束"):
        record_week(store, account_id, "2025-10-27", now="2025-11-03T04:59:59+00:00")
    with pytest.raises(ValueError, match="周一"):
        record_week(store, account_id, "2025-08-05", now=CUTOFF)
    with pytest.raises(ValueError, match="结束以后登记"):
        record_week(store, account_id, "2025-07-21", now=CUTOFF)
