# r175 阶段 0（只读）：7 天策略参与率审计（2026-12-07T09:20 → 2026-12-14T09:20）

## 0. 目的与边界

- 对应计划「阶段 0（只读）：拉取 7 天各策略信号数/被拒数/实际成交数，量化 D3/D4」。
- 本审计只读 `data/trading.db`，未改任何配置/状态、未下单、未重启。
- 窗口采用半开区间 `[2026-12-07T09:20:00, 2026-12-14T09:20:00)`；`order_attempts.ts`
  为 ISO 字符串（`T` 分隔），必须用 ISO 边界比较，否则 12-14 当日行会被静默排除。

## 1. 数据源与可用性

| 数据源 | 行数/状态 | 用途 |
|---|---|---|
| `order_attempts` | 226,366（窗口内 17,020） | **唯一可用**的全链路漏斗：信号拒绝、下单拒绝、下单/成交/撤单、REGIME_SWITCH |
| `trading_signals` | 0 行 | 不可用（无历史信号样本） |
| `signal_generator_history` | 1 行 | 不可用（无法做逐信号归因） |

口径说明：`signal_rejected` 是信号在进入执行层之前被闸门拦下；`order_rejected`
是已进入执行层但被下单前拒绝；`order_placed/filled/cancelled` 为执行事实。由于
`trading_signals` 为空，本审计无法区分“策略没生成信号”与“信号被上游静默丢弃”，
只能以 `order_attempts` 的拒绝理由做下限估计。

## 2. 总量：漏斗极窄

| event_type | 计数 | 占 signal_rejected 比 |
|---|---:|---:|
| `signal_rejected` | **9,830** | 100% |
| `REGIME_SWITCH` | 6,589 | 67.0% |
| `order_rejected` | 728 | 7.4% |
| `order_placed` | **31** | 0.32% |
| `order_filled` | **23** | 0.23% |
| `order_cancelled` | 15 | 0.15% |

结论：7 天内 9,830 条信号被拒，最终仅 23 笔成交；`REGIME_SWITCH` 6,589 次说明
regime 判定本身在窗口内高频翻转（平均每小时 ~39 次），策略/参数没有稳定工作点。

## 3. 分策略漏斗

| 策略 | signal_rejected | order_rejected | order_placed | order_filled | order_cancelled |
|---|---:|---:|---:|---:|---:|
| ema_trend | 5,157 | 116 | 2 | 2 | 0 |
| scalping | 2,873 | 323 | 2 | 2 | 2 |
| grid | 1,418 | 81 | 8 | 6 | 2 |
| spot_grid | 211 | 0 | 6 | 2 | 4 |
| trend | 171 | 12 | 0 | 0 | 0 |
| risk_l3（风控处置） | 0 | 0 | 10 | 10 | 0 |
| global_risk / profit_lock / system | 0 | 0 | 1/1/1 | 1/1/1 | 0 |

参与率（`order_filled / signal_rejected`）：grid 0.42%、ema_trend 0.04%、
scalping 0.07%、spot_grid 0.95%、trend 0%。除风控处置外，没有一条策略形成
可持续的“信号→成交”通道。

7 天成交账本（`trades`，按 `entry_time`）：

| 策略 | 笔数 | `pnl_usdt` 合计 | `fees` 合计 |
|---|---:|---:|---:|
| grid | 2 | +0.013774 | 0.005633 |
| ema_trend | 2 | −0.062767 | 0.014488 |

## 4. 拒绝理由 Top（signal_rejected）

| 理由 | 计数 | 占比 | 归属短板 |
|---|---:|---:|---|
| `trading_paused:global_risk:Max drawdown exceeded` | 2,618 | 26.6% | **D6 假回撤**（旧 engine_peak 分母） |
| `capital_focus_symbol_not_focused` | 1,680 | 17.1% | **D1 单币聚焦** |
| `strategy_breaker:Global breaker active` | 1,406 | 14.3% | 全局熔断串联（D3 反馈缺失的后果） |
| `below_min_notional_at_signal` | 775 | 7.9% | **D7 冷启动/最小名义额** |
| `reversal confirmation insufficient` | 685（575+110） | 7.0% | regime 反转阈值 |
| `signal_conflict` | 501 | 5.1% | 多策略互斥 |
| `risk_gate_blocked:L1_pre_trade` | 470 | 4.8% | 五层风控 L1 |
| `capital_focus_strategy_not_focused` | 356 | 3.6% | **D1 聚焦策略白名单** |
| `risk_gate_blocked:L0_kill_switch` | 155 | 1.6% | L0（历史上的暂停期） |
| `decision_validation:high_churn_rate,ev_cost_gate` | 120 | 1.2% | 成本/换手闸 |
| `regime_gate:scalping@reversal<0.60|main=reversal` | 84 | 0.9% | **D4 regime 闸门** |
| `strategy_priority_blocked` | 55 | 0.6% | 优先级硬编码 |
| `decision_validation:*notional_too_small*`（全部变体） | 109 | 1.1% | **D7** |
| `capital_focus_single_position_limit` | 4 | 0.04% | 单仓上限 |

`order_rejected`（728）主因：`micro_trade` 406（55.8%，**D7**）、`agent_rejected` 77、
`insufficient_volatility` 31、`agent_blacklist_or_pause` 13、`stale_price_drift` 4、
`agent_timeout` 1。

## 5. 对 D1/D3/D4/D7 的量化结论

- **D1 单币聚焦坐实**：`capital_focus_*` 合计 **2,040 条（20.7%）**，其中
  `symbol_not_focused` 1,680 条。焦点品种之外的信号在进入 sizing/融合层之前就被
  丢弃，多币种候选池没有机会表达。
- **D3“自适应样本<5 空转”是结构性必然**：7 天仅 4 笔策略成交（剔除风控处置），
  任何按策略/regime 的绩效窗口都不可能凑到 5 个样本；`strategy_breaker` 1,406 条
  进一步把失败策略锁死，形成“没成交→没样本→默认 0.5→继续没成交”的闭环。
- **D4 需要修正表述**：`regime_gate` 对 scalping 的显式拦截只有 **84 条（0.9%）**；
  scalping 的 2,873 条拒绝主要来自 `trading_paused`（全局假回撤）、`capital_focus`、
  `strategy_breaker`、`below_min_notional`。因此 T4.1“信号先过 Ensemble 再进
  regime_gate”仍值得做，但不能把 scalping 的零成交全部归因于 regime_gate 顺序；
  先修 D6/D1/D3 才会让 scalping 真正到达融合层。
- **D7 冷启动/最小名义额坐实**：`below_min_notional_at_signal` 775 +
  `decision_validation:notional_too_small` 109 + `order_rejected:micro_trade` 406
  = **1,290 条（13.1%）**。在 ~30 USDT 账户、min_notional≈5U 的约束下，仓位器
  与最小名义额强耦合，策略在冷启动期几乎无法成交建样本。
- **D6 假回撤是本窗口最大单一拒绝源**：`trading_paused:Max drawdown exceeded`
  2,618 条（26.6%）。这与 2026-12-14 09:03 现场（engine_peak 55.31 vs
  effective_peak 30.62）一致，是阶段 1 的首要修复对象。

## 6. 不可用数据与后续

- `trading_signals` 0 行、`signal_generator_history` 1 行：无法做“每策略生成了多少
  原始信号、多少被上游静默丢弃”的精确分母；本审计的所有占比均以
  `signal_rejected` 为分母，属保守口径。
- `REGIME_SWITCH` 6,589 条无 `strategy` 字段（system 级），无法拆分 main/detector/
  arbiter 三套 regime 的各自贡献；T2.1 归一后应补 regime 来源字段再审计。
- 建议阶段 4 的“策略贡献归因报表”直接以本文件的 SQL 为底稿，增加 `event_type`
  与 `reason_code` 的日粒度透视，避免再次出现“只有拒绝没有参与”的盲区。
