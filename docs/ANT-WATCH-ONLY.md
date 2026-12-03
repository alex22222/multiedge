# ANT 独立观察池与条件提醒

登记标的：Anthropic, PBC（Nasdaq ANT，CIK 0002130357）。模式固定为`watch_only`、`trade_enabled=false`，没有创建账户、下单、改持仓或切换交易规则的接口。

## 独立运行边界

代码：`multiedge/watch_only.py`；登记模板：`watchlists/ANT.json`。单独Unix用户`multiedge-watch`、发布目录`/opt/multiedge-watch`、状态目录`/var/lib/multiedge-watch`。只复制行情、日历、原始分析与v2结构计算依赖，不复制ResearchStore、dashboard、Paper引擎或券商连接。

服务的文件系统沙箱禁止访问原v2、独立前向Paper及其Web目录；仅观察目录可写。原服务、定时器、页面和账本均不修改。原v2与独立Paper在部署前各做一致性备份，验收核对历史记录保留情况。

## 检查和提醒门槛

- 使用已完成的美股日线，纽约16:30前仅接受上一交易日；要求ANT从11/19上市起完整覆盖SPX同期交易日，末日必须匹配请求日期。证券名称必须匹配Anthropic、币种USD，坏OHLCV、缺日、拆股或日历未覆盖时停止判定并保留上一有效状态。
- 初始观察区94.24–95.66，来自11/30早期基底突破。初始前高参考115.10。它们是有来源的研究锚点，不是保证支撑、实际止损或挂单价。
- 记录突破之后的首次触及；量能基线固定为突破前最多20个完整交易日均量，排除IPO首日和提前收盘日。少于20日时量能成熟度保持未知，不能补零或把短基准当成熟。首次触及不合格也记录，之后第二次不改称第一次；10个交易日后旧窗口过期。
- 后续可记录新的10日高点突破：阳线收盘突破此前10日最高、前收未突破、量至少为前20个合格完整日均量1.5倍；冻结当时价位和0.1ATR容许带。此为旁路观察事件，不修改原引擎结构或计时规则。
- 合格提醒要求：本次完整交易日为该事件首次触及，事件有效、缩量且收复观察位；原冻结引擎同时给出BUY；原v2结构计划有效；成本后至少3R。目标还受已知近端前高限制。原均线、RS、周线、动能等门槛全部保留，不另造IPO短样本买入规则。
- 仅有日线观察筛选通过仍不等于5分钟入场确认、买单或成交。提醒必须写清时间、触及日期、量基准长度、结构锚、参考保护/目标、净RR及缺项。

因此当前ANT历史不足时仅跟踪，BUY和结构有效性保持未知。即使触及94–96，也不会仅凭价格落入区间发出合格提醒。登记首轮只归档基线，不追溯提醒过去机会。相同事件/首次触及只生成一次固定ID提醒，后续新事件独立记录；配置哈希冻结，修改政策须登记新版本。

## 定时与通知

服务器`multiedge-watch.timer`在每个纽约周一至周五18:45检查，19:15补查。成功的同一交易日不重复抓行情；休市沿用上一完整交易日，不生成零结果。冬令时对应北京时间次日07:45/08:15，夏令时06:45/07:15。

Codex独立heartbeat在北京时间周二至周六08:00、09:00只读检查该观察目录。以`alerts/<alert_id>.json`为唯一合格提醒来源，不把`latest.status`、历史基线或原始BUY当作待通知事件。已报告ID在本机独立清单去重；未满足时不发合格提醒，持续数据故障单独报告并保留原因。

通知只能面向当前聊天，不发送邮件/Slack、不调用交易API。服务器outbox持久保存；本机通知清单仅是处理记录，不等同平台送达回执。

## 留证位置

- `/var/lib/multiedge-watch/config.json`：不可静默覆盖的登记及政策。
- `state.json`：已检查交易日、首次触及、失效/过期事件与提醒ID。
- `latest.json`：最新观察或错误；数据失败时保留`last_good_as_of`。
- `observations/*.json`：逐轮不可覆盖的观察回执。
- `data/yahoo/`：独立原始响应、CSV、元数据及SHA；不写旧行情缓存。
- `alerts/*.json`：只观察的合格事件，固定`trade_enabled=false`。
- `/var/lib/multiedge-watch-acceptance/`：仅root可读的部署前备份和验收；运行用户无法访问。

工具入口：`python -m multiedge.watch_only register/check/status --state-dir <独立目录>`；登记需另加`--config watchlists/ANT.json`。部署脚本为`deploy/deploy-watch-only.sh`，不重启原v2或前向Paper服务。

## 2026-12-04 启用验收

- 独立发布：`/opt/multiedge-watch/releases/20261203T173843Z-33c3b77`。服务执行成功，timer为enabled/active，下一轮北京时间12/4 07:45，08:15补查。
- 本地全套506项通过（基线488）；新增18项覆盖首次/第二次回踩、历史首轮不提醒、量/RR/收复门槛、短样本未知、行情失败不推进、政策冻结、截短历史、坏行情和精确来源锚。
- 真实首轮截至纽约12/2：9根完整日线，`waiting_history`；无首次触及、无合格提醒。量基准仅4个合格完整日，尚不足20日，量能条件保持未知。登记参考区94.24–95.66及前高115.10只供跟踪，不是订单。
- 原v2的29条记录与6账户、独立Paper原1011条记录与2账户全部保留，所有既有payload逐字段不变。独立Paper按原timer自然追加1条运行记录。原16项代码/服务/Caddy哈希、原发布路径和Web进程均不变。
- 旧独立Paper文件的既有系统读取权限未改动；观察服务使用的systemd挂载沙箱实测拒绝访问两个Paper账本。隔离目录仅JSON/行情文件，没有SQLite或下单模块。
- 当前聊天条件提醒：Codex heartbeat ID `ant`，北京时间周二至周六08:00/09:00，已回读为ACTIVE并确认聊天绑定。首次只读回取验证0合格事件，没有发送合成提醒。实际未来事件的聊天送达尚待发生；本机Codex定时检查不可用时，服务器outbox继续留存。
- 服务器验收：`/var/lib/multiedge-watch-acceptance/acceptance.json`；本地副本：本worktree的`output/ant-watch-acceptance.json`。通知侧首轮回执：`/Users/henry/projects/multiedge/output/ant-watch-only/observations/`。原始研究锚的响应另存服务器验收目录并核对SHA-256。
