"""Completed New York calendar-week review for one frozen Paper account."""
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
import fcntl

from .agent import record_account
from .holding_review import holding_sessions
from .paper_compliance import evaluate_adherence
from .paper_mra import build_mra
from .pnl import NY, _stamp
from .research import digest


KIND = "agent_weekly_mra"
_ACTIVITY_EVENTS = ("entry_confirmation", "risk_reserved", "risk_released", "entry", "exit", "skipped",
                    "stop_adjustment")


def _period(week_start):
    try:
        monday = date.fromisoformat(week_start)
    except (TypeError, ValueError) as error:
        raise ValueError("week_start 需要纽约周一日期 YYYY-MM-DD") from error
    if monday.weekday() or monday.isoformat() != week_start:
        raise ValueError("week_start 需要纽约周一日期 YYYY-MM-DD")
    next_monday = monday + timedelta(days=7)
    start, end = [datetime.combine(day, time.min, NY).astimezone(timezone.utc) for day in (monday, next_monday)]
    return start, end, {"week_start": week_start, "week_end_exclusive": next_monday.isoformat(),
                        "start_at": start.isoformat(), "end_at_exclusive": end.isoformat(), "timezone": NY.key}


def _times(record, field):
    return _stamp(record.get(field)), _stamp(record.get("recorded_at"))


def _known_before(moment, received, cutoff):
    return moment is not None and received is not None and moment <= received < cutoff


def get_week(store, report_id):
    report = store._get(KIND, report_id)
    if report.get("report_id") != report_id or digest({k: v for k, v in report.items() if k != "report_id"}) != report_id:
        raise ValueError("周报内容与 ID 不一致")
    return report


def record_week(store, account_id, week_start, *, now=None):
    """Archive period-scoped MRA using only Paper evidence received before the cutoff."""
    start, end, period = _period(week_start)
    now = _stamp(now if now is not None else datetime.now(timezone.utc))
    if now is None or now < end:
        raise ValueError("只能记录已结束的纽约交易周")

    # Capture the ledger and its Agent projection under the same read lock.
    with (store.root / "paper.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        account = store.get_paper(account_id)
        state = account.get("state") or account
        config = state.get("config") or {}
        started = _stamp(state.get("started_at"))
        if account.get("mode") != "forward" or not config.get("review_policy") or started is None:
            raise ValueError("周度 MRA 需要有登记时间和复盘政策的前向 Paper 账户")
        if started >= end:
            raise ValueError("账户在本周结束以后登记")
        snapshot = record_account(store, account_id)

    orders = {row["signal_id"]: row for row in state["orders"]}
    cards = {row["signal_id"]: row for row in snapshot["trade_cards"]}
    decisions = {d["event_sequence"]: d["decision_id"] for d in snapshot["decisions"] if d["event_sequence"] is not None}
    events, period_events = defaultdict(list), []
    opening_positions, closing_positions, completed = set(), set(), set()
    omitted_event_count = 0
    for event in state["events"]:
        kind = event["kind"]
        if kind not in _ACTIVITY_EVENTS:
            continue
        at, received = _times(event, "timestamp")
        if not _known_before(at, received, end):
            if at is not None and start <= at < end and (received is None or received <= now):
                omitted_event_count += 1
            continue
        signal = event["signal_id"]
        events[signal].append(event)
        if kind in ("entry", "exit"):
            if at < start and received < start:
                (opening_positions.add if kind == "entry" else opening_positions.discard)(signal)
            (closing_positions.add if kind == "entry" else closing_positions.discard)(signal)
        if kind in ("entry", "skipped"):
            completed.add(signal)
        if start <= at:
            period_events.append(event)

    daily_marks = defaultdict(list)
    for mark in state.get("daily_marks", []):
        daily_marks[mark["source_signal_id"]].append(mark)
    close_cards, evidence, unlinked = [], [], set()
    late_closures = ambiguous_closures = 0
    for trade in state["trades"]:
        exit_at, received = _times(trade, "exit_timestamp")
        if exit_at is None:
            if received is None or start <= received < end:
                ambiguous_closures += 1
            continue
        if not start <= exit_at < end:
            continue
        if not _known_before(exit_at, received, end):
            if received is not None and end <= received <= now:
                late_closures += 1
            elif received is None or received < exit_at:
                ambiguous_closures += 1
            continue
        signal = trade["source_signal_id"]
        card = cards.get(signal)
        if card is None or card["status"] != "closed" or not orders.get(signal):
            unlinked.add(signal)
            continue
        receipts = events[signal]
        review = evaluate_adherence(orders[signal], trade, events=receipts, config=config)
        exit_record = {**card["exit"], "holding_sessions": holding_sessions(trade, daily_marks[signal])}
        close_cards.append({**card, "exit": exit_record, "review": review})
        exit_receipts = [event for event in receipts if event["kind"] == "exit"]
        evidence.append({"trade_id": card["trade_id"], "signal_id": signal, "exit_at": trade["exit_timestamp"],
                         "recorded_at": trade["recorded_at"], "trade_hash": digest(trade),
                         "exit_event_hash": digest(exit_receipts[0]) if len(exit_receipts) == 1 else None,
                         "decision_ids": [decisions[event["sequence"]] for event in receipts
                                          if event["sequence"] in decisions]})

    exits = {event["signal_id"] for event in period_events if event["kind"] == "exit"}
    unlinked.update(exits - {row["signal_id"] for row in evidence})
    timestamps = {signal: _stamp(order.get("observed_at")) for signal, order in orders.items()}
    kinds = Counter(event["kind"] for event in period_events)
    activity = {
        "candidates_observed": sum(at is not None and start <= at < end for at in timestamps.values()),
        "pending_at_cutoff": sum(at is not None and at < end and signal not in completed for signal, at in timestamps.items()),
        "positions_at_open": len(opening_positions), "positions_at_cutoff": len(closing_positions),
        "event_counts": {kind: kinds[kind] for kind in _ACTIVITY_EVENTS},
        "reject_reasons": dict(sorted(Counter(event.get("reason") or "unknown" for event in period_events
                                               if event["kind"] == "skipped").items())),
    }

    curve, omitted_marks = [], 0
    for mark in state.get("equity_curve", []):
        at, received = _times(mark, "date")
        if at is not None and start <= at < end:
            if _known_before(at, received, end):
                curve.append(mark)
            elif received is None or received <= now:
                omitted_marks += 1
    midweek = started > start
    scope = {"account_id": account_id, "rule_version": snapshot["rule_set"]["version"], "paper_mode": account["mode"],
             "execution_model": state["execution_model"], "started_at": started.isoformat(),
             "provider_id": account.get("provider_id"), "engine_revision": account.get("engine_revision"),
             "account_initial_cash": config.get("initial_cash"),
             "initial_cash": config.get("initial_cash") if started >= start else None,
             "unlinked_fill_signal_ids": sorted(unlinked)}
    mra = build_mra(close_cards, equity_curve=curve, scope=scope)
    drawdown = mra["measure"]["drawdown"]
    gaps = late_closures or ambiguous_closures or unlinked or any(row["review"]["counts"]["unknown"] for row in close_cards)
    total_marks = drawdown["ledger_marks"] + omitted_marks
    coverage = {"period_scope": "account_started_midweek" if midweek else "full_week",
                "closed_trades_observed": len(close_cards), "closed_trade_evidence_status": "partial" if gaps else "complete",
                "omitted_late_closures": late_closures, "omitted_ambiguous_closures": ambiguous_closures,
                "omitted_events": omitted_event_count, "omitted_equity_marks": omitted_marks,
                "equity_mark_coverage": drawdown["reliable_marks"] / total_marks if total_marks else None,
                "equity_mark_scope": "archived_marks_only",
                "equity_opening_basis": "initial_cash_at_account_start" if started >= start else "first_reliable_mark_in_week"}
    report = {"schema_version": 1, "period": period, "scope": scope, "activity": activity, "coverage": coverage,
              "evidence": {"closed_trades": sorted(evidence, key=lambda row: row["trade_id"]),
                           "period_events_hash": digest(period_events), "equity_curve_hash": digest(curve)}, "mra": mra}
    report_id = digest(report)
    report = {"report_id": report_id, **report}
    return store._save(KIND, report_id, report)
