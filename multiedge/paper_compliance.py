"""Audit closed v2 Paper executions against their frozen rule and event evidence."""
import math
from datetime import datetime, timedelta
from numbers import Real
from zoneinfo import ZoneInfo

from .intraday import _v2_plan_reason
from .structure_v2 import entry_price_check


NY = ZoneInfo("America/New_York")


def _number(value):
    return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)


def _close(left, right):
    return _number(left) and _number(right) and math.isclose(left, right, rel_tol=1e-10, abs_tol=1e-8)


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp if stamp.tzinfo is not None else None
    except ValueError:
        return None


def _trace(order, trade, confirmation, entry, exit_event):
    records = (confirmation, entry, exit_event)
    sequences = [event.get("sequence") for event in records]
    ticker, signal = trade.get("ticker"), trade.get("source_signal_id")
    if (not ticker or not signal or not all(type(seq) is int for seq in sequences)
            or not all(record.get("ticker") and record.get("signal_id") for record in (*records, order))):
        return None
    return (0 < sequences[0] < sequences[1] < sequences[2]
            and all(event.get("ticker") == ticker and event.get("signal_id") == signal for event in records)
            and order.get("ticker") == ticker and order.get("signal_id") == signal)


def _plan_matches(order, trade, entry, exit_event):
    plan = order.get("risk_plan")
    if not isinstance(plan, dict) or not {"eligible", "strategy_version", "stop", "target", "support_band",
            "maximum_entry_price", "confirmation_close", "retest_ceiling", "minimum_net_rr"} <= plan.keys():
        return None
    if plan["eligible"] is None or not {"stop", "target"} <= order.keys():
        return None
    if _v2_plan_reason(order) is not None:
        return False
    copies = [record.get("risk_plan") for record in (trade, entry, exit_event)]
    if any(other is not None and other != plan for other in copies):
        return False
    if not all(_number(trade.get(field)) for field in ("initial_stop", "target")) or any(other is None for other in copies):
        return None
    return _close(trade["initial_stop"], plan["stop"]) and _close(trade["target"], plan["target"])


def _confirmation_check(order, event):
    saved = event.get("confirmation") or {}
    frozen = order.get("entry_confirmation") or {}
    bar = saved.get("price_bar") or {}
    plan = order.get("risk_plan") or {}
    start, end, observed, registered, event_at, recorded_at = (_stamp(value) for value in
        (bar.get("timestamp"), bar.get("end"), saved.get("observed_at"), order.get("observed_at"),
         event.get("timestamp"), event.get("recorded_at")))
    prices = [bar.get(k) for k in ("open", "low", "close", "volume")]
    levels = [plan.get(k) for k in ("stop", "retest_ceiling", "confirmation_close")]
    if (not all((start, end, observed, registered, event_at, recorded_at, frozen.get("price_bar"),
                 _stamp(frozen.get("observed_at")))) or not all(_number(v) for v in prices + levels)):
        return None
    opening, low, close, volume = prices
    stop, ceiling, reclaim = levels
    return (registered <= start and end - start == timedelta(minutes=5) and end == event_at
            and timedelta(0) <= observed - end <= timedelta(minutes=10) and observed == recorded_at
            and volume > 0 and stop < low <= ceiling and close >= reclaim and close > opening
            and frozen.get("price_bar") == bar and _stamp(frozen.get("observed_at")) == observed)


def _entry_clock(order, trade, confirm, entry, exit_event):
    confirmation = confirm.get("confirmation") or {}
    frozen = order.get("entry_confirmation") or {}
    bar = entry.get("price_bar") or {}
    opened, fill, end, received, observed, cursor, ordered, traded, closed, exit_at = (
        _stamp(value) for value in (bar.get("timestamp"), entry.get("timestamp"), bar.get("end"), entry.get("recorded_at"),
                                    confirmation.get("observed_at"), frozen.get("last_bar_end"), order.get("entry_timestamp"),
                                    trade.get("entry_timestamp"), trade.get("exit_timestamp"), exit_event.get("timestamp")))
    expected_session, signal_day = order.get("entry_session"), order.get("signal_date")
    confirm_session = (confirmation.get("price_bar") or {}).get("session_start")
    if not all((opened, fill, end, received, observed, cursor, ordered, traded, closed, exit_at,
                expected_session, signal_day, confirm_session, bar.get("session_start"), trade.get("entry_date"))):
        return None
    return (observed <= opened == fill == ordered == traded == cursor and end - opened == timedelta(minutes=5)
            and end <= received and opened <= closed == exit_at and expected_session > signal_day
            and opened.astimezone(NY).date().isoformat() == expected_session == trade.get("entry_date")
            and bar["session_start"] == confirm_session)


def _entry_recheck(order, trade, entry, config):
    plan = order.get("risk_plan")
    bar, saved = entry.get("price_bar") or {}, entry.get("entry_checks") or {}
    if not (isinstance(plan, dict) and _number(bar.get("open"))
            and all(_number(config.get(k)) for k in ("fee_bps", "slippage_bps"))):
        return None
    try:
        quote = entry_price_check(plan, bar["open"], fee_bps=config["fee_bps"], slippage_bps=config["slippage_bps"])
    except (KeyError, TypeError, ValueError, IndexError, ZeroDivisionError):
        return None
    if not quote["eligible"] or saved.get("eligible") is False or saved.get("status") == "rejected":
        return False
    fields = ("entry_price", "net_rr", "net_risk_per_share")
    checks = [(saved.get(k), quote[k]) for k in fields]
    checks += [(record.get(field), quote["entry_price"]) for record, field in
               ((entry, "price"), (trade, "entry_price"), (order, "entry_price"))]
    if any(left is not None and not _close(left, right) for left, right in checks):
        return False
    if saved.get("eligible") is not True or saved.get("status") != "passed" or any(left is None for left, _ in checks):
        return None
    return True


def _sizing(entry, trade, config):
    saved = entry.get("entry_checks") or {}
    inputs = saved.get("position_sizing") or {}
    quantity = entry.get("quantity")
    equity, cash, budget = (inputs.get(k) for k in ("equity_before", "cash_before", "risk_budget"))
    risk, price = saved.get("net_risk_per_share"), entry.get("price")
    fee_bps, fraction = config.get("fee_bps"), config.get("risk_fraction")
    if quantity is not None and (type(quantity) is not int or quantity < 1 or quantity != trade.get("quantity", quantity)):
        return False
    if quantity is None or not all(_number(v) for v in (equity, cash, budget, risk, price, fee_bps, fraction)):
        return None
    cost = price * (1 + fee_bps / 10000)
    if not (0 < fraction <= 1 and equity > 0 and risk > 0 and cost > 0) or not _close(budget, equity * fraction):
        return False
    capacity = min(math.floor(budget / risk), math.floor(cash / cost))
    return quantity <= capacity if config.get("portfolio_policy") else quantity == capacity


def _portfolio(entry, events, policy):
    reservations = [event for event in events if event.get("kind") == "risk_reserved"]
    releases = [event for event in events if event.get("kind") == "risk_released"]
    if not reservations or not releases:
        return None, reservations + releases
    if len(reservations) != 1 or len(releases) != 1:
        return False, reservations + releases
    reservation_event, release = reservations[0], releases[0]
    reservation = reservation_event.get("reservation") or {}
    audit = (entry.get("entry_checks") or {}).get("portfolio_fill") or {}
    limits, usage = audit.get("limits") or {}, audit.get("usage_after") or {}
    keys = ("total_risk", "group_risk", "position_concentration", "group_concentration")
    numbers = [value for k in keys for value in (usage.get(k), limits.get(k))]
    first, fill, last = (event.get("sequence") for event in (reservation_event, entry, release))
    quantity, reserved = entry.get("quantity"), reservation.get("quantity")
    reserved_at, expiry, opening = (_stamp(value) for value in
                                   (reservation.get("reserved_at"), reservation.get("session_end"), entry.get("timestamp")))
    reserved_cash, proposed = usage.get("reserved_cash"), usage.get("proposed_cash")
    equity = audit.get("equity")
    fractions = [policy.get(k) for k in
                 ("total_risk_fraction", "max_group_risk_fraction", "max_position_fraction", "max_group_fraction")]
    if (not all(_number(v) for v in numbers + fractions + [quantity, reserved, reserved_cash, proposed, limits.get("cash"), equity])
            or not all(type(seq) is int for seq in (first, fill, last)) or not all((reserved_at, expiry, opening))):
        return None, reservations + releases
    return (first < fill < last and reserved_at <= opening < expiry and release.get("reason") == "filled"
            and _stamp(release.get("timestamp")) == opening and release.get("reservation") == reservation
            and 0 < quantity <= reserved and audit.get("quantity") == quantity
            and all(_close(limits[key], equity * fraction) for key, fraction in zip(keys, fractions))
            and all(usage[k] <= limits[k] or _close(usage[k], limits[k]) for k in keys)
            and (reserved_cash + proposed <= limits["cash"] or _close(reserved_cash + proposed, limits["cash"])),
            reservations + releases)


def _stop_chain(trade, exit_event, events):
    stop, initial = trade.get("stop"), trade.get("initial_stop")
    updates = trade.get("stop_adjustments")
    adjustments = [event for event in events if event.get("kind") == "stop_adjustment"]
    if not (_number(stop) and _number(initial) and isinstance(updates, list)):
        return None, adjustments
    if len(adjustments) < len(updates):
        return None, adjustments
    if len(adjustments) != len(updates):
        return False, adjustments
    previous = initial
    for update, event in zip(updates, adjustments):
        moment, availability, after, closed = (_stamp(value) for value in
            (event.get("timestamp"), update.get("observed_at"), update.get("requested_effective_at"), exit_event.get("timestamp")))
        new = update.get("new_stop")
        if not all((moment, availability, after, closed)) or not _number(new) or not update.get("source_as_of"):
            return None, adjustments
        if not (event.get("adjustment") == update and _close(update.get("old_stop"), previous)
                and _close(event.get("new_stop"), new) and new > previous and availability <= after <= moment <= closed
                and moment.astimezone(NY).date().isoformat() > update["source_as_of"]):
            return False, adjustments
        previous = new
    last_id = updates[-1].get("update_id") if updates else None
    return _close(stop, previous) and trade.get("current_stop_update_id") == last_id, adjustments


def _exit_rule(trade, event, config):
    bar = event.get("price_bar") or {}
    stop, target, slip = trade.get("stop"), trade.get("target"), config.get("slippage_bps")
    opening, low, high, volume = (bar.get(k) for k in ("open", "low", "high", "volume"))
    if not all(_number(v) for v in (stop, target, slip, opening, low, high, volume)):
        return None
    prefix = "trailing_" if trade.get("current_stop_update_id") else ""
    if opening <= stop:
        expected_reason, raw_price = prefix + "stop_gap", opening
    elif opening >= target:
        expected_reason, raw_price = "target_gap", opening
    elif low <= stop:
        expected_reason, raw_price = prefix + ("stop_and_target" if high >= target else "stop"), stop
    elif high >= target:
        expected_reason, raw_price = "target", target
    else:
        return False
    timestamp = _stamp(bar.get("timestamp" if expected_reason.endswith("_gap") else "end"))
    observed, end = _stamp(event.get("recorded_at")), _stamp(bar.get("end"))
    if not all((timestamp, observed, end)) or any(value is None for value in
            (event.get("reason"), event.get("price"), trade.get("exit_reason"), trade.get("exit_price"))):
        return None
    expected_price = raw_price * (1 - slip / 10000)
    return (volume > 0 and expected_reason == event["reason"] == trade["exit_reason"]
            and (trade.get("price_bar") is None or trade["price_bar"] == bar)
            and _stamp(event.get("timestamp")) == timestamp == _stamp(trade.get("exit_timestamp"))
            and end <= observed and _close(event["price"], expected_price) and _close(trade["exit_price"], expected_price))


def _accounting(entry, exit_event, trade, config):
    quantity = trade.get("quantity")
    enter, out, cost, proceeds, pnl, realized_r, initial_risk = (trade.get(key) for key in
        ("entry_price", "exit_price", "entry_fee", "exit_fee", "net_pnl", "realized_r", "initial_risk_per_share"))
    fee = config.get("fee_bps")
    initial_stop = trade.get("initial_stop")
    if not all(_number(v) for v in (quantity, enter, out, cost, proceeds, pnl, realized_r, initial_risk, initial_stop, fee)):
        return None
    if not all(_number(event.get(k)) for event in (entry, exit_event) for k in ("quantity", "fee")):
        return None
    expected_pnl = quantity * (out - enter) - cost - proceeds
    return (quantity == entry["quantity"] == exit_event["quantity"] and quantity > 0 and initial_risk > 0
            and _close(initial_risk, enter - initial_stop)
            and _close(cost, entry["fee"]) and _close(cost, quantity * enter * fee / 10000)
            and _close(proceeds, exit_event["fee"]) and _close(proceeds, quantity * out * fee / 10000)
            and _close(pnl, expected_pnl) and _close(realized_r, expected_pnl / (quantity * initial_risk)))


def evaluate_adherence(order, trade, *, events, config):
    """Return an evidence-scoped review of one closed trade without mutating it.

    A known execution violation overrides missing evidence. An accounting-only
    discrepancy is partially_deviated. Otherwise a required unknown leaves the
    trade unassessable. Coverage is confined to the saved Paper receipts.
    """
    checks = []

    def check(key, rule_id, verdict, sources, reason, *, critical=True):
        checks.append({
            "key": key, "rule_id": rule_id, "status": "pass" if verdict is True else "fail" if verdict is False else "unknown",
            "source_event_sequences": sorted({event["sequence"] for event in sources if type(event.get("sequence")) is int}),
            "reason": reason, "critical": critical,
        })

    if trade:
        matches = {kind: [event for event in events if event.get("kind") == kind]
                   for kind in ("entry_confirmation", "entry", "exit")}
        confirmation, entry, exit_event = (next(iter(values), {}) for values in matches.values())
        duplicates = any(len(values) > 1 for values in matches.values())
        trace = False if duplicates else _trace(order, trade, confirmation, entry, exit_event)
        check("event_identity", "R2", trace, [e for values in matches.values() for e in values], "成交、确认和退出事件身份与顺序")
        check("frozen_plan", "E3", _plan_matches(order, trade, entry, exit_event), (entry, exit_event), "冻结支撑结构、止损和目标")
        check("confirmation", "E4", _confirmation_check(order, confirmation), (confirmation,), "已完成的回踩K线、触区收复和观察时间")
        check("entry_clock", "E4", _entry_clock(order, trade, confirmation, entry, exit_event),
              (confirmation, entry, exit_event), "确认之后的开盘与登记会话")
        check("entry_price", "E4", _entry_recheck(order, trade, entry, config), (entry,), "按冻结计划重算开盘价和净RR")
        check("sizing", "P3", _sizing(entry, trade, config), (entry,), "单笔净风险、现金和整数股约束")
        if config.get("portfolio_policy"):
            result, sources = _portfolio(entry, events, config["portfolio_policy"])
            check("portfolio_limits", "P4", result, (*sources, entry), "预留与释放、组合风险和集中度")
        result, sources = _stop_chain(trade, exit_event, events)
        check("stop_chain", "P5", result, (*sources, exit_event), "原始保护及之后只上移的执行记录")
        check("exit_rule", "X4", _exit_rule(trade, exit_event, config), (exit_event,), "退出原因、跳空和同根止损优先")
        check("accounting", "R1", _accounting(entry, exit_event, trade, config), (entry, exit_event),
              "手续费、已实现净损益和初始价差R的对账", critical=False)
    counts = {status: sum(check["status"] == status for check in checks) for status in ("pass", "fail", "unknown")}
    if any(check["status"] == "fail" and check["critical"] for check in checks):
        verdict = "not_followed"
    elif counts["fail"]:
        verdict = "partially_deviated"
    elif not checks or counts["unknown"]:
        verdict = "unassessable"
    else:
        verdict = "fully_followed"
    return {"scope": "recorded_v2_paper_execution", "rule_adherence": verdict, "checks": checks, "counts": counts}
