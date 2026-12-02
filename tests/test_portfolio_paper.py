"""Portfolio policy controls only the explicitly configured v2 Paper ledger."""
import copy
from datetime import datetime

import pytest

from multiedge.intraday import apply_intraday
from tests.test_intraday import bar
from tests.test_intraday_v2 import CONFIG, POLICY, START, VERSION, candidate, retest
from tests.test_monitor import bar as service_bar, quotes as service_quotes
from tests.test_v2_service import service_run


GROUPS = {"ABC": "technology", "XYZ": "technology"}
TWO_ORDERS = [candidate(ticker="XYZ", signal_id="xyz"), candidate(signal_id="abc")]
CONFIRM_AT = "2026-11-17T14:40:10+00:00"


def limits(**changes):
    return {"version": "portfolio_risk_v1", "total_risk_fraction": .005,
            "max_position_fraction": .2, "max_group_fraction": .4, "max_group_risk_fraction": .05,
            "groups": dict(GROUPS), **changes}


def batch(*bars):
    return {"SPX": [bar(day="2026-11-16", minute="20:55"), *bars], "ABC": list(bars), "XYZ": list(bars)}


def run(policy, bars, *, signals=(), state=None, now=CONFIRM_AT):
    return apply_intraday(signals, bars, now=now, config={**CONFIG, "portfolio_policy": policy},
                          state=state, started_at=START, trailing_policy=POLICY)


def events(result, kind):
    return [event for event in result["events"] if event["kind"] == kind]


def test_simultaneous_confirmations_share_risk_and_retries_do_not_reserve_twice():
    policy = limits()
    confirmed = run(policy, batch(retest()), signals=TWO_ORDERS)
    reservations = confirmed["state"]["risk_reservations"]
    assert confirmed["positions"] == [] and set(reservations) == {"abc", "xyz"}
    # Max executable entry is 102. With a 97 stop, 70 shares use the first order's
    # $350 budget, leaving $150 (30 shares) for the second.
    assert [reservations[key]["quantity"] for key in ("abc", "xyz")] == [70, 30]
    assert sum(reservation["risk"] for reservation in reservations.values()) == pytest.approx(500)
    assert [event["signal_id"] for event in events(confirmed, "risk_reserved")] == ["abc", "xyz"]
    before = copy.deepcopy(confirmed)
    repeated = run(policy, batch(retest()), state=confirmed, signals=TWO_ORDERS)
    assert confirmed == before and repeated["state"] == confirmed["state"]

    following = bar(minute="14:40", o=100.5)
    executable = bar(minute="14:45", o=101)
    filled = run(policy, batch(following, executable), state=confirmed, now="2026-11-17T14:50:10+00:00")
    positions = {p["ticker"]: p for p in filled["positions"]}
    assert {ticker: p["quantity"] for ticker, p in positions.items()} == {"ABC": 70, "XYZ": 30}
    assert all(p["entry_timestamp"] == "2026-11-17T14:45:00+00:00" for p in positions.values())
    assert filled["state"]["risk_reservations"] == {}
    assert [event["signal_id"] for event in events(filled, "risk_released")] == ["abc", "xyz"]
    retried = run(policy, batch(following, executable), state=filled, now="2026-11-17T14:50:10+00:00")
    assert retried["state"] == filled["state"]


@pytest.mark.parametrize("changes,quantities,binding", [
    ({"max_group_fraction": .08}, [70, 8], "group_concentration"),
    ({"max_position_fraction": .04}, [39, 39], "position_concentration"),
    ({"max_group_risk_fraction": .004}, [70, 10], "group_risk"),
])
def test_concentration_limits_count_pending_exposure(changes, quantities, binding):
    policy = limits(total_risk_fraction=.02, **changes)
    result = run(policy, batch(retest()), signals=TWO_ORDERS)
    reservations = result["state"]["risk_reservations"]
    assert [reservations[key]["quantity"] for key in ("abc", "xyz")] == quantities
    assert events(result, "risk_reserved")[-1]["allocation"]["binding_constraint"] == binding
    assert result["cash"] == CONFIG["initial_cash"] and result["positions"] == []


@pytest.mark.parametrize("missing_mark", [False, True])
def test_rechecks_group_concentration_and_fresh_held_marks_before_a_fill(missing_mark):
    policy = limits(total_risk_fraction=.02, max_position_fraction=.2, max_group_fraction=.08)
    confirmed = run(policy, batch(retest()), signals=[candidate()])
    initial = run(policy, batch(bar(minute="14:40", o=100.5), bar(minute="14:45", o=101)),
                  state=confirmed, now="2026-11-17T14:50:10+00:00")
    new_signal = candidate(ticker="XYZ", signal_id="xyz", observed_at="2026-11-17T14:49:00+00:00")
    new_retest = retest(minute="14:50")
    rising_hold = bar(minute="14:50", o=110, low=109, h=111, close=110)
    pending = run(policy, {**batch(new_retest), "ABC": [rising_hold]}, signals=[new_signal],
                  state=initial, now="2026-11-17T14:55:10+00:00")
    assert pending["state"]["risk_reservations"]["xyz"]["quantity"] == 3

    earlier = bar(minute="14:55", o=101)
    attempt = bar(minute="15:00", o=101)
    holding = [bar(minute=minute, o=115, low=114, h=116, close=115) for minute in ("14:55", "15:00")]
    if missing_mark:
        holding.pop()
    result = run(policy, {**batch(earlier, attempt), "ABC": holding},
                 state=pending, now="2026-11-17T15:05:10+00:00")
    assert [position["ticker"] for position in result["positions"]] == ["ABC"]
    xyz = next(order for order in result["orders"] if order["ticker"] == "XYZ")
    assert xyz["status"] == "skipped"
    if missing_mark:
        assert xyz["reason"] == "portfolio_mark_unavailable"
        assert result["positions"][0]["stale"]
    else:
        # $8,050 ABC exposure on $100,980 equity leaves only $28.40 of
        # group capacity, less than one XYZ share.
        assert xyz["reason"] == "portfolio_group_concentration_limit"
    assert result["state"]["risk_reservations"] == {}
    assert [event["signal_id"] for event in events(result, "risk_released")] == ["s1", "xyz"]


def test_unclassified_candidate_does_not_borrow_another_groups_limit():
    policy = limits(groups={"ABC": "technology"})
    result = run(policy, batch(retest()), signals=TWO_ORDERS)
    assert set(result["state"]["risk_reservations"]) == {"abc"}
    orders = {order["ticker"]: order for order in result["orders"]}
    assert orders["XYZ"]["status"] == "skipped"
    assert orders["XYZ"]["reason"] == "portfolio_group_unknown"
    assert result["positions"] == []


@pytest.mark.parametrize("cause", ["entry_above_limit", "signal_expired"])
def test_terminal_recheck_or_expiration_releases_the_reservation_once(cause):
    policy = limits()
    confirmed = run(policy, batch(retest()), signals=[candidate()])
    assert len(confirmed["state"]["risk_reservations"]) == 1
    if cause == "entry_above_limit":
        data = batch(bar(minute="14:40", o=101), bar(minute="14:45", o=103, h=104, close=103.5))
        now = "2026-11-17T14:50:10+00:00"
    else:
        data = {}
        now = "2026-11-18T14:35:10+00:00"
    result = run(policy, data, state=confirmed, now=now)
    assert result["orders"][0]["reason"] == cause and result["positions"] == []
    assert result["state"]["risk_reservations"] == {}
    assert len(events(result, "risk_released")) == 1
    repeated = run(policy, data, state=result, now=now)
    assert repeated["state"] == result["state"]


def test_portfolio_policy_is_part_of_a_separate_frozen_service_account(service_run, monkeypatch):
    service, source = service_run
    original = service.paper(source["run_id"], mode="forward", strategy_version=VERSION)
    policy = limits(groups={"GOOGL": "technology"})
    account = service.paper(source["run_id"], mode="forward", strategy_version=VERSION, portfolio_policy=policy)
    assert account["account_id"] != original["account_id"]
    assert account["state"]["config"]["portfolio_policy"] == policy
    assert account["state"]["risk_reservations"] == {}
    assert service.store.get_paper(original["account_id"]) == original
    assert "risk_reservations" not in original["state"]
    same = service.paper(source["run_id"], mode="forward", strategy_version=VERSION, portfolio_policy=policy)
    assert same["account_id"] == account["account_id"] and same["orders"] == account["orders"]
    with pytest.raises(ValueError, match="configuration"):
        apply_intraday([], {}, now=CONFIRM_AT, config=CONFIG, state=account, trailing_policy=POLICY)

    googl_retest = {**service_bar(low=185.6, high=187.2, close=186.9), "open": 186}
    monkeypatch.setattr("multiedge.intraday.fetch_yahoo_intraday", lambda *a, **k: service_quotes(googl_retest))
    receipt = service.monitor_paper(now=datetime.fromisoformat("2025-08-04T13:35:10+00:00"),
                                    account_id=account["account_id"])
    assert [item["account_id"] for item in receipt["accounts"]] == [account["account_id"]]
    assert service.store.get_paper(account["account_id"])["state"]["risk_reservations"]
    assert service.store.get_paper(original["account_id"]) == original
