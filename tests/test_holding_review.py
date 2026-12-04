from datetime import datetime, timedelta

import pytest

from multiedge.holding_review import VERSION, classify_exit, diagnose_holding, holding_sessions, normalize_review_policy
from multiedge.pnl import record_daily_mark


POLICY = {"version": VERSION, "followup_sessions": 2, "minimum_progress_r": 1.0}
POSITION = {"ticker": "ABC", "source_signal_id": "s1", "entry_timestamp": "2025-08-01T14:00:00+00:00",
            "entry_price": 100, "initial_risk_per_share": 5, "stop": 95, "target": 120}


def ledger_mark(day, price, *, closing=True, recorded_at=None):
    state = {}
    stamp = f"{day}T{'20:00' if closing else '19:55'}:00+00:00"
    time = recorded_at or (datetime.fromisoformat(stamp) + timedelta(seconds=5)).isoformat()
    record_daily_mark(state, POSITION, price=price, timestamp=stamp,
                      session_end=f"{day}T20:00:00+00:00", recorded_at=time)
    return state["daily_marks"][0]


def diagnose(*marks, policy=POLICY, **position):
    current = marks[-1]
    now = (datetime.fromisoformat(current["timestamp"]) + timedelta(seconds=10)).isoformat()
    holding = {**POSITION, "mark": current["price"], "mark_timestamp": current["timestamp"], **position}
    return diagnose_holding(holding, None, policy=policy, marks=marks, checked_at=now)


def test_followup_uses_first_verified_post_entry_closes_not_entry_day_or_intraday_price():
    entry_close = ledger_mark("2025-08-01", 109)
    first_close = ledger_mark("2025-08-04", 102)
    before_second_close = ledger_mark("2025-08-05", 108, closing=False)
    second_close = ledger_mark("2025-08-05", 102)
    assert diagnose(entry_close, first_close, before_second_close)["reason"] == "followup_window_open"
    diagnosis = diagnose(entry_close, first_close, second_close)
    assert diagnosis["state"] == "Not Working"
    assert diagnosis["evidence"]["threshold_price"] == 105
    assert [row["date"] for row in diagnosis["evidence"]["verified_closes"]] == ["2025-08-04", "2025-08-05"]
    assert diagnose(entry_close, first_close, second_close, ledger_mark("2025-08-06", 108))["state"] == "Not Working"
    assert diagnose(entry_close, ledger_mark("2025-08-04", 105), second_close)["reason"] == "followup_progress_met"


@pytest.mark.parametrize("missing", [
    None,
    ledger_mark("2025-08-04", 101, closing=False),
    ledger_mark("2025-08-04", 101, recorded_at="2025-08-05T20:00:11+00:00"),
])
def test_missing_partial_or_future_close_cannot_prove_not_working(missing):
    marks = [] if missing is None else [missing]
    result = diagnose(*marks, ledger_mark("2025-08-05", 102))
    assert result["state"] is None and result["data_health"] == "missing"
    assert result["evidence"]["unverified_session"] == "2025-08-04"


def test_stale_or_unresolved_protection_stays_unknown():
    mark = ledger_mark("2025-08-04", 104)
    assert diagnose(mark, stale=True)["data_health"] == "stale"
    assert diagnose(mark, mark=103)["data_health"] == "conflict"
    assert diagnose(mark, stop=104)["reason"] == "unresolved_exit_trigger"


@pytest.mark.parametrize(("raw_reason", "state", "subtype", "basis", "precedence"), [
    ("stop_gap", "Wrong", "initial_protection_breached", "bar_open", None),
    ("trailing_stop_and_target", "Finished", "protection_rule_completed", "trigger_price", "stop_first"),
    ("target_gap", "Finished", "target_reached", "bar_open", None),
    ("manual", None, None, None, None),
])
def test_exit_classification_comes_from_the_ledger_reason(raw_reason, state, subtype, basis, precedence):
    losing = classify_exit({"exit_reason": raw_reason, "net_pnl": -20})
    winning = classify_exit({"exit_reason": raw_reason, "net_pnl": 20})
    assert losing == winning
    assert (losing["exit_reason"], losing["state"], losing["subtype"], losing["price_basis"], losing["precedence"]) == (
        raw_reason, state, subtype, basis, precedence)


def test_policy_requires_named_inputs_and_finite_progress():
    assert normalize_review_policy(POLICY) == POLICY
    for policy in ({}, {**POLICY, "followup_sessions": True}, {**POLICY, "minimum_progress_r": float("nan")},
                   {**POLICY, "minimum_progress_r": 10 ** 400}):
        with pytest.raises(ValueError):
            normalize_review_policy(policy)


def test_elapsed_sessions_include_the_exit_but_need_intervening_ledger_closes():
    same_day = {**POSITION, "exit_timestamp": "2025-08-01T15:00:00+00:00", "recorded_at": "2025-08-01T15:00:05+00:00"}
    assert holding_sessions(same_day, []) == 0
    later = {**POSITION, "exit_timestamp": "2025-08-06T15:00:00+00:00", "recorded_at": "2025-08-06T15:00:05+00:00"}
    monday, tuesday = ledger_mark("2025-08-04", 101), ledger_mark("2025-08-05", 102)
    assert holding_sessions(later, [monday, tuesday]) == 3
    assert holding_sessions(later, [monday]) is None
    future_receipt = {**tuesday, "recorded_at": "2025-08-06T15:00:06+00:00"}
    assert holding_sessions(later, [monday, future_receipt]) is None
