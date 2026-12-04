"""Check timing and accounting in the isolated daily-bar research replay."""
import pandas as pd
import pytest

from experiments.high_trailing_backtest import near_high, replay


def sample():
    frame = pd.DataFrame({'Open': [100., 100., 101., 103., 104.],
                          'High': [102., 103., 104., 105., 105.],
                          'Low': [99., 98., 100., 103., 99.],
                          'Close': [100., 102., 103., 104., 100.],
                          'Volume': [1000] * 5},
                         index=pd.date_range('2026-01-01', periods=5))
    risk = {'stop': 95., 'support_band': [97., 101.], 'retest_ceiling': 99.,
            'confirmation_close': 101., 'maximum_entry_price': 105.}
    return frame, {'ticker': 'ABC', 'events': {'dividends': [{'date': '2026-01-05', 'amount': 2.}]}}, {'risk_plan': risk}


def test_confirmed_day_enters_next_open_and_raised_stop_is_future_only(monkeypatch):
    frame, meta, plan = sample()
    def update(position, data, **kwargs):
        # Entry day low was 100; a same-day activation would incorrectly exit.
        return {'new_stop': max(position['stop'], 102.)}
    monkeypatch.setattr('experiments.high_trailing_backtest.build_stop_update', update)
    result, reason = replay(frame, meta, 0, plan, True)
    assert reason is None
    assert result['entry_date'] == '2026-01-03'
    assert result['exit_date'] == '2026-01-05'
    assert result['exit_reason'] == 'stop'
    assert result['dividends'] == 2
    assert result['exit_price'] == pytest.approx(102 * (1 - .0005))


def test_retest_needs_both_touch_and_close_and_opening_cannot_gap_below_support():
    frame, meta, plan = sample()
    frame.iloc[1, frame.columns.get_loc('Close')] = 100
    assert replay(frame, meta, 0, plan, False) == (None, 'no_daily_retest_reclaim')
    frame.iloc[1, frame.columns.get_loc('Close')] = 102
    frame.iloc[2, frame.columns.get_loc('Open')] = 96
    assert replay(frame, meta, 0, plan, False) == (None, 'opening_outside_entry_band')


def test_gap_exit_uses_open_and_entry_day_dividend_is_not_credited():
    frame, meta, plan = sample()
    meta['events']['dividends'] = [{'date': '2026-01-03', 'amount': 9.}, {'date': '2026-01-04', 'amount': 2.}]
    frame.iloc[3, frame.columns.get_loc('Open')] = 90.
    frame.iloc[3, frame.columns.get_loc('Low')] = 89.
    result, reason = replay(frame, meta, 0, plan, False)
    assert reason is None and result['exit_date'] == '2026-01-04'
    assert result['exit_price'] == pytest.approx(90 * (1 - .0005))
    assert result['dividends'] == 2.
    assert result['net_r'] < -1


def test_open_position_is_marked_not_claimed_as_a_stop_exit():
    frame, meta, plan = sample()
    result, reason = replay(frame, meta, 0, plan, False)
    assert reason is None and result['exit_reason'] == 'end_mark'
    assert result['exit_date'] == '2026-01-05'
    assert result['dividends'] == 2.


def test_high_filter_only_uses_252_bars_through_signal():
    frame = pd.DataFrame({'High': [100.] * 252 + [1000.], 'Close': [95.] * 253})
    assert near_high(frame, 251)
    frame.loc[251, 'Close'] = 94.99
    assert not near_high(frame, 251)
    assert not near_high(frame, 250)


def test_slippage_must_not_push_entry_above_limit():
    frame, meta, plan = sample()
    frame.iloc[2, frame.columns.get_loc('Open')] = 105.
    assert replay(frame, meta, 0, plan, False) == (None, 'opening_outside_entry_band')
