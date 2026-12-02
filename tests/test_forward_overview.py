"""Safe read-only endpoint and publication from independent Paper evidence."""
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
import json
import os
import stat
import threading
import urllib.error
import urllib.request

import pytest

from multiedge.agent_forward import freeze_forward, run_forward
from multiedge.app import make_handler
from multiedge.forward_overview import MAX_BYTES, STALE_AFTER, publish_overview, read_overview
from multiedge.forward_weekly import publish_due_week
from multiedge.research import ResearchStore, digest
from tests.test_agent_forward import SPEC, pilot
from tests.test_monitor import bar, quotes


@pytest.fixture
def study(pilot, tmp_path, monkeypatch):
    store, clock, _ = pilot
    monkeypatch.setattr("multiedge.research.utc_now", lambda: clock[0])
    manifest = freeze_forward(store, SPEC)
    experiment_id = manifest["experiment_id"]
    scan = run_forward(store, experiment_id, "scan")
    path = tmp_path / "read-only-publication" / "overview.json"
    path.parent.mkdir()
    receipt = {"experiment_id": experiment_id, "checked_at": scan["observed_at"], "status": "completed",
               "action": "scan", "errors": {"private": "/private/database/path"}, "unsafe": "secret"}
    return store, manifest, scan, path, receipt, clock


def test_publish_matches_verified_pair_and_preserves_weekly_empty_result(study):
    store, manifest, scan, path, receipt, _ = study
    experiment_id = manifest["experiment_id"]
    now = datetime.fromisoformat(scan["observed_at"])
    view = publish_overview(store, experiment_id, path, scheduler_receipt=receipt, now=now)
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert read_overview(path, now=now) == view
    assert view["weekly"] == {"status": "pending", "next_due_at": "2025-08-04T04:00:00+00:00", "reports": []}
    assert view["scan"]["counts"]["BUY"] == 1 and view["monitor"] is None
    assert view["scheduler"]["action"] == "scan" and view["accounts"]["control"]["counts"]["pending"] == 1
    assert view["accounts"]["candidate"]["snapshot_id"] == scan["arms"]["candidate"]["snapshot_id"]
    assert "/private" not in path.read_text() and "secret" not in path.read_text()

    now = datetime.fromisoformat("2025-08-04T04:00:00+00:00")
    assert publish_due_week(store, experiment_id, store.root / "weekly-mra", now=now)
    view = publish_overview(store, experiment_id, path, scheduler_receipt=receipt, now=now)
    weekly = view["weekly"]
    one, = weekly["reports"]
    assert weekly["status"] == "published" and weekly["next_due_at"] == "2025-08-11T04:00:00+00:00"
    assert one["period"]["week_start"] == "2025-07-28" and one["observation"]["qualified_paired_session_dates"] == []
    assert one["accounts"]["candidate"]["closed_count"] == 0
    assert one["accounts"]["candidate"]["net_pnl_usd"] is None
    assert one["accounts"]["candidate"]["max_drawdown"] is None
    assert one["accounts"]["candidate"]["adjustments"] == []
    assert one["accounts"]["control"]["candidates_observed"] == 1 and one["accounts"]["control"]["opened_count"] == 0
    assert "summary_markdown" not in path.read_text() and "qualifying_cycle_ids" not in path.read_text()

    archive = store.root / "weekly-mra" / "week-2025-07-28.json"
    archive.write_text("[]")
    view = publish_overview(store, experiment_id, path, scheduler_receipt=receipt, now=now)
    assert view["weekly"] == {"status": "unavailable", "next_due_at": "2025-08-04T04:00:00+00:00", "reports": []}
    assert view["scan"]["status"] == "completed"


def test_week_overview_shares_review_and_adjustment_without_execution_evidence(study, monkeypatch):
    store, manifest, _, path, receipt, clock = study
    experiment_id = manifest["experiment_id"]
    tape = [bar(low=185.6, high=187.2, close=186.9) | {"open": 186},
            bar(minute="13:35", low=186.7, high=188, close=187.5) | {"open": 187},
            bar(minute="13:40", low=187, high=188, close=187.6) | {"open": 187.2},
            bar(minute="13:45", low=184, high=187, close=185) | {"open": 185}]
    for n, stamp in enumerate(("13:35:10", "13:40:00", "13:45:10", "13:50:10"), start=1):
        clock[0] = f"2025-08-04T{stamp}+00:00"
        monkeypatch.setattr("multiedge.intraday.fetch_yahoo_intraday", lambda *a, **k: quotes(*tape[:n]))
        run_forward(store, experiment_id, "monitor")

    now = datetime.fromisoformat("2025-08-11T04:00:00+00:00")
    assert publish_due_week(store, experiment_id, store.root / "weekly-mra", now=now)
    assert publish_due_week(store, experiment_id, store.root / "weekly-mra", now=now)
    view = publish_overview(store, experiment_id, path, scheduler_receipt=receipt, now=now)
    week = view["weekly"]["reports"][0]
    assert week["period"]["week_start"] == "2025-08-04"
    for arm, pnl in (("control", -348.74), ("candidate", -95.84)):
        account = week["accounts"][arm]
        assert account["net_pnl_usd"] == pytest.approx(pnl, abs=0.01)
        assert account["max_drawdown"] < 0
        assert account["category_counts"]["followed_loss"] == 1
        draft, = account["adjustments"]
        assert set(draft) == {"category", "issue", "proposal", "validation", "sample_size"}
        assert draft["category"] == "followed_loss" and draft["sample_size"] == 1
    assert "trade_ids" not in path.read_text() and "scope" not in path.read_text().replace("period_scope", "")


def test_cycle_counts_reject_a_snapshot_from_the_other_arm(study):
    store, manifest, scan, path, receipt, clock = study
    forged = {key: value for key, value in scan.items() if key != "cycle_id"}
    clock[0] = "2025-08-01T22:15:00+00:00"
    forged["observed_at"] = clock[0]
    forged["arms"]["candidate"]["snapshot_id"] = scan["arms"]["control"]["snapshot_id"]
    identifier = digest(forged)
    store._save("forward_cycle", identifier, {"cycle_id": identifier, **forged})
    view = publish_overview(store, manifest["experiment_id"], path, scheduler_receipt=receipt,
                            now=datetime.fromisoformat(clock[0]))
    assert view["accounts"]["candidate"]["snapshot_id"] is None
    assert view["accounts"]["candidate"]["counts"]["pending"] is None
    assert view["accounts"]["control"]["counts"]["pending"] == 1
    with pytest.raises(ValueError, match="试验或发布时间"):
        publish_overview(store, manifest["experiment_id"], path, scheduler_receipt={"experiment_id": "foreign"})


def test_reader_bounds_and_sanitizes_untrusted_publication(tmp_path, study):
    store, manifest, _, path, receipt, _ = study
    assert read_overview(None) == {"status": "unavailable", "reason": "not_configured"}
    assert read_overview(path) == {"status": "unavailable", "reason": "snapshot_missing"}
    now = datetime.now(timezone.utc)
    view = publish_overview(store, manifest["experiment_id"], path, scheduler_receipt=receipt, now=now)
    assert read_overview(path, now=now + STALE_AFTER + timedelta(seconds=1))["status"] == "stale"
    assert read_overview(path, now=now - timedelta(minutes=2))["status"] == "unavailable"
    for body in ("{", "x" * (MAX_BYTES + 1), json.dumps({**view, "private_path": "/secret"}),
                 json.dumps({**view, "accounts": {**view["accounts"], "candidate": {"nested": "secret"}}})):
        path.write_text(body)
        assert read_overview(path) == {"status": "unavailable", "reason": "invalid_snapshot"}

    link = tmp_path / "link.json"
    link.symlink_to(path)
    assert read_overview(link)["status"] == "unavailable"
    fifo = tmp_path / "named-pipe"
    os.mkfifo(fifo)
    assert read_overview(fifo) == {"status": "unavailable", "reason": "invalid_snapshot"}


def test_http_get_reads_fixed_file_without_database_access(tmp_path, study, monkeypatch):
    store, manifest, _, path, receipt, _ = study
    data = publish_overview(store, manifest["experiment_id"], path, scheduler_receipt=receipt)
    handler = make_handler(state_dir=tmp_path / "unrelated-v2-state", forward_overview_file=path)

    def forbidden_database(*args, **kwargs):
        pytest.fail("GET of independent published overview accessed a database")

    monkeypatch.setattr(ResearchStore, "_db", forbidden_database)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    endpoint = f"http://127.0.0.1:{server.server_port}/api/forward-overview"
    try:
        with urllib.request.urlopen(endpoint) as response:
            assert response.headers["Cache-Control"] == "no-store"
            assert json.load(response) == data
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(endpoint + "?file=/private/raw-ledger")
        assert err.value.code == 400 and "raw-ledger" not in err.value.read().decode()
        request = urllib.request.Request(endpoint, data=b"{}", headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(request)
        assert err.value.code == 404
        for field in ("portfolio_policy", "review_policy", "registration_at"):
            request = urllib.request.Request(endpoint.replace("forward-overview", "paper"),
                                             data=json.dumps({field: None}).encode(), headers={"Content-Type": "application/json"})
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(request)
            assert err.value.code == 400 and "独立运行入口" in json.load(err.value)["error"]
        path.unlink()
        with urllib.request.urlopen(endpoint) as response:
            assert json.load(response) == {"status": "unavailable", "reason": "snapshot_missing"}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
