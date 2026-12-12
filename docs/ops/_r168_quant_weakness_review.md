# r168 量化短板深度分析＋强化计划（只读，2026-12-12）

- 窗口：2026-12-12 14:40–15:05 本地（取证回溯 30d；实盘引擎自 02:42 起处于 EXTREME 熔断暂停态）。
- 性质：只读分析与计划，不改配置、不重启、不下单/撤单/划转、不碰暂停/L0/shadow/手动仓；所有恢复与变更须用户另行发令。
- 一句话结论：当前主要短板不在“信号数量”，而在 **账户混用（手动仓与引擎同账户）→ 风控/账本口径污染**、**多套账本不可对账**、**执行链路慢 I/O** 三层叠加。30d 净盈亏 ≈ +0.02U（费用 2.62U），唯一可保留的正期望家族是 grid（30d +1.94U/33 笔）；r166 所称“30 天 +21.5U”实为 10-14 起约 60 天的全表累计（且跨 90→900→50U 权益时代），不能作为当前 6U 帽下的期望证据。

## 1. 当前运行基线（2026-12-12 14:50 实读）

| 项 | 事实 |
|---|---|
| 引擎 | boot 2026-12-12T01:53:25，commit **00b91ca**（r166/r167 后），pid **22788**，heartbeat running；dirty=988、dirty_py=[]、config_dirty=[]（既有未跟踪 docs） |
| 运行态 | `risk_status.is_paused=True`，原因 `EXTREME Circuit breaker: rapid_drawdown (manual reset required)`；自 **02:42:17** 起锁停约 **12h** |
| 权益 | `current_equity=50.3058`、`effective_peak=51.9540`、`engine_peak=51.5838`、`current_drawdown=3.17%`、`daily_pnl=-3.6056`、`repair_id=pr-1326aee28d3a` |
| 暂停双源 | `risk_status.is_paused=True` ↔ `risk_gate_status.trading_paused=False`（L4 导出：daily_pnl=-1.25、daily_trades=5、consecutive_losses=4、leverage_reduction_active=true）；导出代码只含 L4/L5，不含全局熔断 |
| 配置 | r150 保守方案已还原：scalping/spot_grid=False；grid 0.7/trend 0.3；focus=XRP、single_position=true；min_risk_fraction=0.18、max_order_usdt=6.0、min_notional_usd=5.0；max_total_leverage=2.0；tier leverage 2 |
| 本金口径 | `trading.total_capital=21`，但账户权益 50.3（12-11 17:03 流出 −11.02U；12-12 01:48 充值 **+30.07U**）；计划的 21U 限额与实际权益已脱钩 |
| 引擎仓位 | 仅 SUI-USDT-SWAP grid short −5（均价 0.5818，mark 0.5859，保证金 1.45U，2x，uPnL≈−0.02U，14:49 仍在） |
| 手动仓 | 同账户存在操作者手动仓（AT short 等），白名单 `data/manual_override_positions.json` 已登记 **30 条**（最早 11-16，多条陈旧）；02:40 AT 保证金 21.56U ≈ 权益 43% |
| 今日委托 | 02:34 SUI grid sell 10 成交；**08:44–13:34 四笔 `risk_l3` 账户级减仓成交**（AT buy 745 @0.15001、XPL sell 6825 @0.02556、SOL buy 19.47 @57.67、ETH buy 0.211 @1457.51）；12:00 PONS sell 1645 被拒；**02:42 后引擎自身零开仓** |

12-12 熔断链（pause_journal）：02:11 minor→02:12 恢复；02:21 major→02:27 恢复；02:32 minor→02:33 恢复；**02:42:17 extreme → 02:42:19 escalate（manual reset required）**，此后未恢复。

## 2. 量化短板清单（按严重度）

### P0-1 账户混用：手动仓把风控、账本、暂停全部拖下水

事实与量化：

- 手动仓规模远超引擎本金：02:38 used_margin≈24.5U（≈权益 49%），AT 单币保证金 21.56–22.46U（占权益 43–48%），XPL 08:46 平仓名义≈174U、SOL 11:59 平仓名义≈1123U、ETH 13:34 平仓名义≈307U——均非引擎 21–50U 资金体量应出现的敞口。
- 权益含手动仓浮盈亏 ⇒ 全局熔断按总权益波动触发：今日 `Circuit breaker triggered` **165 次**、`EXTREME rapid drawdown` **11 次**（00:57/02:42/03:43/07:01/08:01/09:01/10:01/11:01/12:01/13:34/14:34）；`Drawdown reduce FAILED: no positions to reduce` **1,435 次**（00/01/05–12 时，单小时最高 215 次）；`Position loss % exceeds full close threshold` AT 408×2 行、XPL 302×2 行、PONS 42×2 行；`LIQUIDATION WARNING` 199 条；manual_override 跳过回执 290 条（全局减仓 129／孤儿止损 83／条件单 71）。
- 02:42:17 EXTREME 日志称 “force liquidating ALL positions”，但 02:42–08:44 无对应委托/成交——本地仓仅 SUI grid −5，其余为手动/foreign 被跳过；**熔断对“看得见的权益”开火，对“碰不得的仓位”无法执行**。
- “不碰手动仓”并非硬保证：08:44:10 全局风控判 `skipped:foreign_position`，08:44:12 L3 持仓风险仍建 50% 减仓单，08:44:22 日志才 `#129 … AT 重新出现持仓 ⇒ 回到保护集合`，08:44:27–34 该单成交；08:46:52 报 XPL 孤儿仓，08:46:54 即卖出 6825，08:46:55 才把剩余 1365 登记白名单；12:00 PONS 卖 1645 被拒后才登记 329。
- 日志面：error 日志 3,642 ERROR / 499 CRITICAL / 274 TimeoutError / 0 Traceback，体积 36.9MB/日；绝大多数为上述重复处置与跳过回执。

根因：同一 OKX 账户承载“引擎资金 + 操作者手动交易”；全局风控以账户总权益为分母，但处置链以引擎本地持仓为对象；白名单保护存在“在场性判定/队列时序”竞态；`drawdown_reduce` 用本地空仓去执行账户级减仓，必然空转。

影响：虚假熔断、真实仓位被自动减仓、风险预算被手动仓吃掉、暂停后 12h 无法交易；任何“策略表现”都被手动仓的 3–30U 级浮动污染。

### P0-2 账本不可对账：“+21.5U”是口径误读

| 口径 | 数值 | 说明 |
|---|---|---|
| `trades` 表 30d（11-12 起） | **+0.023U**，111 笔，费用 2.6157U，胜率 52.3%，均赢 0.1228/均亏 −0.1340 | 当前引擎真实平仓账本（10-14 起共 270 行） |
| `strategy_performance` 全表累计 | **+21.518U**，266 笔 | 源码 `core/data_cleaner.py:_refresh_strategy_performance` 从 `trades` **全表**重算（无日期过滤），即 10-14→12-12 约 60 天累计，覆盖权益 90→900→50U 时代；grid 189 笔 +21.57U、胜率 59.3% 即 r166 “30 天 +21.5U、59%”来源——**并非 30 天，也非当前 6U 帽口径** |
| `trades_archive` | −24.755U，1,405 笔，费用 8.163U | 更早历史（grid 1,159 笔 −14.47U） |
| `trade_records`（closed） | −36.838U，848 笔，费用 25.009U | 含 sync −50.8U（费用 12.8U）、bill_backfill +24.6U、grid −19.8U；存在重复行 9 组/多 13 行；代码注释称 43% pnl=NULL（未复核） |
| `equity_curve.realized_pnl` | +19.581U（12-12 04:00 后恒定），total_trades=269 | 与当日 trades +0.0533、trade_records 变动均不一致 |
| `pnl_reconciliation` 最新（14:04） | okx_total_pnl **+3.215** vs db_realized **−46.963**，discrepancy **50.178**，gap_alert=1 | db 侧符号/基数疑似破损 |

- 权益曲线本身不可作 NAV：日快照出现 0.53 / 178.71 / 802.94 等量级跳变（11-22、11-26、12-01），未区分充值/提现/划转/数据源切换；12-12 权益 21→48→51 的主因是 01:48 充值 +30.07，不是交易盈利。
- 30d grid 分币种（`trades`）：SUI 7 笔 +1.456（7/7）、XRP 13 笔 +0.920（61.5%）、ETH 2 笔 +0.354、ARB 11 笔 **−0.791**（45.5%）。grid 30d 合计 +1.938U/33 笔（66.7%），费用 0.2565U——费率/毛利约 9%，仍是正期望但体量只有“全表累计”的 1/11。

影响：无法用账本证明任何加码决策；阶段门禁（≥20 笔净≥0、成本≤30%）在不同口径下可被“通过”或“否决”；对账缺口 50U 属于必须止血的 P0。

### P1-3 收益结构：去掉 grid 后是负和游戏

- 30d 全策略：111 笔净 +0.023U；毛利（盈利单合计）7.124U、毛损 −7.101U、费用 2.616U ⇒ 费用/毛利 **36.7%**（高于 30% 验收线），均赢/均亏 **0.92**，盈亏平衡胜率≈52.2%，实际 52.3% ⇒ 期望≈0。
- 分家族 30d：grid +1.938（费用 0.257，费/毛利约 9%）；ema_trend −0.001（费用 0.334；SL 12 笔 −3.136 对 TP/锁盈 +3.184）；trend +0.060；spot_grid −0.385；scalping +0.243（5 笔、胜率 20%，样本内彩票）；sync −1.831（3 笔、费用 1.757，12-05 强制同步坏账）。
- 成本算术：6U 名义 × 0.6% 间距 ≈ 0.036U 毛利；往返成本 0.165% ≈ 0.0099U（27.5%）；实际全策略 36.7% 说明滑点/止损损耗在吃掉 edge。影子 v2 的 cost_gross 45.8%、SL-never 45.45%、净 −0.409U 与之一致。
- 结论：**grid 可以留，非 grid 家族在当前本金/成本结构下是负和**；ema_trend 的“盈亏比<1 + 胜率≈50%”结构不可加码。

### P1-4 策略路由与资金规模不匹配

- 12-12 单日 `signal_rejected` **1,122 条**：Global breaker 680、capital_focus 138（symbol 123＋strategy 15）、risk_gate 120、below_min_notional 78、regime 30、position_capacity 18、exposure 10、decision_validation 20、其余；`REGIME_SWITCH` 840 条。
- 21U 计划已定“趋势族需权益 ≥27.8U 才能过 5U 地板”，但当前仍启用 trend(aut0)/ema_trend/donchian，持续产生无效信号与 REST/CPU 消耗。
- `single_position=true` + focus=XRP 仅约束信号路径；grid 走自身层级路径，实际同时持有 SUI short、并曾在 ARB/ETH/BTC 挂单——**单仓/单币语义并未端到端成立**。聚焦门饥饿旁路（900s idle→300s bypass）又会周期性放行非聚焦信号，语义随窗口漂移。
- `strategy_priority` 在信号层有硬编码 `_priority_map`（scalping/grid/trend 均 2），配置优先级对 admission 不生效（r165 已证实）。

### P1-5 执行链路慢 I/O（可直接损伤网格边缘）

- 12-12 `fetch_open_orders` 慢 I/O 共 **6,500 次**：p50 **1.84s**、p95 **7.36s**、max **23.4s**、>1s 占 **75.7%**（4,922 次）。
- TimeoutError 274 条；`#169 Reconciliation: failed to fetch exchange positions 39 次 / orders 25 次`；EnterpriseSync `position_ws` gap 1–4s 反复出现。
- 对 0.6% 间距、5–6U 名义的网格，1–23s 的轮询延迟足以错过层级/止盈触发；也是重复撤挂、幽灵单与日志噪声的来源之一。

### P2-6 工程与运维债

- 回归 5F 为既有族（复杂度冻结/r74/r77/r85/test_223），r118 WIP 未触碰；本轮无代码改动，不新增红。
- 风控处置空转与日志刷屏：1,435 次 `no positions to reduce`、752×2 行 full-close threshold、290 条跳过回执；`manual_override_scope` 跳过按 CRITICAL 限频、回执按 WARNING 不限频，量大且不可行动。
- `risk_events.message` 中文在 DB 中乱码（编码问题）；白名单 30 条中约 2/3 为 11 月陈旧条目；`trade_records` 有 9 组重复；`equity_curve` 混入充提/跨资产量级。
- 进程链经核对为“venv 壳 → system python worker”的父子启动链（watchdog 29076→29500→5096→22788；dashboard 32572→31020），非双栈，不列为缺陷，但排障时易误判。

## 3. 强化计划（不执行，待用户选择与发令）

### R1（P0，0–2 天）：先止血——隔离、对账、暂停单源、手动仓铁律

1. **账户隔离（推荐 A）**：为引擎开 OKX 子账户，仅划转计划本金（21U，或按 50U 重新标定并同步所有限额）；手动仓留在主账户。验收：引擎权益/保证金/浮盈亏不含手动仓；熔断只对引擎子账户；`daily_pnl` 与子账户账单一致。
2. **账本单一真源**：以 OKX bills（成交/费用/资金费/充提）为唯一真相，每日重建 NAV 与逐笔归因；`trade_records` 去重（9 组/13 行）、修复 pnl NULL 与 db_realized 符号；`strategy_performance` 改为“当前本金时代/固定窗口”口径并标注区间。验收：连续 3 日 `|db_pnl − okx_pnl| ≤ 0.1U`（或 ≤0.5%），gap_alert=0。
3. **暂停单源**：把全局熔断状态并入 `risk_gate_status.json`（reason/owner/reset_required/last_update），dashboard 只读该源；reset 必须 operator_signed + 二次确认 + 审计行。验收：`is_paused` 与 `trading_paused` 一致率 100%；dry-run 复位流程可复现。
4. **手动仓铁律**：明确二选一——(a) 硬不触碰：L3/全局/系统链对白名单 symbol 一律 skip 并告警，不建单；(b) 显式接管：白名单条目增加 opt-in 标记与到期时间，只有标记为可接管的才允许处置。同时修复“判无仓→放开→成交前又恢复保护”的提交出口竞态。验收：未 opt-in 的白名单 symbol 自动下单数 = 0（回归测试钉死）。
5. 清理白名单陈旧条目（30→当前实际持仓），但**删除方向只依据“交易所确认无仓”**，不以年龄放开（遵循 #129 口径）。

### R2（P1，3–7 天）：策略收敛与成本门禁

1. 仅保留 **grid XRP/SUI**；ARB 30d −0.791 先停；ETH/BTC 网格受 min lot/成本约束先停；trend/ema_trend/donchian 关闭至权益 ≥27.8U；scalping/spot_grid 维持 False。
2. 网格参数：间距 0.6%→**0.8%**（或 maker-only 挂单）；单笔 5–6U；引擎并发 ≤1；日笔 ≤8；日亏上限与本金口径一致（21U→0.42U，50U→1.0U，二选一）。
3. 影子 v3 验收（未过不得加码）：≥50 fills、cost_gross ≤30%、SL-never ≤40%、margin 容量拒 <5%、净盈亏 >0、最大回撤 ≤10%。
4. 24h 实盘观察：真实委托 ≥2/日、名义全落 5–6U、无微单门/成本门异常、无 L0/CB 复发。

### R3（P1，1–2 周）：执行与数据工程

1. `fetch_open_orders` 批量化/降频（目标 p95 <2s、超时 <10/日、对账失败 <2/日）；orders WS 为主、REST 兜底；减少全量轮询。
2. 修复空转：`drawdown_reduce` 只对引擎自有仓执行；无仓时限频跳过（如 60s 一条）；full-close/liquidation 告警去重；日志分级与轮转（100MB×10，保留 7 天）。
3. 数据修复：`trade_records` 去重、`risk_events` 编码、`equity_curve` 标注 source 与充提事件；新增“日对账 + 口径一致性”自动化测试。
4. 技术债：优先清 2 个既有红（复杂度冻结/test_223），保持零新增红。

### R4（P2，2–4 周）：按证据加码

- 权益 ≥27.8U 再评估趋势族；阶段 3 由 6U→9U 仅当最近 20 笔：净 ≥0、费用/毛利 ≤30%、回撤 ≤10%、规则违规 0、账外交易 0、连亏 ≤2、无 L0/暂停复发。
- 任何“日化 X%”承诺先按费用算术证伪；以 30d grid 实测速率（+1.94U/33 笔）为基线，合理预期是 0.4%–1.1%/月量级。

## 4. 验收看板（当前 → 目标）

| 指标 | 现状 | 目标 | 窗口 |
|---|---|---|---|
| 对账缺口 | 50.18U / gap_alert=1 | ≤0.1U / 0 | 连续 3 日 |
| 费用/毛利 | 36.7%（全策略 30d） | ≤30%（grid 单独 ≤15%） | 20 笔 |
| 单笔净期望 | +0.0002U | >0 且 ≥0.01U | 20 笔 |
| 胜率/盈亏比 | 52.3% / 0.92 | grid ≥60% 或盈亏比 ≥1.0 | 20 笔 |
| 引擎真实开仓 | 暂停 12h，0 笔 | ≥2 笔/日 | 24h |
| CB 触发 | 165 次/日 | ≤2 次/日且只源于引擎权益 | 24h |
| 暂停一致性 | false vs true | 100% | 实时 |
| 执行 p95 | 7.36s | <2s | 24h |
| 超时 | 274/日 | <10/日 | 24h |
| 手动仓自动处置 | 今日 4 笔 risk_l3 | 0（未 opt-in） | 每批 |
| 影子验收 | cost 45.8%、SL-never 45.45% | cost ≤30%、SL-never ≤40% | v3 |

## 5. 需要用户决策的点

- **D1 隔离方式**：A 子账户隔离（推荐）；B 同账户但代码层把手动仓保证金/浮盈亏从风控与账本剔除（改动大、仍有竞态）；C 不隔离只修账本（风险最高）。
- **D2 当前暂停**：保持停（默认，安全）或签字 reset；reset 前至少完成 R1-3（暂停单源）与 R1-4（手动仓铁律），否则可能立刻再次熔断。
- **D3 grid 裁剪**：是否同意只留 XRP/SUI、ARB/ETH/BTC 暂停、间距 0.8%。
- **D4 L3 处置权**：确认“硬不触碰手动仓”还是“白名单内 opt-in 可接管”。

## 6. 本轮边界与证据索引

- 边界：只读；零配置变更、零重启、零下单/撤单/划转；未触碰暂停/L0/shadow/手动仓；未跑全量测试（避免与实盘进程争抢）。
- 证据：`data/risk_status.json`、`data/risk_gate_status.json`、`data/pause_journal.jsonl`、`data/manual_override_positions.json`、`data/trading.db`（trades/trades_archive/trade_records/strategy_performance/equity_curve/pnl_reconciliation/risk_events/order_attempts/position_history/fill_quality）、`data/orders.db`、`logs/trading_2026-12-12.log`、`logs/error_2026-12-12.log`、`docs/ops/_growth_plan_21u.md`、`docs/ops_action_ledger.md`（r161–r167）。
- 复核口径提示：`trades` 为“权威平仓表”但会按月归档（当前仅 270 行，10-14 起）；`strategy_performance` 由它全表重算，区间会随归档漂移——引用时必须标注区间与本金时代。
