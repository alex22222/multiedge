"""Measure, Review, Adjust for one frozen Paper account."""
from collections import Counter, defaultdict
from datetime import datetime
from math import isfinite
from numbers import Real


CATEGORIES = (
    "followed_profit", "followed_loss", "deviation_profit", "deviation_loss",
    "partially_deviated", "unassessable", "flat", "outcome_unknown",
)
FOLLOWUPS = {
    "followed_profit": ("复查获利交易的入场条件和执行记录", "用相同版本核对更多独立样本",
                        "逐笔执行可复现，记录同口径样本数量"),
    "followed_loss": ("核对亏损是否符合预设失效条件和成本模型", "冻结规则并观察同类型的独立样本",
                      "止损、费用和净损益逐笔对账，识别重复出现的问题"),
    "deviation_profit": ("复现盈利交易违反的执行规则", "补齐相关规则的拒绝或时序回归用例",
                          "用例能触发同一违规并给出明确原因"),
    "deviation_loss": ("复现亏损交易违反的执行规则", "补齐相关规则的拒绝或时序回归用例",
                        "用例能触发同一违规并给出明确原因"),
    "partially_deviated": ("核对已知偏差及证据缺项", "补齐纸面成交、控制点和触发依据后复查",
                           "逐项区分已证实偏差与待核证据"),
    "unassessable": ("核对当时的执行证据是否有缺口", "从原始决策和成交回执补齐对应记录",
                     "新证据具备来源和观察时间，足以复核具体规则"),
    "outcome_unknown": ("核对平仓结果来源", "从原始账本复核数量、价格和费用",
                        "可从发生时保存的记录复算净损益"),
}


def _number(value):
    return isinstance(value, Real) and not isinstance(value, bool) and isfinite(value)


def _average(values):
    return sum(values) / len(values) if values else None


def _stamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else None
    return None


def _drawdown(curve, initial_cash):
    usable, conflicting = {}, set()
    for point in curve:
        at = _stamp(point.get("date"))
        as_of = _stamp(point.get("price_data_as_of"))
        received = _stamp(point.get("recorded_at"))
        amount = point.get("equity")
        if (not at or at != as_of or not received or received < at or point.get("stale_positions") != 0
                or not _number(amount) or amount < 0):
            continue
        if at in usable and usable[at] != amount:
            conflicting.add(at)
        usable[at] = amount
    marks = sorted((at, amount) for at, amount in usable.items() if at not in conflicting)
    peak = initial_cash if _number(initial_cash) and initial_cash > 0 else None
    has_initial_peak = peak is not None
    values = []
    for _, amount in marks:
        peak = amount if peak is None else max(peak, amount)
        if peak > 0:
            values.append(amount / peak - 1)
    value = min(values) if values and (has_initial_peak or len(marks) > 1) else None
    return {"max_drawdown": value, "basis": "observed_equity_marks",
            "status": ("unavailable" if value is None else "partial" if len(marks) != len(curve) else "observed"),
            "initial_peak_included": has_initial_peak,
            "reliable_marks": len(marks), "ledger_marks": len(curve),
            "mark_coverage": len(marks) / len(curve) if curve else None,
            "first_mark": marks[0][0].isoformat() if marks else None,
            "last_mark": marks[-1][0].isoformat() if marks else None}


def _closed_metrics(cards):
    closed_count = len(cards)
    pnl, calendar_days, trading_sessions, r_values = [], [], [], defaultdict(list)
    for card in cards:
        exit_record = card.get("exit") or {}
        value = exit_record.get("net_pnl")
        if _number(value):
            pnl.append(value)
        for key, values in (("holding_calendar_days", calendar_days), ("holding_sessions", trading_sessions)):
            value = exit_record.get(key)
            if type(value) is int and value >= 0:
                values.append(value)
        basis, value = exit_record.get("realized_r_basis"), exit_record.get("realized_r")
        if isinstance(basis, str) and basis and _number(value):
            r_values[basis].append(value)
    wins, losses = [v for v in pnl if v > 0], [v for v in pnl if v < 0]
    pnl_complete = closed_count > 0 and len(pnl) == closed_count
    no_loss = pnl_complete and not losses
    r_summaries = {
        basis: {"samples": len(values), "observed_total_r": sum(values), "observed_mean_r": _average(values),
                "expectancy_r": _average(values) if len(values) == closed_count else None}
        for basis, values in sorted(r_values.items())
    }
    assessed = 0
    compliant = 0
    for card in cards:
        process = (card.get("review") or {}).get("rule_adherence")
        assessed += process in ("fully_followed", "not_followed", "partially_deviated")
        compliant += process == "fully_followed"
    return {
        "closed_count": closed_count, "known_pnl_count": len(pnl),
        "win_count": len(wins), "loss_count": len(losses),
        "flat_count": len(pnl) - len(wins) - len(losses), "unknown_outcome_count": closed_count - len(pnl),
        "net_pnl_usd": sum(pnl) if pnl_complete else None,
        "observed_net_pnl_usd": sum(pnl) if pnl else None,
        "win_rate": len(wins) / len(pnl) if pnl_complete else None,
        "average_win_usd": _average(wins), "average_loss_usd": _average(losses),
        "profit_factor": sum(wins) / -sum(losses) if pnl_complete and losses else None,
        "profit_factor_status": ("no_closed_trades" if not closed_count else "pnl_incomplete" if not pnl_complete
                                 else "no_losing_trades" if no_loss else "available"),
        "r_by_basis": r_summaries, "known_r_count": sum(row["samples"] for row in r_summaries.values()),
        "holding_calendar_days": {"samples": len(calendar_days), "mean": _average(calendar_days)},
        "holding_sessions": {"samples": len(trading_sessions), "mean": _average(trading_sessions)},
        "adherence": {"assessed_count": assessed, "fully_followed_count": compliant,
                      "coverage": assessed / closed_count if closed_count else None,
                      "rate_among_assessed": compliant / assessed if assessed else None},
    }


def _grouped(cards):
    groups = {"market_regime": defaultdict(list), "trade_type": defaultdict(list)}
    for card in cards:
        labels = {"market_regime": card.get("market_regime"),
                  "trade_type": (card.get("definition") or {}).get("trade_type")}
        for dimension, label in labels.items():
            groups[dimension][label if isinstance(label, str) and label.strip() else "unknown"].append(card)
    return {dimension: {label: _closed_metrics(values) for label, values in sorted(group.items())}
            for dimension, group in groups.items()}


def _category(process, net_pnl):
    if not _number(net_pnl):
        return "outcome_unknown"
    if not net_pnl:
        return "flat"
    if process == "partially_deviated":
        return "partially_deviated"
    if process not in ("fully_followed", "not_followed"):
        return "unassessable"
    return ("followed_" if process == "fully_followed" else "deviation_") + ("profit" if net_pnl > 0 else "loss")


def build_mra(cards, *, equity_curve, scope):
    """Summarize recorded closed trades and count all other cards without scoring their P&L."""
    cohort = sorted(cards, key=lambda card: (card.get("signal_date") or "", card["trade_id"]))
    if len({card["trade_id"] for card in cohort}) != len(cohort):
        raise ValueError("MRA requires one current card per trade")
    for key in ("account_id", "rule_version"):
        if any(card[key] != scope[key] for card in cohort):
            raise ValueError(f"MRA cards must share the declared {key}")
    statuses = Counter(card["status"] for card in cohort)
    closed = [card for card in cohort if card["status"] == "closed"]
    categories = {key: [] for key in CATEGORIES}
    checks_by_category = defaultdict(set)
    process_counts = Counter()
    for card in closed:
        exit_record, review = card.get("exit") or {}, card.get("review") or {}
        process = review.get("rule_adherence") or "unassessable"
        process_counts[process] += 1
        value = exit_record.get("net_pnl")
        category = _category(process, value)
        rule_ids = sorted({c["rule_id"] for c in review.get("checks", []) if c.get("rule_id")
                           and (c.get("status") in ("fail", "unknown")
                                or (category == "followed_loss" and c["rule_id"] == "X4")
                                or (category == "followed_profit" and c["rule_id"] in ("E3", "E4")))})
        checks_by_category[category].update(rule_ids)
        categories[category].append({"trade_id": card["trade_id"], "ticker": card["ticker"],
                                     "rule_adherence": process, "net_pnl_usd": value if _number(value) else None,
                                     "exit_reason": exit_record.get("exit_reason"),
                                     "review_rule_ids": rule_ids})
    drafts = []
    for category, (issue, action, validation) in FOLLOWUPS.items():
        trades = categories[category]
        if trades:
            drafts.append({"category": category, "status": "draft", "issue": issue, "proposal": action,
                           "validation": validation, "sample_size": len(trades),
                           "trade_ids": [trade["trade_id"] for trade in trades],
                           "rule_ids": sorted(checks_by_category[category]) or None,
                           "alternative_explanation": "需要额外样本区分随机波动、行情环境与执行差异",
                           "effect": "research_only", "changes": None})
    measure = _closed_metrics(closed)
    unlinked = sorted(set(scope.get("unlinked_fill_signal_ids") or []))
    if unlinked:
        measure.update(net_pnl_usd=None, win_rate=None, profit_factor=None, profit_factor_status="unlinked_fills")
        for basis in measure["r_by_basis"].values():
            basis["expectancy_r"] = None
    return {
        "scope": dict(scope),
        "measure": {**measure, "card_status_counts": dict(sorted(statuses.items())),
                    "linkage": {"status": "partial" if unlinked else "linked",
                                "unlinked_fill_signal_ids": unlinked, "groups_cover": "linked_closed_cards"},
                    "reject_reasons": dict(sorted(Counter(card.get("plan_reason") or "unknown"
                                                         for card in cohort if card["status"] == "rejected").items())),
                    "groups": _grouped(closed), "drawdown": _drawdown(equity_curve, scope.get("initial_cash")),
                    "excursions": {"status": "unavailable", "mfe": None, "mae": None,
                                   "reason": "缺少持仓全程连续的盘中高低价证据"}},
        "review": {"adherence_counts": dict(sorted(process_counts.items())),
                   "category_counts": {key: len(items) for key, items in categories.items()},
                   "categories": categories},
        "adjust": {"status": "research_only", "drafts": drafts},
    }
