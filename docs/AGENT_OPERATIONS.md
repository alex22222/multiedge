# Agent 与独立前向试验

Agent 从已有的 `structural_retest_v2` Paper 账本生成规则快照和交易卡。以下命令适用于包含 `multiedge.agent` 和 `multiedge.agent_forward` 的版本；网页不负责配置双臂试验或验收规则变更。

## 查看一个账户的决策记录

用 Paper 账户 ID 登记，再用返回的快照 ID 回读。两条命令均输出 JSON：

```bash
python -m multiedge.agent record --state-dir state --account-id '<账户 ID>'
python -m multiedge.agent show --state-dir state --snapshot-id '<快照 ID>'
```

快照包括 16 项规则、缺项、筛选与执行证据、候选交易卡和复盘。相同内容返回同一 ID；后续状态产生新快照，不覆盖旧记录。`source_as_of` 是证据截止，`observed_at` 是证据可得时间，`event_at` 是账本事件时间，`recorded_at` 是快照登记时间。

## 可选账户政策

下面两种政策可单独或同时传给 `ResearchService.paper(..., mode="forward", strategy_version="structural_retest_v2")`。政策在开户时冻结，形成独立账户；用 `monitor_paper(account_id=...)` 明确推进，不混入主库默认账户。

- `portfolio_policy`：设 `version="portfolio_risk_v1"`、`total_risk_fraction`、`max_position_fraction`、`max_group_fraction`、`max_group_risk_fraction` 和股票到分组的 `groups`。回踩确认后才按计划最高含滑点买价预留，成交开盘重验、必要时缩小股数；成交、拒绝及过期释放预留。持仓剩余风险按当前估值到已生效保护价的净退出价值计算。估值或分组缺失时暂停受影响的新风险。
- `review_policy`：设 `version="paper_review_v1"`、`followup_sessions`、`minimum_progress_r`。满期限的收盘证据用于区分仍有效与进展不足，初始保护退出和目标/移动保护退出另列；这些诊断不触发下单。MRA 分开看执行是否遵守规则与结果如何。缺少完整收盘、盘中路径或可靠分母时保持未知，不补算诊断、MFE/MAE 或统计值。

交易卡保留账本原始出场原因、净损益和 R 口径。旧账本缺少入场前权益时，保留已知风险金额，风险占权益比例留空。

## 双臂前向试验

```bash
python -m multiedge.agent_forward --state-dir '<独立目录>' freeze --spec '<协议 JSON>'
python -m multiedge.agent_forward --state-dir '<独立目录>' status --experiment-id '<试验 ID>'
```

冻结研究池、板块映射及两臂政策。已有普通研究库不能用作试验库。用 `scan --experiment-id` 登记完整日线候选，用 `monitor --experiment-id` 让两臂使用同一批行情；缺行情则留证。`session --experiment-id` 从盘中连续检查到收盘，收盘单次补跑不能替代盘中观察。`weekly --experiment-id --week-start YYYY-MM-DD` 归档完整纽约周的两臂 MRA；`show-week --report-id`、`show-cycle --cycle-id` 可回读。

规则变更用 `import-snapshot --path` 归档历史快照，在观察窗前用 `propose --spec` 冻结差异、替代解释和样本门槛，再用 `accept --proposal-id --evidence` 分别记录工程和前向裁定。缺少完整配对会话、已核验平仓或周报时维持 `WITHHOLD`。裁定不改变现有账户规则。

- 协议和提案格式见本地验收回执 `output/agent-phase4/forward-receipt.json`（如已取得）；用 `python -m multiedge.agent_forward --help` 查完整参数。
- 定时运行见[部署说明](../deploy/README.md#independent-forward-paper-schedule)。发布与现场状态以运行回执为准。
- 用 `python -m pytest tests/test_agent.py tests/test_portfolio_paper.py tests/test_paper_review_service.py tests/test_agent_forward.py tests/test_weekly_mra.py tests/test_rule_acceptance.py -q` 复跑本地样例；合成盘中行情不代表真实前向结果。
