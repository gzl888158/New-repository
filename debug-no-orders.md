# debug-no-orders — 长期不开单根因分析（2026-11-03）

## 现象
账户权益 91.03 USDT，零持仓；今日 00:00–08:59 仅 2 笔真实成交（01:32、03:33 均为 trend/ARB），
此后 5+ 小时无新开仓。

## 证据来源（运行时，未插桩）
- `logs/trading_2026-11-03.log`（16.8MB，00:00→08:59）
- `data/risk_budget_state.json`、`risk_gate_status.json`、`allocation_state.json`、
  `capital_utilization_state.json`、`position_state.json`、`agi_orchestrator_state.json`

## 漏斗统计（今日）
| 次数 | 策略 | 门 | 原因 |
|---|---|---|---|
| 649 | scalping | risk_gate | risk_gate_blocked:L1_pre_trade |
| 168 | grid | capital_allocation | capital_focus_symbol_not_focused |
| 135 | scalping | capital_allocation | capital_focus_symbol_not_focused |
| 56 | grid | capital_allocation | capital_focus_strategy_not_focused |
| 21 | grid | regime_gate | trend |
| 14 | scalping | capital_allocation | capital_focus_strategy_not_focused |
| 7 | trend | capital_allocation | capital_focus_symbol_not_focused |
| 4 | trend | regime_gate | range |

底层 sizing 高频拒绝：`Unified sizing rejected: below_min_notional: 0.0000 < 5.00`
（SUI 535 次、XRP 439 次、ARB 36 次）——聚焦模式下非焦点策略 allocation=0 → 名义额 0。

## 假设与判定
| # | 假设 | 证据 | 结论 |
|---|---|---|---|
| H1 | 熔断/全局风控关闭 | kill_switch.enabled=false；risk_gate_status.l4/l5 无触发；trading_paused=false | REJECTED |
| H2 | AGI 暂停锁死策略 | `paused_strategies: []`，cycle=7481 | REJECTED |
| H3 | 非焦点策略被聚焦分配归零导致无法下单 | `below_min_notional 0.0000 < 5.00` 共 1010 次；focus_scalar 仅 trend | CONFIRMED |
| H4 | 聚焦标的收敛到单一币，trend 仅 SUI 可下单 | `Focused allocation blocked: trend ARB (symbol_not_focused)`；SUI trend 通过 funnel | CONFIRMED |
| H5 | 订单实际被智能体审计拒绝（末段） | 9 笔订单 executing→failed；9/9 为 `IntelligentAgent REJECTED: sideways 趋势需 conf>=0.60 (now 0.51~0.57)` | CONFIRMED（直接原因） |
| H6 | 行情 regime 与聚焦策略冲突 | `[REGIME] range_bound`；`P32: Strategy switch -> GRID mode`；grid 已恢复但 allocation=0 | CONFIRMED（系统性冲突） |

## 根因链
1. regime 判定 range_bound/sideways → P32 希望 GRID+SCALP。
2. 配置 `focused_allocation.enabled=true, focus_strategy=trend` → 仅 trend 有资金，grid/scalping/grid/donchian allocation=0
   → 统一 sizing 产出 0 → `below_min_notional` 拒绝（1010 次）。
3. trend 只允许单一聚焦标的（今日为 SUI）→ ARB/XRP trend 信号被 `symbol_not_focused` 拦截。
4. SUI trend 每小时约 1 个信号，能通过 sizing(33 USDT)/成本/最小利润检查，
   但执行前 `IntelligentAgent` 审计要求 sideways 下 conf≥0.60，实际 0.51~0.57 → 9/9 订单 failed，零成交。

## 结论
“长期不开单”不是熔断或暂停导致，而是 **聚焦配置、行情 regime、智能体置信度门三重叠加**：
最末端的置信度门（0.60 vs 0.51~0.57）是直接拒绝原因；聚焦归零使其它策略全部无法下单。

## 建议（未实施，按风险排序）
1. 若坚持 trend：下调 IntelligentAgent sideways 置信度阈值，或对 trend 使用独立阈值。
2. 若顺应当前行情：`focus_strategy: auto` 或切 GRID/SCALP，让 regime 选择落地。
3. 关闭聚焦或提高 nano 阈值，使多策略共享 allocation，避免 `below_min_notional 0`。
4. 单笔 100 USDT 上限 vs scalping 108 USDT 名义额仍需单独收敛。
