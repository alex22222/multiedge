"""A rule proposal freezes evidence and thresholds; research cannot activate it."""
from copy import deepcopy
from datetime import datetime, timedelta

import pytest

from multiedge.agent import _rule_set
from multiedge.agent_forward import freeze_forward
from multiedge.paper_mra import build_mra
from multiedge.research import ResearchStore, digest
from multiedge.rule_acceptance import (ARMS, ENGINEERING_GATES, R_BASIS, archive_source_snapshot, evaluate_proposal,
                                       get_acceptance, get_proposal, register_proposal)
from multiedge.weekly_mra import KIND


FROZEN = "2025-07-31T13:00:00+00:00"
PREREGISTERED = datetime.fromisoformat("2025-07-31T15:00:00+00:00")
WEEK_START = "2025-08-04"
WEEK_END = "2025-08-11"
AFTER_WEEK = datetime.fromisoformat("2025-08-11T04:00:00+00:00")
REVIEW = {"version": "paper_review_v1", "followup_sessions": 1, "minimum_progress_r": .75}
POLICY = {"version": "portfolio_risk_v1", "total_risk_fraction": .003, "max_position_fraction": .2,
          "max_group_fraction": .4, "max_group_risk_fraction": .003}


def _snapshot(store, account, signal_date, realized, *, entry_day=None):
    account_id = account["account_id"]
    rule_set = _rule_set(account, account)
    day = "2025-08-04" if signal_date == "2025-08-01" else "2025-07-28"
    card = {"account_id": account_id, "rule_version": rule_set["version"], "trade_id": digest([account_id, day]),
            "ticker": "GOOGL", "signal_date": signal_date, "status": "closed",
            "entry": {"entry_timestamp": f"{entry_day or day}T13:45:00+00:00"},
            "exit": {"exit_timestamp": f"{day}T13:50:00+00:00", "recorded_at": f"{day}T13:50:10+00:00",
                     "net_pnl": realized * 250, "realized_r": realized, "realized_r_basis": R_BASIS},
            "review": {"rule_adherence": "fully_followed"}}
    card["revision"] = digest(card)
    key = store.save_agent_snapshot({"account_id": account_id, "unlinked_fill_signal_ids": []}, rule_set, [], [card])
    return store.get_agent_snapshot(key)


@pytest.fixture
def study(tmp_path, monkeypatch):
    monkeypatch.setattr("multiedge.agent_forward.utc_now", lambda: FROZEN)
    monkeypatch.setattr("multiedge.research.utc_now", lambda: FROZEN)
    store = ResearchStore(tmp_path / "forward")
    histories = ResearchStore(tmp_path / "historical")
    manifest = freeze_forward(store, {"cohort": {"GOOGL": "technology", "NVDA": "technology"}, "cohort_source": "paired fixture",
                                      "arms": {"control": {"review_policy": REVIEW},
                                               "candidate": {"review_policy": REVIEW, "portfolio_policy": POLICY}}})
    imported = {}
    for name, arm in manifest["arms"].items():
        historical_config = arm["config"]
        if name == "candidate":
            historical_config = {**historical_config, "portfolio_policy": {**historical_config["portfolio_policy"],
                                                                          "groups": {"GOOGL": "technology"}}}
        history = _snapshot(histories, {"account_id": f"history-{name}", "config": historical_config}, "2025-07-25", -.5)
        imported[name] = archive_source_snapshot(store, history)["snapshot_id"]
    spec = {"experiment_id": manifest["experiment_id"], "issue": "控制组合风险", "hypothesis": "冻结组合预算",
            "alternative_explanation": "收益差异可能来自样本波动", "rule_ids": ["P1", "P4"],
            "source_snapshot_ids": list(imported.values()),
            "criteria": {"start_week": WEEK_START, "end_week": WEEK_END, "min_paired_sessions": 1,
                         "min_closed_per_arm": 1, "min_adherence": 1.0, "min_delta_expectancy_r": 0.0}}
    engineering = {"artifact_sha256": "a" * 64, "checks": {rule: "pass" for rule in ENGINEERING_GATES},
                   "historical_snapshot_ids": imported}
    return store, manifest, spec, engineering, histories


def _cycle(store, manifest, body, *, evidence_kind="prospective_paper"):
    receipt = {**body, "experiment_id": manifest["experiment_id"], "evidence_kind": evidence_kind, "status": "completed"}
    key = digest(receipt)
    store._save("forward_cycle", key, {**receipt, "cycle_id": key})
    return key


def _forward_archive(store, manifest, monkeypatch, *, evidence_kind="prospective_paper", candidate_r=1.0, stale_scan=False,
                     monitor_day=WEEK_START, carry_in=False, close_only=False):
    monkeypatch.setattr("multiedge.research.utc_now", lambda: f"{monitor_day}T20:00:09+00:00")
    prior = "2025-08-01" if monitor_day == WEEK_START else WEEK_START
    run = {"run_id": "source-run", "as_of": prior, "coverage": "complete", "imported_at": f"{prior}T20:05:00+00:00",
           "results": [{"ticker": "GOOGL", "verdict": "BUY"}, {"ticker": "NVDA", "verdict": "NO"}],
           "data_snapshot": {"provider_id": "yahoo", "hashes": {"GOOGL": "daily-a", "SPX": "daily-b", "NVDA": "daily-c"}}}
    store.save_run(run)
    scan = {"run_id": run["run_id"], "as_of": run["as_of"], "complete": True, "cohort_hash": digest(manifest["cohort"])}
    _cycle(store, manifest, {"action": "scan", "observed_at": f"{prior}T20:06:00+00:00", "scan": scan}, evidence_kind=evidence_kind)
    arms, ids = {}, {}
    for name, arm in manifest["arms"].items():
        store.save_paper(arm)
        snapshot = _snapshot(store, arm, "2025-08-01", .5 if name == "control" else candidate_r,
                             entry_day="2025-08-01" if carry_in else None)
        scope = {"account_id": arm["account_id"], "rule_version": snapshot["rule_set"]["version"]}
        card, = snapshot["trade_cards"]
        report = {"scope": scope, "period": {"week_start": WEEK_START, "week_end_exclusive": WEEK_END},
                  "coverage": {"period_scope": "full_week", "closed_trade_evidence_status": "complete",
                               "omitted_late_closures": 0},
                  "evidence": {"closed_trades": [{"trade_id": card["trade_id"]}]},
                  "mra": build_mra([card], equity_curve=[], scope=scope)}
        key = digest(report)
        store._save(KIND, key, {**report, "report_id": key})
        ids[name] = [key]
        arms[name] = {"account_id": arm["account_id"], "snapshot_id": snapshot["snapshot_id"], "monitor_status": "checked"}
    opening = datetime.fromisoformat(f"{monitor_day}T13:30:00+00:00")
    closing = datetime.fromisoformat(f"{monitor_day}T20:00:00+00:00")
    times = [] if close_only else [opening + timedelta(minutes=minute) for minute in range(5, 390, 10)]
    for latest in [*times, closing]:
        reference = {"session_complete": latest == closing, "stale": False, "raw_sha256": "b" * 64,
                     "regular_start": opening.isoformat(), "regular_end": closing.isoformat(),
                     "latest_completed_at": latest.isoformat(), "received_at": (latest + timedelta(seconds=5)).isoformat(),
                     "previous_session_date": prior}
        _cycle(store, manifest, {"action": "monitor", "observed_at": (latest + timedelta(seconds=10)).isoformat(),
                                 "session_date": monitor_day, "scan": {**scan, "complete": False} if stale_scan else scan,
                                 "arms": arms, "benchmark": reference}, evidence_kind=evidence_kind)
    return ids


def test_preregistration_is_immutable_and_import_validates_original_snapshot(study):
    store, _, spec, _, histories = study
    proposal = register_proposal(store, spec, now=PREREGISTERED)
    proposal_id = proposal["proposal_id"]
    assert proposal["diff"] == [{"path": "config.portfolio_policy", "before": None,
                                 "after": proposal["arms"]["candidate"]["config"]["portfolio_policy"]}]
    assert register_proposal(store, spec, now=AFTER_WEEK) == get_proposal(store, proposal_id) == proposal
    with pytest.raises(ValueError, match="观察窗口开始前"):
        register_proposal(store, spec | {"issue": "事后改变研究问题"}, now=AFTER_WEEK)
    with pytest.raises(ValueError, match="数值门槛"):
        register_proposal(store, spec | {"criteria": spec["criteria"] | {"min_closed_per_arm": 0}}, now=PREREGISTERED)
    history = histories.get_agent_snapshot(spec["source_snapshot_ids"][0])
    broken = deepcopy(history)
    broken["trade_cards"][0]["exit"]["net_pnl"] = 5000
    with pytest.raises(ValueError, match="内容哈希"):
        archive_source_snapshot(store, broken)
    assert archive_source_snapshot(store, history)["source_recorded_at"] == history["recorded_at"]


def test_engineering_pass_does_not_replace_prospective_evidence(study):
    store, _, spec, engineering, _ = study
    proposal = register_proposal(store, spec, now=PREREGISTERED)
    review = evaluate_proposal(store, proposal["proposal_id"], {"engineering": engineering}, now=AFTER_WEEK)
    assert review["verdict"] == "WITHHOLD" and review["engineering"]["verdict"] == "PASS"
    assert "insufficient_paired_verified_sessions" in review["prospective"]["reasons"]
    assert review == get_acceptance(store, review["acceptance_id"])
    failed = {**engineering, "checks": {**engineering["checks"], "legacy_ledger_unchanged": "fail"}}
    review = evaluate_proposal(store, proposal["proposal_id"], {"engineering": failed}, now=AFTER_WEEK)
    assert review["verdict"] == "FAIL"


@pytest.mark.parametrize(("kind", "candidate_r", "stale_scan", "verdict"), [
    ("prospective_paper", 1.0, False, "PASS"), ("prospective_paper", -.5, False, "FAIL"),
    ("synthetic_fixture", 1.0, False, "WITHHOLD"), ("prospective_paper", 1.0, True, "WITHHOLD"),
])
def test_matched_weekly_r_and_frozen_threshold_drive_research_verdict(study, monkeypatch, kind, candidate_r, stale_scan, verdict):
    store, manifest, spec, engineering, _ = study
    proposal = register_proposal(store, spec, now=PREREGISTERED)
    weeks = _forward_archive(store, manifest, monkeypatch, evidence_kind=kind, candidate_r=candidate_r, stale_scan=stale_scan)
    before = store.papers()
    evidence = {"engineering": engineering, "weekly_report_ids": weeks}
    receipt = evaluate_proposal(store, proposal["proposal_id"], evidence, now=AFTER_WEEK)
    assert receipt["verdict"] == verdict
    assert receipt["effective_scope"] == "research_only" and store.papers() == before
    if verdict == "PASS":
        assert receipt["prospective"]["delta_expectancy_r"] == pytest.approx(.5)
        assert receipt["prospective"]["paired_session_dates"] == [WEEK_START]
        assert evaluate_proposal(store, proposal["proposal_id"], evidence, now=AFTER_WEEK) == receipt
        omitted = {**evidence, "weekly_report_ids": {**weeks, "candidate": []}}
        assert evaluate_proposal(store, proposal["proposal_id"], omitted, now=AFTER_WEEK)["verdict"] == "WITHHOLD"
    elif verdict == "FAIL":
        assert "expectancy_r_delta_below_frozen_threshold" in receipt["prospective"]["reasons"]
    else:
        assert "insufficient_paired_verified_sessions" in receipt["prospective"]["reasons"]


def test_later_paired_snapshot_cannot_certify_a_close_on_an_unobserved_day(study, monkeypatch):
    store, manifest, spec, engineering, _ = study
    proposal = register_proposal(store, spec, now=PREREGISTERED)
    weeks = _forward_archive(store, manifest, monkeypatch, monitor_day="2025-08-05")
    receipt = evaluate_proposal(store, proposal["proposal_id"], {"engineering": engineering, "weekly_report_ids": weeks}, now=AFTER_WEEK)
    assert receipt["verdict"] == "WITHHOLD"
    assert receipt["prospective"]["paired_session_dates"] == ["2025-08-05"]
    assert "missing_or_unmatched_weekly_evidence:candidate" in receipt["prospective"]["reasons"]


def test_carry_in_closes_remain_in_weekly_report_but_do_not_count_in_study(study, monkeypatch):
    store, manifest, spec, engineering, _ = study
    proposal = register_proposal(store, spec, now=PREREGISTERED)
    weeks = _forward_archive(store, manifest, monkeypatch, carry_in=True)
    receipt = evaluate_proposal(store, proposal["proposal_id"], {"engineering": engineering, "weekly_report_ids": weeks}, now=AFTER_WEEK)
    assert receipt["verdict"] == "WITHHOLD"
    assert receipt["engineering"]["verdict"] == "PASS"
    assert receipt["prospective"]["arms"]["candidate"]["excluded_carry_in_count"] == 1
    assert receipt["prospective"]["arms"]["candidate"]["closed_count"] == 0
    assert "insufficient_verified_closes:candidate" in receipt["prospective"]["reasons"]


def test_close_only_backfilled_bars_do_not_prove_contemporaneous_session(study, monkeypatch):
    store, manifest, spec, engineering, _ = study
    proposal = register_proposal(store, spec, now=PREREGISTERED)
    weeks = _forward_archive(store, manifest, monkeypatch, close_only=True)
    receipt = evaluate_proposal(store, proposal["proposal_id"], {"engineering": engineering, "weekly_report_ids": weeks}, now=AFTER_WEEK)
    assert receipt["verdict"] == "WITHHOLD"
    assert receipt["prospective"]["paired_session_dates"] == []
    assert "insufficient_paired_verified_sessions" in receipt["prospective"]["reasons"]
