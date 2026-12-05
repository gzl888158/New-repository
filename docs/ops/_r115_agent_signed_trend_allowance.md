# r115 — 智能体层接入签字豁免戳（趋势单紧急 regime 放行）

日期：2026-12-05（签字确认同日 01:0x）
性质：策略执行链一致性修复（运营者签字确认后才实施）

## 事故面（2026-12-05 00:00–00:35）
- 今日成交 0 笔；最后一笔为 2026-12-04 23:51:16 XRP trend 止盈。
- 趋势信号通过 signal_processor（r112 放行）59 条：
  - BTC ema_trend 29 条 → 全部被 IntelligentAgent 以
    `紧急 regime (extreme_volatility) 不放行趋势策略（fail-closed）` 拒绝；
  - ETH ema_trend 29 条 → 全部被
    `sideways 趋势需 conf>=0.55 (now 0.52)` 拒绝；
  - SUI trend 1 条 → 成本门拒绝（36h 振幅 9.83% < 预期盈利+成本 10.86%）。
- 到达交易所 0 单。order_attempts 双口径：order_rejected 59 / agent_rejected 58。

## 根因
L0 `services/regime_gate.py` 政策：高波动/黑天鹅 regime 均值回归只平仓、
**趋势跟随类放行**（仓位缩量兜底）。r112（2026-12-04 10:31）与 r113（12:01，
签字件）已按此放行优先级门与 24h 波动率门；但 2026-10-12 的
`IntelligentAgent._check_regime_compatibility` deep3 紧急 regime 硬拒仍是最后
一道门，把签字政策 100% 抵消。三层闸门中唯一与 L0 政策矛盾的一层。

## 变更（仅此三点，均已过红/绿测试）
1. `execution/order_executor/_executor.py::_run_intelligent_agent_audit`
   把 `order_data["regime_trend_allowance"]`（r112/r113 盖戳）传给 audit_signal。
2. `core/_agent_signal_audit.py::audit_signal`
   新增 `regime_trend_allowance: str = ""`；经 `_trend_emergency_allowance()`
   归一化（仅 extreme_volatility / funding_crush / liquidity_crisis 生效），
   串行路径与统一过滤链路径（`_build_pre_filter_state`）同步透传。
3. `core/_agent_signal_checks.py::_check_regime_compatibility`
   新增 `trend_emergency_allowance: bool = False`；紧急 regime 下带戳趋势单
   放行并留 `r115: ... 趋势签字放行` 日志；无戳仍 fail-closed。

## 明确不动
- 均值回归（scalping/grid/spot_grid 等）高波动拦截不变；
- SIDEWAYS 置信度门不变（ETH 维持 0.55）；
- 仓位矩阵（extreme 下 trend ≈0.26x）、成本门、置信度门不变；
- ETH 的 29 条拒绝不在本修复范围（需另行签字阈值）。

## 验证
- 红证：`docs/ops/_r115_red_proof.txt`（修复前 9 failed / 1 passed，
  TypeError+断言；无戳基线用例本身通过）。
- 绿证：`docs/ops/_regression_20261205_0134_chunked_final.txt`（全量 489 文件 16 块，
  BelowNormal，**8280 passed / 0 failed / 0 error**，mutation-guard CLEAN rc=0，
  wall 1130s；此前 0125 跑仅复杂度预算门失败，0128/0130 两次因驱动层超时被杀
  未产出背书，均不计入）。
- 行为专项：tests/unit/test_r115_agent_signed_trend_allowance.py 10 用例。
- 复杂度预算门（test_complexity_freeze / test_r74_census）：本修复净增 44 行
  （audit +30、checks +12、executor +2），触发冻结基线 -> 按门禁规定
  `scripts/complexity_freeze.py --update` 刷新至 547 文件 / 262097 LOC / 101 超长函数。
  刷新前快照：`docs/ops/_r115_complexity_baseline_before.json`；基线 diff 38+/24-。

## 生效
- 2026-12-05 07:32:30 经用户确认（仅重启引擎）kill pid 25700；
  watchdog(pid 22904) attempt 1/10 于 07:32:45 拉起新引擎 pid 8752（shim 11668），
  看板/看门狗未动，重启时点空仓、无挂单。
- `trend` 自动暂停（5 连亏，至 01:52:04）已自愈，state 中 strategy_pause={}。
- 观察窗：重启后仍为 extreme_volatility（RegimeArbiter 07:33:16）。
  实盘证据（logs/trading_2026-12-05.log, pid 8752）：
  - 07:43:37 / 07:44:40 `r115: 紧急 regime (extreme_volatility) 趋势签字放行 ema_trend BTC-USDT-SWAP`；
  - 07:44:50 BTC 趋势空单成交：fill_px=45830.6, sz=0.02（margin 1.83, 5x，
    extreme 矩阵缩量后 notional≈9.14 USDT），position_state 已确认 active；
  - 07:34–07:42 期间 BTC 信号被 execution_gate `dirty_orders` 拦（重启后脏单
    对账窗口，属既有交易门），07:44 自动清除后放行，无需人工干预；
  - ETH 07:43:50 `agent_rejected: 未知 regime`（ETH 当时 breakdown，非
    HIGH_VOL/SIDEWAYS 分支 fail-closed）——ETH 维持原策略，符合本次「仅解
    BTC 一路」的签字范围。
  - 生命周期验证（观察窗 ~40 分钟）：首单 07:44:52 入、08:01:11 出
    (45699.2, pnl +0.00287，期间 profit_lock 两次锁利)；08:03:01 再次
    `r115 ... 趋势签字放行`，08:03:37 二次入场（0.02 @45357.5）至今 active；
    ETH 07:44–08:03 持续 `agent_rejected`（breakdown fail-closed）不回归；
    网络侧间歇 TimeoutError/NETWORK-DOWN 属既有链路抖动，自恢复，心跳 ~6s。
