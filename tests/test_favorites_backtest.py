import pandas as pd

from multiedge.favorites_backtest import approximate_trades, scan_history, summarize


def frame(days, start="2024-01-01"):
    index = pd.bdate_range(start, periods=days)
    return pd.DataFrame({"Open": 1, "High": 2, "Low": 1, "Close": 1, "Volume": 100}, index=index)


def test_history_counts_buy_only_on_shared_sessions(monkeypatch):
    def analyze(stock, benchmark, ticker, day, with_chart=False):
        assert with_chart is False
        verdict = "BUY" if day.endswith("15") else "NO"
        return type("Report", (), {"verdict": verdict})()

    monkeypatch.setattr("multiedge.favorites_backtest.analyze", analyze)
    stock = frame(210)
    benchmark = stock.iloc[:-1]
    result = scan_history(stock, benchmark, "ABC", warmup=200)
    assert result["status"] == "scanned"
    assert result["scanned_days"] == 10
    assert result["counts"]["BUY"] == len(result["buy_days"])
    assert all(day.endswith("15") for day in result["buy_days"])
    assert result["end"] == str(benchmark.index[-1].date())


def test_structural_exit_stops_before_target_and_ignores_signals_while_open(monkeypatch):
    def analyze(stock, benchmark, ticker, day, with_chart=False):
        return type("Report", (), {"stop": 95.0, "target": 108.0})()

    monkeypatch.setattr("multiedge.favorites_backtest.analyze", analyze)
    index = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"])
    stock = pd.DataFrame({"Open": [100, 100, 100, 90], "High": [101, 109, 101, 91],
                          "Low": [99, 90, 99, 89], "Close": [100, 100, 100, 90], "Volume": 1}, index=index)
    result = approximate_trades(stock, stock, "ABC", ["2024-01-02", "2024-01-03"])
    assert result["skipped"] == []
    trade, = result["trades"]
    assert trade["entry"] == "2024-01-03" and trade["reason"] == "stop"
    assert trade["exit_price"] == 95 and trade["return"] == 95 / 100 - 1
    assert trade["exit"] == "2024-01-03"


def test_three_r_filter_rejects_missing_target_and_short_reward(monkeypatch):
    def analyze(stock, benchmark, ticker, day, with_chart=False):
        target = None if day == "2024-01-02" else 108.0
        return type("Report", (), {"stop": 95.0, "target": target})()

    monkeypatch.setattr("multiedge.favorites_backtest.analyze", analyze)
    index = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"])
    stock = pd.DataFrame({"Open": [100, 100, 100], "High": [101, 101, 130],
                          "Low": [99, 96, 99], "Close": [100, 100, 120], "Volume": 1}, index=index)
    result = approximate_trades(stock, stock, "ABC", ["2024-01-02", "2024-01-03"],
                                require_target=True, minimum_net_rr=3)
    assert [item["reason"] for item in result["skipped"]] == ["no_target", "rr_below_minimum"]
    assert result["trades"] == []


def test_short_history_is_excluded_from_rates():
    empty = scan_history(frame(40), frame(40), "NEW", warmup=200)
    scanned = {"ticker": "ABC", "status": "scanned", "scanned_days": 4, "counts": {"BUY": 1, "WATCH": 1, "NO": 2}, "buy_days": ["2024-01-02"]}
    summary = summarize([empty, scanned])
    assert empty["status"] == "short_history"
    assert summary["scanned_stocks"] == 1
    assert summary["stock_rate"] == 1
    assert summary["day_rate"] == .25
