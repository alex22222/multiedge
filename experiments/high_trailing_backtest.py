"""Offline, daily-bar study of targetless BUYs; never touches Paper accounts."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import pandas as pd

from multiedge.engine import analyze
from multiedge.structure_v2 import build_entry_plan, build_stop_update, POLICY_VERSION

START, SIGNAL_END, END = '2026-01-01', '2026-10-30', '2026-11-25'
FEE = SLIP = .0005
SUFFIX = '_2023-06-01_2026-11-25'


def load_snapshot(root, ticker):
    base = root / (ticker + SUFFIX)
    meta = json.loads(Path(str(base) + '.meta.json').read_text())
    csv = Path(str(base) + '.csv').read_bytes()
    raw = (root / 'raw' / (meta['raw_sha256'] + '.json')).read_bytes()
    if hashlib.sha256(csv).hexdigest() != meta['csv_sha256'] or hashlib.sha256(raw).hexdigest() != meta['raw_sha256']:
        raise ValueError('snapshot hash mismatch')
    if meta['ticker'] != ticker or meta['request_end'] != END:
        raise ValueError('snapshot identity mismatch')
    frame = pd.read_csv(Path(str(base) + '.csv'), parse_dates=['Date']).set_index('Date')
    if not frame.index.is_monotonic_increasing or not frame.index.is_unique:
        raise ValueError('duplicate or unordered dates')
    if meta['events']['splits']:
        raise ValueError('split within snapshot; point-in-time price history not established')
    return frame, meta


def validate_coverage(frame, spx):
    history_start = f'{int(START[:4]) - 1}-01-01'
    expected = spx.loc[history_start:END].index
    missing = expected.difference(frame.index)
    if len(missing):
        raise ValueError(f'missing {len(missing)} benchmark sessions since {history_start}')
    if not frame.index[-1] == spx.index[-1]:
        raise ValueError('latest session mismatch')


def near_high(frame, i):
    return i >= 251 and float(frame.Close.iloc[i]) >= .95 * float(frame.High.iloc[i - 251:i + 1].max())


def replay(frame, meta, signal_index, plan, trailing):
    """D+1 daily reclaim; D+2 open entry. Stop updates effective next session."""
    confirm = frame.iloc[signal_index + 1]
    risk = plan['risk_plan']
    if confirm.Low > risk['retest_ceiling'] or confirm.Close < risk['confirmation_close']:
        return None, 'no_daily_retest_reclaim'
    entry_index = signal_index + 2
    raw = float(frame.Open.iloc[entry_index])
    entry = raw * (1 + SLIP)
    if raw <= risk['stop'] or raw < risk['support_band'][0] or entry > risk['maximum_entry_price']:
        return None, 'opening_outside_entry_band'
    initial = risk['stop']
    entry_cost = entry * (1 + FEE)
    risk_net = entry_cost - initial * (1 - SLIP) * (1 - FEE)
    if risk_net <= 0:
        return None, 'nonpositive_risk'
    stop = initial
    entry_day = frame.index[entry_index].date().isoformat()
    dividends = {x['date']: x['amount'] for x in meta['events']['dividends']}
    cash = 0.0
    updates = []
    for i in range(entry_index, len(frame)):
        day = frame.index[i].date().isoformat()
        if day > END:
            break
        bar = frame.iloc[i]
        if i > entry_index:
            cash += dividends.get(day, 0)
        if float(bar.Open) <= stop or float(bar.Low) <= stop:
            raw_exit = min(float(bar.Open), stop)
            exit_price = raw_exit * (1 - SLIP)
            proceeds = exit_price * (1 - FEE) + cash
            return {'entry_date': entry_day, 'entry_price': entry, 'initial_stop': initial,
                    'exit_date': day, 'exit_price': exit_price, 'exit_reason': 'stop',
                    'dividends': cash, 'net_r': (proceeds - entry_cost) / risk_net,
                    'net_return': (proceeds - entry_cost) / entry_cost, 'updates': updates}, None
        if trailing:
            holding = {'ticker': meta['ticker'], 'source_signal_id': 'offline', 'entry_date': entry_day,
                       'stop': stop, 'risk_plan': {'strategy_version': POLICY_VERSION}}
            source = frame.iloc[:i + 1].copy()
            source.attrs['splits'] = []
            stamp = datetime.combine(frame.index[i].date(), datetime.min.time(), tzinfo=timezone.utc).replace(hour=23, minute=59)
            update = build_stop_update(holding, source, source_as_of=day, observed_at=stamp,
                                       enabled_at='2023-01-01T00:00:00+00:00')
            if update['new_stop'] > stop:
                stop = update['new_stop']
                updates.append({'observed': day, 'effective_next_session': True, 'stop': stop})
    exit_price = float(frame.loc[:END].Close.iloc[-1]) * (1 - SLIP)
    proceeds = exit_price * (1 - FEE) + cash
    return {'entry_date': entry_day, 'entry_price': entry, 'initial_stop': initial,
            'exit_date': frame.loc[:END].index[-1].date().isoformat(), 'exit_price': exit_price, 'exit_reason': 'end_mark',
            'dividends': cash, 'net_r': (proceeds - entry_cost) / risk_net,
            'net_return': (proceeds - entry_cost) / entry_cost, 'updates': updates}, None


def summarize(trades, arm):
    rows = [t[arm] for t in trades]
    closed = [r for r in rows if r['exit_reason'] == 'stop']
    vals = [r['net_r'] for r in rows]
    return {'entries': len(rows), 'closed_stops': len(closed), 'end_marks': len(rows) - len(closed),
            'mean_r': sum(vals) / len(vals) if vals else None,
            'median_r': float(pd.Series(vals).median()) if vals else None,
            'win_fraction': sum(x > 0 for x in vals) / len(vals) if vals else None,
            'sum_r_not_portfolio_return': sum(vals),
            'mean_trade_return': sum(r['net_return'] for r in rows) / len(rows) if rows else None}


def run(root):
    spx, spx_meta = load_snapshot(root, 'SPX')
    if spx.index[-1].date().isoformat() != END:
        raise ValueError('benchmark does not reach study end')
    names = sorted(p.name[:-len(SUFFIX + '.meta.json')] for p in root.glob('*' + SUFFIX + '.meta.json') if not p.name.startswith('SPX_'))
    exclusions, counters, trades, manifests = {}, Counter(), [], {}
    for ticker in names:
        try:
            frame, meta = load_snapshot(root, ticker)
            validate_coverage(frame, spx)
        except (ValueError, OSError, KeyError) as error:
            exclusions[ticker] = str(error)
            continue
        manifests[ticker] = {'csv_sha256': meta['csv_sha256'], 'raw_sha256': meta['raw_sha256'], 'retrieved_at': meta['retrieved_at']}
        blocked_until = None
        for i, date in enumerate(frame.index):
            day = date.date().isoformat()
            if day < START or day > SIGNAL_END or (blocked_until and day <= blocked_until):
                continue
            if i < 251 or i + 2 >= len(frame):
                continue
            counters['evaluated_stock_days'] += 1
            if not near_high(frame, i):
                continue
            counters['near_high_stock_days'] += 1
            report = analyze(frame.iloc[:i + 1], spx.loc[:day], ticker, day).to_dict()
            if report['verdict'] != 'BUY' or report['target'] is not None:
                continue
            counters['buy_without_target'] += 1
            plan = build_entry_plan(report, frame.iloc[:i + 1], source_as_of=day,
                                    observed_at=day + 'T23:59:00+00:00')
            if plan['reason'] != 'missing_target':
                counters['rejected_' + plan['reason']] += 1
                continue
            counters['structure_eligible'] += 1
            fixed, reason = replay(frame, meta, i, plan, False)
            if reason:
                counters[reason] += 1
                continue
            moving, other_reason = replay(frame, meta, i, plan, True)
            assert other_reason is None
            trades.append({'ticker': ticker, 'signal_date': day, 'signal_close': report['close'],
                           'confirm_date': frame.index[i + 1].date().isoformat(),
                           'fixed_stop': fixed, 'trailing': moving})
            blocked_until = max(fixed['exit_date'], moving['exit_date'])
        print(f'{ticker}: candidates={counters["buy_without_target"]} paired_trades={len(trades)}', flush=True)
    return {'period': {'signal_start': START, 'signal_end': SIGNAL_END, 'mark_end': END},
            'cost_bps_each_side': {'fee': 5, 'slippage': 5},
            'benchmark': {'csv_sha256': spx_meta['csv_sha256'], 'raw_sha256': spx_meta['raw_sha256'], 'retrieved_at': spx_meta['retrieved_at']},
            'universe_count': len(names), 'included_count': len(manifests), 'exclusions': exclusions,
            'source_manifest': manifests, 'counters': dict(counters), 'trades': trades,
            'summary': {'fixed_stop': summarize(trades, 'fixed_stop'), 'trailing': summarize(trades, 'trailing')}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--signal-start', default=START)
    parser.add_argument('--signal-end', default=SIGNAL_END)
    parser.add_argument('--data', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    START, SIGNAL_END = args.signal_start, args.signal_end
    if not START <= SIGNAL_END < END:
        parser.error('signal dates must be ordered and precede the end of the snapshot')
    result = run(args.data)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n')
    print(json.dumps({'counters': result['counters'], 'summary': result['summary']}, ensure_ascii=False))
