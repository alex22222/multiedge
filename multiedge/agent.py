"""Record the existing v2 Paper decisions and trade cards for research."""
import argparse
from collections import defaultdict
from datetime import date, datetime, timezone
import json
import math

from .holding_review import classify_exit, diagnose_holding, holding_sessions
from .intraday import STRUCTURE_V2
from .paper_compliance import evaluate_adherence
from .paper_mra import build_mra
from .research import ResearchStore, digest


DESIGN = "docs/2026-12-02-MULTIEDGE-AGENT-DESIGN.md"
RULES = (
    ("E1", "市场环境", "partial", "engine.py", "个股周线过滤与大盘急跌否定条件", "D01 市况分类与风险映射"),
    ("E2", "选股", "partial", "engine.py / research.py", "冻结股票池、动能、RS、量能与价格催化代理", "D02 流动性与点时股票池；D03 催化及板块证据"),
    ("E3", "交易形态", "implemented", "engine.py / structure_v2.py", "首回调、成熟结构共振、同次回踩锚与ATR缓冲", None),
    ("E4", "触发条件", "implemented", "structure_v2.py / intraday.py", "下一会话完整5分钟回踩收复，观察后再核验开盘和净RR", None),
    ("P1", "风险预算", "pending", DESIGN, None, "D04 组合总风险与预留"),
    ("P2", "单笔风险", "partial", "intraday.py", "权益×账户单笔风险比例，以成本后风险定仓", "D04 市况与回撤对应的限额"),
    ("P3", "仓位大小", "partial", "intraday.py", "取单笔净风险与现金允许的较小整数股数", "D05 组合、集中度与流动性上限"),
    ("P4", "组合检查", "partial", "intraday.py / dashboard.py", "现金约束、同股已有仓位拒绝、行情与拆股检查", "D05 集中度与相关性；D06 事件风险"),
    ("P5", "动态调整", "partial", "structure_v2.py / intraday.py", "后续结构共振时只上移保护", "D07 加仓与分批减仓"),
    ("X1", "交易定义", "partial", "structure_v2.py", "日线结构回踩，以初始结构保护和前高目标界定交易", "D08 持仓期限与预期进展"),
    ("X2", "新证据", "partial", "structure_v2.py / intraday.py", "完整日线的更高低点与均线共振、已接受盘中行情", "D03 基本面持续核验；D06 事件处理"),
    ("X3", "状态诊断", "partial", DESIGN, "从已保存的持仓和退出事件生成影子诊断", "D08 未按预期发展；D09 完整状态与合规准则"),
    ("X4", "行动", "partial", "intraday.py", "原模型的结构止损、移动保护和目标退出", "D07 分批动作；D08 时间退出"),
    ("R1", "量度", "partial", "intraday.py / pnl.py", "账本净损益、费用、回撤和初始价差R", "D10 分组统计、样本与覆盖要求"),
    ("R2", "复盘", "partial", DESIGN, "交易卡分别记录底层原因、结果和待评价的遵守程度", "D09 合规评价；D10 归因证据"),
    ("R3", "调整", "pending", DESIGN, None, "D11 规则变更的独立验证与采用"),
)
BASELINE_CHECKS = {
    "weekly_regime": "E1", "no_negation": "E1", "momentum": "E2", "rs": "E2",
    "volume_pattern": "E2", "catalyst": "E2", "first_pullback": "E3", "structural": "E3",
}
PORTFOLIO_RULES = {
    "P1": ("组合已用风险、预留风险与总预算；成交前按当时的估值复核", "D04 市况与回撤对应的动态预算"),
    "P3": ("单笔预算、组合余额、集中度和现金共同约束整数股数", "D05 流动性上限"),
    "P4": ("按冻结分组检查单股与同组市值、同组净风险，计入待执行预留", "D05 相关性；D06 事件压力"),
}
REVIEW_RULES = {
    "X1": ("冻结日线回踩交易定义及 Paper 进展观察窗口", "其他持仓策略独立定义"),
    "X3": ("按保护事件与已观察的持仓进展记录四状态", "D08 时间出场未启用"),
    "X4": ("保存原始出场原因、归类与仲裁证据", "D07 分批动作待定义"),
    "R1": ("每账户分开统计净盈亏、R、持有期、PF 与权益回撤", "D10 样本外效力与完整盘中路径"),
    "R2": ("分开审计 Paper 规则遵守程度与净损益结果", "D09 定性研究过程须有独立证据"),
    "R3": ("按可核对的原因生成 MRA 调整草案", "D11 采用仍需独立前向验证"),
}


def _rule_set(account, state):
    paper_policy = state.get("config") or {}
    rules = []
    for rule_id, label, coverage, source, definition, pending in RULES:
        if paper_policy.get("portfolio_policy") and rule_id in PORTFOLIO_RULES:
            definition, pending = PORTFOLIO_RULES[rule_id]
            coverage, source = "partial", "portfolio_risk.py / intraday.py"
        if paper_policy.get("review_policy") and rule_id in REVIEW_RULES:
            definition, pending = REVIEW_RULES[rule_id]
            coverage, source = "partial", "holding_review.py / paper_compliance.py / paper_mra.py"
        sheet_page = {"E": 3, "P": 4, "X": 5, "R": 6}[rule_id[0]]
        rule = {"rule_id": rule_id, "label": label, "coverage": coverage, "source": source,
                "sheet_page": sheet_page, "definition": definition, "pending": pending}
        rules.append({**rule, "rule_hash": digest(rule)})
    registration = {"schema_version": 1, "design": DESIGN, "rule_sheet": "docs/交易系统记录表.pdf",
                    "strategy_version": STRUCTURE_V2, "engine_revision": account.get("engine_revision"),
                    "paper_config": paper_policy, "profile_id": account.get("profile_id"),
                    "entry_policy": state.get("entry_policy"),
                    "trailing_policy": {key: value for key, value in (state.get("trailing_policy") or {}).items()
                                        if key != "enabled_at"} or None,
                    "rules": rules}
    return {**registration, "version": digest(registration)}


def _fields(value, *keys):
    return {key: value.get(key) for key in keys}


def _check(rule_id, key, result, actual=None, threshold=None, reason=None):
    status = "pass" if result is True else "fail" if result is False else "unknown"
    return {"rule_id": rule_id, "key": key, "status": status, "actual": actual,
            "threshold": threshold, "reason": reason}


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return result if result.tzinfo is not None else None


def _scan_result(run, row):
    report, market = row.get("report") or {}, run.get("data_snapshot") or {}
    evidence = {"baseline_verdict": row["verdict"], "source": run.get("source"),
                "engine_revision": run.get("engine_revision"), "engine_config_hash": digest(run["config"]) if run.get("config") else None,
                "provider": market.get("provider"), "price_basis": market.get("price_basis"),
                "source_hash": row.get("source_hash") or (market.get("hashes") or {}).get(row["ticker"]),
                "benchmark_hash": (market.get("hashes") or {}).get("SPX"),
                "report_hash": digest(report) if report else None,
                "report": _fields(report, "close", "mea_zone", "pullback_age", "structural_mature", "trendline_frozen",
                                  "stop_anchor", "stop", "target", "rr", "edges", "risks")}
    checks = []
    for value in report.get("checklist") or []:
        key = value["key"]
        if key in BASELINE_CHECKS:
            reason = "价格催化代理" if key == "catalyst" else value.get("label")
            checks.append(_check(BASELINE_CHECKS[key], key, value.get("ok"), value.get("actual"),
                                 value.get("threshold"), reason))
    checks.extend([
        _check("E1", "market_regime", None, reason="D01 市况分类待定义"),
        _check("E2", "verified_catalyst", None, reason="真实催化需要独立证据"),
        _check("E4", "baseline_buy", row["verdict"] == "BUY" if report else None,
               row["verdict"], "BUY", row.get("error")),
    ])
    return evidence, checks


def _entry_risk(quantity, checks, fraction):
    per_share = checks.get("net_risk_per_share")
    sizing = checks.get("position_sizing") or {}
    equity = sizing.get("equity_before")
    amount = quantity * per_share if quantity is not None and per_share is not None else None
    return {"net_risk_per_share": per_share, "net_amount": amount, "equity_before": equity,
            "cash_before": sizing.get("cash_before"), "budget_amount": sizing.get("risk_budget"),
            "budget_fraction": fraction, "fraction_of_equity": amount / equity if amount is not None and equity else None}


def _portfolio_checks(allocation):
    usage, limits = allocation.get("usage_after", {}), allocation.get("limits", {})
    keys = ("position_concentration", "group_concentration", "group_risk")
    accepted = bool(allocation["quantity"])
    return [
        _check("P1", "portfolio_budget", True if accepted else None, usage.get("total_risk"),
               limits.get("total_risk"), allocation["reason"]),
        _check("P4", "concentration", True if accepted else None, _fields(usage, *keys),
               _fields(limits, *keys), allocation["reason"]),
    ]


def _event_decision(event, order, fraction):
    kind, reason = event["kind"], event.get("reason")
    bar = event.get("price_bar") or {}
    moment = event.get("timestamp")
    evidence = {"event_hash": digest(event)}
    if kind == "risk_reserved":
        evidence.update(_fields(event, "reservation", "allocation"))
        checks = _portfolio_checks(event["allocation"])
        moment = event["allocation"].get("valuation_at")
    elif kind == "risk_released":
        evidence["reservation"] = event["reservation"]
        checks = [_check("P1", "reservation_released", True, event["reservation"]["risk"], reason=reason)]
    elif kind == "entry_confirmation":
        confirmation = event["confirmation"]
        evidence["confirmation"] = confirmation
        plan = order.get("risk_plan") or {}
        checks = [_check("E4", "retest_confirmed", True, confirmation["price_bar"],
                         _fields(plan, "retest_ceiling", "confirmation_close", "stop"), reason)]
        moment = confirmation["price_bar"]["end"]
    elif kind == "entry":
        # The complete bar receipt arrives later. The entry recheck uses its opening price.
        evidence["price_bar"] = _fields(bar, "timestamp", "open", "content_sha256", "source_sha256")
        checked = event.get("entry_checks") or {}
        evidence.update(entry_checks=checked, **_fields(event, "price", "quantity", "fee"))
        risk = _entry_risk(event["quantity"], checked, fraction)
        amount, budget, cash = risk["net_amount"], risk["budget_amount"], risk["cash_before"]
        cost = event["quantity"] * event["price"] + event["fee"]
        checks = [_check("E4", "opening_price_recheck", checked.get("eligible"), checked.get("net_rr"),
                         checked.get("minimum_net_rr"), checked.get("reason")),
                  _check("P2", "single_trade_budget", amount <= budget if amount is not None and budget is not None else None,
                         risk, budget),
                  _check("P3", "filled_quantity", event["quantity"] > 0, event["quantity"], "正整数股数"),
                  _check("P4", "cash_limit", (cost <= cash or math.isclose(cost, cash)) if cash is not None else None,
                         cost, cash)]
        if checked.get("portfolio_fill"):
            checks.extend(_portfolio_checks(checked["portfolio_fill"]))
    elif kind == "skipped":
        checked = order.get("entry_checks") or {}
        plan = order.get("risk_plan") or {}
        moment = order["signal_date"] if plan.get("eligible") is False else None
        if checked.get("checked_at") == event.get("recorded_at"):
            evidence["entry_checks"] = checked
            moment = checked.get("entry_timestamp") or checked.get("available_bar_start") or moment
        rule = {"insufficient_budget": "P3", "already_holding": "P4"}.get(reason, "E4")
        if reason and reason.startswith("portfolio_"):
            rule = "P4" if any(key in reason for key in ("group", "concentration")) else "P1"
        checks = [_check(rule, "paper_admission", False, checked.get("net_rr") if reason == "entry_rr_below_minimum" else reason,
                         checked.get("minimum_net_rr") if reason == "entry_rr_below_minimum" else None, reason)]
    elif kind == "stop_adjustment":
        evidence["adjustment"] = event["adjustment"]
        moment = event["adjustment"].get("source_as_of")
        checks = [_check("P5", "protective_stop_applied", True, event.get("new_stop"), event.get("old_stop"), reason)]
    else:  # exit
        evidence.update(_fields(event, "price", "quantity", "fee"))
        evidence["price_bar"] = (_fields(bar, "timestamp", "open", "content_sha256", "source_sha256")
                                 if reason and reason.endswith("_gap") else bar)
        checks = [_check("X4", "paper_exit_recorded", True, event.get("price"), reason=reason)]
    return evidence, checks, moment


def _diagnose(holding, trade, mark, quote_error):
    if trade:
        reason = trade.get("exit_reason") or ""
        if reason in ("stop", "stop_gap", "stop_and_target"):
            state = "Wrong"
        elif reason in ("target", "target_gap", "trailing_stop", "trailing_stop_gap", "trailing_stop_and_target"):
            state = "Finished"
        else:
            state = None
        return {"state": state, "status": "complete" if state else "unknown",
                "data_health": None, "reason": reason, "shadow": True}
    if holding:
        price, stop, target = (holding.get(key) for key in ("mark", "stop", "target"))
        if holding.get("stale") or holding.get("data_error") or quote_error:
            health = "stale"
        elif mark is None or None in (price, stop, target):
            health = "missing"
        else:
            health = "ok" if price == mark.get("price") else "conflict"
        working = health == "ok" and stop < price < target
        return {"state": "Still Working" if working else None, "status": "partial" if working else "unknown",
                "data_health": health, "shadow": True,
                "reason": ("仅按已记录的结构保护和目标复核，持仓时间规则待定义" if working
                           else quote_error or holding.get("data_error") or "缺少可用持仓证据或待核对保护触发")}
    return {"state": None, "status": "not_applicable", "data_health": None,
            "reason": "尚无持仓", "shadow": True}


def _card(order, holding, trade, diagnosis, refs, plan_decision, scan, account_id, rule_set, review=None):
    fill = trade or holding
    plan = order.get("risk_plan") or {}
    status = ("closed" if trade else "open" if holding else "rejected" if order["status"] == "skipped"
              else "candidate" if order["status"] == "pending" else "unknown")
    entry = exit_record = None
    if fill:
        entry = _fields(fill, "entry_timestamp", "entry_date", "entry_price", "quantity",
                        "entry_fee", "initial_stop", "initial_risk_per_share", "target", "net_rr")
        checked = fill.get("entry_checks") or {}
        entry.update(confirmation_observed_at=checked.get("confirmation_observed_at"),
                     risk=_entry_risk(fill["quantity"], checked, rule_set["paper_config"].get("risk_fraction")))
    if trade:
        exit_record = _fields(trade, "exit_timestamp", "exit_date", "exit_price", "exit_fee",
                              "exit_reason", "net_pnl", "realized_r", "recorded_at")
        exit_record["holding_calendar_days"] = (date.fromisoformat(trade["exit_date"]) - date.fromisoformat(trade["entry_date"])).days
        exit_record["realized_r_basis"] = "net_pnl / initial_price_gap_risk"
    plan_state = order["status"]
    if plan_state == "pending":
        plan_state = "confirmed" if order.get("entry_confirmation") else "waiting"
    card = {"trade_id": digest([account_id, order["signal_id"]]), "account_id": account_id,
            **_fields(order, "ticker", "signal_id", "signal_date", "source_run_id"),
            "status": status, "rule_version": rule_set["version"],
            "baseline_verdict": scan["evidence"]["baseline_verdict"] if scan else None,
            "market_regime": None, "plan_state": plan_state, "plan_reason": order.get("reason"),
            "plan": _fields(plan, "stop", "target", "anchor_date", "anchor_price", "support_band", "reference_net_rr"),
            "definition": {"trade_type": "daily_structural_retest", "thesis": "当次回踩收复冻结的共振带后，结构保护仍有效",
                           "entry_rule_ids": ["E3", "E4"], "invalidation": plan.get("stop"),
                           "expected_holding_sessions": None},
            "initial_plan_decision_id": plan_decision["decision_id"], "decision_ids": refs,
            "entry": entry, "current_stop": fill.get("stop") if fill else None, "exit": exit_record,
            "diagnosis": diagnosis,
            "review": {"rule_adherence": "unassessable" if trade else None, "learning": None, "rule_change": None}}
    if rule_set["paper_config"].get("portfolio_policy"):
        card["portfolio"] = _fields(order.get("entry_checks") or {}, "portfolio_reservation", "portfolio_fill")
    policy = rule_set["paper_config"].get("review_policy")
    if policy:
        card["definition"]["progress_policy"] = policy
        if trade:
            card["exit"]["classification"] = classify_exit(trade)
            card["exit"]["holding_sessions"] = review["holding_sessions"]
            card["review"].update(review["adherence"])
    return {**card, "revision": digest(card)}


def record_account(store, account_id):
    """Write an immutable view of a saved v2 account. Reads archived inputs only."""
    account = store.get_paper(account_id)
    state = account.get("state") or account
    if (state.get("execution_model") != "intraday_5m"
            or (state.get("config") or {}).get("strategy_version") != STRUCTURE_V2):
        raise ValueError("Agent 记录仅支持结构回踩 v2 Paper 账户")
    rule_set = _rule_set(account, state)
    review_policy = state["config"].get("review_policy")
    fraction = rule_set["paper_config"].get("risk_fraction")
    hashes = {rule["rule_id"]: rule["rule_hash"] for rule in rule_set["rules"]}
    orders = {order["signal_id"]: order for order in state.get("orders", [])}
    holdings = {pos["source_signal_id"]: pos for pos in state.get("positions", [])}
    trades = {trade["source_signal_id"]: trade for trade in state.get("trades", [])}
    marks = {(mark["source_signal_id"], mark["timestamp"]): mark for mark in state.get("daily_marks", [])}
    decisions, cards = [], []
    scans, plans = {}, {}
    evidence_events, evidence_marks = defaultdict(list), defaultdict(list)
    if review_policy:
        for mark in marks.values():
            evidence_marks[mark["source_signal_id"]].append(mark)

    def append(kind, ticker, evidence, checks, *, source_as_of, observed_at,
               run_id=None, signal_id=None, event=None, reason=None):
        evidence_id = digest(evidence)
        provenance = {"rule_version": rule_set["version"], "evidence_id": evidence_id,
                      "source_as_of": source_as_of, "observed_at": observed_at}
        decision = {**provenance, "account_id": account_id, "kind": kind, "ticker": ticker, "run_id": run_id,
                    "signal_id": signal_id, "reason": reason, "event_sequence": event.get("sequence") if event else None,
                    "event_at": event.get("timestamp") if event else None, "evidence": evidence,
                    "checks": [{**check, **provenance, "rule_hash": hashes[check["rule_id"]]} for check in checks]}
        decision["decision_id"] = digest(decision)
        decisions.append(decision)
        return decision

    run_ids = {order.get("source_run_id") for order in orders.values()} | {account.get("run_id")}
    missing_runs = []
    for run_id in sorted(run_ids - {None}):
        try:
            run = store.get_run(run_id, include_evidence=False)
        except KeyError:
            missing_runs.append(run_id)
            continue
        for row in sorted(run["results"], key=lambda row: row["ticker"]):
            evidence, checks = _scan_result(run, row)
            scans[(run_id, row["ticker"])] = append(
                "scan", row["ticker"], evidence, checks, run_id=run_id,
                source_as_of=run["as_of"], observed_at=run.get("imported_at"), reason=row.get("error"))

    for signal_id, order in orders.items():
        run_id, ticker = order.get("source_run_id"), order["ticker"]
        plan = order.get("risk_plan") or {}
        scan = scans.get((run_id, ticker))
        observed = _stamp(order.get("observed_at"))
        if scan:
            imported = _stamp(scan["observed_at"])
            price_hash = plan.get("source_price_hash")
            if (not imported or not observed or imported > observed or scan["source_as_of"] != order["signal_date"]
                    or (price_hash and price_hash != scan["evidence"]["source_hash"])):
                scan = None
        plan_decision = append(
            "candidate", ticker, {"risk_plan": plan or None, "scan_decision_id": scan["decision_id"] if scan else None},
            [_check("E4", "v2_entry_plan", plan.get("eligible"), plan.get("reference_net_rr"),
                    plan.get("minimum_net_rr"), plan.get("reason")),
             _check("P1", "portfolio_budget", None, reason=("回踩确认后计算组合风险预留"
                    if state["config"].get("portfolio_policy") else "D04 组合总预算待定义"))],
            source_as_of=order["signal_date"], observed_at=order.get("observed_at"), signal_id=signal_id,
            run_id=run_id, reason=plan.get("reason"))
        plans[signal_id] = plan_decision, scan

    for event in state.get("events", []):
        signal_id = event.get("signal_id")
        if signal_id not in orders or event["kind"] not in (
                "entry_confirmation", "entry", "skipped", "exit", "stop_adjustment", "risk_reserved", "risk_released"):
            continue
        order = orders[signal_id]
        if review_policy:
            evidence_events[signal_id].append(event)
        evidence, checks, source_as_of = _event_decision(event, order, fraction)
        append(event["kind"], order["ticker"], evidence, checks, event=event, reason=event.get("reason"),
               signal_id=signal_id, run_id=order.get("source_run_id"), source_as_of=source_as_of,
               observed_at=event.get("recorded_at"))

    for update in state.get("stop_updates", []):
        signal_id = update["source_signal_id"]
        if signal_id not in orders:
            continue
        order = orders[signal_id]
        evidence = _fields(update, "update_id", "source_completed_at", "observed_at", "effective_at",
                           "new_stop", "policy_version", "reason", "evidence")
        append("protection_review", order["ticker"], evidence,
               [_check("X2", "confluent_higher_low", update["reason"] == "confluent_higher_low_confirmed",
                       update["new_stop"], reason=update["reason"])],
               source_as_of=update["source_as_of"], observed_at=update["observed_at"],
               signal_id=signal_id, run_id=order.get("source_run_id"), reason=update["reason"])

    diagnoses, reviews = {}, {}
    errors = (account.get("monitor") or {}).get("errors") or {}
    for signal_id, order in orders.items():
        holding, trade = holdings.get(signal_id), trades.get(signal_id)
        mark = marks.get((signal_id, holding.get("mark_timestamp"))) if holding else None
        if review_policy:
            diagnosis = diagnose_holding(holding, trade, policy=review_policy, marks=evidence_marks[signal_id],
                                         checked_at=state.get("last_checked_at"), quote_error=errors.get(order["ticker"]))
        else:
            diagnosis = _diagnose(holding, trade, mark, errors.get(order["ticker"]))
        diagnoses[signal_id] = diagnosis
        if review_policy and trade:
            review = evaluate_adherence(order, trade, events=evidence_events[signal_id], config=state["config"])
            reviews[signal_id] = {"adherence": review,
                                  "holding_sessions": holding_sessions(trade, evidence_marks[signal_id])}
            append("execution_review", order["ticker"], {"adherence": review, "exit": classify_exit(trade)},
                   [_check("R2", "execution_adherence",
                           {"fully_followed": True, "partially_deviated": False, "not_followed": False}
                           .get(review["rule_adherence"]), review["rule_adherence"])],
                   source_as_of=trade.get("exit_timestamp"), observed_at=trade.get("recorded_at"),
                   signal_id=signal_id, run_id=order.get("source_run_id"),
                   reason="根据原始模拟成交和决策证据复核")
        if holding:
            checks = [_check("X3", "holding_structure", True if diagnosis["state"] else None,
                             (mark or {}).get("price"), _fields(holding, "stop", "target"), diagnosis["reason"])]
            if review_policy:
                progress = diagnosis["evidence"]
                checks.append(_check("X3", "followup_progress",
                                     {"followup_progress_met": True, "followup_progress_not_met": False}
                                     .get(diagnosis["reason"]), progress.get("best_close"),
                                     progress.get("threshold_price"), diagnosis["reason"]))
            append("holding_review", order["ticker"],
                   {"mark": mark, "diagnosis": diagnosis, **_fields(holding, "stop", "target")},
                   checks,
                   source_as_of=holding.get("mark_timestamp"), observed_at=state.get("last_checked_at"),
                   signal_id=signal_id, run_id=order.get("source_run_id"), reason=diagnosis["reason"])

    decisions.sort(key=lambda d: (_stamp(d["observed_at"]) or datetime.max.replace(tzinfo=timezone.utc),
                                  d["event_sequence"] or 0))
    refs = defaultdict(list)
    for decision in decisions:
        if decision["signal_id"] is not None:
            refs[decision["signal_id"]].append(decision["decision_id"])
    for signal_id, order in orders.items():
        plan_decision, scan = plans[signal_id]
        cards.append(_card(order, holdings.get(signal_id), trades.get(signal_id), diagnoses[signal_id],
                           refs[signal_id], plan_decision, scan, account_id, rule_set, reviews.get(signal_id)))

    source = {"account_id": account_id, "paper_mode": account.get("mode"), "origin": account.get("source"),
              "execution_model": state["execution_model"], "missing_run_ids": missing_runs,
              "unlinked_fill_signal_ids": sorted((holdings.keys() | trades.keys()) - orders.keys())}
    if state["config"].get("portfolio_policy"):
        source["risk_reservations"] = state["risk_reservations"]
    mra = None
    if review_policy:
        scope = {**source, "rule_version": rule_set["version"], "review_policy": review_policy,
                 "initial_cash": state["config"]["initial_cash"], "start_date": state.get("start_date"),
                 "data_as_of": state.get("last_data_at"), "observed_at": state.get("last_checked_at")}
        mra = build_mra(cards, equity_curve=state.get("equity_curve", []), scope=scope)
    snapshot_id = store.save_agent_snapshot(source, rule_set, decisions, cards, mra=mra)
    return store.get_agent_snapshot(snapshot_id)


def main():
    parser = argparse.ArgumentParser(prog="python -m multiedge.agent", description="记录和读取结构回踩 v2 Paper 的 Agent 快照")
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record")
    record.add_argument("--account-id", required=True)
    show = commands.add_parser("show")
    show.add_argument("--snapshot-id", required=True)
    for command in (record, show):
        command.add_argument("--state-dir", default="state")
    args = parser.parse_args()
    store = ResearchStore(args.state_dir)
    try:
        result = (record_account(store, args.account_id) if args.command == "record"
                  else store.get_agent_snapshot(args.snapshot_id))
    except (KeyError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
