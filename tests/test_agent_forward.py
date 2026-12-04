"""Exercise the paired runner with an isolated GOOGL historical fixture."""
from copy import deepcopy
from datetime import datetime, timedelta
from urllib.parse import unquote, urlsplit

import pytest

from multiedge.agent_forward import freeze_forward, run_forward, run_session
from multiedge.dashboard import ResearchService
from multiedge.research import ResearchStore, build_local_run, load_prices
from multiedge.weekly_mra import record_week
from tests.test_jobs import archived_yahoo_prices, yahoo_response_for
from tests.test_monitor import DATA, bar, quotes


POLICY = {"version": "portfolio_risk_v1", "total_risk_fraction": .002, "max_position_fraction": .08,
          "max_group_fraction": .12, "max_group_risk_fraction": .002}
REVIEW = {"version": "paper_review_v1", "followup_sessions": 1, "minimum_progress_r": .75}
SPEC = {"cohort": {"GOOGL": "Communication Services"}, "cohort_source": "historical fixture",
        "arms": {"control": {"review_policy": REVIEW}, "candidate": {"review_policy": REVIEW, "portfolio_policy": POLICY}}}


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    clock = ["2025-08-01T22:00:00+00:00"]
    run = build_local_run(["GOOGL"], "2025-08-01", DATA)
    run["imported_at"] = clock[0]
    run["data_snapshot"]["provider_id"] = "yahoo"
    store = ResearchStore(tmp_path / "new-study")
    monkeypatch.setattr("multiedge.agent_forward.utc_now", lambda: clock[0])
    monkeypatch.setattr("multiedge.agent_forward.latest_complete_date", lambda: "2025-08-01")
    monkeypatch.setattr("multiedge.agent_forward.build_local_run", lambda *a, **k: deepcopy(run))
    monkeypatch.setattr("multiedge.dashboard.utc_now", lambda: clock[0])
    monkeypatch.setattr("multiedge.dashboard.load_prices", lambda ticker, day, root: load_prices(ticker, day, DATA))
    monitor = ResearchService.monitor_paper
    monkeypatch.setattr(ResearchService, "monitor_paper", lambda self, **kw: monitor(self, now=datetime.fromisoformat(clock[0]), **kw))
    frames = {ticker: load_prices(ticker, "2025-08-01", DATA) for ticker in ("GOOGL", "SPX")}
    monkeypatch.setattr(ResearchService, "_trailing_frames", lambda *a: (frames, {}))
    return store, clock, run


def test_paired_runner_reserves_enforces_and_reviews_under_the_same_observation(pilot, monkeypatch):
    store, clock, _ = pilot
    manifest = freeze_forward(store, SPEC)
    assert freeze_forward(store, SPEC) == manifest
    identifier = manifest["experiment_id"]
    scan = run_forward(store, identifier, "scan")
    assert scan["status"] == "completed" and scan["scan"]["counts"]["BUY"] == 1
    ids = [manifest["arms"][arm]["account_id"] for arm in ("control", "candidate")]
    initial = [store.get_paper(account_id) for account_id in ids]
    assert initial[0]["orders"][0]["observed_at"] == initial[1]["orders"][0]["observed_at"] == scan["scan"]["registration_at"]
    assert run_forward(store, identifier, "scan")["arms"] == scan["arms"]
    tape = [bar(low=185.6, high=187.2, close=186.9) | {"open": 186}]
    calls = []

    def fetch(tickers, *, now, cache_dir):
        calls.append((tickers, cache_dir))
        result = quotes(*tape)
        result["sources"]["SPX"].update(regular_start="2025-08-04T13:30:00+00:00", regular_end="2025-08-04T20:00:00+00:00",
                                         received_at=clock[0], latest_completed_at=now.replace(second=0).isoformat(), raw_sha256="a" * 64)
        return result

    monkeypatch.setattr("multiedge.intraday.fetch_yahoo_intraday", fetch)
    clock[0] = "2025-08-04T13:35:10+00:00"
    assert run_forward(store, identifier, "monitor")["status"] == "completed"
    tape.append(bar(minute="13:35", low=186.7, high=188, close=187.5) | {"open": 187})
    clock[0] = "2025-08-04T13:40:00+00:00"
    reserved = run_forward(store, identifier, "monitor")
    assert reserved["arms"]["candidate"]["counts"]["reservations"] == 1
    assert reserved["arms"]["control"]["counts"]["reservations"] == 0
    tape.append(bar(minute="13:40", low=187, high=188, close=187.6) | {"open": 187.2})
    clock[0] = "2025-08-04T13:45:10+00:00"
    assert run_forward(store, identifier, "monitor")["arms"]["candidate"]["counts"]["positions"] == 1
    tape.append(bar(minute="13:45", low=184, high=187, close=185) | {"open": 185})
    clock[0] = "2025-08-04T13:50:10+00:00"
    closed = run_forward(store, identifier, "monitor")
    assert closed["status"] == "completed" and closed["scan"]["run_id"] == scan["scan"]["run_id"]
    assert len(calls) == 4 and all(tickers == ["GOOGL"] and cache == store.root / "intraday_quotes" for tickers, cache in calls)
    for arm, expected_size in (("control", 131), ("candidate", 36)):
        ledger = store.get_paper(closed["arms"][arm]["account_id"])
        trade, = ledger["trades"]
        assert trade["quantity"] == expected_size and trade["exit_reason"] == "stop"
        snapshot = store.get_agent_snapshot(closed["arms"][arm]["snapshot_id"])
        assert snapshot["trade_cards"][0]["diagnosis"]["state"] == "Wrong"
        assert snapshot["trade_cards"][0]["review"]["rule_adherence"] == "fully_followed"
        report = record_week(store, ledger["account_id"], "2025-08-04")
        assert report["mra"]["measure"]["net_pnl_usd"] == pytest.approx(ledger["cash"] - 100000)
        assert report["mra"]["review"]["category_counts"]["followed_loss"] == 1


def test_failed_universe_never_enrolls_and_other_paper_store_cannot_be_reused(pilot):
    store, _, run = pilot
    old_store = ResearchStore(store.root.parent / "old")
    old_store.save_run(run)
    with pytest.raises(ValueError, match="新的独立目录"):
        freeze_forward(old_store, SPEC)
    changed = deepcopy(SPEC)
    changed["arms"]["candidate"]["portfolio_policy"]["total_risk_fraction"] = .003
    manifest = freeze_forward(store, SPEC)
    with pytest.raises(ValueError, match="已冻结"):
        freeze_forward(store, changed)
    run["results"][0].update(verdict="ERROR", error="invalid OHLCV")
    run["counts"].update(BUY=0, ERROR=1)
    cycle = run_forward(store, manifest["experiment_id"], "scan")
    assert cycle["status"] == "partial" and not cycle["scan"]["complete"]
    assert cycle["errors"] == {"GOOGL": "invalid OHLCV"}
    assert all(account["orders"] == [] for account in store.papers())


def test_paired_scan_retries_the_same_date_after_benchmark_publication(tmp_path, monkeypatch):
    day = "2025-08-01"
    store = ResearchStore(tmp_path)
    manifest = freeze_forward(store, SPEC)
    identifier = manifest["experiment_id"]
    monkeypatch.setattr("multiedge.agent_forward.latest_complete_date", lambda: day)
    monkeypatch.setattr("multiedge.dashboard.latest_complete_date", lambda: day)
    frames, calls = archived_yahoo_prices(day), []

    def provider(request, **kwargs):
        symbol = unquote(urlsplit(request.full_url).path.rsplit("/", 1)[-1])
        calls.append(symbol)
        frame = frames[symbol].iloc[:-1] if len(calls) == 1 else frames[symbol]
        return yahoo_response_for(frame, symbol)

    monkeypatch.setattr("urllib.request.urlopen", provider)
    stale = run_forward(store, identifier, "scan")
    assert stale["status"] == "failed" and stale["scan"] == {"requested_as_of": day, "complete": False}
    assert not store.papers()
    retry = run_forward(store, identifier, "scan")
    assert retry["status"] == "completed" and retry["scan"]["as_of"] == day
    arms = store.papers()
    assert len(arms) == 2 and all(account["orders"][0]["risk_plan"]["eligible"] for account in arms)
    assert calls == ["^GSPC", "^GSPC", "GOOGL"]


def test_interrupted_scan_cannot_advance_unmatched_accounts(pilot, monkeypatch):
    store, _, _ = pilot
    manifest = freeze_forward(store, SPEC)
    identifier = manifest["experiment_id"]
    run_forward(store, identifier, "scan")
    account = store.get_paper(manifest["arms"]["candidate"]["account_id"])
    store.save_paper({**account, "run_id": "interrupted-next-run"})

    def unexpected(*args, **kwargs):
        pytest.fail("an unmatched pair reached the market monitor")

    monkeypatch.setattr(ResearchService, "monitor_paper", unexpected)
    result = run_forward(store, identifier, "monitor")
    assert result["status"] == "partial" and "paired_enrollment" in result["errors"]
    retry = run_forward(store, identifier, "scan")
    assert retry["status"] == "completed"
    assert {account["run_id"] for account in store.papers()} == {retry["scan"]["run_id"]}


def test_foreground_observer_collects_close_and_stops(monkeypatch):
    clock = [datetime.fromisoformat("2025-08-04T19:59:58+00:00")]
    moments = []

    def monitor(*args):
        moments.append(clock[0].isoformat())
        return {"status": "completed", "benchmark": {"regular_end": "2025-08-04T20:00:00+00:00",
                                                     "session_complete": len(moments) == 2}}

    monkeypatch.setattr("multiedge.agent_forward.utc_now", lambda: clock[0].isoformat())
    monkeypatch.setattr("multiedge.agent_forward.run_forward", monitor)
    monkeypatch.setattr("multiedge.agent_forward.sleep", lambda seconds: clock.__setitem__(0, clock[0] + timedelta(seconds=seconds)))
    result = run_session(None, "study")
    assert result["status"] == "close_observed" and result["monitor_checks"] == 2
    assert moments == ["2025-08-04T19:59:58+00:00", "2025-08-04T20:00:10+00:00"]


@pytest.mark.parametrize("instant", ["2026-01-19T15:00:00+00:00", "2026-11-27T18:11:00+00:00"])
def test_foreground_observer_skips_holidays_and_respects_early_close(instant, monkeypatch):
    def unexpected(*args):
        pytest.fail("fetched outside the scheduled session")

    monkeypatch.setattr("multiedge.agent_forward.utc_now", lambda: instant)
    monkeypatch.setattr("multiedge.agent_forward.run_forward", unexpected)
    with pytest.raises(ValueError, match="纽约常规盘中"):
        run_session(None, "study")
