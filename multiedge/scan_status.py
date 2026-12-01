"""NYSE session dates and read-only daily-scan status; never execute Paper here."""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


NY = ZoneInfo("America/New_York")
CALENDAR_SOURCE = "https://www.nyse.com/trade/hours-calendars"
# Published NYSE 2026–2028 calendar. Unknown years fail closed, not weekday-only.
HOLIDAYS = {
    2026: {"01-01": "元旦", "01-19": "马丁路德金纪念日", "02-16": "总统日", "04-03": "耶稣受难日",
           "05-25": "阵亡将士纪念日", "06-19": "六月节", "07-03": "独立日补休", "09-07": "劳动节",
           "11-26": "感恩节", "12-25": "圣诞节"},
    2027: {"01-01": "元旦", "01-18": "马丁路德金纪念日", "02-15": "总统日", "03-26": "耶稣受难日",
           "05-31": "阵亡将士纪念日", "06-18": "六月节补休", "07-05": "独立日补休", "09-06": "劳动节",
           "11-25": "感恩节", "12-24": "圣诞节补休"},
    2028: {"01-17": "马丁路德金纪念日", "02-21": "总统日", "04-14": "耶稣受难日", "05-29": "阵亡将士纪念日",
           "06-19": "六月节", "07-04": "独立日", "09-04": "劳动节", "11-23": "感恩节", "12-25": "圣诞节"},
}
EARLY_CLOSE = {"2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24"}


def session_info(day):
    if day.year not in HOLIDAYS:
        raise ValueError(f"交易日历未覆盖 {day.year} 年，需核验交易所日历")
    reason = "周末" if day.weekday() >= 5 else HOLIDAYS[day.year].get(day.strftime("%m-%d"))
    early = day.isoformat() in EARLY_CLOSE and reason is None
    return {"market_date": day.isoformat(), "is_session": reason is None, "reason": reason,
            "early_close": early,
            "close_at": datetime.combine(day, time(13 if early else 16), NY).isoformat() if reason is None else None,
            "scan_at": datetime.combine(day, time(18, 30), NY).isoformat() if reason is None else None}


def scan_overview(runs, last_job, now):
    now = now.astimezone(NY)
    scans = sorted((r for r in runs if isinstance(r.get("source"), str) and r["source"].startswith("服务器日线扫描")),
                   key=lambda r: (r.get("imported_at", ""), r["as_of"]), reverse=True)
    successful = [r for r in scans if r.get("counts") and not r["counts"].get("ERROR") and not r["counts"].get("MISSING")]
    latest = scans[0] if scans else None
    attempt = last_job if last_job and last_job.get("command") == "daily" else None
    if attempt is None and latest:
        has_errors = latest["counts"].get("ERROR") or latest["counts"].get("MISSING")
        has_valid = any(latest["counts"].get(kind) for kind in ("BUY", "WATCH", "NO"))
        status = "partial" if latest.get("status") == "partial" and has_valid else "failed" if has_errors else "completed"
        attempt = {"command": "daily", "status": status,
                   "observed_at": latest.get("imported_at"), "run_id": latest["run_id"],
                   "session_date": latest.get("requested_as_of") or latest["as_of"], "derived_from_snapshot": True}
    result = {"checked_at": now.astimezone(timezone.utc).isoformat(), "market_date": now.date().isoformat(),
              "calendar_source": CALENDAR_SOURCE, "last_attempt": attempt,
              "last_success": {k: successful[0].get(k) for k in ("run_id", "as_of", "imported_at", "counts")} if successful else None,
              "next_scan_at": None, "session": None}
    try:
        session = session_info(now.date())
        result["session"] = session
        next_day = now.date()
        while True:
            candidate = session_info(next_day)
            if candidate["scan_at"] and datetime.fromisoformat(candidate["scan_at"]) > now:
                result["next_scan_at"] = candidate["scan_at"]
                break
            next_day += timedelta(days=1)
    except ValueError as error:
        return {**result, "phase": "calendar_unavailable", "reason": str(error)}
    attempted_today = (attempt and attempt.get("observed_at") and
                       datetime.fromisoformat(attempt["observed_at"]).astimezone(NY).date() == now.date())
    if not session["is_session"]:
        phase, reason = "market_closed", session["reason"]
    elif attempted_today and attempt["status"] == "failed":
        phase, reason = "failed", attempt.get("error") or "扫描包含行情异常，未完整成功"
    elif attempted_today and attempt["status"] == "partial":
        phase, reason = "partial", "部分完成：异常标的或账户已隔离；其余合法标的继续处理，具体原因见任务回执"
    elif successful and successful[0]["as_of"] == session["market_date"]:
        phase, reason = "completed", "本交易日扫描已完整完成"
    elif now < datetime.fromisoformat(session["scan_at"]):
        phase, reason = "waiting_scan", "等待收盘后扫描；计划纽约18:30执行，提前收盘日也沿用此时间"
    elif now < datetime.fromisoformat(session["scan_at"]) + timedelta(minutes=10):
        phase, reason = "waiting_result", "已到计划时间，等待任务结果；尚未收到成功回执"
    else:
        phase, reason = "overdue", "已超过计划时间，尚无本交易日完整扫描，请检查任务日志"
    return {**result, "phase": phase, "reason": reason}
