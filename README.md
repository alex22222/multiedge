# Multi-Edge · 美股策略研究台

用 J Law 的多趋势验证规则做三件事：**收盘后筛选股票、复核候选证据、模拟交易并复盘**。`BUY` 是研究信号，不是订单；系统不接券商，也不下真实订单。

1. **研究总览 → 候选池**：查看扫描日期、数据覆盖和 `BUY / WATCH / NO`，点开标的查看催化、板块和技术证据。
2. **模拟交易（Paper）**：历史回放和前向观察独立记账；从账户查看持仓、入场复核、止损和盈亏。
3. **指标实验**：用同一快照对照 RSI/MACD 配置与原始规则，不覆盖基准。**数据与基准**页保存验收口径。

## 本地打开

用 Python 3.10+ 初始化仓库中的 GOOGL、NVDA 历史样例，不需要拉取新行情：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m multiedge.jobs seed --data-dir data --state-dir state
.venv/bin/python -m multiedge.app --state-dir state
```

访问 [127.0.0.1:8321](http://127.0.0.1:8321/)。单股报告另见 [`/analyze`](http://127.0.0.1:8321/analyze) 或 [`reports/`](reports/) 中可离线打开的样例。运行测试：`.venv/bin/python -m pytest -q`。

## 项目入口

- [`multiedge/`](multiedge/)：`app` 和 `static/` 是网页，`jobs` 负责导入、日扫和盘中检查；原始判定在 `engine`，共用研究服务在 `dashboard`。
- [`data/`](data/)、[`reports/`](reports/)、[`tests/`](tests/)：历史样例行情、可离线查看的报告、回归测试。运行状态留在独立的 SQLite 目录（本地 `state/`）。
- [`deploy/`](deploy/)：服务及定时任务。服务器扫描与盘中 5 分钟行情使用 Yahoo Finance，和 MarketWatch 历史验收缓存分开。

深入阅读：[系统架构](ARCHITECTURE.md) · [数据与 Paper 规则](docs/RESEARCH_PLATFORM.md) · [Agent 快照、双臂试验与周度复盘（CLI）](docs/AGENT_OPERATIONS.md) · [部署](deploy/README.md)
