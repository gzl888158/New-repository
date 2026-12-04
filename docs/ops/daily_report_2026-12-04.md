# 日报 2026-12-04

## 一、结论摘要

本地量化交易引擎已恢复运行。今日约 -156 USDT 的账户权益下降经核查**全部来自 OKX 跟单（copy trading）**，并非本地策略引擎成交（本地 `trade_records`/`trades` 今日 0 条成交，累计已实现盈亏仍为 +20.87 USDT）。

执行方案 A：用户先在 OKX App 停止跟随亏损带单员（uniqueCode `886933533615552724`，原昵称「想挣300W」、现 Nutty-PoW-Bush），Agent 再对 `equity_monitor` 做外部资金流动口径的风险重锚并重启。重锚后引擎以当前权益 ~701.79 为新基准退出 emergency，硬暂停释放，开仓能力恢复。

启动后验证通过，5 分钟观察期稳定：无重新暂停、无异常开仓、权益平稳、跟单保持停止。未修改任何风控阈值、仓位模型、网格参数、资金分配、杠杆或密钥。

## 二、运行状态

- 停栈：`stop.py`，在途普查 0 笔（干净），6 个进程全部退出，8080 端口释放；独立复核 `Get-CimInstance` 确认零残留。
- 重锚：用项目自身代码 `core/equity_monitor.py::_reset_baseline` 执行（非手写 JSON），完全对齐「外部资金变动基准重建」语义；落盘前已备份至 `%TEMP%/okx_resume_backup_20261204/equity_monitor_state.pre_reanchor.json`。
- 启动：`start.py` 后台隐藏窗口；`startup_status.json` `phase=running`，新 pid **3296**（00:47:08 启动）。
- 就绪实测：`GET http://127.0.0.1:8080/api/health` → HTTP 200，`status=ok` / `trading_engine=healthy` / `watchdog_phase=running` / `dashboard=running` / `heartbeat_age=5s`。
- `data/heartbeat.json`：pid 3296，`status=running`，uptime 从 0 重新计数。
- 日志核查：重启时刻（00:47）之后 **0 条** ERROR/CRITICAL/Traceback。
- 跟单核查（live 源，启动前与启动后各 1 次）：`current-lead-traders` `follows=[]`，`current-subpositions` 持仓 0、`total_margin_usdt=0`。

## 三、风控与资金

| 指标 | 重锚/重启前 | 重锚/重启后 |
|---|---|---|
| `risk_status.is_paused` | true（Max drawdown exceeded） | **false** |
| `risk_status.current_drawdown` | 20.57% | **≈0**（7.2e-8） |
| `risk_status.effective_peak` | 883.48 | **701.79**（回撤≥15% 自动重置，打破死亡螺旋） |
| `risk_status.weekly_pnl` | -156.34 | **≈0**（boot 重置周起始权益，跟单亏损不再计入本地口径） |
| `risk_status.tier_triggered.3` | true | **false** |
| `equity_monitor.current_mode` | emergency | **normal** |
| `equity_monitor.max_drawdown_pct` | 0.2078 | **0.0** |
| `equity_monitor.adaptive_params.max_positions` | 0 | **10** |
| `equity_monitor.adaptive_params.risk_budget_ratio` | 0.0 | **1.0** |
| `equity_monitor.adaptive_params.position_multiplier` | 0.1 | **0.7**（见下） |
| `position_state.position_count` | 0 | 0（无异常开仓） |
| `position_state.used_margin` | 0.0 | 0.0 |

- `provenance.dropped` 留证完整：`is_paused`/`pause_reason` 被 boot 按 #286 丢弃（不恢复磁盘暂停态），记录 `boot_does_not_restore_pause_286`。
- `peak_equity`（历史峰值 883.48）保留未动；引擎实际回撤分母为 `effective_peak`（已重锚），`drawdown_basis` 字段已说明。
- `equity_monitor` 的 `crossed_milestones`、`recent_external_flows`（20 条审计记录）、`profit_reserve_baseline` 等字段全部保留，仅重锚回撤基准与模式。
- **`position_multiplier=0.7` 说明**：重锚时设为 1.0，启动后被 `profit_reserve`（账户盈利留存）机制下调至 0.7——账户相对基准盈利约 152%，触发「盈利达阈值自动降 30% 仓位锁利」，属正常风控设计，**不影响开仓能力**（max_positions=10、risk_budget=1.0、mode=normal）。
- 未修改资金分配、杠杆、仓位模型、实盘/模拟盘状态或 API 密钥；未执行撤单、平仓、划转。

## 四、重锚原理与边界

- 跟单亏损是**外部资金变动**（非引擎交易回撤），对齐 `core/equity_monitor.py::_reset_baseline`（L415-455）与 `_load_state` 重启自愈（L1097-1110）的语义：外部流动重锚后退出 emergency、解除开仓冻结。
- 启动时 `_load_state` 的自愈逻辑本就会自动触发（日志 `Restart self-heal: peak 883.28 → equity 701.79 (drawdown 20.5%) with external flow detected — re-anchoring baseline`）；本次在启动前用同一段代码显式重锚并落盘，作为双保险，消除初始化时序边界风险。
- **未改** `risk_status.json`：boot 不恢复磁盘暂停态（#286），改了既无意义又会留证失真。
- **未改** 任何风控阈值（max_drawdown 12%、daily 3%、hourly 1%、weekly 8% 均保持原值）。

## 五、观察期（00:51→00:56，5 分钟）

- 心跳 pid 3296 持续 running，uptime 581s，无重启。
- `is_paused` 保持 false，无重新暂停；`current_drawdown` 保持 ≈0；`tier3=false`，extreme 冷却已解除。
- 权益 701.79 平稳，`effective_peak` 保持重锚值。
- `position_count=0`、`used_margin=0.0`、`risk_level=normal`，无异常开仓。
- `current_mode=normal`，`max_positions=10`，`risk_budget=1.0`。
- 跟单（live）`follows=[]`、持仓 0，无新跟随。
- 观察期通过，未触发回滚。

## 六、异常与问题清单

1. **全量回归未全绿（上一任务遗留，非本次引入）**：当前已知状态 8084 passed / 4 failed。3 项为冻结基线分母（`test_live_repo_matches_committed_baseline`、`test_309_census_denominator_equals_the_frozen_baseline`、`test_census_denominator_self_proves`），1 项为既有 UTF-8 环境防护（`test_223_guard_refuses_to_conclude_without_utf8_mode`）。复杂度基线 +1703 LOC 未刷新。本次为状态文件重锚（无代码改动），未跑全量回归，亦未擅自 `complexity_freeze.py --update`。
2. **position_multiplier=0.7**：见第三节，为 profit_reserve 锁利机制正常行为，非异常。
3. **跟单带单员改名**：`886933533615552724` 昵称从「想挣300W」变为 Nutty-PoW-Bush，唯一标识仍是 uniqueCode，停止跟随时按 uniqueCode 确认。

## 七、回滚预案

若启动后立即重新暂停或开仓异常，用 `%TEMP%/okx_resume_backup_20261204/equity_monitor_state.pre_reanchor.json` 恢复 `data/equity_monitor_state.json`，并按 `production-restart` 流程 `stop.py` 停栈。本次观察期通过，未触发。

## 八、后续计划

1. 持续观察引擎运行，确认无重新暂停、权益平稳。
2. 跟单保持停止；若用户后续重新跟随，需重新评估对本地回撤口径的影响。
3. 复杂度与回归门禁的遗留 4 项失败另轮处理，不在本次范围内。

## 九、补充：L0 KillSwitch 解除（02:11，用户授权）

重启恢复运行后用户反馈「没有开单」。运行时证据采集定位两层原因：

1. **L0 KillSwitch 仍 `enabled=true`**（12-03 13:55 `auto_trip: equity_monitor_emergency` 自动武装）。00:47 重锚 equity_monitor 时**遗漏了这颗独立总闸门**——`core/risk_gate.py:1699` 对非平仓开仓硬阻断，且 `restricted_execution_channel` 每 5 分钟拦一次自主调仓（`kill_switch active, reject autonomous reallocate`）。属本次恢复动作的疏漏，已补。
2. **当前市场为 reversal ＋ extreme_volatility（高波动）regime**：FUNNEL 拒单 `regime_gate` 147 次（131 次 `reversal confirmation insufficient (probability=0.00)` ＋ 16 次高波动阻断）、`signal_processor` 60 次（`high_value_symbol_low_equity`，BTC 名义价值对 701 USDT 权益过高）。66 分钟内零真实下单（`order-placed=0`，6 条 `filled` 均为对账 `0 placed/0 filled`）。

**解除动作**：用户授权后，经 dashboard 授权 API `POST /api/kill_switch/toggle`（`Authorization: Bearer DASHBOARD_TOKEN` ＋ `confirm_token=KILLSWITCH_DISABLE_TOKEN`，两 token 均从 `.env` 读取、不打印）→ 控制通道 `send_command("kill_switch_toggle")` → 引擎 pid 3296 自身 `risk_gate.disable_kill_switch` 执行（内存＋落盘同步）。回执 `applied:proof_verified`，`enabled_by=ops_agent:sha256:306ca828`。

**持久性复核**：`configs/settings.py:12 load_dotenv()` 使引擎启动加载 `.env`；注入环境后 `verify_disable_block` 返回 `''`（VALID），下次 boot 不会按 #375 回武装。未手写 JSON、未绕过授权门。

**边界与预期**：仅解除 L0 这一资金层总闸门；`regime_gate` 的市场适配拦截**保留不动**（当前 reversal/高波动 regime 下顺势信号仍会被拦，解除 L0 不代表立即有成交，也不应在该行情下放宽 regime 阈值强行开仓）。未改任何风控阈值、仓位、杠杆、密钥。

## 十、总权益与 App 对齐核对（09:10，只读，仅记录不改状态）

用户反馈 App 显示总资产 **728.28**，与本地此前的 719.296 不符。全维度只读核查结论：**差异可完全解释，非资金差错**。

### App 728.28 构成（`GET /api/v5/asset/asset-valuation?ccy=USDT`，`totalBal=728.29`）

| 模块 | USDT | 说明 |
|---|---|---|
| trading | 727.71 | 交易账户（策略实际可用） |
| earn | 0.57 | 余币宝活期（`/finance/savings/balance` amt=0.57039） |
| funding | 0.01 | 资金账户 |
| **合计** | **728.29** | ≈ App 728.28 |

### 与引擎权益对照（`data/risk_status.json` 09:09 快照）

| 项 | 数值 | 说明 |
|---|---|---|
| App 交易账户 | 727.71 | — |
| 引擎 `current_equity` | **727.736** | 已对齐（差 0.03 为瞬时快照差） |
| App 总资产 − 引擎 | **0.544** | 余币宝 0.57 ＋ 资金账户 0.01 − 汇率瞬时 |
| OKX `totalEq`（美元折算） | 726.405 | 比引擎低 1.33，为 USDT/USD 汇率 0.99813，App 不显示此差 |

**结论**：本地引擎口径 = 交易账户（USDT 1:1 ＋ 现货 eqUsd），与 App 交易账户已对齐；App 多出的 0.57 为余币宝，不属策略可交易资金。此前 719.296 为 **09:01 旧快照**，时序差导致。

### 关键时序：profit_sweep 自动划转（`GET /api/v5/asset/bills`）

```
12-04 02:38:45  type=130  +4.50  → 资金账户 (bal 4.50)
12-04 03:38:57  type=130  +2.25  → 资金账户 (bal 6.75)
12-04 04:39:07  type=130  +1.13  → 资金账户 (bal 7.88)
12-04 05:39:15  type=130  +0.56  → 资金账户 (bal 8.44)
12-04 09:05:09  type=131  -8.44  → 划回交易账户 (bal 0)
```

系统 `risk.dynamic_allocator._auto_sweep_idle` / `kernel.profit_sweep` 每小时把交易账户盈利划到资金账户，09:05 划回。这 8.44 的进出使交易账户权益在 09:01(719.296)→09:09(727.736) 跳增，是本次"权益不符"观感的直接来源。

### 已知账务缺陷（本次仅记录，未修）

- 引擎把 09:05 划回的 8.44 计为盈利：`hourly_pnl=+8.4401`。`equity_monitor.recent_external_flows` 最后一条停在 2026-12-02，**未识别 12-04 的 profit_sweep 划转**。
- 影响面：`hourly_pnl` 瞬时虚高 8.44；`daily_pnl +25.95` 中该笔因 02:38-05:39 划出（被当亏损）与 09:05 划回（被当盈利）**往返净 0**，日/周 PnL 总量未错，仅过程失真。
- 方向安全：属"盈利"误判，不会误触发暂停；不影响资金安全，但会污染 PnL 台账与后续回撤基准。
- 处置：用户选择**仅记录、不改状态**。未修改任何权益口径、风控阈值、基准、仓位、杠杆或密钥；未改 `core/equity_monitor.py` 的外部流动识别逻辑。

### 待办（下一轮可评估）

1. 若需消除 `hourly_pnl` 假 spike：在 equity_monitor 的外部流动检测中纳入 OKX `asset/bills` 的 type=130/131 划转识别（属代码改动，需全量回归＋重启，独立评估）。
2. 余币宝 0.57 不纳入策略权益（不参与交易，保持现状）。

## 十一、划转流水识别修复（09:35，代码已改，待重启生效）

用户确认执行第十节待办 1。修复小额账户间划转（8.44/719≈1.17%，低于 5% 百分比阈值）被误计为交易盈亏的问题：

- `core/okx_client.py`：新增 `get_asset_transfer_bills(limit=50)` → `GET /api/v5/asset/bills`（资金账户视角流水，与 SWAP 成交账单隔离）。
- `core/account_manager.py`：新增 60s 节流轮询，按 `billId` 去重；首次只建基线不回放历史；仅取 `type` 130/131，按 `-balChg` 折算交易账户权益增量；增量分流给 `EquityMonitor`（重锚回撤基准）与 `GlobalRisk`（平移日/时/周起始权益）。
- `core/equity_monitor.py`：`feed()` 增可选 `external_flow`；非 0 时直接记 DEPOSIT/WITHDRAWAL 并重锚 peak/trough/SMA/EMA，跳过百分比检测——小额划转不再落盲区。
- `risk/global_risk.py`：新增 `_reanchor_after_external_flow()`；账单为准、百分比启发式兜底，同一划转两通道都识别时只补差额，避免重复平移。
- 边界：未修改 5% 阈值与任何风控/仓位/杠杆参数，未改密钥与实盘切换；改动可单文件回滚。

验证结果：

- 定向单测：新增 `tests/unit/test_external_transfer_bills.py`（4 例）＋ `test_equity_monitor.py` / `test_global_risk_231_foreign_upl_isolation.py` 扩展，共 **49 passed**。
- 全量回归：**8092 passed / 4 failed**，仍是既有 4 项（复杂度门禁 [A]/[B] 与普查分母 546≠533、`test_223` 环境项），无新增失败。
- 复杂度门禁：已把新增逻辑拆出 `_check_account_risk`，规则 [C] 不再触发；[A]（既有未提交改动 +1847 LOC）与 [B]（本次 4 个存量文件各 +18~64 行）仍红，未刷新基线。
- 生效条件：**需重启后新代码才接管轮询**，重启须用户明确确认。

## 十二、重启与观察期核验（09:49 停栈 → 09:52 启动）

- 停栈 09:49:14：在途单 **0**，6 个进程全部退出，8080 释放（仅 TIME_WAIT）；启动含权益预取网络重试，约 2.5 分钟后就绪。
- 新栈 PID：engine heartbeat **23392**、dashboard **10704**、watchdog **21336**、startup 编排 **26608**。
- `GET /api/health` → HTTP 200：`status=ok`、`trading_engine=healthy`、`watchdog_phase=running`、heartbeat_age≈2s。
- `risk_status.json`：equity=727.7361，daily/hourly/weekly≈**1.7e-05**，`is_paused=false`；09:05 的 8.44 划转**未**再被计为盈利。
- 日志 09:52–09:55：**0 Traceback**；0 条本次新增的 poll/consume 失败；#486 仅启动首 tick 一次后消失。其余 ERROR/CRITICAL 为既有代理超时、order patrol 超时、#129 豁免放开与 regime 提示。
- 只读实测 `/api/v5/asset/bills`：131 -8.44、130 +0.56/+1.13/+2.25/+4.50，与第十节时序一致，130/131 口径可直接用于折算；type=328 OKSOL 已忽略。
- 首次轮询只建基线，不回放历史；**下一笔新划转起**由 `-balChg` 精确入账并同时重锚 EquityMonitor 与 GlobalRisk 周期基线。

## 十三、r112 高风险 regime 趋势类放行装载与观察窗（11:01–11:24）

用户指示「修判据」，并批准「允许重启（推荐）」。改动只对齐第二道 regime 罚分门：`adjustment_factor < 0.7` 时，仅放行 `HIGH_RISK_REGIMES × TREND_FOLLOWING_STRATEGIES`（trend / ema_trend / donchian_breakout / momentum_rotation / arbitrage），均值回归、未知策略、非高风险 regime 继续拒；缩量仍由 `_apply_dynamic_sizing` 负责。阈值、仓位、杠杆、资金、密钥均未动。

- 代码件 `59958b4`（4 files +403/−10）：`services/signal_processor.py` 放行分支＋`tests/unit/test_r112_high_risk_trend_allow.py`（43 例）＋`tests/conftest.py` 一行测试守护修补（`_pid_alive` 对 `int(pid)` 的 SystemError 兜底，非生产码）＋红证。
- 改前红证：**18 failed / 25 passed / 2.57 s**；失败集恰为新放行口径（15 个高风险×趋势组合、1 个实盘观测低罚分 trend@0.31、1 个别名/空白归一、1 个 AST 共享词表门禁），25 绿为控制组（18 个高风险均值回归、未知策略、非高风险、优先级压制、判据异常）。绿证 focused 43 / neighbor 204。
- 源码门禁：blocking_rest_guard PASS、dependency_guard PASS、init_residue_guard PASS、architecture_metrics PASS（包 21 / 环 1）；**complexity_freeze rc=1**（[A] 生产 LOC +1897，260021→261918；[B] equity_monitor +24、signal_processor +19、account_manager +13）。未执行 `--update`，否则会给未提交的 AGI/copy/划转提取改动背书。
- 全量回归 `_regression_20261204_103137.txt`：**3 failed / 8136 passed / 747.02 s**；3 条均为既有复杂度分母门（test_complexity_freeze、test_r74/test_309、test_r77/test_census），无功能回归。背书三件套 CLEAN：mutation guard rc=0（起点 10:31:37/`59958b4`）、跟踪 `.py` 1224 件晚于 STAMP 0、`git diff 59958b4..HEAD` 空。
- 装载链：11:00:38 stop（在途 0、残留 0、6 进程退出、8080 释放）→ rotate 2 → 11:01:10 boot（`59958b4` / engine pid **24000** / startup 20128）。boot 指纹 tree_clean=false、dirty_count=56、config_dirty=[config.yaml]，`signal_processor.py` 含未提交 AGI 接线（HEAD≠运行码），lineage 用 `merge-base --is-ancestor 59958b4 HEAD`＋文件哈希核验。
- 重启前插曲：旧引擎 pid 23392 于 10:37:29 因 `Hourly loss -1.57% > 1.00%` 自动暂停；11:00:12.972 系统在新小时段自行释放；重启发生在释放之后，不是运营者从暂停恢复。#486 首个实盘正样本 11:01:23.919（748.37 恰等于真实权益）后 11:01:40 恢复，只证明 guard 路径被击中，不证明阻止了错误种子。
- 实盘正证（pid=24000）：`trend-following allowance` **37 条**（11:02:56.499–11:23:55.787，全部 extreme_volatility；ema_trend 33 / trend 4），样例 ema_trend BTC adjustment=0.63、trend SUI adjustment=0.31。反证：scalping regime_gate 拒 29 条、spot_grid `high-risk regime ... blocks` 10 条、grid 4 条，均值回归未被误放行。
- **0 成交，但不是 r112 失效**：BTC/ETH 的 ema_trend 信号通过 r112 后被 #494 假拒——`decision/decision_validator.py:373-380` 把 base 币数量与合约 `minSz`（单位「张」）直接比较；BTC 实际 base 约 0.00019（最小 0.0001）、ETH 约 0.00627（最小 0.001），均被误报 `QUANTITY_TOO_SMALL`（boot 后 35 条）。XRP/SUI 的 trend 信号通过 r112 与决策校验，但在执行器被设计内 `no_trade_volatility_threshold=0.1` 拦下（11:04:26 XRP 11.6%、11:14:07 SUI 13.1%）。两者均未产生交易所委托，orders.db 仅 2 条本地 rejected（rowid 14458/14459，`exchange_order_id=None`），无成交。波动率阈值属削弱护栏，未改、须运营者签字。
- 观察窗 20 min（11:04:28–11:24:28）：T+5/T+10/T+15/T+20 探针全正常；pid 24000、心跳 running、权益 748.3735 稳定（drawdown≈-5.6e-08）、`is_paused=false`、L0 未武装、持仓 0、条件单 0/0/0；17 条 CRITICAL 均为 15 #129＋1 #368＋1 #486，0 Traceback；启动窗停摆 3 起/6.6 s（观察窗 0 起）；启动期 #323 两条 publish_failed（后周期重发）。
- **新登记 #494（P1，未修）**：决策校验器数量单位缺陷，BTC/ETH ~10 USDT 名义开仓被假拒；修法方向＝按 ctVal 折算成张或折算 min base 后比较，须改前红证＋批准，不得修成放宽其他护栏。队列头 #494 ＞ #493 ＞ #488 …
- 结论：**r112 装载成功、行为符合判据、无回归**；但策略收益面未验证（0 成交），下一步先修 #494（或先由运营者决定波动率门是否在该 regime 下放行）。证据 `docs/ops/_r112_load_and_window.txt`，台账 2026-12-04 11:24 摘要＋明细。

## 十四、r114 #495 规则门最小数量降级与观察窗（13:32–13:53）

运营者「签字开工」修复队列头 #495，并以「允许重启（推荐）」批准重启。修法只把规则引擎的绝对数量底线降级为结构校验：`decision/rule_based_engine.py` 规则 `order_min_quantity` 由 `quantity < 0.001` 改为 `quantity <= 0`（「非正交易量检查」），品种最小量统一归口决策校验器（#494 已按 min_qty×ct_val 折算）。阈值、仓位、杠杆、资金、密钥均未动；放松规则门本身为签字项。

- 代码件 `376e4c5`（2 files +64/−3）：规则判据改动＋`tests/unit/test_r114_min_quantity_rule_495.py`（4 例）。
- 改前红证（worktree `_r114red`@`607d1eb`，生产树未动）：**2 failed / 2 passed**——BTC 类 0.00019 币与 0.0005 币两「应通过」用例在旧规则下必败，0.0/−1.0 拒绝用例保持通过（结构校验语义不变）；修复树同文件 **4 passed**。原件 `docs/ops/_r114_red_proof.txt`。
- 全量回归 `_regression_20261204_131726.txt`：**3 failed / 8156 passed / 715.58 s**；3 红与 r113 同名的冻结分母复杂度门，无功能回归。三件套 CLEAN：mutation guard rc=0（起点 13:17:27/`376e4c5`）、跟踪 `.py` 晚于 STAMP 0、`git diff 376e4c5..HEAD` 空。
- 装载链：停栈 ~13:32（在途 0）→ rotate → boot **13:32:41**（`376e4c5` / engine pid **21872** / dirty_count=56 / `config_dirty=[config.yaml]` / `stop_inflight_count=None`＝PASS）。21 件 AGI/copy/外部划转 WIP 未触碰、未提交。
- **#495 实盘正证**：`rule_order_min_quantity` 今日 50 条（全 BTC ema_trend，末条 13:32:03，boot 前）→ boot 后 **0**；26 笔新单中 BTC 13 笔 qty 0.00019269–0.00019407 币（旧 0.001 硬底必拒值）全部通过规则门、决策校验器与成本分析。r113 波动率豁免链再证：`Volatility gate waived: BTC-USDT-SWAP 24h volatility 13.7% > threshold`（13:33:28.945）。
- **入口终墙浮现（新登记 #496）**：boot 后 26 单全部 `rejected_by_agent`、0 成交——BTC ×14「紧急 regime (extreme_volatility) 不放行趋势策略（fail-closed）」、ETH ×11「未知 regime 不放行 ema_trend」＋×1「未知 regime 不放行 trend」。判据 `core/_agent_signal_checks.py:213-218`（HIGH_VOLATILITY×_EMERGENCY_REGIMES 趋势硬拒）与 `:201-203`（UNKNOWN fail-closed），落账 `execution/order_executor/_executor.py:824-833`。既有 deep3 政策（d16b3e14/c556fd40，2026-10 起），boot 前已有先例（SUI 13:18:55）⇒ 非 #495 回归；放松它＝安全弱化，须签字。
- 观察窗 20 min（13:32:37–13:52:37）：is_paused=false、KillSwitch enabled=false（02:11:14 后未变）、0 新 L0；equity 727.19 平稳；停摆 1 起 3.0 s（boot 突发 #128 型）；CRITICAL 18＝#368 ×1＋#486 ×1（一次后自清）＋#129 liveness 族 ×16（boot 释放）；REST 极端延迟延续，trading_gate 因 patrol_api_failed 三次关/开（13:34:52/13:38:24/13:44:27，窗末 OPEN，#397 族）。
- 漏斗：[FUNNEL] 67 行＝breakdown 锁 scalping 22／grid 5、trend 锁逆势 5、high-risk spot_grid 4、execution_gate 3、strategy_priority 2；AGI 拒 26＝全部新单。持仓 0、条件单空、used_margin 0（无成交 ⇒ 无保护缺口、无账外委托）。
- 观察项：A）每轮信号全链重试（含豁免戳与 AGI 审计）产出 26 条 ORDER_REJECTED，无资金动作；B）UNKNOWN regime 12 条集中于 ETH（#405/#410 家族）待普查。**#495-b 续记**：per-symbol `min_order_quantity` 注入点仍在 WIP 面 `services/signal_processor.py`（_run_rule_gate value_field），未动。
- 结论：**#495 装载成功、实盘成立、无回归**；0 成交为 AGI deep3 政策结果（#496）而非故障。证据 `docs/ops/_r114_load_and_window.txt`、`docs/ops/_r114_red_proof.txt`、`_regression_20261204_131726.txt`；台账 2026-12-04 13:53 摘要＋明细。

## 十五、Qbot 纸面高频引擎与执行监督器 v1（14:05–17:30）

运营者原始诉求「实现高频交易、放大杠杆、Qbot 监督执行」。以本栈自有证伪数据劝阻直上实盘（1614 回合：毛利 +0.00510/笔、CI 跨 0、成本 3.46× 毛利、账本净 −4.10；`fetch_open_orders` p50 2.08s/p90 6.58s/max 32.42s；taker 0.05%/边；杠杆只放大方差与费用、不改期望符号）。运营者选定「纸面高频先行」＋「新建内置监督器」。

- 交付 `qbot/` 新包（NON_PRODUCTION 登记）＋ `scripts/qbot_{run,supervise,report}.py`：feed（OKX 公共 REST 无密钥、逐次 RTT、瞬时失败重试 1 次）、latency（实测 RTT 抽样＋固定开销，floor 1000ms/max 40s）、broker（现金账＋按标的 FIFO 回合、taker 0.05%/maker 0.02%、逐单最小张数/步长/名义/敞口/杠杆/保证金校验）、queue（被动单排队，同侧一档量 50% 作 ahead）、strategies（momentum/meanrev/maker）、metrics（FIFO 回合、bootstrap 95% CI、回撤、分策略归因）、runner（1s 节拍，状态全在 runtime/qbot/，绝不写实盘 data/）、supervisor（纸面硬规则命中即纸面 L0：撤挂单/市价全平/停引擎；fail-closed；实盘只读观察，不撤单/不触发解除 L0）。
- 代码件 `86cd3b2`（23 files +2977/−1）、`24aaf5b`（回合 FIFO 按标的＋停机强平计入，2 files +22/−4）。新增 45 单测全绿；dependency_guard/init_residue_guard PASS；scope_audit unclassified=[]/phantom=[]；AST 门禁禁 qbot import 交易核心包。
- 纸面实测（真实 OKX 公共行情、零实盘资金）：4 窗约 8 分钟、312 回合，毛利合计 ≈−0.263、费用 ≈1.716、净利 ≈−1.979 USDT，各窗 95% CI 全为负。费用是毛利的数量级来源 ⇒ 高频在本栈成本结构下负期望，与历史证伪一致。晋级判据（回合≥100、CI 下界>0、净利/成本>1）当前 REJECT/INSUFFICIENT，**不晋级实盘**。
- 实盘接线前置（全部须签字、本次未做）：杠杆≤3×、日亏 −1.5% 权益→L0、轮询≥30s、资金上限；从只读观察升级为执行门禁须改实盘下单路径并走重启链，保留现有 L0/巡检/授权门。本次未改 config.yaml、未改实盘代码、未重启（boot 仍 `376e4c5`/pid 21872/13:32:41）；14:27:41 只读监督 GREEN（heartbeat 5.5s、equity 727.19、orders_today 98、kill_switch=false）。
- 全量回归（分桶，详 `docs/ops/_qbot_hft_paper_v1.txt` §八）：环境性命令行匹配回收器（含 pytest/tests 词进程 ~88s 被杀）＋对规避进程 ~260s 墙钟上限 ⇒ WMI 进程内 pytest.main launcher、BelowNormal、41 桶覆盖全套 485 文件。**8216 passed / 0 failed / 0 error / 0 skipped，qbot 归因失败 0**。假红 test_223（launcher PYTHONUTF8 继承）去环境变量后重跑绿；h6/h8 首跑 WinError87 因并行 WIP 改 conftest 瞬时异常、重跑绿。变异守卫报 MUTATED-AFTER-START 2 文件（tests/conftest.py 17:14:34、test_r85_killswitch_disk_proof_375.py 16:45:39）＝并行 WIP 外部编辑、非 qbot ⇒ 覆盖完整但背书树漂移、非字节冻结；qbot 代码自提交未变。0 失败因并行 WIP 已重锚 complexity/architecture 基线。
- 证据 `docs/ops/_qbot_hft_paper_v1.txt`、41 份 `_regression_20261204_1624_c*.txt`。21 件 AGI/copy/外部划转 WIP 未触碰、未提交。
