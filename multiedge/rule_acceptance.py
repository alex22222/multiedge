"""Register and assess a frozen rule change in matched forward Paper arms."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
import json
import math
import re
from zoneinfo import ZoneInfo

from .agent import RULES, _rule_set
from .research import digest, encoded
from .weekly_mra import get_week


NY = ZoneInfo("America/New_York")
ARMS = ("control", "candidate")
R_BASIS = "net_pnl / initial_price_gap_risk"
ENGINEERING_GATES = frozenset({"causal_execution", "portfolio_invariants", "reconciliation", "legacy_ledger_unchanged"})
MAX_OBSERVATION_GAP = timedelta(minutes=10)


def _stamp(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def _clock(value):
    now = value or datetime.now(timezone.utc)
    if now.utcoffset() is None:
        raise ValueError("验收时间必须含时区")
    return now.astimezone(timezone.utc)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _date(value):
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return day if day.isoformat() == value else None


def _weeks(criteria):
    start, end = (_date(criteria.get(key)) for key in ("start_week", "end_week"))
    if not start or not end or start.weekday() != 0 or end.weekday() != 0 or end <= start:
        raise ValueError("前向验收区间须使用纽约周一，结束边界不包含在内")
    return start, end


def _criteria(spec):
    if not isinstance(spec, dict) or set(spec) != {"start_week", "end_week", "min_paired_sessions",
                                                    "min_closed_per_arm", "min_adherence", "min_delta_expectancy_r"}:
        raise ValueError("验收标准必须显式冻结期间、最少会话、最少平仓、遵守率和相对对照的期望 R 门槛")
    start, end = _weeks(spec)
    if (type(spec["min_paired_sessions"]) is not int or not 1 <= spec["min_paired_sessions"] <= (end - start).days // 7 * 5
            or type(spec["min_closed_per_arm"]) is not int or spec["min_closed_per_arm"] < 1
            or not (_number(spec["min_adherence"]) and 0 < spec["min_adherence"] <= 1)
            or not _number(spec["min_delta_expectancy_r"])):
        raise ValueError("验收样本数与数值门槛无效")
    return spec


def _archive(store, kind, id_key, body, time_key, now):
    key = digest(body)
    timestamp = now.isoformat()
    value = {**body, id_key: key, time_key: timestamp}
    with store._db() as db:
        db.execute("INSERT INTO records VALUES (?,?,?,?) ON CONFLICT(kind,id) DO NOTHING",
                   (kind, key, encoded(value), timestamp))
    return _read(store, kind, id_key, time_key, key)


def _read(store, kind, id_key, time_key, key):
    with store._db() as db:
        row = db.execute("SELECT payload, created_at FROM records WHERE kind=? AND id=?", (kind, key)).fetchone()
    if row is None:
        raise KeyError("未找到规则变更验收档案")
    value, stored_at = json.loads(row[0]), row[1]
    if (value.get(id_key) != key or value.get(time_key) != stored_at
            or digest({k: v for k, v in value.items() if k not in (id_key, time_key)}) != key):
        raise ValueError("规则变更验收档案与内容哈希不一致")
    return value


def get_proposal(store, proposal_id):
    return _read(store, "rule_proposal", "proposal_id", "registered_at", proposal_id)


def get_acceptance(store, acceptance_id):
    return _read(store, "rule_acceptance", "acceptance_id", "evaluated_at", acceptance_id)


def _verify_snapshot(snapshot):
    try:
        rule_set, decisions, cards = (snapshot[k] for k in ("rule_set", "decisions", "trade_cards"))
        index = {"schema_version": snapshot["schema_version"], "source": snapshot["source"],
                 "rule_version": rule_set["version"], "decision_ids": [row["decision_id"] for row in decisions],
                 "card_revisions": [row["revision"] for row in cards]}
        if "mra" in snapshot:
            index["mra"] = snapshot["mra"]
        names = [(rule_set, "version"), *((rule, "rule_hash") for rule in rule_set["rules"]),
                 *((row, "decision_id") for row in decisions), *((row, "revision") for row in cards)]
        if (snapshot["schema_version"] == 1 and digest(index) == snapshot["snapshot_id"]
                and _stamp(snapshot["recorded_at"]) and snapshot["source"].get("account_id")
                and all(digest({k: v for k, v in row.items() if k != name}) == row[name] for row, name in names)):
            return snapshot
    except (KeyError, TypeError, AttributeError):
        pass
    raise ValueError("源快照字段或内容哈希不一致")


def archive_source_snapshot(store, snapshot_dict):
    """Archive an exported historical Agent snapshot under its original identity."""
    snapshot = _verify_snapshot(snapshot_dict)
    key = snapshot["snapshot_id"]
    return store._save("rule_source_snapshot", key, {"snapshot_id": key, "evidence_kind": "historical_research",
                                                    "source_recorded_at": snapshot["recorded_at"], "snapshot": snapshot})


def _source_snapshot(store, key):
    try:
        return store.get_agent_snapshot(key)
    except KeyError:
        return _verify_snapshot(store._get("rule_source_snapshot", key)["snapshot"])


def _changes(before, after, path="config"):
    result = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if isinstance(old, dict) and isinstance(new, dict):
            result.extend(_changes(old, new, f"{path}.{key}"))
        elif old != new:
            result.append({"path": f"{path}.{key}", "before": old, "after": new})
    return result


def _arms(manifest):
    arms = manifest.get("arms") or {}
    if set(arms) != set(ARMS):
        raise ValueError("前向验收须配对独立的对照与候选账户")
    control, candidate = (arms[name] for name in ARMS)
    configs = [arm["config"] for arm in (control, candidate)]
    if (not control.get("account_id") or not candidate.get("account_id") or control["account_id"] == candidate["account_id"]
            or not all(cfg.get("mode") == "forward" and cfg.get("execution_model") == "intraday_5m"
                       and cfg.get("review_policy") for cfg in configs)
            or not all(_number(configs[0].get(key)) and configs[0][key] == configs[1].get(key)
                       for key in ("initial_cash", "fee_bps", "slippage_bps"))):
        raise ValueError("比较账户需具备独立身份、相同资金和成本，并启用持仓复盘")
    changes = _changes(*configs)
    if not changes:
        raise ValueError("候选政策必须有可核对的规则差异")
    return arms, changes


def register_proposal(store, spec, *, now=None):
    """Freeze the source, actual rule diff and tests before the comparison window."""
    now = _clock(now)
    required = {"experiment_id", "issue", "hypothesis", "alternative_explanation", "rule_ids", "source_snapshot_ids", "criteria"}
    if not isinstance(spec, dict) or set(spec) != required or any(not isinstance(spec[k], str) or not spec[k].strip()
            for k in ("experiment_id", "issue", "hypothesis", "alternative_explanation")):
        raise ValueError("请登记实验、问题、拟议变更、替代解释、受影响规则、来源快照和验收标准")
    known_rules = {rule[0] for rule in RULES}
    if (not isinstance(spec["rule_ids"], list) or not spec["rule_ids"]
            or any(not isinstance(k, str) or k not in known_rules for k in spec["rule_ids"])
            or not isinstance(spec["source_snapshot_ids"], list) or not spec["source_snapshot_ids"]
            or any(not isinstance(k, str) or not k for k in spec["source_snapshot_ids"])):
        raise ValueError("提案须引用已登记的规则和至少一份真实来源快照")
    criteria = _criteria(spec["criteria"])
    manifest = store._get("forward_manifest", spec["experiment_id"])
    frozen = _stamp(manifest.get("frozen_at"))
    if (manifest.get("experiment_id") != spec["experiment_id"] or manifest.get("evidence_kind") != "prospective_paper"
            or not manifest.get("provider") or not manifest.get("cohort") or frozen is None):
        raise ValueError("提案须引用已冻结的配对前向实验")
    arms, changes = _arms(manifest)
    source_ids = sorted(set(spec["source_snapshot_ids"]))
    body = {**spec, "schema_version": 1, "rule_ids": sorted(set(spec["rule_ids"])), "source_snapshot_ids": source_ids,
            "manifest_hash": digest(manifest), "cohort": manifest["cohort"], "provider": manifest["provider"],
            "arms": arms, "diff": changes, "effective_scope": "new_isolated_paper_research"}
    key = digest(body)
    try:
        return get_proposal(store, key)
    except KeyError:
        pass
    start, _ = _weeks(criteria)
    if not frozen <= now < datetime.combine(start, time.min, NY):
        raise ValueError("验收标准须在纽约前向观察窗口开始前登记")
    for source_id in source_ids:
        snapshot = _source_snapshot(store, source_id)
        recorded_at = _stamp(snapshot.get("recorded_at"))
        if not recorded_at or recorded_at > now:
            raise ValueError("提案引用的来源快照尚未登记")
    return _archive(store, "rule_proposal", "proposal_id", body, "registered_at", now)


def _paper_config_matches(snapshot, arm, historical_tickers=None):
    saved = snapshot.get("rule_set", {}).get("paper_config", {})
    stored = arm["config"]
    if not saved or any(saved.get(key) != stored.get(key) for key in
                        ("initial_cash", "fee_bps", "slippage_bps", "risk_fraction", "strategy_version", "review_policy")):
        return False
    actual, expected = (config.get("portfolio_policy") for config in (saved, stored))
    if historical_tickers is None or not actual or not expected:
        return actual == expected
    return ({k: v for k, v in actual.items() if k != "groups"} == {k: v for k, v in expected.items() if k != "groups"}
            and all(ticker in actual["groups"] and ticker in expected["groups"]
                    and actual["groups"][ticker] == expected["groups"][ticker] for ticker in historical_tickers))


def _engineering(store, proposal, evidence):
    if not evidence:
        return "WITHHOLD", ["missing_engineering_and_historical_evidence"]
    gates = evidence.get("checks", {})
    artifact = evidence.get("artifact_sha256")
    if not isinstance(gates, dict) or any(key not in ENGINEERING_GATES or verdict not in ("pass", "fail")
                                          for key, verdict in gates.items()):
        raise ValueError("工程评审声明需按指定检查项填写 pass 或 fail")
    if not (isinstance(artifact, str) and re.fullmatch(r"[0-9a-f]{64}", artifact)):
        return "WITHHOLD", ["missing_engineering_artifact_hash"]
    if any(gates.get(gate) == "fail" for gate in ENGINEERING_GATES):
        return "FAIL", [f"engineering_fail:{gate}" for gate in sorted(ENGINEERING_GATES) if gates.get(gate) == "fail"]
    if any(gates.get(gate) != "pass" for gate in ENGINEERING_GATES):
        return "WITHHOLD", ["missing_pass_for_required_engineering_checks"]
    references = evidence.get("historical_snapshot_ids") or {}
    if (not isinstance(references, dict) or set(references) != set(ARMS)
            or any(not isinstance(key, str) or not key for key in references.values()) or len(set(references.values())) != 2):
        return "WITHHOLD", ["missing_matched_historical_snapshots"]
    historical_inputs = []
    start, _ = _weeks(proposal["criteria"])
    for name in ARMS:
        try:
            snapshot = _source_snapshot(store, references[name])
        except KeyError:
            return "WITHHOLD", [f"historical_snapshot_not_archived:{name}"]
        closed = [card for card in snapshot.get("trade_cards", []) if card.get("status") == "closed"]
        tested = {(card.get("ticker"), card.get("signal_date")) for card in snapshot["trade_cards"]}
        tickers = {ticker for ticker, _ in tested}
        source = snapshot.get("source", {})
        recorded_at = _stamp(snapshot.get("recorded_at"))
        start_at = datetime.combine(start, time.min, NY)
        exits = [_stamp((card.get("exit") or {}).get("exit_timestamp")) for card in closed]
        if (not recorded_at or recorded_at >= start_at or not closed or any(at is None or at >= start_at for at in exits)
                or not source.get("account_id") or not tickers <= proposal["cohort"].keys()
                or source.get("unlinked_fill_signal_ids")
                or not _paper_config_matches(snapshot, proposal["arms"][name], historical_tickers=tickers)):
            return "WITHHOLD", [f"historical_replay_scope_unproven:{name}"]
        historical_inputs.append(tested)
    if historical_inputs[0] != historical_inputs[1]:
        return "WITHHOLD", ["historical_candidate_sets_do_not_match"]
    return "PASS", []


def _qualified_scan(store, receipt, manifest):
    scan = receipt.get("scan") or {}
    day = _date(scan.get("as_of"))
    observed = _stamp(receipt.get("observed_at"))
    if (receipt.get("status") != "completed" or scan.get("complete") is not True
            or scan.get("cohort_hash") != digest(manifest["cohort"])
            or day is None or observed is None or day > observed.astimezone(NY).date()):
        return False
    try:
        run = store.get_run(scan.get("run_id"), include_evidence=False)
    except KeyError:
        return False
    market = run.get("data_snapshot") or {}
    imported = _stamp(run.get("imported_at"))
    tickers = set(manifest["cohort"])
    return (run.get("as_of") == day.isoformat() and run.get("coverage") == "complete" and imported is not None
            and _stamp(manifest["frozen_at"]) <= imported <= observed
            and market.get("provider_id") == manifest["provider"]
            and tickers | {"SPX"} <= (market.get("hashes") or {}).keys()
            and tickers == {row["ticker"] for row in run.get("results", [])}
            and all(row.get("verdict") in ("BUY", "WATCH", "NO") for row in run["results"]))


def _reference_observation(receipt, day, observed):
    reference = receipt.get("benchmark") or {}
    start, end, latest, received = (_stamp(reference.get(key)) for key in
                                   ("regular_start", "regular_end", "latest_completed_at", "received_at"))
    if (receipt.get("status") == "completed" and reference.get("stale") is False
            and isinstance(reference.get("raw_sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", reference["raw_sha256"])
            and all((start, end, latest, received)) and start < latest <= end and latest <= received <= observed
            and observed - latest <= MAX_OBSERVATION_GAP
            and start.astimezone(NY).date() == day == end.astimezone(NY).date()):
        return start, end, latest
    return None


def _paired_arms(receipt, proposal):
    arms = receipt.get("arms") or {}
    for name in ARMS:
        arm = arms.get(name) or {}
        if (arm.get("account_id") != proposal["arms"][name]["account_id"] or not arm.get("snapshot_id")
                or arm.get("monitor_status") not in ("checked", "no_active_orders")):
            return False
    return True


def _monitor_snapshots(store, receipt, proposal, observed):
    snapshots = {}
    for name in ARMS:
        arm = receipt["arms"][name]
        try:
            snapshot = store.get_agent_snapshot(arm["snapshot_id"])
        except KeyError:
            return None
        saved_at = _stamp(snapshot.get("recorded_at"))
        if (saved_at is None or saved_at > observed or (snapshot.get("source") or {}).get("account_id") != arm["account_id"]
                or snapshot["source"].get("unlinked_fill_signal_ids") or not _paper_config_matches(snapshot, proposal["arms"][name])):
            return None
        snapshots[name] = snapshot
    return snapshots


def _prospective_receipts(store, manifest, proposal, start, end, now):
    start_at, end_at = (datetime.combine(day, time.min, NY) for day in (start, end))
    scans, monitors = defaultdict(list), defaultdict(list)
    for receipt in store._list("forward_cycle"):
        if (receipt.get("experiment_id") != manifest["experiment_id"] or receipt.get("evidence_kind") != "prospective_paper"
                or receipt.get("cycle_id") != digest({k: v for k, v in receipt.items() if k != "cycle_id"})):
            continue
        observed = _stamp(receipt.get("observed_at"))
        if not observed or not (_stamp(manifest["frozen_at"]) <= observed <= now):
            continue
        if receipt.get("action") == "scan" and observed < end_at and _qualified_scan(store, receipt, manifest):
            scans[digest(receipt["scan"])].append((observed, receipt["cycle_id"]))
        day = _date(receipt.get("session_date"))
        scan = receipt.get("scan") or {}
        if (receipt.get("action") != "monitor" or not day or not start <= day < end or day.weekday() >= 5
                or not start_at <= observed < end_at or scan.get("complete") is not True or not _paired_arms(receipt, proposal)):
            continue
        previous = _date((receipt.get("benchmark") or {}).get("previous_session_date"))
        bounds = _reference_observation(receipt, day, observed)
        if bounds and previous and previous < day and scan.get("as_of") == previous.isoformat():
            opening, closing, latest = bounds
            monitors[(day, digest(scan), opening, closing)].append((latest, observed, receipt))
    paired_days, receipt_ids, closes = set(), set(), {name: {} for name in ARMS}
    for (day, scan_hash, opening, closing), observations in monitors.items():
        first = opening + timedelta(minutes=5)
        qualified = [(latest, observed, receipt) for latest, observed, receipt in observations if first <= latest <= closing
                     and any(scan_at <= observed for scan_at, _ in scans[scan_hash])]
        clocks = sorted({latest for latest, _, _ in qualified})
        if (not clocks or clocks[0] != first or clocks[-1] != closing
                or any(second - first > MAX_OBSERVATION_GAP for first, second in zip(clocks, clocks[1:]))):
            continue
        complete = [item for item in qualified if item[0] == closing and item[2]["benchmark"].get("session_complete") is True]
        if not complete:
            continue
        _, observed, receipt = max(complete, key=lambda item: item[1])
        snapshots = _monitor_snapshots(store, receipt, proposal, observed)
        if not snapshots:
            continue
        paired_days.add(day.isoformat())
        receipt_ids.update(cycle["cycle_id"] for _, _, cycle in qualified)
        receipt_ids.update(cycle_id for scan_at, cycle_id in scans[scan_hash] if scan_at <= observed)
        for name, snapshot in snapshots.items():
            for card in snapshot.get("trade_cards", []):
                exit_record = card.get("exit") or {}
                at, recorded = (_stamp(exit_record.get(key)) for key in ("exit_timestamp", "recorded_at"))
                if card.get("status") == "closed" and at and recorded and start_at <= at <= recorded <= observed:
                    closes[name][card["trade_id"]] = card
    return sorted(paired_days), sorted(receipt_ids), closes


def _forward_metrics(store, proposal, name, ids, start, end, paired_days, closes):
    account_id = proposal["arms"][name]["account_id"]
    try:
        account = store.get_paper(account_id)
        reports = [get_week(store, key) for key in ids]
    except KeyError:
        return None
    version = _rule_set(account, account.get("state") or account)["version"]
    weeks = {(start + timedelta(days=i)).isoformat() for i in range(0, (end - start).days, 7)}
    if len(reports) != len(weeks) or {report["period"]["week_start"] for report in reports} != weeks:
        return None
    linked_ids = set()
    for report in reports:
        scope, coverage = report["scope"], report["coverage"]
        if (scope.get("account_id") != account_id or scope.get("rule_version") != version
                or coverage.get("closed_trade_evidence_status") != "complete" or coverage.get("omitted_late_closures") != 0
                or coverage.get("period_scope") != "full_week"):
            return None
        for evidence in report["evidence"]["closed_trades"]:
            trade_id = evidence["trade_id"]
            if trade_id in linked_ids or trade_id not in closes:
                return None
            exit_at = _stamp(closes[trade_id]["exit"]["exit_timestamp"])
            local_day = exit_at.astimezone(NY).date()
            if (local_day.isoformat() not in paired_days
                    or (local_day - timedelta(days=local_day.weekday())).isoformat() != report["period"]["week_start"]):
                return None
            linked_ids.add(trade_id)
    if linked_ids != closes.keys():
        return None
    if sum(report["mra"]["measure"]["closed_count"] for report in reports) != len(linked_ids):
        return None
    start_at = datetime.combine(start, time.min, NY)
    values, followed, carry_in = [], 0, 0
    for card in closes.values():
        entry_at = _stamp((card.get("entry") or {}).get("entry_timestamp"))
        if entry_at is None:
            return None
        if entry_at < start_at:
            carry_in += 1
            continue
        outcome, review = card["exit"], (card.get("review") or {}).get("rule_adherence")
        if (outcome.get("realized_r_basis") != R_BASIS or not _number(outcome.get("realized_r"))
                or review not in ("fully_followed", "partially_deviated", "not_followed")
                or entry_at.astimezone(NY).date().isoformat() not in paired_days):
            return None
        followed += review == "fully_followed"
        values.append(outcome["realized_r"])
    count = len(values)
    return {"closed_count": count, "excluded_carry_in_count": carry_in,
            "fully_followed_rate": followed / count if count else None,
            "expectancy_r": sum(values) / count if count else None}


def evaluate_proposal(store, proposal_id, evidence=None, *, now=None):
    """Keep engineering and prospective evidence separate. No account is mutated."""
    now = _clock(now)
    proposal = get_proposal(store, proposal_id)
    if now < _stamp(proposal["registered_at"]):
        raise ValueError("验收时间不能早于提案登记")
    evidence = {} if evidence is None else evidence
    if not isinstance(evidence, dict) or set(evidence) - {"engineering", "weekly_report_ids", "cycle_ids"}:
        raise ValueError("验收材料须为工程评审声明、周度 MRA 标识和可选前向回执标识")
    manifest = store._get("forward_manifest", proposal["experiment_id"])
    if digest(manifest) != proposal["manifest_hash"]:
        raise ValueError("前向实验的冻结配置与提案不一致")
    engineering_evidence = evidence.get("engineering", {})
    if not isinstance(engineering_evidence, dict):
        raise ValueError("工程评审声明必须为对象")
    engineering, engineering_reasons = _engineering(store, proposal, engineering_evidence)
    criteria = proposal["criteria"]
    start, end = _weeks(criteria)
    days, cycle_ids, closes = _prospective_receipts(store, manifest, proposal, start, end, now)
    references = evidence.get("weekly_report_ids", {})
    declared_cycles = evidence.get("cycle_ids", [])
    if (not isinstance(references, dict) or set(references) - set(ARMS)
            or any(not isinstance(ids, list) or any(not isinstance(key, str) or not key for key in ids)
                   for ids in [declared_cycles, *references.values()])):
        raise ValueError("周度 MRA 和前向回执标识须以列表提供")
    reports = {name: sorted(set(references.get(name, []))) for name in ARMS}
    metrics = {name: _forward_metrics(store, proposal, name, reports[name], start, end, days, closes[name]) for name in ARMS}
    missing = []
    if now < datetime.combine(end, time.min, NY):
        missing.append("forward_window_open")
    if len(days) < criteria["min_paired_sessions"]:
        missing.append("insufficient_paired_verified_sessions")
    if set(declared_cycles) - set(cycle_ids):
        missing.append("unverified_referenced_cycles")
    for name in ARMS:
        if metrics[name] is None:
            missing.append(f"missing_or_unmatched_weekly_evidence:{name}")
        elif metrics[name]["closed_count"] < criteria["min_closed_per_arm"]:
            missing.append(f"insufficient_verified_closes:{name}")
    delta = None
    failed = []
    if not missing:
        delta = metrics["candidate"]["expectancy_r"] - metrics["control"]["expectancy_r"]
        if delta < criteria["min_delta_expectancy_r"]:
            failed.append("expectancy_r_delta_below_frozen_threshold")
        for name in ARMS:
            if metrics[name]["fully_followed_rate"] < criteria["min_adherence"]:
                failed.append(f"adherence_below_frozen_threshold:{name}")
    forward = "WITHHOLD" if missing else "FAIL" if failed else "PASS"
    verdict = "FAIL" if "FAIL" in (engineering, forward) else "PASS" if engineering == forward == "PASS" else "WITHHOLD"
    body = {"schema_version": 1, "proposal_id": proposal_id, "experiment_id": proposal["experiment_id"],
            "verdict": verdict, "effective_scope": "research_only",
            "engineering": {"verdict": engineering, "reasons": engineering_reasons, "evidence": engineering_evidence,
                            "checks_basis": "reviewer_attestation_with_historical_snapshot_linkage"},
            "prospective": {"verdict": forward, "reasons": missing + failed, "paired_session_dates": days,
                            "cycle_ids": cycle_ids, "weekly_report_ids": reports, "arms": metrics, "delta_expectancy_r": delta}}
    return _archive(store, "rule_acceptance", "acceptance_id", body, "evaluated_at", now)
