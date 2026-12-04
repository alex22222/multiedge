"""Publish paired weekly Paper sources after their New York cutoff."""
import json

import pytest

from multiedge.agent_forward import freeze_forward, run_forward
from multiedge.forward_weekly import first_week_report, publish_due_week
from multiedge.weekly_mra import get_week
from tests.test_agent_forward import SPEC, pilot
from tests.test_monitor import bar, quotes


def _enroll(pilot):
    store, _, _ = pilot
    manifest = freeze_forward(store, SPEC)
    identifier = manifest["experiment_id"]
    run_forward(store, identifier, "scan")
    return store, identifier


def test_first_week_keeps_partial_scope_and_no_sample_metrics(pilot, tmp_path):
    store, identifier = _enroll(pilot)
    target = tmp_path / "first-report"
    before = {paper["account_id"]: paper for paper in store.papers()}
    assert publish_due_week(store, identifier, target, now="2025-08-04T03:59:59+00:00") is None
    assert first_week_report(store, identifier, target) is None and not target.exists()

    first = publish_due_week(store, identifier, target, now="2025-08-04T04:00:00+00:00")
    path = target / "week-2025-07-28.json"
    assert first == first_week_report(store, identifier, target) == json.loads(path.read_text())
    assert publish_due_week(store, identifier, target, now="2025-08-04T04:01:00+00:00") is None
    assert first["observation"]["complete_signal_dates"] == ["2025-08-01"]
    assert first["observation"]["qualified_paired_session_dates"] == []
    assert "周中启动" in first["summary_markdown"] and "| 已实现净损益（美元） | — | — |" in first["summary_markdown"]
    assert "| 平仓证据 | 无平仓样本 | 无平仓样本 |" in first["summary_markdown"]
    for report in first["accounts"].values():
        assert get_week(store, report["report_id"]) == report
        assert report["coverage"]["period_scope"] == "account_started_midweek"
        assert report["mra"]["measure"]["closed_count"] == 0
        assert report["mra"]["measure"]["win_rate"] is None
    assert {paper["account_id"]: paper for paper in store.papers()} == before


def test_catch_up_publishes_in_order_and_keeps_ledger_results_separate(pilot, tmp_path, monkeypatch):
    store, identifier = _enroll(pilot)
    _, clock, _ = pilot
    points = [bar(low=185.6, high=187.2, close=186.9) | {"open": 186},
              bar(minute="13:35", low=186.7, high=188, close=187.5) | {"open": 187},
              bar(minute="13:40", low=187, high=188, close=187.6) | {"open": 187.2},
              bar(minute="13:45", low=184, high=187, close=185) | {"open": 185}]
    n = 0

    def fetch(*args, **kwargs):
        result = quotes(*points[:n])
        result["sources"]["SPX"].update(regular_start="2025-08-04T13:30:00+00:00", regular_end="2025-08-04T20:00:00+00:00",
                                         received_at=clock[0], latest_completed_at=clock[0][:16] + ":00+00:00",
                                         raw_sha256="b" * 64, stale=False)
        return result

    monkeypatch.setattr("multiedge.intraday.fetch_yahoo_intraday", fetch)
    for n, stamp in enumerate(("13:35:10", "13:40:00", "13:45:10", "13:50:10"), start=1):
        clock[0] = f"2025-08-04T{stamp}+00:00"
        run_forward(store, identifier, "monitor")

    due = "2025-08-11T04:00:00+00:00"
    target = tmp_path / "catch-up-reports"
    first = publish_due_week(store, identifier, target, now=due)
    second = publish_due_week(store, identifier, target, now=due)
    assert first["period"]["week_start"] == "2025-07-28" and second["period"]["week_start"] == "2025-08-04"
    assert first_week_report(store, identifier, target) == first
    assert publish_due_week(store, identifier, target, now=due) is None
    assert second["observation"]["reference_observation_dates"] == ["2025-08-04"]
    assert second["observation"]["qualified_paired_session_dates"] == []
    for arm, amount in (("control", -348.74), ("candidate", -95.84)):
        report = second["accounts"][arm]
        assert report["mra"]["measure"]["closed_count"] == 1
        assert report["mra"]["measure"]["net_pnl_usd"] == pytest.approx(amount, abs=0.01)
        assert report["mra"]["review"]["adherence_counts"] == {"fully_followed": 1}
    assert "| 已实现净损益（美元） | -348.74 | -95.84 |" in second["summary_markdown"]
    first_file = target / "week-2025-07-28.json"
    first_file.write_text(json.dumps({**first, "summary_markdown": "malformed"}))
    with pytest.raises(ValueError, match="归档路径不匹配"):
        first_week_report(store, identifier, target)
