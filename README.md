# Multi-Edge（多趋势验证买入系统）

从 J Law（Chart Fanatics）视频观点建模的研究/回看验证工具。输入一只股票和截止日期，系统会评估各观点与指标的成熟度，并给出是否出现多趋势验证买入信号的初步判定。

**这是研究工具，不构成投资建议，也不能作为下单依据。**

## 快速开始

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# 对一只股票跑判定
.venv/bin/python -m multiedge.cli GOOGL --as-of 2025-08-01

# 历史逐日扫描
.venv/bin/python -m multiedge.cli GOOGL --as-of 2025-08-08 --scan 2025-04-01 2025-08-08

# 测试
.venv/bin/python -m pytest tests/ -q
```

## 可视化报告

生成单个自包含 HTML（样式和图表全部内联，打开时不需要联网）：

```bash
.venv/bin/python -m multiedge.report GOOGL --as-of 2025-08-01 -o reports/GOOGL_2025-08-01.html
```

`reports/` 下预生成了三份示例：

- `GOOGL_2025-08-01.html`：视频中的 Google 案例，判定为 BUY
- `GOOGL_2025-06-30.html`：对照案例，判定为 NO
- `NVDA_2025-11-14.html`：止损/目标不可用时的示例，判定为 NO

用浏览器双击即可打开。

本地交互页面（输入股票代码和日期）只监听本机：

```bash
.venv/bin/python -m multiedge.app    # 默认 8321 端口
# 浏览器打开 http://127.0.0.1:8321/
```

页面上的数字都来自引擎输出，渲染层不会重新计算指标或判定。

## 服务器研究台与 Paper

新增研究台展示任务来源、冻结候选池、单股认知/直觉/技术三层证据、独立 Paper 账户及 RSI/MACD 指标实验。先初始化历史验收样例：

```bash
.venv/bin/python -m multiedge.jobs seed --data-dir data --state-dir state
.venv/bin/python -m multiedge.app --state-dir state
```

原始判定规则保持冻结。历史回放与前向 Paper 分开记录；服务器新增 Yahoo 数据源与原始 MarketWatch 验收缓存分别留档。详细口径、验证边界和任务导入见 [研究平台说明](docs/RESEARCH_PLATFORM.md)，部署见 [部署说明](deploy/README.md)。

## Multi-Edge Agent 规则与记录

使用 Paper 页面的账户 ID，为已保存的 `structural_retest_v2` 账户登记规则并导出决策快照和交易卡。`record` 将内容写入该研究库的 Agent 记录，`show` 按输出的 `snapshot_id` 读取指定版本。两条命令均输出 JSON。

```bash
python3 -m multiedge.agent record --state-dir state --account-id '账户ID'
python3 -m multiedge.agent show --state-dir state --snapshot-id '快照ID'
```

快照包括16项规则及待补定义、关联筛选和 Paper 决策、每个候选的当前交易卡。每次调用 `record` 都以当时保存的账本为准。对同一内容重复登记会返回同一快照 ID，后续状态保存为新的快照，旧快照仍可回读。`source_as_of` 是证据截止时间，`observed_at` 来自原记录，`event_at` 是 Paper 事件时间，快照的 `recorded_at` 则是实际登记时间。

持仓诊断为影子判断，引用已记录的结构保护与目标。缺少入场前权益的旧账本保留已知净风险金额，实际占权益比例显示为空。交易卡同时保存原始退出原因、盈亏、原账本的 R 口径与过程评价状态。

使用仓库已有的 GOOGL 样例验证候选、确认、开仓及平仓，另验证目标缺失时的拒绝记录。样例使用缓存日线和合成5分钟K线：

```bash
python3 -m pytest tests/test_agent.py -q
```

### 独立组合风控 Paper

通过 `ResearchService.paper(run_id, mode="forward", strategy_version="structural_retest_v2", portfolio_policy=policy)` 创建账户。政策填写 `version="portfolio_risk_v1"`、`total_risk_fraction`、`max_position_fraction`、`max_group_fraction`、`max_group_risk_fraction` 及 `groups`（股票代码到分组）。各比例均按该次决策的账户权益计算，配置冻结后进入账户身份。使用 `monitor_paper(account_id=...)` 明确选择该账户执行检查。

已确认的回踩才预留额度。预留以冻结计划允许的最高含滑点买价计算，约束计划股数，并计入总风险、现金及集中度。成交前按同一开盘时点复核，实际股数可在预留股数范围内缩小。成交、拒绝和过期都会释放预留。持仓按当前估值到已生效保护价的净退出价值计算剩余风险，行情缺失或分组缺失时暂停相关新开仓。

Agent 快照记录预留、释放及实际定仓依据。组合账户由显式调用推进，默认日扫和监控仍按既有账户范围运行。固定限额用于此轮 Paper 验证，动态市况预算、事件压力损失、相关性和流动性模型均待独立研究。盘中样例使用合成行情，复跑命令为 `python3 -m pytest tests/test_portfolio_paper.py -q`。

### 独立持仓复盘 Paper

在同一创建入口传入 `review_policy`，填写 `version="paper_review_v1"`、`followup_sessions` 和 `minimum_progress_r`。复盘政策进入独立账户身份，可与显式的 `portfolio_policy` 一同配置。用 `monitor_paper(account_id=...)` 检查该账户，再用 Agent 的 `record` 和 `show` 保存及回读诊断和 MRA。

- `Still Working` 表示当前结构仍有效，进展窗口未结束或已达标。`Not Working` 表示最初 N 个可核验的完整入场后交易日均未触及规定的收盘进展，进展以入场时初始价差 R 计算。行情陈旧或缺少完整收盘证据时显示未知。两个状态均用于诊断。
- `Wrong` 来自初始保护触发。`Finished` 来自目标触发或移动保护退出。交易卡同时保留账本的原始原因、跳空和同根触发依据。
- 规则遵守评价基于已记录的 Paper 执行，核对计划、确认、入场定仓和出场证据。MRA 另外统计净损益、R、平均盈亏、PF、已观察权益回撤和数据覆盖，按遵守程度与结果做复盘分类，并给出可验证的调整草案。

样例的期限和进展门槛用于回放检验。假期无法从账本确认时按证据缺口处理。市况分类缺失时显示未知，缺少完整盘中路径的 MFE/MAE 或缺少可信分母的统计保留为空。复跑入口为 `python3 -m pytest tests/test_paper_review_service.py -q`。

### 独立前向验证和周度 MRA

用 `python3 -m multiedge.agent_forward --state-dir <独立目录>` 运行。`freeze --spec <协议 JSON>` 冻结研究池、板块映射和两套账户政策，输出 `experiment_id`。继续已有试验时从登记回执取该 ID，再用 `status` 查看协议和运行回执。复用已有研究数据库会被拒绝。

| 子命令 | 使用方式 |
| --- | --- |
| `scan --experiment-id <ID>` | 截至纽约最近完整交易日扫描。覆盖完整后，两臂共用候选与登记时间。行情不全时保存错误，暂停新候选登记。 |
| `monitor --experiment-id <ID>` | 在纽约常规盘中用同批 5 分钟行情推进两臂，并保存查核、决策和交易卡快照。收盘复查时记录基准 K 线覆盖。 |
| `session --experiment-id <ID>` | 在交易时段开始时前台运行，逐个 5 分钟周期检查，到收盘回执后退出。只在收盘调用一次无法补齐盘中观察。 |
| `weekly --experiment-id <ID> --week-start YYYY-MM-DD` | 纽约周一至下周一，周结束后按当周已取得的平仓证据分别归档。`show-week --report-id <ID>` 回读。 |
| `status --experiment-id <ID>` | 查看冻结设置和最近扫描、盘中回执。`show-cycle --cycle-id <ID>` 回读指定回执。 |

规则变更先用 `import-snapshot --path <导出的 Agent 快照>` 归档历史证据，再用 `propose --spec <提案 JSON>` 在观察窗之前冻结受影响规则、差异、替代解释和样本门槛。用 `accept --proposal-id <ID> --evidence <验收证据 JSON>` 写入工程和前向两个裁定，`show-acceptance --acceptance-id <ID>` 回读。`engineering` 记录 `artifact_sha256`、四项 `checks` 及双臂 `historical_snapshot_ids`，`weekly_report_ids` 按 `control`、`candidate` 提供每周 ID。缺少完整配对交易时段、已核验平仓或周报时维持 `WITHHOLD`。验收保存研究结论，现行账户按开户版本管理。

前向试验沿用既有 5 分钟执行与数据源。服务器可用独立的 `multiedge-forward-paper.timer` 推进盘中监控、纽约 16:30 后日线扫描和周报发布。盘中回执按实际收到的 K 线计数，漏采时段保留为缺口。手动验证仍可使用 `session`、`scan` 和 `weekly`。当前试验覆盖固定风险预算、分组集中度和诊断，动态市况预算、流动性和财报压力规则仍待独立验证。历史全链路可用 `python3 -m pytest tests/test_agent_forward.py tests/test_weekly_mra.py tests/test_rule_acceptance.py -q` 复跑。

概览页的「独立 Paper」区块读取定时器发布的只读摘要，显示两套账户的挂单、持仓、平仓、风险预留和带来源时间的检查回执。结束的纽约周会出现周度 MRA。空样本指标保留为空，过期回执标为上次数据。

## 文档

- `PRD.md`：需求、买入判定规则，以及视频之外的操作化假设
- `ARCHITECTURE.md`：模块、数据流、边缘打分
- `VIEWPOINTS.md`：视频观点清单（带时间戳）
- `ITERATION_LOG.md`：迭代记录

## 数据

默认使用 MarketWatch 历史 CSV（Dow Jones，未复权口径）。`data/` 中缓存了 GOOGL、NVDA 和标普 500（SPX）的示例区间，可直接复现上述报告和测试。没有缓存时会按需下载。

## 许可

未添加许可证。如需明确开源条款，请在仓库中补充 LICENSE。
