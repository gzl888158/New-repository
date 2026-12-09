# r143 B3-P3 批次：保本/移动分层（profit_lock 0.4%/0.5%＋MFE≥1% 门＋冷却 120s；trend/grid 关保本改移动接管）

- 依据：r134 §4 P3（breakeven 0.9%→0.35–0.5%；trailing 0.7%→0.5% 且仅在 MFE≥1%（到达率 38%）后激活；
  冷却 60→120s。验收：MFE 捕获 p50 9.8%→≥40%；保本族占出场 ≤15%（30d 现 25.6%））。
- 状态：**不装载**（装载体等用户签字）；本批只改代码/配置/测试/文档，不动引擎/看板/watchdog。
- 红证：`docs/ops/_r143_red_proof.txt`（HEAD 23e36a6 上 16F/6P；6 通过项均为向后兼容保留项）。

## 1 勘察（三层出场实现＋30d live 基线复算）

出场分三层，P3 分别施策：

| 层 | 位置 | 机制 | 本批处置 |
|---|---|---|---|
| A. ProfitLockEngine（全局） | `core/profit_lock_engine.py`，scheduler `_check_trailing_take_profit` 循环 | reasons `profit_lock_breakeven / profit_lock_partial / profit_lock_trailing`；保本 0.9%、部分 1.2%、追踪 0.7%、冷却 60s | 保本 0.4%、追踪 0.5%＋**MFE≥1% 激活门**、冷却 120s |
| B. EnhancedStopLoss（按族本地经理） | `kernel/profit_optimizer.py`，`_stop_managers` grid/trend/scalping/…，动态止损循环 5s | signal_type `dynamic_{stop_type}_stop`；tp1/external_partial/profit 触发三处 SL 上抬到成本 | 新增 `breakeven_enabled`（族开关，默认 True）＋`trailing_min_profit_pct`（追踪浮盈门槛，默认 0） |
| C. 策略级止损 | trend `strategies/trend/_positions.py::_check_stop_loss` 每 tick 用现价重算 adjusted_sl；grid `strategies/grid_strategy/_stop_loss.py::_check_stop_loss_orders` 上抬交易所 SL 并武装 `trailing_activated` | trend 保本仅当 spot≥触发线时生效；max_stop_loss 钳制（adjusted>max 时赋 max，属放宽）；grid local check_stop_trigger 被跳过（「grid 仓由交易所SL/分批TP兜底」） | trend/grid 双关保本；grid 触发线只武装移动层 |

30d live 基线（只读 DB 复算，n=117）：出场分布 dynamic_tp1_breakeven_stop 26 / stop_loss 20 /
profit_lock_partial 13 / take_profit 11 / profit_lock_trailing 11 / tp_tp1 10 / grid_layer_exit 9 /
risk_reduce 6 / profit_lock_breakeven 4 / unknown 3 / tp_tp2 3 / dynamic_tp2_sl_uplift_stop 1；
**保本族 = {dynamic_tp1_breakeven_stop, profit_lock_breakeven, dynamic_*_breakeven_stop…} = 30/117 = 0.2564**；
**MFE 捕获 = pnl_usdt/mfe_usdt（mfe_usdt>0，n=26）p50 = 0.0982**。与 r134 §4 逐位一致（0.2564/0.0982）。

关键归因：tp1_breakeven 停损里 trend 22 笔 + scalping 4 笔（grid 0 笔；grid 的保本出场是 profit_lock_breakeven 4 笔）。
⇒ trend 保本层是保本族大头且 MFE 捕获≈0，本批让 trend 保本退场、移动层在原触发点（1.2%）接管；
scalping 不动（4 笔/30d，且其保本有 scalping 快进快出语义）。

## 2 设计

1) **config.yaml `profit_lock`**：`breakeven_pct 0.009→0.004`、`trailing_distance_pct 0.007→0.005`、
   `cooldown_seconds 60→120`、新增 `trailing_activation_mfe_pct: 0.01`；`partial_pct 0.012` 不变。
2) **ProfitLockEngine**：新增 `_trailing_activation_mfe_pct`（默认 0=legacy 全放行）；compute() phase-3
   trailing 分支先算 `_mfe_pct(direction, entry, peak)`，≥门才进 `_decide_trailing` 整流全平，否则 debug 日志跳过；
   **只门控 trailing 全平**，不影响 partial/breakeven 分支。
3) **EnhancedStopLoss**：新增 `_breakeven_enabled`（默认 True）与 `_trailing_min_profit_pct`（默认 0）；
   保本上抬四处（tp1_filled / external_partial_done / profit≥trigger / record_partial_close 的 SL 上抬）
   统一受 `_breakeven_enabled` 门控；trailing 块增加 `profit_pct ≥ _trailing_min_profit_pct` 条件。
4) **trend**：`breakeven_enabled: false` 两层都关（config 供策略层读取；EnhancedStopLoss 按族读同一键）；
   `trailing_stop_pct 0.04→0.01`（4% 宽追踪替换保本层后承担保护职责）；`trailing_min_profit_pct: 0.012`
   （原保本触发点 1.2% 之后才交给移动层，避免 1% 内的噪声直接触发追踪）。
5) **grid**：`breakeven_enabled: false` 两层都关（不再把 SL 抬到成本+0.3%）；`breakeven_trigger_pct` 保留，
   触发线只负责武装 `trailing_activated`；`trailing_stop_pct` 维持 0.010（0.8–1.0% 带内）。
6) **scalping/arbitrage/spot_*：不动**（config 缺键 → 默认 True/0，行为不变）。
7) **审计扩展**（`scripts/ops/exit_arbiter_audit.py`）：
   - `CAPTURE_BASELINE_SCHEMA="mfe_capture_baseline.v1"`；`capture_summary(rows)` 输出
     total/be_family/be_share/capture_n/capture_p50（`pnl_usdt/mfe_usdt`，mfe>0 且 pnl 非空，p50=median 取 4 位）；
   - `capture_verify_rc(summary, baseline=_MISSING, target_capture=0.40, target_be=0.15, tolerance=0.0)`：
     基线显式缺失→2（fail-honest）；capture<目标−容差 或 be_share>目标+容差→1；否则 0；
   - `FAMILY_TRAILING` 增加 `trailing_stop` reason（r143 起 EnhancedStopLoss 移动出场口径）；
   - CLI 增加 `capture-baseline` / `capture-verify`（默认 `data/_mfe_capture_baseline.json`）。

## 3 验收对照（装载后观察窗）

| 指标 | 现状（30d live 复算） | 目标 | 验证方式 |
|---|---|---|---|
| MFE 捕获 p50（落袋/MFE，mfe>0） | 9.8%（n=26） | ≥40% | `python scripts/ops/exit_arbiter_audit.py capture-baseline` 建档 → 窗后 `capture-verify` rc=0 |
| 保本族出场占比 | 25.6%（30/117） | ≤15% | 同上（capture-verify 双指标） |
| profit_lock 参数 | 0.009/0.007/60 | 0.004/0.005/120＋MFE门 1% | config pin 测试 |

基线文件已落 `data/_mfe_capture_baseline.json`（gitignored data/）：{total 117, be_family 30, be_share 0.2564,
capture_n 26, capture_p50 0.0982, schema mfe_capture_baseline.v1}。装载前 `capture-verify` 当前 rc=1（未达标，符合预期）。

## 4 风险与边界

- **MFE 门只门控 trailing 全平**：partial（1.2% 减半）与保本（0.4%）路径不变；门后 0.5% 追踪距离比旧 0.7% 更紧，
  配合 MFE≥1% 门避免小峰值噪声被追踪洗出——这是本批的核心权衡。
- **trend 保护真空窗**：保本层退场后，浮盈 <1.2% 期间无保本保护，仅剩初始 2% 止损；1.2% 后移动层 1.0% 追踪接管
  （旧保本在 0.9% 就开始把 SL 抬到成本）。若 1%→1.2% 区间回撤，将由 stop_loss 出场——属设计内敞口，观察窗重点核查
  stop_loss 占比是否异常抬升（>25% 报警）。
- **grid 触发线**：local 经理 check_stop_trigger 在 grid 被跳过（交易所 SL 兜底），`breakeven_enabled: false` 后
  `breakeven_trigger_pct 1.2%` 只剩武装 `trailing_activated` 的作用；grid 的 SL 上抬路径（交易所条件单）不再改写，
  剩余仓位由交易所 SL（初始 2%/3.5% 钳制）＋ trailing 1.0% 兜底。
- **trend 策略层语义**：`_check_stop_loss` 每 tick 用现价重算 adjusted_sl，保本仅当 spot≥触发线时生效；
  关闭后 adjusted 保持初始 SL（受 max_stop_loss 0.03 钳制，钳制方向为放宽，无收紧副作用）。
- 冷却 120s 同时影响 breakeven/partial/trailing 三动作节流（引擎级 cooldown_seconds 单键）；观测窗内出场频次
  预期下降，若单笔回吐加深需对照 MFE 捕获分布判断。
- 外来 r118 WIP（config give_back hunk＋8 个 orchestration py＋`_r118_*` 文档）不触碰不代提交；
  config.yaml 编辑选择性暂存，仅提交本批 4 处 hunk（grid/trend/profit_lock 三块）。

## 5 测试清单（`tests/unit/test_r143_b3p3_be_trailing.py`，22 用例）

config pins 3（profit_lock 0.004/0.005/120/0.01；trend be False＋trail 0.01＋min_profit 0.012；grid be False＋trail 带内）
＋MFE 门 4（解析、MFE 0.6% 抑制、峰值 101.2 回撤 100.6 过门触发、默认关 legacy 整流）
＋保本/冷却 2（0.4% 武装 100.45 后 100.0 平仓、120s 冷却阻断后回拨 last_action_ts 放行）
＋EnhancedStopLoss 层 5（be 关不抬 tp1 SL、trailing 门 2%、默认保留 legacy tp1 保本、
record_partial_close 门控、record_partial_close legacy 上抬）
＋trend 层 2（be 关 adjusted 保持初始/钳制、be 开→100.3）＋grid 层 2（be 关仅 trailing 上抬 100.485
且 `trailing_activated` 仍武装、be 开先 100.3 后 trailing）
＋审计 4（schema 常量、trailing_stop 归族、capture 数学 rows A–E→be_share 0.4/capture_p50 0.08、
verify rc 语义 0/2/1/1/0）＝22。红证 16F/6P（6 绿＝门控前 legacy 行为守卫，属预期先行绿）见 `_r143_red_proof.txt`。
