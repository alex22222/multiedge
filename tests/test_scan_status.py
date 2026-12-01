"""Exchange sessions, scan receipts and the read-only overview stay distinct."""
import copy
from datetime import date, datetime
import json

import pytest

from multiedge.dashboard import ResearchService


def moment(value):
    return datetime.fromisoformat(value)


def snapshot(day="2026-11-25", errors=0):
    return {"run_id": "daily-test", "as_of": day, "requested_as_of": day,
            "source": "服务器日线扫描 · 冻结规则", "imported_at": day + "T23:31:00+00:00",
            "counts": {"BUY": 1, "WATCH": 19, "NO": 81-errors, "ERROR": errors, "MISSING": 0}}


def test_thanksgiving_is_closed_and_black_friday_has_an_early_close():
    from multiedge.scan_status import session_info
    closed = session_info(date(2026, 11, 26))
    early = session_info(date(2026, 11, 27))
    assert not closed["is_session"] and closed["reason"] == "感恩节"
    assert early["close_at"] == "2026-11-27T13:00:00-05:00"
    assert early["scan_at"] == "2026-11-27T18:30:00-05:00"
    assert not session_info(date(2026, 11, 28))["is_session"]
    with pytest.raises(ValueError, match="未覆盖"):
        session_info(date(2029, 1, 2))


def test_closed_day_keeps_the_previous_failure_and_last_success_visible():
    from multiedge.scan_status import scan_overview
    job = {"command": "daily", "status": "failed", "observed_at": "2026-11-25T23:31:10+00:00", "error": "SNDK日期不一致"}
    state = scan_overview([snapshot("2026-11-24")], job, moment("2026-11-26T18:00:00-05:00"))
    assert state["phase"] == "market_closed" and state["reason"] == "感恩节"
    assert state["next_scan_at"] == "2026-11-27T18:30:00-05:00"
    assert state["last_attempt"] == job
    assert state["last_success"]["as_of"] == "2026-11-24"


@pytest.mark.parametrize("when", ["2026-11-27T12:28:00-05:00", "2026-11-27T13:20:00-05:00"])
def test_open_or_early_closed_market_waits_for_the_scheduled_scan(when):
    from multiedge.scan_status import scan_overview
    state = scan_overview([snapshot()], None, moment(when))
    assert state["phase"] == "waiting_scan"
    assert state["session"]["early_close"]
    assert state["next_scan_at"] == "2026-11-27T18:30:00-05:00"


def test_failed_overdue_and_successful_attempts_are_not_confused():
    from multiedge.scan_status import scan_overview
    now = moment("2026-11-27T19:00:00-05:00")
    job = {"command": "daily", "status": "failed", "observed_at": now.isoformat(), "error": "SNDK日期不一致"}
    assert scan_overview([snapshot()], job, now)["phase"] == "failed"
    assert scan_overview([snapshot()], None, now)["phase"] == "overdue"
    assert scan_overview([snapshot("2026-11-27", errors=1)], job, now)["last_success"] is None
    job = {"command": "daily", "status": "completed", "observed_at": now.isoformat(), "result": {"as_of": "2026-11-27"}}
    state = scan_overview([snapshot("2026-11-27")], job, now)
    assert state["phase"] == "completed"


def test_scan_schedule_respects_daylight_saving_time_and_unsupported_years():
    from multiedge.scan_status import scan_overview
    summer = scan_overview([], None, moment("2026-07-02T15:00:00-04:00"))
    assert summer["next_scan_at"].endswith("18:30:00-04:00")
    unknown = scan_overview([], None, moment("2029-01-02T15:00:00-05:00"))
    assert unknown["phase"] == "calendar_unavailable" and unknown["next_scan_at"] is None


def test_workspace_exposes_durable_failed_scan_without_rewriting_records(tmp_path, monkeypatch):
    service = ResearchService(state_dir=tmp_path)
    run = {**snapshot(errors=1), "results": [{"ticker": "SNDK", "verdict": "ERROR", "error": "个股2026-11-19，指数2026-11-25"}]}
    service.store.save_run(run)
    before = copy.deepcopy(service.store.get_run(run["run_id"]))
    job = {"command": "daily", "status": "failed", "observed_at": "2026-11-26T23:30:57+00:00", "error": "扫描包含1个失败标的，见快照 daily-test"}
    (tmp_path / "last-scan.json").write_text(json.dumps(job))
    (tmp_path / "last-job.json").write_text(json.dumps({"command": "seed", "status": "completed"}))
    monkeypatch.setattr("multiedge.dashboard.utc_now", lambda: "2026-11-27T17:28:00+00:00")
    state = service.state()["scan_status"]
    assert state["phase"] == "waiting_scan"
    assert state["last_attempt"]["errors"][0]["ticker"] == "SNDK"
    assert state["last_success"] is None
    assert service.store.get_run(run["run_id"]) == before


def test_partial_receipt_is_visible_as_partial_with_no_false_full_success():
    from multiedge.scan_status import scan_overview
    now = moment("2026-11-30T18:32:00-05:00")
    run = {**snapshot("2026-11-30", errors=1), "status": "partial"}
    job = {"command": "daily", "status": "partial", "observed_at": now.isoformat(),
           "run_id": run["run_id"], "errors": [{"ticker": "UBER", "error": "invalid range"}]}
    state = scan_overview([run], job, now)
    assert state["phase"] == "partial" and state["last_success"] is None
    assert "隔离" in state["reason"]
    fallback = scan_overview([run], None, now)
    assert fallback["last_attempt"]["status"] == "partial" and fallback["phase"] == "partial"
    legacy = {**run, "status": "completed"}
    assert scan_overview([legacy], None, now)["phase"] == "failed"
