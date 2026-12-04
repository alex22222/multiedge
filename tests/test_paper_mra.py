"""Check MRA evidence coverage and independence between execution and outcome."""
import json

import pytest

from multiedge.paper_mra import build_mra


SCOPE = {"account_id": "paper", "rule_version": "rules", "initial_cash": 100}
R_BASIS = "net_pnl / initial_price_gap_risk"


def card(label, process, result, status="closed", **fields):
    return {"trade_id": label, "ticker": "ABC", "account_id": "paper", "rule_version": "rules",
            "status": status, "market_regime": None, "definition": {"trade_type": "daily_structural_retest"},
            "review": {"rule_adherence": process, "checks": [{"rule_id": "E4", "status": "fail"}
                       ] if process == "not_followed" else []},
            "exit": {"net_pnl": result, "realized_r": result / 2 if result is not None else None,
                     "realized_r_basis": R_BASIS, "holding_calendar_days": 0}, **fields}


def mark(minute, equity, *, stale=0, as_of=None):
    stamp = f"2026-12-01T15:{minute:02d}:00+00:00"
    return {"date": stamp, "price_data_as_of": as_of or stamp, "recorded_at": stamp,
            "equity": equity, "stale_positions": stale}


def test_closed_measure_and_review_keep_process_separate_from_profit():
    cards = [card("compliant-loss", "fully_followed", -4), card("deviated-profit", "not_followed", 6),
             card("partial", "partially_deviated", -2), card("unknown", "unassessable", 1),
             card("flat", "fully_followed", 0), card("open", None, 90, status="open"),
             card("rejected", None, None, status="rejected", plan_reason="missing_target")]
    report = build_mra(cards, equity_curve=[], scope=SCOPE)
    measure = report["measure"]
    assert measure["closed_count"] == 5
    assert measure["net_pnl_usd"] == 1
    assert measure["win_rate"] == .4
    assert measure["profit_factor"] == pytest.approx(7 / 6)
    assert measure["r_by_basis"][R_BASIS]["expectancy_r"] == pytest.approx(.1)
    assert measure["groups"]["market_regime"]["unknown"]["closed_count"] == 5
    assert measure["reject_reasons"] == {"missing_target": 1}
    categories = report["review"]["categories"]
    assert categories["followed_loss"][0]["trade_id"] == "compliant-loss"
    assert categories["deviation_profit"][0]["trade_id"] == "deviated-profit"
    assert categories["partially_deviated"][0]["trade_id"] == "partial"
    assert categories["unassessable"][0]["trade_id"] == "unknown"
    assert categories["flat"][0]["trade_id"] == "flat"
    drafts = {draft["category"]: draft for draft in report["adjust"]["drafts"]}
    assert drafts["deviation_profit"]["rule_ids"] == ["E4"]
    assert drafts["deviation_profit"]["trade_ids"] == ["deviated-profit"]
    assert drafts["deviation_profit"]["changes"] is None
    assert build_mra(cards[::-1], equity_curve=[], scope=SCOPE) == report
    json.dumps(report, allow_nan=False)


def test_quality_gaps_and_missing_profit_factor_denominator_are_explicit():
    curve = [mark(0, 100), mark(5, 150, stale=1), mark(10, 80),
             mark(15, 200, as_of="2026-12-01T15:10:00+00:00"), mark(20, 110), mark(20, 115)]
    measure = build_mra([card("winner", "fully_followed", 8)], equity_curve=curve, scope=SCOPE)["measure"]
    assert measure["drawdown"]["max_drawdown"] == pytest.approx(-.2)
    assert measure["drawdown"]["reliable_marks"] == 2 and measure["drawdown"]["status"] == "partial"
    assert measure["profit_factor"] is None and measure["profit_factor_status"] == "no_losing_trades"
    measure = build_mra([card("known", "fully_followed", 4), card("gap", "unassessable", None)],
                        equity_curve=[], scope=SCOPE)["measure"]
    assert measure["net_pnl_usd"] is None and measure["observed_net_pnl_usd"] == 4
    assert measure["r_by_basis"][R_BASIS]["expectancy_r"] is None
    empty = build_mra([], equity_curve=[], scope=SCOPE)["measure"]
    assert empty["net_pnl_usd"] is None and empty["drawdown"]["max_drawdown"] is None
    linked_only = build_mra([card("linked", "fully_followed", 8)], equity_curve=[],
                            scope={**SCOPE, "unlinked_fill_signal_ids": ["orphan"]})["measure"]
    assert linked_only["observed_net_pnl_usd"] == 8 and linked_only["net_pnl_usd"] is None
    assert linked_only["linkage"]["status"] == "partial"
    assert linked_only["r_by_basis"][R_BASIS]["expectancy_r"] is None


def test_mra_rejects_a_mixed_rule_version():
    cohort = [card("current", "fully_followed", 4), card("previous", "fully_followed", 2, rule_version="other")]
    with pytest.raises(ValueError, match="rule_version"):
        build_mra(cohort, equity_curve=[], scope=SCOPE)
