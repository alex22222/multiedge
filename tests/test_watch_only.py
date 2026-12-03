"""A first-retest observer never opens an account or creates an order."""
import copy
from datetime import datetime
import json
from pathlib import Path

import pandas as pd
import pytest

from multiedge.watch_only import check, evaluate, load_frames, register


CONFIG = Path(__file__).resolve().parents[1] / 'watchlists/ANT.json'


def frames(end='2026-12-03', count=180):
    dates = pd.bdate_range(end=end, periods=count)
    dates = dates[~dates.strftime('%Y-%m-%d').isin(['2026-11-26'])]
    price = pd.DataFrame({'Open': 100., 'High': 101., 'Low': 99., 'Close': 100., 'Volume': 1000}, index=dates)
    price.loc['2026-11-30'] = [98., 109., 96., 106., 2000]
    if '2026-12-01' in price.index:
        price.loc['2026-12-01'] = [105., 108., 102., 107., 800]
    if '2026-12-02' in price.index:
        price.loc['2026-12-02'] = [107., 109., 104., 108., 800]
    if '2026-12-03' in price.index:
        price.loc['2026-12-03'] = [96., 100., 95., 99., 600]
    price.attrs = {'raw_sha256': 'a' * 64, 'csv_sha256': 'b' * 64, 'events': {'splits': []}}
    benchmark = price.copy()
    benchmark.attrs = {'raw_sha256': 'c' * 64, 'csv_sha256': 'd' * 64}
    return price, benchmark


def watch(tmp_path):
    root = tmp_path / 'watch'
    config = register(root, CONFIG, now=datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    return root, config


def ready(monkeypatch):
    monkeypatch.setattr('multiedge.watch_only.analyze', lambda *a, **k: type('Report', (), {'to_dict': lambda self: {
        'verdict': 'BUY', 'close': 99., 'target': 120., 'pullback_age': 1, 'checklist': [],
        'edges': {}, 'structural_mature': ['ma_zone', 'sr_flip']}})())
    monkeypatch.setattr('multiedge.watch_only.build_entry_plan', lambda *a, **k: {
        'eligible': True, 'reason': 'entry_plan_ready', 'risk_plan': {'stop': 94., 'target': 120., 'reference_net_rr': 3.5}})


def test_registration_is_watch_only_and_idempotent_without_a_paper_database(tmp_path):
    root, config = watch(tmp_path)
    assert config['trade_enabled'] is False and config['mode'] == 'watch_only'
    assert register(root, CONFIG) == config
    assert not list(tmp_path.rglob('*.sqlite3'))


def test_existing_paper_directory_and_trade_capable_config_are_rejected(tmp_path):
    (tmp_path / 'research.sqlite3').write_bytes(b'protected-history')
    with pytest.raises(ValueError, match='Paper|账本'):
        register(tmp_path, CONFIG)
    bad = json.loads(CONFIG.read_text()); bad['trade_enabled'] = True
    path = tmp_path / 'bad.json'; path.write_text(json.dumps(bad))
    with pytest.raises(ValueError, match='只观察'):
        register(tmp_path / 'watch', path)


def test_bootstrap_records_historical_first_touch_but_never_alerts(tmp_path, monkeypatch):
    root, config = watch(tmp_path); ready(monkeypatch)
    price, benchmark = frames()
    result, state, alerts = evaluate(config, {}, price, benchmark, datetime.fromisoformat('2026-12-03T23:50:00+00:00'))
    assert not alerts and state['notify_after_session'] == '2026-12-03'
    assert any(e.get('first_touch_date') == '2026-12-03' for e in state['episodes'])
    assert result['trade_enabled'] is False


def test_new_first_touch_can_alert_once_but_never_relabel_a_second_touch(tmp_path, monkeypatch):
    root, config = watch(tmp_path); ready(monkeypatch)
    p0, b0 = frames('2026-12-02')
    _, state, _ = evaluate(config, {}, p0, b0, datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    price, benchmark = frames()
    result, advanced, alerts = evaluate(config, state, price, benchmark, datetime.fromisoformat('2026-12-03T23:50:00+00:00'))
    assert len(alerts) == 1 and result['status'] == 'ready'
    assert alerts[0]['mode'] == 'watch_only' and alerts[0]['trade_enabled'] is False
    _, _, repeated = evaluate(config, advanced, price, benchmark, datetime.fromisoformat('2026-12-04T00:15:00+00:00'))
    assert repeated == []
    price.loc[pd.Timestamp('2026-12-04')] = [98., 100., 95., 99., 500]
    benchmark = price.copy()
    _, next_state, second = evaluate(config, advanced, price, benchmark, datetime.fromisoformat('2026-12-04T23:50:00+00:00'))
    assert not second
    assert next_state['episodes'][0]['first_touch_date'] == '2026-12-03'


@pytest.mark.parametrize('failure', ['volume', 'rr', 'target', 'reclaim'])
def test_unmet_evidence_cannot_raise_a_ready_alert(tmp_path, monkeypatch, failure):
    root, config = watch(tmp_path); ready(monkeypatch)
    p0, b0 = frames('2026-12-02')
    _, state, _ = evaluate(config, {}, p0, b0, datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    price, benchmark = frames()
    if failure == 'volume': price.loc['2026-12-03', 'Volume'] = 5000
    if failure == 'reclaim': price.loc['2026-12-03', ['Open', 'Low', 'Close']] = [94., 93., 94.]
    if failure in ('rr', 'target'):
        monkeypatch.setattr('multiedge.watch_only.build_entry_plan', lambda *a, **k: {
            'eligible': False, 'reason': 'reference_rr_below_minimum' if failure == 'rr' else 'missing_target',
            'risk_plan': {'stop': 94., 'target': None if failure == 'target' else 100., 'reference_net_rr': 1.}})
    result, _, alerts = evaluate(config, state, price, benchmark, datetime.fromisoformat('2026-12-03T23:50:00+00:00'))
    assert not alerts and result['status'] != 'ready'


def test_ipo_history_stays_unknown_instead_of_buy_or_no(tmp_path):
    root, config = watch(tmp_path)
    price, benchmark = frames('2026-12-02', count=10)
    result, _, alerts = evaluate(config, {}, price, benchmark, datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    assert result['strategy']['status'] == 'insufficient_history' and not alerts
    assert result['checks']['v2_signal_buy'] is None and result['checks']['structure_and_net_rr'] is None


def test_partial_future_stale_and_missing_bars_fail_without_advancing_state(tmp_path):
    root, config = watch(tmp_path)
    price, benchmark = frames()
    for p, b in ((price, benchmark.iloc[:-1]), (price.drop(pd.Timestamp('2026-12-01')), benchmark)):
        with pytest.raises(ValueError):
            evaluate(config, {}, p, b, datetime.fromisoformat('2026-12-03T23:50:00+00:00'))
    with pytest.raises(ValueError):
        evaluate(config, {}, price, benchmark, datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    with pytest.raises(ValueError):
        evaluate(config, {}, price, benchmark, datetime.fromisoformat('2029-01-03T23:50:00+00:00'))


def test_failure_preserves_last_good_state_and_does_not_create_an_account(tmp_path, monkeypatch):
    root, config = watch(tmp_path)
    p, b = frames('2026-12-02', count=10)
    monkeypatch.setattr('multiedge.watch_only.load_frames', lambda *a: (p, b))
    first = check(root, now=datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    before = (root / 'state.json').read_bytes()
    def unavailable(*a): raise OSError('quote provider unavailable')
    monkeypatch.setattr('multiedge.watch_only.load_frames', unavailable)
    failure = check(root, now=datetime.fromisoformat('2026-12-03T23:50:00+00:00'))
    assert failure['status'] == 'data_error' and failure['last_good_as_of'] == '2026-12-02'
    assert (root / 'state.json').read_bytes() == before
    assert not list(root.rglob('*.sqlite3')) and not list((root / 'alerts').glob('*.json'))


def test_same_completed_session_does_not_fetch_again(tmp_path, monkeypatch):
    root, _ = watch(tmp_path)
    p, b = frames('2026-12-02', count=10)
    monkeypatch.setattr('multiedge.watch_only.load_frames', lambda *a: (p, b))
    check(root, now=datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    monkeypatch.setattr('multiedge.watch_only.load_frames', lambda *a: pytest.fail('duplicate fetch'))
    assert check(root, now=datetime.fromisoformat('2026-12-03T18:00:00+00:00'))['status'] == 'already_checked'


def test_failed_first_touch_cannot_become_a_ready_second_touch(tmp_path, monkeypatch):
    root, config = watch(tmp_path); ready(monkeypatch)
    p0, b0 = frames('2026-12-02')
    _, state, _ = evaluate(config, {}, p0, b0, datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    price, benchmark = frames()
    price.loc['2026-12-03', 'Volume'] = 5000
    _, state, alerts = evaluate(config, state, price, benchmark, datetime.fromisoformat('2026-12-03T23:50:00+00:00'))
    assert not alerts
    price.loc[pd.Timestamp('2026-12-04')] = [98., 100., 95., 99., 500]
    _, state, alerts = evaluate(config, state, price, price.copy(), datetime.fromisoformat('2026-12-04T23:50:00+00:00'))
    assert not alerts and state['episodes'][0]['first_touch_date'] == '2026-12-03'


def test_registered_policy_cannot_change_midstream(tmp_path, monkeypatch):
    root, config = watch(tmp_path)
    p, b = frames('2026-12-02', count=10)
    _, state, _ = evaluate(config, {}, p, b, datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    changed = copy.deepcopy(config); changed['seed']['lower'] = 93.
    with pytest.raises(ValueError, match='政策|配置'):
        evaluate(changed, state, p, b, datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    monkeypatch.setattr('multiedge.watch_only.load_frames', lambda *a: (p, b))
    check(root, now=datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    (root / 'config.json').write_text(json.dumps(changed))
    assert check(root, now=datetime.fromisoformat('2026-12-03T17:30:00+00:00'))['status'] == 'data_error'


def test_wrong_ant_company_is_rejected_before_loading_benchmark(tmp_path, monkeypatch):
    root, config = watch(tmp_path)
    p, _ = frames('2026-12-02', count=10)
    raw = {'chart': {'result': [{'meta': {'longName': 'Ant Group', 'currency': 'USD'}}]}}
    directory = root / 'data/yahoo/raw'; directory.mkdir(parents=True)
    (directory / ('a' * 64 + '.json')).write_text(json.dumps(raw))
    monkeypatch.setattr('multiedge.watch_only.fetch_yahoo_daily', lambda *a, **k: p)
    with pytest.raises(ValueError, match='证券身份'):
        load_frames(root, config, '2026-12-02')


def test_invalid_ohlcv_and_splits_do_not_create_alerts(tmp_path):
    root, config = watch(tmp_path)
    price, benchmark = frames()
    price.loc['2026-12-03', 'High'] = 90
    with pytest.raises(ValueError, match='OHLCV'):
        evaluate(config, {}, price, benchmark, datetime.fromisoformat('2026-12-03T23:50:00+00:00'))
    price.loc['2026-12-03', 'High'] = 100
    price.attrs['events']['splits'] = [{'date': '2026-12-03'}]
    with pytest.raises(ValueError, match='拆股'):
        evaluate(config, {}, price, benchmark, datetime.fromisoformat('2026-12-03T23:50:00+00:00'))


def test_truncated_ipo_start_is_rejected_even_when_the_last_date_is_current(tmp_path, monkeypatch):
    root, config = watch(tmp_path)
    price, _ = frames('2026-12-02', count=2)
    directory = root / 'data/yahoo/raw'; directory.mkdir(parents=True)
    (directory / ('a' * 64 + '.json')).write_text(json.dumps({'chart': {'result': [{'meta': {'longName': 'Anthropic, PBC', 'currency': 'USD'}}]}}))
    monkeypatch.setattr('multiedge.watch_only.fetch_yahoo_daily', lambda *a, **k: price)
    with pytest.raises(ValueError, match='上市|历史'):
        load_frames(root, config, '2026-12-02')


def test_exact_frozen_yahoo_anchor_counts_as_a_touch(tmp_path, monkeypatch):
    root, config = watch(tmp_path); ready(monkeypatch)
    p0, b0 = frames('2026-12-02')
    _, state, _ = evaluate(config, {}, p0, b0, datetime.fromisoformat('2026-12-03T17:00:00+00:00'))
    price, benchmark = frames()
    price.loc['2026-12-03', 'Low'] = 95.66000366210938  # Original 11/30 Yahoo Low, shown as $95.66.
    _, state, _ = evaluate(config, state, price, benchmark, datetime.fromisoformat('2026-12-03T23:50:00+00:00'))
    assert state['episodes'][0]['first_touch_date'] == '2026-12-03'
