# 每日巡检报告 2026-11-13

> 生成时间：2026-11-13 11:05（Asia/Shanghai）｜依据 `docs/ops_agent_charter.md`
> 数据窗口：2026-11-13 08:00 – 11:05，日志 `logs/trading_2026-11-13.log`（22,527 行 / 3.7 MB）

## 一、系统概览

| 项 | 现状 |
|---|---|
| 运行状态 | **运行中**（11:00:5x 恢复；此前 09:30:18–11:00 停机 90 分钟） |
| 进程 | 8 个 python.exe（launcher/fork 工作进程 ×2、watchdog、dashboard 及其转发壳），结构正常 |
| 心跳 | `pid=45324`，`start_time=11:01:09`，uptime 90s+，`status=running`，心跳年龄 7s |
| 健康 | HTTP 200：`status=ok`、`trading_engine=healthy`、`watchdog_phase=running`、`restart_count=0` |
| 账户权益 | 总权益 **101.79**（含现货市值，方案B 口径）；USDT 可用 **82.86**、冻结 **1.50**（保证金占用） |
| 持仓 | `XRP-USDT-SWAP` 多 0.08，浮亏 -0.166；无挂单（pending=0） |
| 回撤 | `effective_peak` 已重置为当前权益，回撤 ≈ 0.0002%；`daily_pnl` +0.0023 |
| 策略 | 5 个现货网格（BTC 6 / ETH 7 / XRP 5 / ARB 9 / SUI 5 层）已恢复并重建 |
| 利润落袋 | `enabled=True threshold=1.00 ratio=50% cooldown=3600s`，`swept_total=0.0`，今日 0 次划转 |

## 二、巡检详情与异常清单

### 今日时间线

| 时间 | 事件 |
|---|---|
| 08:07:46 | 本会话按用户指令启动交易系统，`READY 10s`，health 正常 |
| 08:12:56 | `PnL 对账缺口异常: slippage_spread=-18.6853`（阈值 2.04；DB realized=+6.2881） |
| 08:14:07 | `reconciliation_mismatch`：订单 0 个、持仓 1 个不一致告警 |
| 09:02 | API 延迟 3011–3030ms，超 3000ms 阈值 |
| 09:03:31 | **CRITICAL** `账户保证金与策略账本对账失败；禁止进攻性资金调配` |
| 09:07–09:11 | 并行会话巡检：发现系统 Python 双实例（PID 17020/41636），判定 CPU/内存/API 配额被占用 |
| 09:11–09:30 | 并行会话多轮 kill + 重启（09:18/09:22/09:26/09:30 各一次） |
| 09:30:18 | 日志戛然而止（最后一行 CPU 100% 告警），**无 Traceback、无退出日志** → 进程被外部终止 |
| 09:30–11:00 | 全栈停机，无进程、8080 无监听、心跳停留 09:30 |
| 11:00:50 | 本轮巡检发现停机，WMI `start.py` 恢复，`READY 10s`，health ok |

### 异常清单（按风险等级）

| 等级 | 异常 | 证据 | 处置/状态 |
|---|---|---|---|
| **P1** | 全栈停机 90 分钟（09:30:18–11:00:50） | 日志最后时间 09:30:18；11:00 实测无 python 进程、8080 无监听、心跳陈旧 1.5h | **已恢复**（11:01 ready，health ok），期间无持仓变动、无挂单 |
| **P1** | watchdog 未自愈 | 停机期间 0 进程，说明 watchdog 随主栈一并消亡 | 未解决，列入待办 |
| **P1** | 保证金与账本对账失败 | 09:03:31 CRITICAL，AGI 禁止进攻性调配 | 重启后未复现，观察中 |
| **P1** | PnL 对账缺口 -18.6853（阈值 2.04） | 08:12:56 `risk.pnl_reconciler` | 未解决，列入待办 |
| **P2** | API 延迟 3.0–3.38s | 今日 29 条超阈/告警 | 既有代理链路抖动，观察 |
| **P2** | 挂单巡检慢 I/O / 超时 | 581 条 slow patrol I/O，3 次 `fetch_open_orders` 10s 超时 | 同上 |
| **P2** | CPU 100% 告警 | 今日 ≥7 次；启动预热 + 双实例残留为主因 | 09:30 后明显缓解，11:01–11:02 仍有 2 次 |
| **P2** | `illegal transition rejected: rejected -> filled` | 11:01:32、11:01:43 各 1 条 | 新出现，待定位 |
| **P3** | 结构化日报未送达 | 09:11/09:30 仅写台账，未生成日报文件、未返回结论 | 本次已按 5.5 新规补齐 |

### 行情与交易通道

- 行情：`get_ticker('BTC-USDT-SWAP')` 正常返回，REST 通道可用。
- 交易：持仓与挂单查询正常；`pending=0`。
- 网格：5 个网格恢复（`state restored: grids=5, positions=1`）并全部重建成功。
- **首笔现货成交：今日 0 笔**（日志无任何网格下单记录），仍待价格穿越档位。

## 三、当日变更与验证

- **代码/配置改动：无**（今日只有运维处置，未改策略、参数、风控阈值）。
- 变更均在昨日（`53613d6`/`e031018`/`472f8a7`/`3041c6f`/`367648d`），昨日已过门禁与全量回归 5211 passed。
- 今日运维动作：并行会话清双实例（09:11–09:30）、本轮恢复全栈（11:00:50）。
- 验证结论：恢复后 90s 观察窗内 health 连续正常、心跳 7s、日志无 Traceback、网格全部重建；仅 2 条 CPU 预热告警 + 2 条 illegal transition。
- 是否回滚：**未触发回滚**（无代码变更可回滚；停机为进程级故障）。

## 四、待办与优先级

| 优先级 | 事项 | 说明 |
|---|---|---|
| P1 | 外部存活监测 | watchdog 随主栈消亡导致 90 分钟无人值守；需独立于主栈的心跳监测（如系统计划任务读取 `data/heartbeat.json` 陈旧即拉起 + 告警） |
| P1 | PnL 对账缺口定位 | `slippage_spread=-18.69` vs 阈值 2.04，核对 DB realized 与交易所成交口径 |
| P1 | 对账失败 CRITICAL 复现观察 | 重启后未复现，需 24h 观察 |
| P2 | API 延迟/巡检超时治理 | 代理 127.0.0.1:7897 抖动，评估超时与重试参数 |
| P2 | `illegal transition rejected` 根因 | 订单状态机 rejected→filled，查事件回放与成交回报时序 |
| P2 | 首笔现货成交验证 | 网格已就绪，等待触发 |
| P3 | 日报落地机制 | 已写入准则 5.5，后续每轮强制三处落地 |

## 五、风险提示

1. **无人值守空窗**：本次停机 90 分钟内若价格剧烈波动，现有 XRP 持仓无止损保护（当前仓位极小，绝对风险约 0.17 USDT）。
2. **自愈能力缺失**：watchdog 与主栈同生共死，不能覆盖"整栈被外部终止"场景。
3. **告警不出机器**：webhook/telegram 均未启用，所有告警只写本地日志，用户侧无法及时感知。
4. **对账可信度**：PnL 对账缺口与保证金对账失败同时出现，说明账本口径仍有偏差，资金调配能力被 AGI 主动限制。

## 六、明日计划

1. 落地独立存活监测（计划任务 + 心跳陈旧检测 + 自动拉起），消除无人值守空窗。
2. 完成 PnL 对账缺口口径核对（DB realized vs 交易所账单）。
3. 观察现货网格首笔成交与 `[PROFIT_SWEEP]` 累计利润，出现划转时单独告警。
4. 治理 API 延迟与挂单巡检超时（代理与超时参数）。
5. 按 5.5 规则持续输出日报（文件 + 台账摘要 + 回复）。

---

## 七、本轮追加交付（11:05–11:08）：独立存活监测 + 告警外发

### 7.1 栈外看门狗（已完成，已上线）

- **实现**：`scripts/ops/external_watchdog.py`，由 Windows 计划任务 `OKXQT_ExternalWatchdog` 每 2 分钟拉起，
  与交易栈无父子关系，整栈被杀后仍能工作。
- **判定**：心跳 `last_update` 年龄 > 120s，或心跳 PID 不存活，或 8080 未监听 → 计一次异常；
  **连续 2 次**异常才拉起 `start.py`（避免瞬时抖动误拉起）。
- **防重启风暴**：每小时最多 3 次拉起、两次间隔 ≥ 300s；被限频时保留证据、不动作、不重复告警。
- **拉起后复核**：150s 内轮询心跳/端口；成功→`CRITICAL 交易栈已自动拉起`，失败→
  `CRITICAL 交易栈自动拉起失败` 并附探针快照与日志路径，等待人工介入。
- **留证**：`logs/ops_watchdog.log`（每次判定一行）、`data/ops/watchdog_state.json`（异常计数、拉起历史、last_result）。
- **验证**：`--self-test` **5/5 PASS**（存活不动作 / 首次仅计数 / 连续两次拉起 / 小时满额限频 / 间隔不足限频）；
  计划任务注册成功，手动触发 `LastResult=0`，11:07:02 自动触发一次亦为 0，下次 11:09。

### 7.2 告警外发（代码链路已通，等待一个密钥）

- **现状核实**：`notifications.providers` 已含 telegram/webhook，`telegram.bot_token/chat_id` 与
  `monitoring.alert_webhook` 均取自环境变量，但 **`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` / `ALERT_WEBHOOK` 全为空**，
  所以此前告警只落本地日志。
- **新增**：`scripts/ops/alert_push.py`，Telegram 优先、Webhook 次之；未配置或发送失败一律写
  `data/alerts_outbox.jsonl`（含 `delivered/channel/error`），保证告警不丢。
- **文本格式**：`[等级] 标题 / 时间 / 现象 / 已执行 / 来源`，满足 P0/P1 要素。
- **端到端验证（本地 HTTP 接收端，无需真实密钥）**：
  - `push_alert` → webhook 送达 `True`，正文含 `[CRITICAL]`、时间、现象、已执行；
  - 引擎侧 `AlertManager.send_alert(severity=CRITICAL)` → webhook 同样送达，payload 含 `severity/alert_type/message/timestamp`。
- **仍需你做一步**：在 `.env` 填 **任一** 通道后即可送达手机：
  - `ALERT_WEBHOOK=<可接收 JSON POST 的地址>`，或
  - `TELEGRAM_BOT_TOKEN=<token>` + `TELEGRAM_CHAT_ID=<chat_id>`。
  填完执行 `python scripts/ops/alert_push.py CRITICAL 联调 测试 无` 验证；引擎需重启一次才会加载新 `.env`，
  看门狗自身每次运行都会重新读取，无需重启。

### 7.3 本轮验证与风险

- 未改动交易逻辑、仓位、风控参数；仅新增 `scripts/ops/` 下两个脚本（不进入复杂度冻结统计目录）。
- 风险：看门狗只覆盖"整栈消失"，不覆盖"进程在但策略空转"；限频会牺牲极端场景下的第 4 次拉起，
  届时停在 `rate_limited` 并留证，需人工介入。

---

## 八、本轮追加（11:12–11:18）：PnL 口径核对 + illegal transition 根因

### 8.1 `illegal transition rejected -> filled`（已定位并修复）

**证据链（trace `evt-mwee4355-00001`，XRP-USDT-SWAP 兜底减仓单）**

| 时间 | 事件 |
|---|---|
| 11:01:16.703 | `create INIT`（订单创建） |
| 11:01:17.572 | `init residue -> rejected`（**创建后 0.87s 被判残留**） |
| 11:01:24.323 | 状态 validation → executing |
| 11:01:32.586 | `Order executed: 4094865173969080320, short XRP @ 1.0188`（提交成功） |
| 11:01:32.590 | `illegal transition: rejected -> pending` |
| 11:01:43.371 | `Order filled @ 1.0189`，随后 `illegal transition: rejected -> filled` |
| 11:01:43.368 | `update_trade_record: trade_id=4094865173969080320 not found` |
| 11:01:43.369 | `Position closed (no open record)` |

**根因**：`OrderPatrolService` 把"无 exchange_order_id 的 INIT 订单"一律判为重启残留并置 REJECTED，
**没有校验订单年龄**，因此在途订单（校验+发单耗时 16s）被提前判死；随后真实成交无法落库。

**修复**（`execution/order_persistence.py`，提交 `20dd999`）：
1. 残留判定增加 **300s 年龄门槛**，在途订单不再被误判；
2. 允许 `REJECTED -> FILLED`（交易所成交为准），作为历史残留订单的兜底纠正。

**验证**：重启后 70s 观察窗内 `illegal transition = 0`、`init residue = 0`、`no open record = 0`；
相关单测 43 passed；全量回归 **5312 passed**；复杂度门禁 PASS（223056/223060）。

### 8.2 PnL 对账缺口 -18.69（口径已核对，结论：账本本身不可信）

**口径定义**（`data/sqlite_storage.py` L183-185）：`slippage_spread` 是**残差**，
= 交易所总盈亏 − DB 已实现 − 外部资金流 − 资金费；OKX 无滑点/点差独立账单，残差无法再细分。

**最新实测（11:06:25 落库）**

| 字段 | 数值 |
|---|---|
| `okx_equity` / `okx_total_pnl` | 101.3754 / **-12.7783** |
| `db_realized_pnl` | **+6.2867** |
| `external_flow` / `funding_fee` | -0.3858 / +0.0061 |
| `discrepancy` = `slippage_spread` | **-19.0650 / -19.0711** |

**结论**：不是"滑点过大"，而是**本地账本高估收益约 19 USDT**（交易所口径亏 12.78，本地记盈 6.29）。三个成因：

1. **成交未落库**：今日 `init residue` 误判 9 条、`no open record` 2 条、`trade_id not found` 2 条 → 亏损/盈利直接丢失（已由 8.1 修复，止住新增）。
2. **口径不同**：`okx_total_pnl` 含浮动盈亏与手续费，`db_realized` 只统计已平仓记录，不能直接相减；
   需按"已实现 + 资金费 + 手续费"分别对账。
3. **历史方向性异常**：11-12 16:34 残差为 **+34.09**，与今日 -19.07 方向相反，说明该时段存在重复记账或错记，
   账本不能只做增量修补。

**建议处置（P1，下一步执行）**：新增一次性对账脚本，拉 `/api/v5/account/bills`（trade/funding/transfer）
重建 `trade_records` 与已实现盈亏，再与 `pnl_reconciliation` 对齐；重建前先备份 `data/trading.db`。

### 8.3 本轮其它发现

- `MiniBacktester add_trade error: 'timestamp' is an invalid keyword argument`（今日 3 条）：影子回测写库参数名错误，静默失败，P2。
- `update_trade_record: trade_id not found`（今日 2 条）：与 8.1 同源，修复后应消失，需持续观察。

---

## 九、本轮追加（11:20–11:27）：账本重建脚本 + 回测记录修复 + 告警密钥

### 9.1 账本重建脚本（已交付，尚未写库）

`scripts/ops/pnl_rebuild.py`：按 `ordId` 对比交易所平仓账单（`/api/v5/account/bills`，subType 5/6）
与本地 `trade_records`，列出缺失记录；默认 **dry-run**，`--apply` 会先备份 `data/trading.db`，
补录行统一 `trace_id=pnl_rebuild`（可一条 SQL 回滚），并对"同标的 ±120s 已有记录"做二次去重防重复入账。

**30 天实测（只读）**：缺失 **66 条**，`pnl_sum=+24.5903`，集中在 `MERL-USDT-SWAP`（本地该标的一条记录都没有）。

**核对结论修正**：本地账本不只是"高估"，而是**整段缺失 + 口径不一致**：
本地 `SUM(pnl) closed = -31.96`，对账器 `db_realized_pnl = +6.2867`（窗口口径），
交易所 `total_pnl = -12.78`（含浮盈、手续费）。三者不可直接比较，需按账单重建后才能评估真实亏损。
**尚未 `--apply`**：补录会改写历史盈亏口径，需你确认后执行一条命令即可。

### 9.2 `MiniBacktester add_trade error`（已修复）

**根因**：`_order_tracking.py` 中 `TradeRecord` 导入自 `data.sqlite_storage`（SQLAlchemy ORM 模型，
无 `timestamp` 字段），而 `MiniBacktester.add_trade` 需要 `kernel.mini_backtester.TradeRecord` dataclass；
构造即抛 `TypeError`，被 `except` 吞成 `logger.debug`，导致**影子回测长期收不到任何成交**。

**修复**：改为 `from kernel.mini_backtester import get_mini_backtester, TradeRecord as MiniTradeRecord`，
两条平仓路径（主路径/二级路径）同时修正，行数零增长。

**验证**：模块导入 OK；`test_backtest_simulation.py` 8 passed；全量回归 **5312 passed**；
复杂度门禁 PASS（223056/223060）；重启 `READY 11s` + health ok（11:26:28）。

### 9.3 告警密钥（未完成，缺凭据）

- 实测 `ALERT_WEBHOOK` / `TELEGRAM_BOT_TOKEN` 仍为空，`ENV_HAS_CHANNEL=False`。
- 外部推送链路已验证可用（本地 HTTP 接收端 `delivered=true`），看门狗告警现落
  `data/alerts_outbox.jsonl`（当前 2 条），**不会丢，但到不了手机**。
- 需要你提供任一凭据后填入 `.env`：`ALERT_WEBHOOK=<URL>` 或 `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`；
  填完执行 `python scripts/ops/alert_push.py CRITICAL 联调 测试 无` 即可验证，引擎重启一次生效。

### 9.4 本轮验证与风险

- 计划任务 `OKXQT_ExternalWatchdog` 11:25:00 自动运行 `LastResult=0`，看门狗持续生效。
- 风险：`pnl_rebuild --apply` 属历史数据改写，建议在低峰执行并保留备份；
  若存在"同一成交被本地以其他 id 记录"的极端情形，仍可能重复计账，故保留二次去重与可回滚 trace_id。

---

## 十、账本重建执行结果（11:28，已授权执行）

### 10.1 执行记录

| 项 | 结果 |
|---|---|
| 命令 | `pnl_rebuild.py --days 30 --apply` |
| 备份 | `data/backups/trading_20261113_112815.db` |
| 补录 | **66 行**（trace_id=`pnl_rebuild`，可一条 SQL 回滚） |
| 幂等复核 | 再跑 dry-run → `MISSING 0 rows` |
| 行数变化 | 780 → **846**（MERL 由 0 → 20 条） |
| `trade_records` 已实现合计 | -31.96 → **-7.3713** |
| 引擎状态 | 写入期间 health 持续 ok（11:28:28，心跳 8s） |

### 10.2 关键发现：对账器读的不是 trade_records

重建后 `pnl_reconciliation` 的 `db_realized_pnl` **仍是 6.2867 未变**。查证 `data/sqlite_storage.py`
`get_authoritative_realized_pnl()` 后确认：对账器用的是 **TradeJournal `trades` 表**（按 symbol/direction/entry
聚类、取最大 quantity 行），不是 `trade_records`。

**三套口径现状**

| 来源 | 数值 | 说明 |
|---|---|---|
| 交易所权益差（initial 114.15 → 101.13） | **-13.03** | 含已实现+浮盈+手续费+资金费 |
| TradeJournal `trades`（163 条，10-14 起） | **+19.183** | 对账器聚类后取 +6.2867 |
| `trade_records`（重建后） | **-7.3713** | 本次补录后已明显收敛 |

结论：**两个本地账本互相矛盾且都偏离交易所**，Journal 高估约 32 USDT。当前"缺口 -19"主要来自
Journal，而非 `trade_records`。下一步应统一到单一权威源（建议以 `trade_records`+账单为准，
Journal 改为同源派生），而不是继续各自修补。

### 10.3 本轮风险与待办

- 风险：本次补录只修正 `trade_records`，**对账告警数值不会立刻改善**，避免误判为"修复无效"。
- 待办 P1：Journal 侧重建或对账口径切换（需决定唯一权威源）；
- 待办 P1：账单分页只取到近 7 天（200 条），全周期核对需扩大分页上限；
- 待办 P2：告警密钥仍为空（`ENV_HAS_CHANNEL=False`）。

---

## 十一、统一对账权威源（方案 a，11:31–11:37）

### 11.1 变更

`data/sqlite_storage.py::get_authoritative_realized_pnl()` 不再取 TradeJournal `trades` 聚类值，
改为直接返回 `get_db_realized_pnl()`（`trade_records` 热表 + 全部月度分片，`status='closed'`）。
Journal 仅保留用于策略归因（`get_recent_strategy_pnl_authoritative` 未改）。文件净减 24 行。

**验证**：相关单测 62 passed；全量回归 **5311 passed**；复杂度门禁 PASS（223036/223060）；
重启 `READY 11s`、health ok（11:34:29）；对账器 `position_interval=15min` 已加载新代码。

### 11.2 重要发现：换源后暴露出第二个口径问题

新的权威值 = **-20.9173**（并非预期 -7.37），构成如下：

| 数据源 | 行数 | 已实现 |
|---|---|---|
| `trade_records`（热表，09-14 起） | 846 | **-7.358** |
| `trade_records_202609` | 110 | -0.3011 |
| `trade_records_202608` | 2962 | +0.9856 |
| `trade_records_202607` | 409 | -14.2437 |
| 合计（新权威值） | 4327 | **-20.9173** |

而交易所权益差 = **-13.04**（initial_capital 114.15 → 101.11）。差异原因是**统计区间不同**：

- 对账器的 `initial_capital=114.15` 是历史快照，**没有记录起始时间**；
- `risk_status.json` 的基线已被重锚为 **101.166**（11-12 09:42）；
- 7–9 月的分片记录（-13.56）不属于当前基线区间，却仍被计入。

**结论**：缺口本质不是"账本错"，而是**基线与账本区间不对齐**。两个账本互相矛盾的旧结论到此收敛为
"记账区间问题"。要让残差真正归零，需给对账器补一个 `initial_capital_at` 时间戳，并按同一时间窗汇总。

### 11.3 下一步

1. P1：对账器记录 `initial_capital_at`，`get_db_realized_pnl(since=...)` 按同窗口汇总（预计改动 <20 行）；
2. P1：确认 7–9 月分片是否属于"上一轮资金周期"，若是则从对账口径中排除；
3. P2：告警密钥仍缺凭据。

---

## 十二、对账时间窗对齐（11:55–12:10，用户确认后执行）

### 12.1 变更

- `get_db_realized_pnl(since=None)`：新增 `close_time >= since` 过滤，热表与全部分片统一生效；
- 新增 `get_first_reconciliation_ts()`：取对账链最早一条记录时间，作为 `initial_capital` 建立时刻的近似；
- 对账器改为 `get_authoritative_realized_pnl(since=对账链起点)`，不再跨资金周期累加。

### 12.2 验证

| 口径 | 数值 |
|---|---|
| 对账链起点 | 2026-09-07 14:24:09 |
| 窗口内已实现（新口径） | **-7.9791** |
| 全历史已实现（旧口径） | -20.9173 |
| 交易所权益差 | -13.04 |
| 残差（改革前） | -19.33 |
| 残差（窗口对齐后，预估） | **约 -5.1** |

- 相关单测 31 passed；全量回归 **5311 passed**；复杂度门禁 PASS（223050/223060）；
- 重启 `READY 10s`、health ok（12:08:06）；
- 11:39:38 的对账行仍是旧口径（db=-20.9173、残差 +7.84）；下一周期（约 12:15）应体现新口径，需复核确认。

### 12.3 结论与残留

- 「账本错账」的最终定性：**是记账区间与基准区间不一致**，不是漏记金额；补录 66 行修复了漏记，
  窗口对齐修复了跨期累加，两者叠加后残差从 -19.33 收敛到约 -5.1。
- 剩余约 -5.1 的构成：未实现盈亏、手续费、资金费与少量未归因，需要后续逐项拆解（P2）。
- 若后续仍有 `gap_alert=1`，属残差超阈值的**真实告警**，不应再屏蔽。
