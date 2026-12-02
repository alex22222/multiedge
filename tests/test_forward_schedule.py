"""Scheduler chooses a causal tick from completed market and runner receipts."""
from datetime import datetime

import pytest

from multiedge.agent_forward import freeze_forward
from multiedge.forward_schedule import tick
from multiedge.research import ResearchStore, digest
from tests.test_agent_forward import SPEC


def when(value):
    return datetime.fromisoformat(value + "+00:00")


@pytest.fixture
def scheduled(tmp_path, monkeypatch):
    store = ResearchStore(tmp_path)
    exp = freeze_forward(store, SPEC)["experiment_id"]
    monkeypatch.setattr("multiedge.forward_schedule.publish_due_week", lambda *a, **kw: None)
    return store, exp


def archive(store, exp, action, observed, status="completed", **evidence):
    body = {"experiment_id": exp, "action": action, "status": status, "observed_at": observed.isoformat(),
            "errors": {}, **evidence}
    key = digest(body)
    return store._save("forward_cycle", key, {"cycle_id": key, **body})


def test_monitor_retries_stale_exchange_bars_and_deduplicates_the_current_bar(scheduled, monkeypatch):
    store, exp = scheduled
    now = when("2026-12-02T14:35:15")
    checks = []

    def monitor(ledger, identifier, action):
        checks.append(now)
        if len(checks) == 1:
            return archive(ledger, identifier, action, now, status="partial")
        return archive(ledger, identifier, action, now, benchmark={"latest_completed_at": "2026-12-02T14:35:00+00:00"})

    monkeypatch.setattr("multiedge.forward_schedule.run_forward", monitor)
    assert tick(store, exp, now=when("2026-12-02T14:34:59"))["status"] == "idle"
    assert tick(store, exp, now=now)["status"] == "partial"
    assert tick(store, exp, now=when("2026-12-02T14:35:59"))["status"] == "idle"
    now = when("2026-12-02T14:36:15")
    assert tick(store, exp, now=now)["status"] == "completed"
    assert tick(store, exp, now=when("2026-12-02T14:39:58"))["status"] == "idle"
    assert len(checks) == 2


@pytest.mark.parametrize(("clock", "action", "publishes_week"), [
    ("14:04:15", "scan", True),
    ("14:05:00", None, False),
    ("14:29:15", None, False),
    ("14:34:59", None, False),
    ("14:35:15", "monitor", False),
])
def test_pending_heavy_work_does_not_block_first_complete_bar(scheduled, monkeypatch, clock, action, publishes_week):
    store, exp = scheduled
    now = when(f"2026-12-03T{clock}")
    events = []

    def advance(ledger, identifier, selected, *, scan_as_of=None):
        events.append(selected)
        return archive(ledger, identifier, selected, now)

    monkeypatch.setattr("multiedge.forward_schedule.run_forward", advance)
    monkeypatch.setattr("multiedge.forward_schedule.publish_due_week", lambda *a, **k: events.append("weekly"))
    assert tick(store, exp, now=now)["action"] == action
    assert events == ([action] if action else []) + (["weekly"] if publishes_week else [])


def test_scan_retries_only_after_backoff_and_never_enrolls_on_a_holiday(scheduled, monkeypatch):
    store, exp = scheduled
    now = when("2026-12-24T21:30:05")
    calls = []

    def scan(ledger, identifier, action, *, scan_as_of):
        calls.append(scan_as_of.isoformat())
        if len(calls) == 1:
            return archive(ledger, identifier, action, now, status="failed",
                           scan={"requested_as_of": calls[-1], "complete": False})
        return archive(ledger, identifier, action, now,
                       scan={"as_of": calls[-1], "requested_as_of": calls[-1], "complete": True})

    monkeypatch.setattr("multiedge.forward_schedule.run_forward", scan)
    assert tick(store, exp, now=now)["status"] == "failed"
    assert tick(store, exp, now=when("2026-12-24T21:49:00"))["status"] == "idle"
    now = when("2026-12-24T21:51:00")
    assert tick(store, exp, now=now)["status"] == "completed"
    assert tick(store, exp, now=when("2026-12-25T16:00:00"))["status"] == "idle"
    assert calls == ["2026-12-24", "2026-12-24"]


def test_half_session_closes_through_its_final_retry_and_publication_runs_outside_open(scheduled, monkeypatch):
    store, exp = scheduled
    events = []
    now = when("2026-12-24T18:07:00")
    archive(store, exp, "scan", when("2026-12-23T22:01:00"),
            scan={"as_of": "2026-12-23", "requested_as_of": "2026-12-23", "complete": True})

    def monitor(ledger, identifier, action):
        events.append(action)
        return archive(ledger, identifier, action, now,
                       benchmark={"latest_completed_at": "2026-12-24T18:00:00+00:00", "session_complete": True})

    monkeypatch.setattr("multiedge.forward_schedule.run_forward", monitor)
    monkeypatch.setattr("multiedge.forward_schedule.publish_due_week", lambda *a, **k: events.append("weekly"))
    assert tick(store, exp, now=now)["action"] == "monitor"
    assert tick(store, exp, now=when("2026-12-24T18:09:00"))["action"] is None
    assert tick(store, exp, now=when("2026-12-24T18:11:00"))["action"] is None
    assert events == ["monitor", "weekly"]


def test_overview_export_runs_on_idle_tick_and_failure_is_reported(scheduled, monkeypatch):
    store, exp = scheduled
    now = when("2026-12-24T18:11:00")
    archive(store, exp, "scan", when("2026-12-23T22:01:00"),
            scan={"as_of": "2026-12-23", "requested_as_of": "2026-12-23", "complete": True})
    overview = store.root / "overview.json"
    received = []

    def publish(ledger, identifier, path, *, scheduler_receipt):
        received.append((ledger, identifier, path, scheduler_receipt["status"]))
        raise OSError("export directory unavailable")

    monkeypatch.setattr("multiedge.forward_schedule.publish_overview", publish)
    receipt = tick(store, exp, now=now, overview_file=overview)
    assert received == [(store, exp, overview, "idle")]
    assert receipt["errors"] == {"overview": "export directory unavailable"}
