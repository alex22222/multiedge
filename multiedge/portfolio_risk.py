"""Size Paper trades against frozen portfolio limits without mutating the ledger."""
import math
from collections import defaultdict
from numbers import Real

from .research import validate_ticker


PORTFOLIO_VERSION = "portfolio_risk_v1"
FRACTIONS = ("total_risk_fraction", "max_position_fraction", "max_group_fraction", "max_group_risk_fraction")


def _number(value, minimum=0):
    return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value) and value >= minimum


def normalize_policy(value):
    """Require explicit size and group limits for an independent Paper policy."""
    if (not isinstance(value, dict) or set(value) != {"version", "groups", *FRACTIONS}
            or value["version"] != PORTFOLIO_VERSION):
        raise ValueError("invalid portfolio policy fields or version")
    fractions = {}
    for name in FRACTIONS:
        number = value[name]
        if not _number(number) or not 0 < number <= 1:
            raise ValueError(f"{name} must be greater than 0 and at most 1")
        fractions[name] = float(number)
    if not isinstance(value["groups"], dict) or not value["groups"]:
        raise ValueError("portfolio policy needs an explicit symbol-to-group mapping")
    groups = {}
    for ticker, group in value["groups"].items():
        ticker = validate_ticker(ticker.upper() if isinstance(ticker, str) else ticker)
        if ticker in groups or not isinstance(group, str) or not group.strip():
            raise ValueError("portfolio group mapping has empty or duplicate entries")
        groups[ticker] = group.strip().casefold()
    return {"version": PORTFOLIO_VERSION, **fractions, "groups": dict(sorted(groups.items()))}


def _net_exit(price, fee, slip):
    return price * (1 - slip) * (1 - fee)


def reservation_entry_price(plan, fee, slip):
    """Return the highest gross buy fill price compatible with the v2 plan."""
    price = plan.get("maximum_entry_price")
    stop, target, minimum_rr = (plan.get(key) for key in ("stop", "target", "minimum_net_rr"))
    band = plan.get("support_band")
    if (not all(_number(v) and v > 0 for v in (price, stop, target, minimum_rr))
            or not band or not _number(band[0]) or not 0 <= fee < 1 or not 0 <= slip < 1):
        return None
    # Solve T_net - entry_cost >= minimum_rr * (entry_cost - S_net).
    rr_price = (_net_exit(target, fee, slip) + minimum_rr * _net_exit(stop, fee, slip)) / (1 + minimum_rr) / (1 + fee)
    cap = min(price, rr_price)
    raw_open = cap / (1 + slip)
    return cap if cap < target and raw_open > stop and raw_open >= band[0] else None


def quote_allocation(policy, positions, reserves, *, ticker, marks, cash, fee, slip,
                     risk_fraction, entry_price, stop, quantity_cap=None):
    """Quote whole shares using current, validated marks and other active reserves.

    Limits are measured in dollars against marked equity at the decision time.
    Pending cash is reserved but remains part of equity until a fill. Proposal
    risk assumes both sides' costs and held risk begins at the accepted mark.
    """
    result = {"quantity": 0, "equity": None, "risk_per_share": None, "cash_per_share": None,
              "risk": 0.0, "notional": 0.0, "cash": 0.0}
    groups = policy["groups"]
    group = groups.get(ticker)
    if group is None:
        return {**result, "reason": "portfolio_group_unknown", "affected_ticker": ticker}
    if (not all(_number(v) for v in (cash, fee, slip, risk_fraction, entry_price, stop))
            or not (entry_price > stop > 0 and 0 < risk_fraction <= 1 and fee < 1 and slip < 1)
            or (quantity_cap is not None and (type(quantity_cap) is not int or quantity_cap < 0))):
        return {**result, "reason": "portfolio_inputs_invalid"}
    per_share_cash = entry_price * (1 + fee)
    per_share_risk = per_share_cash - _net_exit(stop, fee, slip)
    result.update(group=group, risk_per_share=per_share_risk, cash_per_share=per_share_cash)

    notional_by_ticker, notional_by_group, risk_by_group = defaultdict(float), defaultdict(float), defaultdict(float)
    held_value = held_risk = reserved_risk = reserved_cash = 0.0
    for position in positions:
        symbol, quantity, protected_at = (position.get(key) for key in ("ticker", "quantity", "stop"))
        mark = marks.get(symbol)
        if symbol not in groups:
            return {**result, "reason": "portfolio_group_unknown", "affected_ticker": symbol}
        if type(quantity) is not int or quantity <= 0:
            return {**result, "reason": "portfolio_inputs_invalid", "affected_ticker": symbol}
        if not _number(mark) or not mark or not _number(protected_at) or not protected_at:
            return {**result, "reason": "portfolio_mark_unavailable", "affected_ticker": symbol}
        if mark <= protected_at:
            return {**result, "reason": "portfolio_mark_through_stop", "affected_ticker": symbol}
        notional = quantity * mark
        risk = quantity * max(0.0, mark - _net_exit(protected_at, fee, slip))
        held_value += notional
        held_risk += risk
        notional_by_ticker[symbol] += notional
        notional_by_group[groups[symbol]] += notional
        risk_by_group[groups[symbol]] += risk

    for reserve in reserves:
        symbol = reserve.get("ticker")
        if symbol not in groups:
            return {**result, "reason": "portfolio_group_unknown", "affected_ticker": symbol}
        risk, notional, reserve_cash = (reserve.get(key) for key in ("risk", "notional", "cash"))
        if not all(_number(v) for v in (risk, notional, reserve_cash)):
            return {**result, "reason": "portfolio_reservation_invalid", "affected_ticker": symbol}
        reserved_risk += risk
        reserved_cash += reserve_cash
        notional_by_ticker[symbol] += notional
        notional_by_group[groups[symbol]] += notional
        risk_by_group[groups[symbol]] += risk

    equity = cash + held_value
    total_risk = held_risk + reserved_risk
    if not _number(equity) or not equity or not all(_number(v) for v in (total_risk, reserved_cash, per_share_cash, per_share_risk)):
        return {**result, "reason": "portfolio_inputs_invalid"}
    limits = {"total_risk": equity * policy["total_risk_fraction"], "trade_risk": equity * risk_fraction,
              "group_risk": equity * policy["max_group_risk_fraction"],
              "position_concentration": equity * policy["max_position_fraction"],
              "group_concentration": equity * policy["max_group_fraction"], "cash": cash}
    usage = {"total_risk": total_risk, "held_risk": held_risk, "reserved_risk": reserved_risk,
             "group_risk": risk_by_group[group], "position_concentration": notional_by_ticker[ticker],
             "group_concentration": notional_by_group[group], "reserved_cash": reserved_cash}
    available = {"total_risk": limits["total_risk"] - total_risk, "trade_risk": limits["trade_risk"],
                 "group_risk": limits["group_risk"] - usage["group_risk"],
                 "position_concentration": limits["position_concentration"] - usage["position_concentration"],
                 "group_concentration": limits["group_concentration"] - usage["group_concentration"],
                 "cash": cash - reserved_cash}
    result.update(equity=equity, limits=limits, available=available, usage_before=usage, usage_after=usage)
    # After a mark or equity change another group can be over limit even if the
    # candidate's group still has space. Freeze new allocations on any breach.
    for name, exposures in (("group_risk", risk_by_group), ("group_concentration", notional_by_group),
                            ("position_concentration", notional_by_ticker)):
        for key, amount in sorted(exposures.items()):
            if amount > limits[name]:
                return {**result, "reason": f"portfolio_{name}_limit", "binding_constraint": name,
                        "breach": {"key": key, "amount": amount, "limit": limits[name]}}

    unit_cost = {"total_risk": per_share_risk, "trade_risk": per_share_risk, "group_risk": per_share_risk,
                 "position_concentration": entry_price, "group_concentration": entry_price, "cash": per_share_cash}
    capacities = {name: math.floor(max(0, available[name]) / unit) for name, unit in unit_cost.items()}
    if quantity_cap is not None:
        capacities["reserved_quantity"] = quantity_cap
    binding = min(capacities, key=capacities.get)
    quantity = capacities[binding]
    result.update(binding_constraint=binding, quantity_limits=capacities)
    if not quantity:
        return {**result, "reason": f"portfolio_{binding}_limit"}
    risk, notional, cost = quantity * per_share_risk, quantity * entry_price, quantity * per_share_cash
    after = {**usage, "total_risk": total_risk + risk, "proposed_risk": risk, "proposed_cash": cost,
             "group_risk": usage["group_risk"] + risk,
             "position_concentration": usage["position_concentration"] + notional,
             "group_concentration": usage["group_concentration"] + notional}
    return {**result, "quantity": quantity, "risk": risk, "notional": notional, "cash": cost,
            "usage_after": after, "reason": "portfolio_allocated"}
