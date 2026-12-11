# r150 · 21U 阶段余额增长方案（事实／成本算术／配置落地／预注册验收）

- **一句话结论**：21U 不是“缩小版 52U 实盘”，而是**只保留账本证明为正期望的 grid（XRP/SUI，有效杠杆≤2×）**，
  把 spot_grid／scalping 归零，单笔名义封 6U、日亏封 0.42U；先让“费用＜毛利”成立，再谈复利。
  预期基线是 **0–2%/月**，任何“加杠杆/加频率/马丁翻本”的方案在 Lv1 费率与最小名义下期望为负。
- **关键数字**：`totalEq` **21.0299** USDT（2026-12-11 16:27 只读探针，持仓 0、挂单 0）；
  30d 账本 grid XRP **+0.1253**（13 笔、胜率 84.6%）、grid SUI **+0.0679**（7/7）、ema_trend ETH **+0.0992**；
  负期望：spot_grid SUI **−0.0437**、spot_grid ETH **−0.0105**、grid ARB **−0.0165**、ema_trend BTC **−0.0152**、scalping 2 笔 0。
  往返综合成本 **≈0.165%**（SWAP taker 0.05%/边 + 价差/滑点/资金费）。
- **边界**：本轮只改 `config.yaml` 与新增门禁测试；不解除 L0、不重启、不下单（重启与解除 L0 须用户确认）。
- 配套门禁：`tests/unit/test_small_account_growth_gate.py`（7 项，红→绿已闭环）。

## 1 事实核对（只读）

| 项目 | 实测 | 备注 |
|---|---|---|
| totalEq | **21.0299** USDT | 与用户口径 21U 一致 |
| 持仓／挂单 | 0 / 0 | 无在途风险 |
| 运行栈 | 0 个 python 进程 | 引擎当前停止 |
| `data/risk_status.json` | `equity=28.299`、`is_paused=true`、`pause_reason=EXTREME Circuit breaker: rapid_drawdown (manual reset required)` | 停机前最后状态 |
| `data/kill_switch_state.json` | **enabled=true**（16:03:11 `risk_volatility value=0.8754 threshold=0.6000 level=emergency` 自动 L0） | 解除须走 operator_signed 流程 |
| 交易所最小名义 | SWAP：PEPE≈3.605U、XRP≈0.801U、SUI≈0.590U、DOGE≈0.470U、SHIB≈0.321U、ARB≈0.101U | 决定单格最小不可再降 |
| 费率 | SWAP Lv1 maker −0.02%/边、taker −0.05%/边；SPOT maker −0.08%、taker −0.10% | 现货费率最高，与账本负期望一致 |

### 1.1 成本算术（为什么间距必须 ≥0.6%）

```
往返成本 = 开仓 taker 0.05% + 平仓 0.05%（或 maker 0.02%）
         + 价差/滑点 ≈0.03% + 资金费 ≈0.01%   →  ≈0.165%/往返
网格单格净利 = 间距 − 往返成本 − 未成交损耗
间距 0.3%：净利 ≈ 0.135% − 损耗 → 单格常在 0 附近，遇滑点即负
间距 0.6%：净利 ≈ 0.435% → 费用占毛利 ≈ 27.5%（<30% 验收线）
```

因此 `strategies.grid.min_grid_spacing` 由 0.003 提到 **0.006**，并把 `min_profit_cost_ratio` 2.5 保持为硬门槛。
`entry_post_only` **不动**（保持 false）：r142 的 ghost_close 事故证明强制 post_only 在行情穿越时被 OKX 拒单
（51279）并造成账本漂移，费率差 0.03% 远小于漂移代价；改用“间距 ≥3× 成本”覆盖费率差更安全。

## 2 配置落地（本轮实际改动）

| 区块 | 字段 | 旧 | 新 | 依据 |
|---|---|---|---|---|
| currencies | tier1/2/3 `leverage_max` | 5 | **2** | `_trend_base._get_leverage`、`_grid_order` 实际取 tier 值，策略层 leverage 只是声明值 |
| currencies | tier1/2/3 `leverage_default` | 3/5/3 | **2** | 同上 |
| currencies | tier1/2/3 `leverage_min` | 2/3/2 | **1** | 避免策略发出的 1× 信号被 `check_leverage_limit` 拒单 |
| currencies | `symbol_overrides.ARB` 杠杆 | 3/5/4 | **1/2/2** | 与 tier 对齐 |
| risk | `max_single_order_usd` | 100 | **8** | 旧口径对 21U 无约束力 |
| risk | `max_single_order_ratio` | 0.8 | **0.4** | 单笔 ≤40% 权益 |
| risk | `max_symbol_position_ratio` | 0.7 | **0.3** | 21×0.3×0.95≈**6U** 单币种名义上限 |
| trading | `total_capital` | 52.0 | **21.0** | 对齐实测权益，防按旧本金放大仓位 |
| trading | `trading_capital_ratio` / `risk_reserve_ratio` | 0.95 / 0.05 | **0.85 / 0.15** | 合计 1.0；强制留 15% 现金 |
| trading | `max_total_leverage` | 5.0 | **2.0** | 组合级杠杆上限 |
| trading | `risk_per_trade` | 0.02 | **0.01** | 单笔风险 ≈0.21U |
| trading | `daily_max_loss` / `daily_risk_limit` | 0.03 | **0.02** | ≈0.42U/日 |
| trading | `hourly_max_loss` | 0.01 | **0.007** | ≈0.15U/时 |
| trading | `weekly_max_loss` | 0.08 | **0.05** | 周亏封顶 |
| trading | `max_drawdown` | 0.12 | **0.10** | 与 E 级熔断配合 |
| trading | `max_concurrent_positions` | 12 | **2** | 2×6U≈57% 权益 |
| trading | `max_consecutive_losses` | 5 | **3** | 小账户连胜概率低，连亏 3 即停 |
| trading | `max_daily_trades` / `_per_symbol` | 100 / 4 | **24 / 3** | 禁高频刷单 |
| trading | `min_notional_usd` | 5.0 | **5.0（保持）** | r160 签字钉住，与 6U 上限构成 5–6U 有效名义带，不下调 |
| trading | `grid_allocation` / `scalping_allocation` / `spot_grid_allocation` | 0.2 / 0.3 / 0.2 | **0.7 / 0 / 0** | 与 trend 0.3 合计 1.0（pydantic 硬校验） |
| trading | `min_utilization` / `target_utilization` | 0.75 / 0.85 | **0.5 / 0.6** | 小账户不追求满仓，防止为“利用率”硬开单 |
| adaptive_position_sizing | `min_notional_usd` | 5.0 | **5.0（保持）** | r160 防漂移钉住（`test_r160_...::test_config_yaml_risk_bounds_pinned`）；`max_order_usdt` 保持 6.0 |
| risk_budget | `daily_risk_budget_pct` / `hourly_max_loss_pct` / `max_per_trade_risk_pct` | 0.03 / 0.01 / 0.02 | **0.02 / 0.007 / 0.01** | 与 trading 层同口径 |
| strategies.grid | `min_grid_spacing` | 0.003 | **0.006** | ≥3× 往返成本 |
| strategies.grid | `max_daily_loss_usdt` | 1.0 | **0.4** | ≈1.9% 权益 |
| strategies.spot_grid | `enabled` | true | **false** | 30d 负期望 + 最高费率 |
| strategies.scalping | `enabled` | auto | **false** | 0.2% 止损被 0.165% 成本吃光 |
| strategies.trend | `max_position_usdt` | 15 | **3** | 名义 = 3×有效杠杆 2 = 6U |
| strategies.ema_trend | `leverage` / `max_position_usdt` / `max_concurrent_positions` / `capital_allocation` | 5 / 15 / 2 / 0.1 | **1 / 3 / 1 / 0.25** | 同口径收紧 |
| strategies.donchian_breakout | `leverage` / `max_position_usdt` / `capital_allocation` | 5 / 15 / 0.1 | **1 / 3 / 0.25** | 同口径收紧 |
| focused_allocation | `focus_strategy` / `focus_symbol` | spot_grid / SUI | **auto / XRP** | 焦点币切到 XRP；策略用 auto（r84 白名单只允许 auto/trend/spot_grid），靠 `strategy_priority` 首位 grid 表达优先 |
| focused_allocation | `strategy_priority` / `symbol_priority` | spot_grid 首位 | **grid 首位 / XRP 首位** | 与焦点一致 |

未改：`profit_sweep`（已实现利润落袋继续生效）、`min_balance`、密钥、账户模式、L0 开关、`circuit_breakers` 阈值（不放松）。

## 3 分阶段路线

### 阶段 0 · 保命与上膛（当前）

1. 配置与门禁已就绪（本文件 + `test_small_account_growth_gate.py` 7 项绿）。
2. **重启与解除 L0 须用户明确确认**：`stop.py`（喂空输入）→ `start.py` 后台 → 读 `data/startup_status.json`
   （`phase=running`、`main_ready`、`dashboard_ready`）→ 实测 `/api/health` → 核对 `risk_status.is_paused=false`、
   `kill_switch_state.enabled=false`、心跳 PID 与 `equity` 与交易所一致。
3. 观察第一小时：`EXTERNAL_FLOW_STALE` 只允许启动瞬态；`risk_volatility` 不得再次打到 0.6；
   `hourly_pnl` 无划转假 spike。

### 阶段 1 · 影子取证（不放大本金）

- grid 只跑 XRP/SUI，名义 **5–6U**（下限沿用 r160 的 5U 微单门，上限由 `max_symbol_position_ratio` 0.3 封顶），
  间距 ≥0.6%，允许 1× 有效杠杆（tier 已封 2×）。
- 采集：每格成交价、实际费率、滑点、资金费、单格净利、拒单（51279 类）计数。
- 晋级条件（对象：≥10 个完整网格循环）：净利 > 0 且 费用/毛利 ≤ 30% 且 拒单率 < 10%。

### 阶段 2 · 小额实盘（6U 名义）

- 维持阶段 1 参数不变，只把数据源从影子切到真实成交（配置已允许直接实盘，无需再改参数）。
- **预注册验收（≥20 笔已平仓）**：
  1. 净盈亏 ≥ 0；
  2. 费用/毛利 ≤ **30%**；
  3. 最大回撤 ≤ **10%**；
  4. 规则违规 **0**（无越权名义、无超过日亏、无并发 >2）；
  5. 账外交易 **0**（clOrdId 全部 `okxqt` 前缀、`position_state.json` 可对账）；
  6. 连亏 ≤ 2 次、无 L0 再触发。
- **一票否决（任一命中即回到阶段 0/1）**：单笔亏损 > 0.5U；触及 grid 日亏 0.4U；连亏 3；L0 或 `is_paused=true` 再现；
  出现 ghost_close 账本漂移；账户权益与交易所偏差 >1%。

### 阶段 3 · 按证据加码（不按预期加码）

- 仅当阶段 2 全项达标：名义 6U → **9U**（+50%），`max_concurrent_positions` 2→3，`daily_max_loss` 0.02→0.025。
- 每次加码后必须重新跑满 20 笔验收；任一项不达标回退到上一档，**不允许跨档跳级**。
- 加码同时把 `profit_sweep.threshold_usdt` 保持 1.0（利润先落袋，不滚入风险）。

## 4 复利现实与预期管理

| 口径 | 计算 | 结果 |
|---|---|---|
| 单格净利（6U 名义、0.6% 间距、0.165% 成本） | 6×0.6% − 6×0.165% | ≈ **0.026U/格** |
| 4 格/日 | 0.026×4 | ≈ **0.104U/日**（≈0.5%/日，需行情配合，实际远低于此） |
| 30d 账本已验证速率 | 净 +0.24U／21 天 | ≈ **0.4%–1.1%/月** |

结论：21U 阶段的现实目标是 **先做到不亏、费用占比可控**，而不是快速翻倍。任何承诺“日化 X%”的方案都先按费用算术证伪。

## 5 失败模式与回滚

| 失败模式 | 触发信号 | 处置 |
|---|---|---|
| 费用吞噬 | 费用/毛利 > 30% | 加宽间距（0.6%→0.8%）或降频；不得加杠杆补收益 |
| 连亏 | `max_consecutive_losses=3` | 自动停策略，人工复核后再开 |
| 网格单边 | 浮亏加仓被 P0-3 拦截日志高频 | 缩短 `max_hold_hours` 或暂停该币种 |
| 幽灵成交 | reconcile ghost_close 计数上升 | 停止该币种网格，核对 clOrdId 与账本 |
| L0 再触发 | `kill_switch_state.enabled=true` | 按仓库流程 operator_signed 解除，并回到阶段 1 |
| 配置漂移 | `test_small_account_growth_gate.py` 变红 | 阻断上线，先修为绿 |

## 6 变更闭环记录

- 备份/提交（`9bd7b6c`）→ 语法与配置加载（`load_config()` 通过，pydantic 分配总和/资本比例硬校验通过）
  → 门禁 `test_small_account_growth_gate.py` 7 项绿 → 全量回归 5F/8,807P（5F 全为既有族）
  → 用户确认后 17:01–17:03 重启（stop.py 清零 → start.py 就绪 12s → health 200）
  → 17:06:48 带运营者证明解除 L0（`applied:proof_verified`）→ 17:07:40 授权 `reset_pause` 清掉启动 tick 误判的暂停。

## 7 运行时实测校准（2026-12-11 17:03–17:09，重启后）

| 事实 | 数值／处置 |
|---|---|
| 权益 | `current_equity=21.0422`、`effective_peak=21.0432`、`current_drawdown≈0` |
| L0 | 解除成功：`enabled=false`，`kill_switch_state.history` 末条 `disable / ops_agent_r150:operator_signed`，`control_audit` 落 `applied:proof_verified`（新 rid） |
| 盘面授权通道缺陷复现 | `POST /api/kill_switch/toggle` 返回 success 但引擎判 `duplicate_skipped`（dashboard 进程内先消费同一 rid，r91 同症状）；改用 `send_command(..., request_id=rid)` 直投新 rid 后两侧一致生效 |
| 启动 tick 假回撤 | 17:03:43 用旧 `engine_peak=32.4556` 判出 **35.16%** 回撤并自动全平＋暂停（无持仓，实际零动作）；`effective_peak` 重锚 21.04 后回撤≈0，经 `risk_control.json` 带证明 `reset_pause` 解除（#366 日志在案） |
| 委托闸门 | `[order_persistence] trading gate OPENED` 17:03:43，`startup sync local=1 exchange=0 dirty=0 ok=True`（停机在途 `evt-mxip2t48-00304` 已对齐，未触发 608s 关闸） |
| 网格实例 | `Grid built for XRP-USDT-SWAP: 3 levels, range [0.7668, 0.7840], ATR spacing 0.0110`（1.10% ≥ 0.6% 成本线） |
| 重启后委托 | `orders` 表 17:00 以后 **0 行**（网格层级价未触；无越权开单） |
| 17:03:42 权益判定 | `WITHDRAWAL DETECTED: equity 31.95 → 21.04 (-11.02 USDT, 34.5%)` + `BASELINE RESET (withdrawal)`；当日引擎成交仅 1 笔 grid XRP **+0.0003**、全天 0 持仓 0 委托 ⇒ **21U 是外部流出，不是交易亏损** |
| 17:07:57 假回撤复发 | `Max drawdown 35.17% exceeded threshold 10.00% (effective_peak=21.04, current=21.04)`：`external_pnl_exclusion` 开启时回撤分母是 **`engine_peak_equity`**，`reset_pause` 只清暂停不清分母，故每 tick 重新暂停 |
| 17:11 签字 peak_repair | 按 r136/r157 口径（basis `A_max_current_initial`）把峰值族 **32.4556 → 21.0452**：`repair_id=pr-2af938bfba64`，归档 `data/peak_repair_applied/peak_repair_pr-2af938bfba64.json`，journal 已落审计行，源文件已消费 |
| 17:12 终态 | `equity=21.041`、`effective_peak=21.0452`、`current_drawdown≈0.02%`、`is_paused=false`、`kill_switch.enabled=false`、8 进程、health 200、`orders` 0 行 |

### 7.1 21U 下“实际可交易家族”口径（重要）

- 统一仓位按 `risk_fraction` 计名义：21.04 × 0.18 = **3.79U** < 执行器 5.00U 硬下限
  ⇒ `ema_trend / trend / donchian_breakout` 的每个开仓信号都落 `execution_gate/below_min_notional_at_signal`，
  **在 21U 权益下无法开仓**（日志已实测：BTC 4.17U、ETH/ARB/XRP 3.79U 全部被拒）。
- `grid` 走自身层级预算（`_grid_order` 计算 ≈8.9U 名义 → 被 `max_symbol_position_ratio` 0.3 封到 ≈6U），
  会被统一仓位拒绝但 fail-open 保留原数量 ⇒ **grid 是唯一实际可下单家族**，与阶段 2 定位一致。
- 不为此下调被 r160 钉住的 5U 下限（`test_r160_..._risk_bounds_pinned`），也不上调被钉住的 0.18 风险分数。
  **趋势族重新生效的权益门槛：5.00 / 0.18 ≈ 27.8U**，到点再评估是否恢复。
