"""Review evidence accepted by the Paper ledger without changing execution."""
from datetime import timedelta
import math
from sys import float_info

from .pnl import NY, _stamp


VERSION = "paper_review_v1"
EXIT_REASONS = {
    "stop": ("Wrong", "initial_protection_breached"),
    "stop_gap": ("Wrong", "initial_protection_breached"),
    "stop_and_target": ("Wrong", "initial_protection_breached"),
    "trailing_stop": ("Finished", "protection_rule_completed"),
    "trailing_stop_gap": ("Finished", "protection_rule_completed"),
    "trailing_stop_and_target": ("Finished", "protection_rule_completed"),
    "target": ("Finished", "target_reached"),
    "target_gap": ("Finished", "target_reached"),
}


def _number(value):
    return type(value) in (int, float) and -float_info.max <= value <= float_info.max


def normalize_review_policy(value):
    if (not isinstance(value, dict) or set(value) != {"version", "followup_sessions", "minimum_progress_r"}
            or value["version"] != VERSION):
        raise ValueError("review policy requires paper_review_v1, followup_sessions and minimum_progress_r")
    sessions, progress = value["followup_sessions"], value["minimum_progress_r"]
    if type(sessions) is not int or sessions <= 0:
        raise ValueError("followup_sessions must be a positive integer")
    if not _number(progress) or progress < 0:
        raise ValueError("minimum_progress_r must be a finite nonnegative number")
    return {"version": VERSION, "followup_sessions": sessions, "minimum_progress_r": float(progress) or 0.0}


def classify_exit(trade):
    """Archive the reason; the realized result does not enter this classification."""
    reason = trade.get("exit_reason")
    state, subtype = EXIT_REASONS.get(reason, (None, None))
    gap = reason.endswith("_gap") if state else None
    both_hit = reason in ("stop_and_target", "trailing_stop_and_target") if state else None
    return {
        "exit_reason": reason,
        "state": state,
        "subtype": subtype,
        "price_basis": "bar_open" if gap else "trigger_price" if state else None,
        "gap": gap,
        "same_bar_stop_and_target": both_hit,
        "precedence": "stop_first" if both_hit else None,
    }


def _diagnosis(reason, *, state=None, status="unknown", data_health=None, evidence=None):
    return {"state": state, "status": status, "data_health": data_health,
            "reason": reason, "shadow": True, "evidence": evidence or {}}


def _accepted_mark(mark, holding, entered, cutoff):
    if (mark.get("source_signal_id") != holding.get("source_signal_id") or mark.get("ticker") != holding.get("ticker")
            or mark.get("basis") != "paper_ledger" or mark.get("interval") != "5m"
            or not _number(mark.get("price")) or mark["price"] <= 0):
        return None
    stamp, recorded, end = (_stamp(mark.get(key)) for key in ("timestamp", "recorded_at", "session_end"))
    if stamp is None or recorded is None or end is None or not entered < stamp <= end or not stamp <= recorded <= cutoff:
        return None
    day = stamp.astimezone(NY).date()
    if day.weekday() >= 5 or day != end.astimezone(NY).date() or day.isoformat() != mark.get("date"):
        return None
    return stamp, end, day


def _mark_evidence(mark):
    return {key: mark.get(key) for key in ("date", "price", "timestamp", "recorded_at", "session_end",
                                         "complete", "content_sha256", "source_sha256")}


def _weekdays_after(start, end):
    day = start + timedelta(days=1)
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += timedelta(days=1)


def holding_sessions(trade, marks):
    """Count post-entry sessions through the known exit session.

    An intervening weekday needs a verified close because the trade ledger
    alone cannot identify missing sessions or holidays.
    """
    entered, exited, cutoff = (_stamp(trade.get(key)) for key in ("entry_timestamp", "exit_timestamp", "recorded_at"))
    if None in (entered, exited, cutoff) or not entered <= exited <= cutoff:
        return None
    entry_day, exit_day = entered.astimezone(NY).date(), exited.astimezone(NY).date()
    if entry_day.weekday() >= 5 or exit_day.weekday() >= 5:
        return None
    if entry_day == exit_day:
        return 0

    verified = {}
    for mark in marks:
        time = _accepted_mark(mark, trade, entered, cutoff)
        if time and mark.get("complete") is True and time[0] == time[1] and time[0] < exited:
            verified.setdefault(time[2], set()).add((time[0], mark["price"]))

    count = 1  # The recorded exit proves its own session.
    for day in _weekdays_after(entry_day, exit_day - timedelta(days=1)):
        if len(verified.get(day, ())) != 1:
            return None
        count += 1
    return count


def diagnose_holding(holding, trade, *, policy, marks, checked_at, quote_error=None):
    """Diagnose structure and the first N complete post-entry session closes.

    Missing weekday closes make elapsed trading-session coverage uncertain.
    Daily marks alone cannot establish whether a missing weekday was a holiday.
    """
    if trade:
        exit_record = classify_exit(trade)
        state = exit_record["state"]
        return _diagnosis(exit_record["exit_reason"], state=state, status="complete" if state else "unknown",
                          evidence=exit_record)
    if not holding:
        return _diagnosis("no_position", status="not_applicable")
    if holding.get("stale") or holding.get("data_error") or quote_error:
        return _diagnosis("stale_holding_mark", data_health="stale",
                          evidence={"quote_error": quote_error or holding.get("data_error")})

    entered, now, marked_at = (_stamp(value) for value in
                               (holding.get("entry_timestamp"), checked_at, holding.get("mark_timestamp")))
    price, stop, target, entry, risk = (holding.get(key) for key in
                                        ("mark", "stop", "target", "entry_price", "initial_risk_per_share"))
    if None in (entered, now, marked_at) or not all(_number(value) and value > 0
                                                   for value in (price, stop, target, entry, risk)):
        return _diagnosis("missing_holding_evidence", data_health="missing")
    accepted = []
    for mark in marks:
        time = _accepted_mark(mark, holding, entered, now)
        if time and time[0] <= marked_at:
            accepted.append((time, mark))
    current = [(end, day, mark) for (stamp, end, day), mark in accepted if stamp == marked_at]
    if not current:
        return _diagnosis("missing_current_mark", data_health="missing")
    if any(mark["price"] != price or end != current[0][0] for end, _, mark in current):
        return _diagnosis("conflicting_current_mark", data_health="conflict")
    end, day, mark = current[0]
    cutoff = now.replace(second=0, microsecond=0) - timedelta(minutes=now.minute % 5)
    if day == now.astimezone(NY).date():
        cutoff = min(cutoff, end)
    if cutoff - marked_at > timedelta(minutes=10):
        return _diagnosis("stale_holding_mark", data_health="stale", evidence={"mark": _mark_evidence(mark)})
    evidence = {"checked_at": now.isoformat(), "mark": _mark_evidence(mark), "stop": stop, "target": target,
                "entry_price": entry, "initial_risk_per_share": risk,
                "followup_sessions": policy["followup_sessions"], "minimum_progress_r": policy["minimum_progress_r"]}
    if not stop < price < target:
        # Exit events, rather than a close in isolation, resolve trigger ordering.
        return _diagnosis("unresolved_exit_trigger", data_health="conflict", evidence=evidence)

    threshold = entry + risk * policy["minimum_progress_r"]
    if not math.isfinite(threshold):
        return _diagnosis("invalid_progress_threshold", data_health="conflict", evidence=evidence)
    closes = {}
    for (stamp, close_at, mark_day), row in accepted:
        if row.get("complete") is True and stamp == close_at:
            closes.setdefault(mark_day, []).append((stamp, row))

    verified = []
    evidence.update(threshold_price=threshold, verified_closes=verified)
    last_due = day if now >= end else day - timedelta(days=1)
    for expected in _weekdays_after(entered.astimezone(NY).date(), last_due):
        if len(verified) == policy["followup_sessions"]:
            break
        rows = closes.get(expected)
        if not rows:
            evidence["unverified_session"] = expected.isoformat()
            return _diagnosis("missing_complete_close", data_health="missing", evidence=evidence)
        if len({(stamp, row["price"]) for stamp, row in rows}) != 1:
            evidence["unverified_session"] = expected.isoformat()
            return _diagnosis("conflicting_complete_close", data_health="conflict", evidence=evidence)
        verified.append(_mark_evidence(rows[0][1]))

    if len(verified) < policy["followup_sessions"]:
        return _diagnosis("followup_window_open", state="Still Working", status="partial",
                          data_health="ok", evidence=evidence)
    best_close = max(row["price"] for row in verified)
    evidence["best_close"] = best_close
    if best_close < threshold:
        return _diagnosis("followup_progress_not_met", state="Not Working", status="complete",
                          data_health="ok", evidence=evidence)
    return _diagnosis("followup_progress_met", state="Still Working", status="complete",
                      data_health="ok", evidence=evidence)
