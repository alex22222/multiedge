"""Count frozen-rule outcomes over a candidate's own completed sessions.

The caller supplies already loaded daily frames. SPX dates bound the scored
sessions, and the first 199 bars stay in the indicator warmup.
"""
import html

import pandas as pd

from .engine import analyze


WARMUP = 200


def scan_history(stock, benchmark, ticker, warmup=WARMUP):
    if warmup < 60:
        raise ValueError("warmup must cover the engine minimum")
    counts = {"BUY": 0, "WATCH": 0, "NO": 0}
    buy_days = []
    errors = 0
    days = [day for day in stock.index[warmup - 1:] if day in benchmark.index]
    if len(stock) < warmup or not days:
        return {"ticker": ticker, "status": "short_history", "rows": int(len(stock)),
                "scanned_days": 0, "counts": counts, "errors": 0, "buy_days": []}
    for day in days:
        try:
            report = analyze(stock.loc[:day], benchmark.loc[:day], ticker, str(day.date()), with_chart=False)
        except ValueError:
            errors += 1
            continue
        counts[report.verdict] += 1
        if report.verdict == "BUY":
            buy_days.append(str(day.date()))
    return {"ticker": ticker, "status": "scanned", "rows": int(len(stock)),
            "start": str(days[0].date()), "end": str(days[-1].date()),
            "scanned_days": sum(counts.values()), "counts": counts, "errors": errors, "buy_days": buy_days}


def net_reward_risk(raw_open, stop, target, fee_bps=5, slippage_bps=5):
    """Net reward divided by net risk at the next open, using both-side costs."""
    slip, fees = slippage_bps / 10000, fee_bps / 10000
    entry = raw_open * (1 + slip)
    if target is None or stop is None or not stop < raw_open or not target > entry:
        return None
    entry_cost = entry * (1 + fees)
    risk = entry_cost - stop * (1 - slip) * (1 - fees)
    reward = target * (1 - slip) * (1 - fees) - entry_cost
    if risk <= 0 or reward <= 0:
        return None
    return reward / risk


def approximate_trades(stock, benchmark, ticker, buy_days, *, require_target=False, minimum_net_rr=None):
    """Replay structural exits for non-overlapping BUY signals.

    Entry is the next session open. A same-day stop and target uses the stop.
    A gap uses that open. Price return ignores fees; the 3R gate includes them.
    """
    trades, skipped = [], []
    held_until = None
    for day in buy_days:
        signal = pd.Timestamp(day)
        if held_until is not None and signal <= held_until:
            continue
        report = analyze(stock.loc[:signal], benchmark.loc[:signal], ticker, str(signal.date()), with_chart=False)
        later = stock.index[stock.index > signal]
        if report.stop is None or len(later) == 0:
            skipped.append({"ticker": ticker, "signal": str(signal.date()), "reason": "no_stop_or_entry"})
            continue
        entry_day = later[0]
        entry = float(stock.loc[entry_day, "Open"])
        stop, target = float(report.stop), report.target
        if require_target and target is None:
            skipped.append({"ticker": ticker, "signal": str(signal.date()), "reason": "no_target"})
            continue
        ratio = net_reward_risk(entry, stop, target)
        if minimum_net_rr is not None and (ratio is None or ratio < minimum_net_rr):
            skipped.append({"ticker": ticker, "signal": str(signal.date()), "reason": "rr_below_minimum"})
            continue
        if stop >= entry or (target is not None and target <= entry):
            skipped.append({"ticker": ticker, "signal": str(signal.date()), "reason": "invalid_prices"})
            continue
        exit_price, reason, exit_day = None, "open", stock.index[-1]
        for stamp in stock.index[stock.index >= entry_day]:
            bar = stock.loc[stamp]
            if stamp != entry_day and bar["Open"] <= stop:
                exit_price, reason, exit_day = float(bar["Open"]), "stop_gap", stamp
                break
            if stamp != entry_day and target is not None and bar["Open"] >= target:
                exit_price, reason, exit_day = float(bar["Open"]), "target_gap", stamp
                break
            if bar["Low"] <= stop:
                exit_price, reason, exit_day = stop, "stop", stamp
                break
            if target is not None and bar["High"] >= target:
                exit_price, reason, exit_day = float(target), "target", stamp
                break
        if exit_price is None:
            exit_price = float(stock.loc[exit_day, "Close"])
        held_until = exit_day
        trades.append({"ticker": ticker, "signal": str(signal.date()), "entry": str(entry_day.date()),
                       "exit": str(exit_day.date()), "entry_price": entry, "exit_price": exit_price,
                       "stop": stop, "target": None if target is None else float(target),
                       "net_rr": ratio, "reason": reason, "return": exit_price / entry - 1})
    return {"trades": trades, "skipped": skipped}


def return_summary(trades):
    closed = [trade for trade in trades if trade["reason"] != "open"]
    returns = [trade["return"] for trade in closed]
    wins = [value for value in returns if value > 0]
    ordered = sorted(returns)
    midpoint = ordered[len(ordered) // 2] if ordered else None
    if ordered and len(ordered) % 2 == 0:
        midpoint = (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2
    return {"closed": len(closed), "open": len(trades) - len(closed),
            "wins": len(wins), "win_rate": len(wins) / len(closed) if closed else None,
            "average_return": sum(returns) / len(returns) if returns else None,
            "median_return": midpoint, "sum_return": sum(returns) if returns else 0.0}


def _pct(value):
    return "—" if value is None else f"{value * 100:+.1f}%"


def render_comparison_html(scan, variants):
    """Compare the original entry with the two pre-specified filters."""
    cards = []
    for variant in variants:
        summary = variant["summary"]
        cards.append(
            f"<article><span>{html.escape(variant['name'])}</span><strong>{_pct(summary['average_return'])}</strong>"
            f"<small>{summary['wins']} / {summary['closed']} 胜 · 未平 {summary['open']} · 合计 {_pct(summary['sum_return'])}</small></article>")
    chosen = variants[-1]
    rows = []
    for trade in sorted((item for item in chosen["trades"] if item["reason"] != "open"), key=lambda item: (item["exit"], item["ticker"])):
        rows.append("<tr><td>{ticker}</td><td>{signal}</td><td>{entry}</td><td>{exit}</td><td>{entry_price:.2f}</td><td>{stop:.2f}</td><td>{target:.2f}</td><td>{net_rr:.2f}</td><td>{shown_reason}</td><td>{ret}</td></tr>".format(
            shown_reason={"stop": "止损", "stop_gap": "跳空止损", "target": "止盈", "target_gap": "跳空止盈"}[trade["reason"]],
            ret=_pct(trade["return"]), **{key: value for key, value in trade.items() if key != "reason"}))
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>候选池调整回测</title>
<style>body{{margin:0;font:15px/1.6 ui-sans-serif,sans-serif;background:#f4f5f9;color:#171721}}main{{max-width:1100px;margin:auto;padding:32px 20px 56px}}h1{{font-size:32px;letter-spacing:-.03em;margin:0 0 8px}}h2{{font-size:20px;margin:28px 0 8px}}p{{color:#5c5e6e}}.cards{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:22px 0}}.cards article{{background:#fff;border:1px solid #e2e4ee;border-radius:12px;padding:14px}}.cards span,.cards small{{display:block;color:#5c5e6e;font-size:13px}}.cards strong{{display:block;margin:4px 0;font-size:24px;font-variant-numeric:tabular-nums}}ol{{color:#171721}}table{{width:100%;border-collapse:collapse;background:#fff;font-size:13px}}th,td{{padding:9px 10px;border-bottom:1px solid #eef0f6;text-align:left;white-space:nowrap}}th{{color:#5c5e6e;background:#f7f8fc}}.wrap{{overflow-x:auto;border:1px solid #e2e4ee;border-radius:12px}}@media(max-width:800px){{.cards{{grid-template-columns:1fr}}h1{{font-size:26px}}}}</style></head>
<body><main><p>头脑风暴 · 候选池</p><h1>调整后的回测</h1>
<p>同一份 2026-12-03 候选池、同一段 2024-03-18 至 2026-12-03 日线。选股规则没有改。只改进场：没有前高目标的不做；次日开盘按买卖各 5bps 费用和滑点重算，净收益风险比低于 3 的不做。出场仍是结构止损和前高，同日双触发先止损。5 分钟回踩确认这次没有日线数据可以检验。</p>
<h2>两条调整</h2><ol><li>信号日必须已有高于收盘 2% 的前高目标。</li><li>次日开盘扣双边成本后，目标距离至少是止损距离的 3 倍。</li></ol>
<section class="cards">{"".join(cards)}</section>
<p>平均收益率只含已平仓。未平仓不计入。三列使用同一套价格路径，区别只在哪些信号被允许进场。</p>
<h2>净收益风险比至少 3 的已平仓交易</h2>
<div class="wrap"><table><thead><tr><th>标的</th><th>信号日</th><th>进场</th><th>出场</th><th>进场价</th><th>止损</th><th>止盈</th><th>净 R</th><th>原因</th><th>收益率</th></tr></thead><tbody>{"".join(rows) or '<tr><td colspan="10">没有达到 3R 的已平仓交易。</td></tr>'}</tbody></table></div>
</main></body></html>"""


def render_returns_html(scan, trades, summary):
    """One self-contained report for the candidate replay and its price returns."""
    closed = [trade for trade in trades if trade["reason"] != "open"]
    rows = []
    for trade in sorted(closed, key=lambda item: (item["exit"], item["ticker"])):
        target = "仅止损" if trade["target"] is None else f"{trade['target']:.2f}"
        reason = {"stop": "止损", "stop_gap": "跳空止损", "target": "止盈", "target_gap": "跳空止盈"}[trade["reason"]]
        rows.append("<tr><td>{ticker}</td><td>{signal}</td><td>{entry}</td><td>{exit}</td><td>{entry_price:.2f}</td><td>{stop:.2f}</td><td>{shown_target}</td><td>{exit_price:.2f}</td><td>{shown_reason}</td><td>{ret}</td></tr>".format(
            shown_reason=reason, ret=_pct(trade["return"]), shown_target=target, **{key: value for key, value in trade.items() if key not in ("target", "reason")}))
    scanned = [row for row in scan["results"] if row["status"] == "scanned"]
    stocks = len(scanned)
    matched = sum(row["counts"]["BUY"] > 0 for row in scanned)
    days = sum(row["scanned_days"] for row in scanned)
    buy_days = sum(row["counts"]["BUY"] for row in scanned)
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>候选池回测与收益率</title>
<style>body{{margin:0;font:15px/1.6 ui-sans-serif,sans-serif;background:#f4f5f9;color:#171721}}main{{max-width:1100px;margin:auto;padding:32px 20px 56px}}h1{{font-size:32px;letter-spacing:-.03em;margin:0 0 8px}}p{{color:#5c5e6e}}.cards{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:22px 0}}.cards article{{background:#fff;border:1px solid #e2e4ee;border-radius:12px;padding:14px}}.cards span,.cards small{{display:block;color:#5c5e6e;font-size:13px}}.cards strong{{display:block;margin:4px 0;font-size:24px;font-variant-numeric:tabular-nums}}table{{width:100%;border-collapse:collapse;background:#fff;font-size:13px}}th,td{{padding:9px 10px;border-bottom:1px solid #eef0f6;text-align:left;white-space:nowrap}}th{{color:#5c5e6e;background:#f7f8fc}}.wrap{{overflow-x:auto;border:1px solid #e2e4ee;border-radius:12px}}@media(max-width:800px){{.cards{{grid-template-columns:1fr 1fr}}h1{{font-size:26px}}}}</style></head>
<body><main><p>头脑风暴 · 候选池</p><h1>回测与大致收益率</h1>
<p>名单是 2026-12-03 候选页的 {html.escape(str(scan.get("expected", stocks)))} 只股票。2024-03-18 至 2026-12-03，满 200 根日线后，只统计与 SPX 同一天都有行情的交易日。BUY 使用信号日冻结的结构止损和前高目标；次一交易日开盘进场。同一根日线同时碰到止损和目标时先记止损，跳空按开盘。未扣费用和滑点，也不是 5 分钟成交。</p>
<section class="cards"><article><span>出现过 BUY</span><strong>{matched} / {stocks}</strong><small>{matched / stocks * 100:.1f}%</small></article>
<article><span>BUY 交易日</span><strong>{buy_days} / {days}</strong><small>{buy_days / days * 100:.1f}%</small></article>
<article><span>已平仓胜率</span><strong>{summary["wins"]} / {summary["closed"]}</strong><small>{_pct(summary["win_rate"]).replace("+", "")}</small></article>
<article><span>已平仓平均收益率</span><strong>{_pct(summary["average_return"])}</strong><small>单笔简单平均 · 合计 {_pct(summary["sum_return"])}</small></article></section>
<p>持仓中的信号不重复开仓。仍未出场 {summary["open"]} 笔，不计入胜率和平均收益率。当前候选页 2026-12-03 为 0 个 BUY。</p>
<div class="wrap"><table><thead><tr><th>标的</th><th>信号日</th><th>进场</th><th>出场</th><th>进场价</th><th>止损</th><th>止盈</th><th>出场价</th><th>原因</th><th>收益率</th></tr></thead><tbody>{"".join(rows) or '<tr><td colspan="10">没有已平仓交易。</td></tr>'}</tbody></table></div>
</main></body></html>"""


def summarize(results):
    scanned = [row for row in results if row["status"] == "scanned"]
    day_count = sum(row["scanned_days"] for row in scanned)
    buy_days = sum(row["counts"]["BUY"] for row in scanned)
    matched = sum(row["counts"]["BUY"] > 0 for row in scanned)
    return {"stocks": len(results), "scanned_stocks": len(scanned), "stocks_with_buy": matched,
            "stock_rate": matched / len(scanned) if scanned else None,
            "scanned_days": day_count, "buy_days": buy_days,
            "day_rate": buy_days / day_count if day_count else None}
