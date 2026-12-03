"""Independent, daily first-retest observations; no ledger or execution imports."""
import argparse
import copy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
from pathlib import Path
import tempfile

import pandas as pd

from .engine import analyze
from .forward_calendar import calendar_verified, scan_cutoff
from .indicators import atr, swing_pivots
from .market import fetch_yahoo_daily
from .scan_status import NY, session_info
from .structure_v2 import build_entry_plan


PROTECTED = (Path('/var/lib/multiedge'), Path('/var/lib/multiedge-forward'), Path('/var/lib/multiedge-forward-web'))


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def identity(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()[:24]


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.watch-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(encoded(value) + '\n')
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def validate_root(root):
    root = Path(root).resolve()
    if any(root == p or p in root.parents for p in PROTECTED) or (root / 'research.sqlite3').exists():
        raise ValueError('观察目录不能使用现有Paper账本或生产目录')
    return root


def validate_config(config):
    required = {'watch_id': 'ant-watch-only-v1', 'schema_version': 1, 'ticker': 'ANT', 'cik': '0002130357', 'listing_date': '2026-11-19',
                'mode': 'watch_only', 'trade_enabled': False, 'policy_version': 'v2_daily_first_retest_observation_v1',
                'minimum_net_rr': 3, 'fee_bps': 5, 'slippage_bps': 5, 'first_retest_max_sessions': 10}
    if any(config.get(k) != v for k, v in required.items()) or config.get('trade_enabled') is not False:
        raise ValueError('本程序仅支持冻结的ANT只观察政策，不能启用交易或静默改规则')


def register(root, source, *, now=None):
    root = validate_root(root)
    proposed = json.loads(Path(source).read_text())
    validate_config(proposed)
    root.mkdir(parents=True, exist_ok=True)
    with (root / 'watch.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / 'config.json'
        if path.exists():
            old = json.loads(path.read_text())
            if {k: v for k, v in old.items() if k != 'registered_at'} != proposed:
                raise ValueError('已有观察登记不可覆盖，请创建新版本')
            return old
        proposed['registered_at'] = (now or datetime.now(timezone.utc)).isoformat()
        write_json(path, proposed)
        (root / 'alerts').mkdir(exist_ok=True)
        return proposed


def load_frames(root, config, as_of):
    cache = root / 'data/yahoo'
    stock = fetch_yahoo_daily(config['ticker'], '2022-01-01', as_of, cache, require_end=True)
    raw = json.loads((cache / 'raw' / (stock.attrs['raw_sha256'] + '.json')).read_text())
    meta = raw['chart']['result'][0]['meta']
    if 'anthropic' not in (meta.get('longName', '') + ' ' + meta.get('shortName', '')).lower() or meta.get('currency') != 'USD':
        raise ValueError('ANT证券身份未匹配Anthropic/USD，暂停观察')
    if str(stock.index[0].date()) != config['listing_date'] or pd.Timestamp(config['seed']['breakout_date']) not in stock.index:
        raise ValueError('ANT上市历史被截短，不能核验首次回踩')
    benchmark = fetch_yahoo_daily('SPX', '2022-01-01', as_of, cache, require_end=True)
    return stock, benchmark


def validate_prices(stock, benchmark, as_of):
    for frame in (stock, benchmark):
        if (frame.empty or not isinstance(frame.index, pd.DatetimeIndex) or not frame.index.is_monotonic_increasing
                or not frame.index.is_unique or str(frame.index[-1].date()) != as_of):
            raise ValueError('完整行情未覆盖应检查交易日，或包含重复/未来日期')
        for o, h, low, close, volume in frame[['Open', 'High', 'Low', 'Close', 'Volume']].itertuples(index=False, name=None):
            if (not all(math.isfinite(x) for x in (o, h, low, close, volume)) or min(o, h, low, close) <= 0
                    or h < max(o, close) or low > min(o, close) or volume < 0 or not float(volume).is_integer()):
                raise ValueError('观察源包含非法OHLCV')
    expected = benchmark.loc[stock.index[0]:].index
    if not expected.equals(stock.index):
        raise ValueError('ANT与大盘交易日缺口或日期不一致')
    if stock.attrs.get('events', {}).get('splits'):
        raise ValueError('观察期间存在拆股，结构价位须另行核验')


def volume_baseline(stock, breakout):
    dates = [d for d in stock.loc[:breakout].index[:-1] if d != stock.index[0]
             and session_info(d.date())['is_session'] and not session_info(d.date())['early_close']][-20:]
    return (float(stock.loc[dates].Volume.mean()) if dates else None), len(dates)


def seed_episode(config, stock):
    seed = config['seed']
    base, count = volume_baseline(stock, seed['breakout_date'])
    return {'episode_id': identity({'watch': config['watch_id'], 'seed': seed}), **seed,
            'volume_baseline': base, 'baseline_sessions': count, 'origin': 'registered_research_reference'}


def new_episode(config, frame):
    if len(frame) < 21:
        return None
    last = frame.iloc[-1]
    level = float(frame.High.iloc[-11:-1].max())
    day = str(frame.index[-1].date())
    base, count = volume_baseline(frame, day)
    if (count < 20 or last.Close <= level or frame.Close.iloc[-2] > level or last.Close <= last.Open
            or last.Volume < 1.5 * base):
        return None
    tolerance = .1 * float(atr(frame, 14).iloc[-1])
    return {'episode_id': identity({'watch': config['watch_id'], 'breakout': day, 'level': level}),
            'breakout_date': day, 'lower': level, 'upper': level + tolerance, 'breakout_low': float(last.Low),
            'volume_baseline': base, 'baseline_sessions': count, 'origin': 'ten_session_breakout'}


def net_rr(price, stop, target, config):
    fee, slip = config['fee_bps'] / 10000, config['slippage_bps'] / 10000
    entry = price * (1 + slip) * (1 + fee)
    risk = entry - stop * (1 - slip) * (1 - fee)
    reward = target * (1 - slip) * (1 - fee) - entry
    return reward / risk if risk > 0 and reward > 0 else None


def evaluate(config, previous, stock, benchmark, now):
    validate_config(config)
    if now.utcoffset() is None or not calendar_verified(now.astimezone(NY).date()):
        raise ValueError('时间或交易日历未核验')
    as_of = scan_cutoff(now).isoformat()
    validate_prices(stock, benchmark, as_of)
    state = copy.deepcopy(previous)
    config_hash = identity(config)
    if state.get('config_hash', config_hash) != config_hash:
        raise ValueError('观察政策或配置不可中途改写，请保留历史并登记新版本')
    state['config_hash'] = config_hash
    bootstrap = not state.get('last_evaluated_as_of')
    state.setdefault('notify_after_session', as_of)
    state.setdefault('episodes', [seed_episode(config, stock)])
    state.setdefault('alert_ids', [])
    prior_day = state.get('last_evaluated_as_of', config['seed']['breakout_date'])
    if prior_day > as_of:
        raise ValueError('观察不能向过去推进')
    for stamp in stock.index:
        day = str(stamp.date())
        if day <= prior_day:
            continue
        bar = stock.loc[stamp]
        for episode in state['episodes']:
            if day <= episode['breakout_date']:
                continue
            age = len(stock.loc[episode['breakout_date']:day]) - 1
            episode['age_sessions'] = age
            if age > config['first_retest_max_sessions']:
                episode.setdefault('expired_at', day)
                continue
            if episode.get('invalidated_at'):
                continue
            if bar.Low <= episode['upper'] and not episode.get('first_touch_date'):
                base = episode['volume_baseline']
                episode.update(first_touch_date=day, first_touch_close=float(bar.Close),
                               first_touch_volume_ratio=float(bar.Volume / base) if base else None,
                               volume_contracted=bool(bar.Volume <= base) if base and episode['baseline_sessions'] >= 20 else None,
                               source_raw_sha256=stock.attrs.get('raw_sha256'))
            if bar.Close < episode['lower']:
                episode.setdefault('invalidated_at', day)
        episode = new_episode(config, stock.loc[:day])
        if episode and not any(e['episode_id'] == episode['episode_id'] for e in state['episodes']):
            state['episodes'].append(episode)
    close = float(stock.Close.iloc[-1])
    relevant = [e for e in state['episodes'] if not e.get('expired_at') and not e.get('invalidated_at')]
    touches = [e for e in relevant if e.get('first_touch_date') == as_of]
    episode = (touches or relevant or state['episodes'])[-1]
    strategy, plan = {'status': 'insufficient_history', 'sessions': len(stock), 'minimum_sessions': 60}, None
    if len(stock) >= 60:
        report = analyze(stock, benchmark, config['ticker'], as_of).to_dict()
        highs, _ = swing_pivots(stock, 3)
        ceilings = [float(stock.High.iloc[i]) for i in highs if stock.High.iloc[i] > close and i >= len(stock) - 61]
        target_ref = config['seed']['target_reference']
        if target_ref > close:
            ceilings.append(target_ref)
        if report.get('target') is not None and ceilings:
            report['target'] = min(report['target'], min(ceilings))
        plan = build_entry_plan(report, stock, source_as_of=as_of, observed_at=now.isoformat(), source_run_id=config['watch_id'])
        strategy = {'status': report['verdict'], 'sessions': len(stock), 'checklist': report['checklist'],
                    'plan_reason': plan['reason']}
    reference = {'kind': 'unconfirmed_reference_upper_bound', 'stop_reference': config['seed']['breakout_low'],
                 'target_reference': config['seed']['target_reference'], 'is_trade_plan': False,
                 'net_rr': net_rr(close, config['seed']['breakout_low'], config['seed']['target_reference'], config)}
    if plan is not None:
        reference = {'kind': 'v2_structure_plan', 'is_trade_plan': False, **plan['risk_plan']}
    checks = {'first_touch_this_session': episode.get('first_touch_date') == as_of,
              'setup_active': not episode.get('expired_at') and not episode.get('invalidated_at'),
              'volume_contracted': episode.get('volume_contracted'),
              'source_reclaimed': close >= episode['lower'],
              'v2_signal_buy': strategy['status'] == 'BUY' if len(stock) >= 60 else None,
              'structure_and_net_rr': bool(plan['eligible'] and plan['risk_plan'].get('reference_net_rr', 0) >= config['minimum_net_rr']) if plan else None}
    ready = all(checks.values())
    alert_id = identity({'watch': config['watch_id'], 'episode': episode['episode_id'], 'touch': episode.get('first_touch_date')})
    result = {'watch_id': config['watch_id'], 'ticker': config['ticker'], 'company': config['company'],
              'mode': 'watch_only', 'trade_enabled': False, 'observed_at': now.isoformat(), 'as_of': as_of,
              'status': 'ready' if ready else 'waiting_history' if len(stock) < 60 else 'waiting_conditions',
              'close': close, 'strategy': strategy, 'checks': checks, 'episode': episode, 'risk': reference,
              'notify_after_session': state['notify_after_session'], 'bootstrap': bootstrap,
              'source_hashes': {t: {k: f.attrs.get(k) for k in ('raw_sha256', 'csv_sha256')} for t, f in (('ANT', stock), ('SPX', benchmark))},
              'pending_execution_confirmation': '仅日线观察筛选；未执行5分钟确认，不是买入指令或成交'}
    alerts = []
    if ready and not bootstrap and as_of > state['notify_after_session'] and alert_id not in state['alert_ids']:
        alerts.append({**result, 'alert_id': alert_id, 'alert_type': 'daily_watch_conditions_met'})
        state['alert_ids'].append(alert_id)
    state['last_evaluated_as_of'] = as_of
    return result, state, alerts


def check(root, *, now=None):
    root = validate_root(root)
    config = json.loads((root / 'config.json').read_text())
    validate_config(config)
    now = now or datetime.now(timezone.utc)
    with (root / 'watch.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state_path = root / 'state.json'
        state = json.loads(state_path.read_text()) if state_path.exists() else {}
        try:
            if now.utcoffset() is None:
                raise ValueError('检查时间必须带时区')
            if not calendar_verified(now.astimezone(NY).date()):
                raise ValueError('交易日历未核验，暂停观察')
            if state.get('config_hash', identity(config)) != identity(config):
                raise ValueError('观察政策或配置不可中途改写，请创建新版本')
            as_of = scan_cutoff(now).isoformat()
            if state.get('last_evaluated_as_of') == as_of:
                return {'status': 'already_checked', 'as_of': as_of, 'trade_enabled': False}
            stock, benchmark = load_frames(root, config, as_of)
            result, updated, alerts = evaluate(config, state, stock, benchmark, now)
            for alert in alerts:
                target = root / 'alerts' / (alert['alert_id'] + '.json')
                if not target.exists():
                    write_json(target, alert)
            write_json(state_path, updated)
        except (ValueError, OSError, RuntimeError, KeyError) as error:
            result = {'watch_id': config['watch_id'], 'ticker': config['ticker'], 'mode': 'watch_only', 'trade_enabled': False,
                      'observed_at': now.isoformat(), 'status': 'data_error', 'error': str(error),
                      'last_good_as_of': state.get('last_evaluated_as_of')}
        name = now.strftime('%Y%m%dT%H%M%S%fZ') + '-' + identity(result) + '.json'
        write_json(root / 'observations' / name, result)
        write_json(root / 'latest.json', result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('register', 'check', 'status'))
    parser.add_argument('--state-dir', type=Path, required=True)
    parser.add_argument('--config', type=Path)
    args = parser.parse_args()
    if args.command == 'register':
        if args.config is None:
            parser.error('register requires --config')
        result = register(args.state_dir, args.config)
    elif args.command == 'check':
        result = check(args.state_dir)
    else:
        result = json.loads((validate_root(args.state_dir) / 'latest.json').read_text())
    print(encoded(result))
    if result.get('status') == 'data_error':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
