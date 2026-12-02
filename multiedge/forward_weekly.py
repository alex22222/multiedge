"""Publish a paired weekly Paper review from the two archived account reports."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import tempfile

from .agent_forward import ARMS, get_manifest
from .pnl import NY, _stamp
from .research import digest
from .rule_acceptance import R_BASIS, _prospective_receipts
from .weekly_mra import _period, get_week, record_week


def _first_period(store, manifest):
    starts = []
    for arm in ARMS:
        account_id = manifest["arms"][arm]["account_id"]
        account = store.get_paper(account_id)
        start = _stamp((account.get("state") or account).get("started_at"))
        if start is None or account.get("mode") != "forward":
            raise ValueError("配对周报需要两套已登记的前向 Paper 账户")
        starts.append(start)
    paired_from = max(starts)
    day = paired_from.astimezone(NY).date()
    return day - timedelta(days=day.weekday()), paired_from


def _archive_path(reports_dir, week):
    return Path(reports_dir) / f"week-{week.isoformat()}.json"


def _read_report(store, path, manifest, week):
    publication = json.loads(path.read_text(encoding="utf-8"))
    body = {key: value for key, value in publication.items() if key != "report_id"}
    if (publication.get("report_id") != digest(body) or publication.get("experiment_id") != manifest["experiment_id"]
            or publication.get("period", {}).get("week_start") != week.isoformat()):
        raise ValueError(f"配对周报内容与归档路径不匹配：{path}")
    for arm in ARMS:
        account = publication["accounts"][arm]
        archived = get_week(store, account["report_id"])
        if (archived != account or archived["scope"]["account_id"] != manifest["arms"][arm]["account_id"]
                or archived["period"] != publication["period"]):
            raise ValueError(f"配对周报的账户依据不匹配：{path}")
    return publication


def _observation(store, manifest, week, paired_from, start, end, now):
    monitor_dates, close_dates, signal_dates = set(), set(), set()
    scan_status, monitor_status = Counter(), Counter()
    for cycle in store._list("forward_cycle"):
        observed = _stamp(cycle.get("observed_at"))
        if (cycle.get("experiment_id") != manifest["experiment_id"] or cycle.get("evidence_kind") != "prospective_paper"
                or observed is None or not max(start, paired_from) <= observed < end
                or cycle.get("cycle_id") != digest({key: value for key, value in cycle.items() if key != "cycle_id"})):
            continue
        status = cycle["status"]
        if cycle["action"] == "scan":
            scan_status[status] += 1
            if status == "completed" and (cycle.get("scan") or {}).get("complete") is True:
                signal_dates.add(cycle["scan"]["as_of"])
        elif cycle["action"] == "monitor":
            monitor_status[status] += 1
            day = observed.astimezone(NY).date().isoformat()
            benchmark = cycle.get("benchmark") or {}
            if status == "completed" and benchmark.get("stale") is False:
                monitor_dates.add(day)
                if benchmark.get("session_complete") is True:
                    close_dates.add(day)
    paired_days, evidence_ids, _ = _prospective_receipts(store, manifest, manifest, week, week + timedelta(days=7), now)
    return {"paired_from_at": paired_from.isoformat(), "scan_cycle_status_counts": dict(scan_status),
            "complete_signal_dates": sorted(signal_dates), "monitor_cycle_status_counts": dict(monitor_status),
            "reference_observation_dates": sorted(monitor_dates), "complete_reference_close_dates": sorted(close_dates),
            "qualified_paired_session_dates": sorted(day for day in paired_days if day >= paired_from.astimezone(NY).date().isoformat()),
            "qualifying_cycle_ids": evidence_ids}


def _summarize(period, accounts, observation):
    def label(value, spec):
        return format(value, spec) if value is not None else "—"

    def column(report):
        activity, coverage, metrics = report["activity"], report["coverage"], report["mra"]["measure"]
        evidence = "有缺口" if coverage["closed_trade_evidence_status"] == "partial" else (
            "齐全" if metrics["closed_count"] else "无平仓样本")
        return [activity["candidates_observed"], activity["event_counts"]["entry"], metrics["closed_count"],
                activity["positions_at_cutoff"], activity["pending_at_cutoff"], label(metrics["net_pnl_usd"], "+,.2f"),
                label(metrics["r_by_basis"].get(R_BASIS, {}).get("expectancy_r"), "+.3f"),
                label(metrics["win_rate"], ".1%"), label(metrics["profit_factor"], ".2f"),
                f'{metrics["adherence"]["fully_followed_count"]} / {metrics["adherence"]["assessed_count"]}',
                label(metrics["drawdown"]["max_drawdown"], ".2%"), evidence]

    rows = ("新候选", "开仓", "平仓", "期末持仓", "期末挂单", "已实现净损益（美元）", "平均初始风险 R", "胜率",
            "Profit Factor", "完全遵守 / 已评价", "已观测最大回撤", "平仓证据")
    dates = observation["qualified_paired_session_dates"]
    text = ["# Multi-Edge 独立 Paper 周度 MRA", "",
            f'纽约时间 {period["week_start"]} 至 {period["week_end_exclusive"]} 周一零时。', "",
            f'健康盘中回执覆盖 {len(observation["reference_observation_dates"])} 天，'
            f'收盘行情完整 {len(observation["complete_reference_close_dates"])} 天，'
            f'符合采样质量要求的完整配对会话 {len(dates)} 天。', "",
            "| 指标 | 对照账户 | 组合风控候选账户 |", "| --- | ---: | ---: |"]
    text.extend(f"| {name} | {control} | {candidate} |" for name, control, candidate in zip(rows, *(column(accounts[arm]) for arm in ARMS)))
    if any(report["coverage"]["period_scope"] == "account_started_midweek" for report in accounts.values()):
        text.extend(["", "账户在周中启动，本周含首周部分观察。"])
    text.extend(["", "— 表示缺少可用样本或分母。"])
    return "\n".join(text) + "\n"


def publish_due_week(store, experiment_id, reports_dir, *, now=None):
    """Publish the oldest available unpublished week, with both archive IDs."""
    current = _stamp(now if now is not None else datetime.now(timezone.utc))
    if current is None:
        raise ValueError("周报发布时间必须含时区")
    manifest = get_manifest(store, experiment_id)
    week, paired_from = _first_period(store, manifest)
    start, end, period = _period(week.isoformat())
    if current < end:
        return None
    with (store.root / "forward.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        while end <= current and _archive_path(reports_dir, week).exists():
            _read_report(store, _archive_path(reports_dir, week), manifest, week)
            week += timedelta(days=7)
            start, end, period = _period(week.isoformat())
        if current < end:
            return None
        accounts = {arm: record_week(store, manifest["arms"][arm]["account_id"], week.isoformat(), now=current) for arm in ARMS}
        observation = _observation(store, manifest, week, paired_from, start, end, current)
        body = {"schema_version": 1, "experiment_id": experiment_id, "period": period, "accounts": accounts,
                "observation": observation, "summary_markdown": _summarize(period, accounts, observation)}
        publication = {"report_id": digest(body), **body}
        path = _archive_path(reports_dir, week)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(json.dumps(publication, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n")
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return publication


def first_week_report(store, experiment_id, reports_dir):
    """Return the already published first week, or None while it is pending."""
    manifest = get_manifest(store, experiment_id)
    week, _ = _first_period(store, manifest)
    path = _archive_path(reports_dir, week)
    return _read_report(store, path, manifest, week) if path.exists() else None
