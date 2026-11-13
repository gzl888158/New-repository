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
