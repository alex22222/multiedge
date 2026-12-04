"""Verify adherence against archived execution receipts, including incomplete evidence."""
import copy

import pytest

from multiedge.paper_compliance import evaluate_adherence
from tests.test_intraday import bar
from tests.test_intraday_v2 import CONFIG, apply, candidate, filled, retest
from tests.test_portfolio_paper import batch, limits, run


CONFIG_WITH_COSTS = {**CONFIG, "fee_bps": 5, "slippage_bps": 5}
CLOSED_AT = "2026-11-17T14:55:10+00:00"


def _closed(**prices):
    return apply(bar(minute="14:50", **prices), state=filled(CONFIG_WITH_COSTS), signals=[],
                 now=CLOSED_AT, config=CONFIG_WITH_COSTS)


def _review(result):
    return evaluate_adherence(result["orders"][0], result["trades"][0], events=result["events"],
                              config=result["state"]["config"])


@pytest.mark.parametrize(("o", "low", "high", "close", "reason"), [
    (102, 96, 121, 100, "stop_and_target"),
    (102, 101, 121, 120, "target"),
    (96, 94, 101, 97, "stop_gap"),
    (121, 96, 122, 100, "target_gap"),
])
def test_archived_v2_exits_follow_the_recorded_trigger_priority(o, low, high, close, reason):
    result = _closed(o=o, low=low, h=high, close=close)
    assert result["trades"][0]["exit_reason"] == reason
    review = _review(result)
    assert review["rule_adherence"] == "fully_followed"
    assert review["scope"] == "recorded_v2_paper_execution"
    assert review["counts"]["unknown"] == review["counts"]["fail"] == 0
    assert next(c["source_event_sequences"] for c in review["checks"] if c["key"] == "exit_rule")


def test_profitable_choice_of_target_on_a_dual_touch_is_a_deviation():
    result = _closed(o=102, low=96, h=121, close=100)
    trade = result["trades"][0]
    exit_event = next(event for event in result["events"] if event["kind"] == "exit")
    quantity = trade["quantity"]
    price = trade["target"] * (1 - .0005)
    fee = quantity * price * .0005
    pnl = quantity * (price - trade["entry_price"]) - trade["entry_fee"] - fee
    exit_event.update(reason="target", price=price, fee=fee)
    trade.update(exit_reason="target", exit_price=price, exit_fee=fee, net_pnl=pnl,
                 realized_r=pnl / (quantity * trade["initial_risk_per_share"]))
    assert pnl > 0
    review = _review(result)
    assert review["rule_adherence"] == "not_followed"
    assert next(c["status"] for c in review["checks"] if c["key"] == "exit_rule") == "fail"


def test_evidence_that_is_missing_is_unknown_and_accounting_only_has_its_own_category():
    normal = _closed(o=102, low=96, h=103, close=100)
    without_entry_evidence = copy.deepcopy(normal)
    without_entry_evidence["events"] = [e for e in normal["events"] if e["kind"] != "entry"]
    result = _review(without_entry_evidence)
    assert result["rule_adherence"] == "unassessable" and result["counts"]["fail"] == 0
    bad_r = copy.deepcopy(normal)
    bad_r["trades"][0]["realized_r"] += 1
    assert _review(bad_r)["rule_adherence"] == "partially_deviated"
    assert _review(normal)["rule_adherence"] == "fully_followed"


def test_portfolio_receipts_prove_a_reduced_fill_respected_its_limits():
    policy = limits(total_risk_fraction=.002)
    waiting = run(policy, batch(retest()), signals=[candidate()])
    state = run(policy, batch(bar(minute="14:40", o=100.5), bar(minute="14:45", o=101)),
                state=waiting, now="2026-11-17T14:50:10+00:00")
    complete = run(policy, batch(bar(minute="14:50", o=102, low=96, h=103, close=100)), state=state, now=CLOSED_AT)
    review = _review(complete)
    assert review["rule_adherence"] == "fully_followed"
    check = next(check for check in review["checks"] if check["key"] == "portfolio_limits")
    assert len(check["source_event_sequences"]) == 3 and check["status"] == "pass"
