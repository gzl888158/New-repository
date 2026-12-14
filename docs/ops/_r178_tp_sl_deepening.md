# r178 止损/止盈（TP/SL）挂单与移动止损（trailing/breakeven）逻辑深化

- 轮次：r178（深化交易策略子轮；开发轮，代码**未装载**）
- 指令原文：「止损/止盈（TP/SL）的具体挂单与移动止损（trailing/breakeven）逻辑深化」
- 基线：HEAD 4e6d9d6（r177.1，12-14 17:31），工作树除本批改动外干净
- 运行态（开发时点，只读）：r177 Phase 1 影子窗口进行中（worker 20860/20872、watchdog 11852/31560 实读 env `OKXQT_SHADOW_MIRROR=shadow`），
  `risk_status.is_paused=False`、current_equity=30.7013、effective_peak=30.7079 → 交易所委托被提交层抑制，本轮零触达实盘
- 边界：零代下单/撤单/划转；不触碰手动仓/跟单仓/交易所条件单；不装载（装载须运营者单独发令）；r118 WIP 不触碰

---

## 一、交付摘要

本轮完成 TP/SL 双层架构全量勘测（交易所条件单层 × 引擎止损层），定位 5 个缺口，落地其中 3 个
资金安全级修复（G1/G2/G3，接口级红证先行），并文档化 2 个受控缺口（G4/G5）：

| 缺口 | 问题 | 处置 | 位置 |
|---|---|---|---|
| G1 | EnhancedStopLoss 的保本/移动/TP 联动上移只进引擎内存，**交易所兜底 SL 停留在初始宽止损**；进程死亡后保护口径回退 | **本轮修复**：新增 `sl_sync` 同步链（只紧不松/fail-closed/节流），engine→exchange 落 SL | `core/conditional_order_manager.py::tighten_stop_loss`（L1510）＋`_signal_handling.py::_sync_engine_sl_uplift`（L527） |
| G2 | 部分成交后 TP/SL 数量重挂为 **cancel-first**——旧 SL 先撤、新单失败即裸仓 | **本轮修复**：改为先挂新后撤旧；多旧 SL 合并为一张新单 | `execution/order_executor/_partial_fill.py`（L244） |
| G3 | `ConditionalOrderManager.update_stop_loss` 为 cancel-first 死 API（零调用方），未来接错即裸仓 | **本轮修复**：fail-closed 重写（先挂后撤） | `core/conditional_order_manager.py::update_stop_loss`（L1665） |
| G4 | grid 策略 `_update_stop_loss_order` 只更新本地 dict，不触交易所 | 设计如此（软件止损链＋交易所冗余 SL 兜底），**不改**，见 §四证据 | `strategies/grid_strategy/_stop_loss.py` |
| G5 | 多套 trailing 参数权威并存（grid 1.8% / profit_lock 0.5% / ATR 族 × regime） | 分层管辖对照表入档，**不改**，见 §五 | config.yaml / profit_optimizer |

---

## 二、现状架构全图（勘测结论）

### 2.1 交易所条件单层（兜底保护，进程死亡后仍生效）

1. **入口挂单链**：`_order_placement.py`（P27/P17/P0-3 价差守卫）→ `_place_stop_loss`（manager-first，无直连 fallback）
   → `_place_staged_take_profit`（三档阶梯 0.6%/1.35%/2.2% 数量 40/50/10%）→ `ConditionalOrderManager.place_stop_loss`（L914）：
   熔断 → 限流 → `_has_active_order` 等价短路（drift>1% 撤旧换新）→ `validate_conditional_price` →
   存量仓立即触发守卫 → **#219 净仓校正**（fail-closed）→ `place_order conditional reduceOnly pos_side=` → 跟踪 + 异步验证。
2. **心跳恢复**：`heartbeat_check`（L2474）15s 周期；SL 缺失时用 `AdaptiveTpSlEngine.compute` 或
   `_calculate_stop_price`（mark×8% 粗粒度）恢复 —— **不感知 EnhancedStopLoss 内部抬升值**，这正是 G1 的伤害面。
3. **TP 触发联动**：`update_stop_loss_after_tp`（L2360）——tp1→保本+手续费缓冲、tp2→TP1 估算（0.6 插值下界保本）；
   **已是 fail-closed 范本**（先挂新后撤旧，失败保留旧单）。
4. **对账/清理**：`reconcile_stop_loss_states` boot 清理＋孤儿单/超限 51261 清理＋`_validate_placement_async` 三轮确认
   （2/8/15s，裸仓强制处置开关 `stop_loss_unconfirmed_force_close`）。
5. **只读口径**：`TpSlMonitor`（保本缓冲＝max(taker×2×1.5, 0.1%)、保护视图、止损执行统计）。

### 2.2 引擎止损层（主动决策，5s 循环）

1. **EnhancedStopLoss.update_stop**（profit_optimizer.py L631–776）按序返回 (new_stop, stop_type)：
   `tp1_breakeven → tp2_sl_uplift → partial_breakeven → breakeven(≥触发) → trailing(≥trailing_min_profit_pct，
   ATR×0.7/1.0/1.2/1.5×regime) → tp3_trailing`，全部**只紧不松**持久化。
2. **触发链**：`_check_dynamic_stop_loss`（_signal_handling.py L403）先 TP 后 SL（L445–473 注释：保证 tp1_filled 当轮可见）；
   `check_stop_trigger` → `dynamic_{type}_stop` 平仓信号 → **r141 exit_arbiter 单一仲裁** → 订单队列。
   grid 仓触发被排除（L483 管辖权注释：grid 由交易所 SL/分批 TP 兜底，本地止损砍浮亏格是 24h 大亏 92% 源）。
3. **ProfitLockEngine**：四相阶梯（保本 0.4% → 部分 1.2%/50% → 移动 0.5%），MFE≥1% 门 + 深化因子 + S4
   「tighter wins」与 SL trailing 仲裁 + 120s 冷却。
4. **AdaptiveTpSlEngine**：纯计算，保护棘轮 none→breakeven→trailing，EMA 平滑＋冲击旁路。

### 2.3 本轮改动点（G1 挂接）

```
_check_dynamic_stop_loss (5s)
  ├─ check_take_profit → tp1/tp2 动作 → update_stop_loss_after_tp（既有 fail-closed 换 SL）
  ├─ sm.update_stop → (new_stop, stop_type)
  │    └─ r178: _sync_engine_sl_uplift → ConditionalOrderManager.tighten_stop_loss
  │         守卫：shadow 跳过 / 受保护仓跳过 / grid 跳过 / 仅收紧型 stop_type
  │         规则：只紧不松(≥0.15%) + 60s 节流 + 立即触发守卫 + 数量继承（bot 口径）
  │         执行：place_stop_loss(replace_existing=True) 先挂新 → 成功后撤全部旧 SL（fail-closed）
  └─ check_stop_trigger → 仲裁 → 引擎平仓（unchanged）
```

---

## 三、r178 具体实现（G1/G2/G3）

### 3.1 新增配置 `sl_sync`（config.yaml L1420）

```yaml
sl_sync:
  enabled: true               # false 即回滚为零行为变化
  min_step_pct: 0.0015        # 新止损须比现存交易所 SL 至少收紧 0.15%（兼作最小步长防抖）
  min_interval_seconds: 60    # 同一 symbol:direction 两次同步尝试最小间隔（REST 节流）
```

### 3.2 `ConditionalOrderManager.tighten_stop_loss`（L1510，新方法）

安全规则按序执行：参数/开关 → `is_protected_symbol` 守卫（+guard_skip_receipt）→ 60s 节流 →
收集现存 SL（本地缓存；缺失时交易所兜底恢复，含 posSide=net/legacy 单）→ **只紧不松**（long 取现存最紧价
max、short 取 min，差值 < min_step_pct 跳过）→ `_check_immediate_trigger` 守卫 → 数量＝现存 SL 覆盖量
max（保守继承 bot 口径，避免把手动仓并入；恢复单 quantity=0 时回退 `_get_net_position_for_symbol`）→
`place_stop_loss(replace_existing=True)` **先挂新** → 成功才逐张 `cancel_conditional_order` 旧单（排除新单 id）
→ 审计 `tighten_stop_loss` + `[SL_SYNC]` 日志 + `_sl_sync_stats` 计数（attempts/placed/skipped_step/
skipped_throttle/skipped_guard/failed）。**无现存 SL 时不新建**——缺失 SL 由心跳恢复链兜底，避免双写。
异常统一 fail-open（记日志返回 None），绝不影响引擎止损主链路。

### 3.3 `place_stop_loss(..., replace_existing=False)`（L914 参数化）

新增参数：`True` 时跳过 `_has_active_order` 短路（含 drift>1% 的**cancel-first 分支**），由调用方在
新单确认成功后自行取消旧单。默认 `False` 保持全部既有调用方行为不变（幂等返回现有单）。

### 3.4 `update_stop_loss`（L1665）fail-closed 重写

原实现「撤旧 → 挂新」，挂新失败即裸仓；重写为「先挂新（replace_existing=True）→ 成功后撤旧」，
失败保留旧单并告警。零调用方（死 API）故零回归面，但消除未来接错的地雷。

### 3.5 `_signal_handling._sync_engine_sl_uplift`（L527，新方法）

挂接于 `new_stop, stop_type = sm.update_stop(...)`（L473）之后。守卫：影子窗口（`_shadow_mirror.is_shadow()`）
跳过——观测期不产生新的交易所委托；受保护仓跳过；`strategy_name == "grid"` 跳过（管辖权同 L483）；
仅同步 `{breakeven, trailing, tp1_breakeven, tp2_sl_uplift, partial_breakeven, tp3_trailing}` 六类收紧型
stop_type；价格按 `get_price_precision(symbol)` 取整；全程 fail-open。

### 3.6 `_partial_fill._adjust_tp_sl_after_partial_fill`（L244）G2 修复

SL 段由「逐张撤旧→重挂」改为：**先挂一张新数量 SL（replace_existing=True）→ 成功后将全部旧 SL 合并撤销**；
挂单失败保留全部旧单（fail-closed）。TP 段维持原状（TP 非保护性，撤挂窗口由心跳兜底；下一轮候选）。

---

## 四、G4：grid 本地止损仅本地 —— 设计确认（不改）

证据链：
1. grid 的 `_update_stop_loss_order`（strategies/grid_strategy/_stop_loss.py L286）只更新本地
   `sl_order["price"]`，其消费方是自身的软件触发链 `_check_stop_loss_orders → _trigger_stop_loss`
   （L139，软件平仓 + 冷却/连击守卫），不是交易所条件单。
2. r143 管辖权定案（`_signal_handling.py` L483 注释 + `_stop_loss.py` L36 注释）：grid 仓的**引擎侧
   动态止损触发**被禁用，由交易所 SL/分批 TP 兜底——本地止损砍浮亏格是历史 24h 大亏 92% 的来源。
3. 交易所侧冗余 SL（r177 矩阵：SUI SL 9@0.583 FULL + 冗余 9@0.5958）由入口挂单链/心跳维护，
   与 grid 本地档位互相独立。
结论：grid 的双轨（本地软件止损 + 交易所冗余 SL）是刻意设计，不并入本轮 engine→exchange 同步；
若未来要把 grid 本地档位推上交易所，需先改 r143 管辖权，属独立立项。

---

## 五、G5：trailing 参数权威分层对照（入档，不改）

| 层 | 参数 | 值 | 作用对象 | 触发条件 |
|---|---|---|---|---|
| grid 软件层 | trailing_stop_pct | 1.8% ×（cfg grid） | grid 仓本地档位 | trailing_activated 后（保本关闭） |
| EnhancedStopLoss | ATR×0.7–1.5 × regime | 动态 | 非 grid 策略引擎止损 | profit ≥ trailing_min_profit_pct（族级） |
| ProfitLockEngine | trailing_distance_pct | 0.5%（可深化 ×1.6） | 全策略利润锁 | MFE≥1% 门 + 120s 冷却 + S4 仲裁 |
| AdaptiveTpSl | trailing_distance_pct | 0.8% | TP/SL 自适应计算 | 保护棘轮 trailing 态 |
| 交易所 move_stop | callbackRatio | —（`place_move_stop` 零调用方） | 无 | 不启用（与 exit_arbiter 单一仲裁冲突） |

分层原则：各层只对自己的触发链负责，r141 exit_arbiter 是**平仓信号**的唯一去重仲裁；
SL **价位**权威按策略族归属，r178 只把 EnhancedStopLoss 权威同步到交易所兜底，不引入新的 trailing 权威。

---

## 六、验证

### 6.1 红证语义（接口级）

- `update_stop_loss`：新测试断言调用序列 `[("place",96), ("cancel","OLD1")]`；旧实现为 cancel-first，
  红证在旧代码上必失败（G3）。
- `_adjust_tp_sl_after_partial_fill`：断言 `calls[0][0]=="place"` 且失败时 `("cancel","OLD1") not in calls`（G2）。
- `tighten_stop_loss`：19 用例覆盖 只紧不松双向 / 最小步长 / 立即触发 / 无 SL 委托心跳 / 交易所恢复 /
  受保护仓 / 配置关闭 / 挂单失败保旧 / 先挂后撤顺序 / 60s 节流 / replace_existing 绕过短路。

### 6.2 执行记录

- 新增 `tests/unit/test_r178_sl_uplift_sync.py`：**19 passed**
- 条件单与 B3 相关回归（CM 三件 + r141/r142/r143）：**163 passed**
- 执行层受影响回归（enterprise_hardening_round2 / execution_position / order_executor_metrics /
  r133 / r172 / r173）：**90 passed**
- `py_compile` 三改动模块：OK
- 收口定向绿证（14 文件：上列全部＋test_blocking_rest_guard＋test_complexity_freeze）：
  **292 passed**（`docs/ops/_r178_green.out`）
- 全量 `tests/unit`：见 §6.3

### 6.3 全量回归

- 终树全量 `tests/unit`：**1 failed, 8638 passed**（664.88s）——唯一红为 r85 已知红
  （`qbot/live_runner.py` 额外写 L0 状态文件，qbot 轮既知红，r160 同项记载，不代修）；
  输出 `docs/ops/_r178_regression_full.out`（rc=1 仅因该已知红）。
- 收口红→绿轨迹（除功能外全部为门禁面/证据面问题，均已闭环；最早一轮收口前 13F 的
  r49 族与复杂度基线三件成因见 §6.4-1/2/3）：
  - 次轮 **2 failed / 8637 passed**：阻塞守卫基线（本批新调用点，`--update` 登记后
    test_blocking_rest_guard 12P 全绿，§6.4-4）＋r85；
  - 三轮 **7 failed / 8632 passed**：r49×6＝本批台账行先于证据文件 git add 的时序红
    （#299 文档形态「磁盘存在、索引未跟踪即判红」；`git add` 闭索引后 r49 二十八测全绿）
    ＋r85；
  - 终轮 **1 failed / 8638 passed**＝仅 r85 已知红。

### 6.4 门禁面顺带修复（非本功能代码）

1. **复杂度冻结基线刷新**：`scripts/complexity_freeze.py --update`（文件数 574，总 LOC 264,597→271,270，
   净 +6,673 为 r161–r177 各轮累积增长＋本批 ~250 行；本批已先按门禁要求把新函数
   `tighten_stop_loss` 从 154 行拆到软上限 150 以下——抽出 `_collect_sl_orders_for_sync` /
   `_sl_sync_step_ok` 两个辅助函数，`place_stop_loss` 文档压缩回净零行数）。基线 diff 随 feat 提交作审计痕迹。
2. **台账简写引用修复**：r177 两行台账中 `{...}` 花括号简写引用（`_r177_phase1_{stop,...}.out`、
   `_regression_20261214_r177_{...}.out`）被 `ledger_row_gate.py --evidence` 判为不可核对
   （其中 `_regression_*` 命中 `.gitignore` 模式本就不入库）。已把 phase1 四件展开为显式路径
   （四件均已在 HEAD），回归三件改为文字说明（不入账为可核对证据）。修后证据整检
   rc=0：345 条点名引用全部存在、git 跟踪、可逐条核对（HEAD 口径 345/345）。
3. **r85 killswitch 磁盘证明**：唯一残留红——`qbot/live_runner.py` 额外写入 L0 状态文件
   （qbot 轮既知红，r160 记载同项），与 r178 无交集，不代修。
4. **阻塞守卫基线刷新**：`scripts/blocking_rest_guard.py --update`——本批新增
   `tighten_stop_loss::cancel_conditional_order~via ×1` 入基线（遗留 8→9 处）。该调用属守卫
   文档规则 D 明示的「cancel_conditional_order 故意留在循环上」口径：此路径改写 `_active_orders`
   共享状态，挪进线程会与事件循环上的同字典遍历并发（最坏 dictionary changed size during
   iteration），根治需显式串行化（#57 独立工单）。基线 diff 随 feat 提交作审计痕迹；
   敏感方法集同步 +3（get_fills／get_orders_checked／place_reduce_market——okx_client 方法演进
   被自动推导纳入，无新增调用点）。

---

## 七、装载后验收（本轮不装载）

1. 装载须运营者单独发令（影子窗口 r177 Phase 1 观察至 ~12-15 12:07 结束，二者不得混轮）。
2. 装载后观测：`[SL_SYNC]` 日志与 `data/conditional_orders.json` 审计 `tighten_stop_loss` 条目；
   计数 `_sl_sync_stats`（placed 增长即链路激活；skipped_step 高频属稳态）；
   交易所侧每 symbol 始终仅一张收紧后的 SL（旧单已撤）；心跳零新增重复 SL。
3. 回滚：`sl_sync.enabled: false` 重启即回零行为（其他修复 G2/G3 独立生效无副作用）。

## 八、后续候选（下一轮，未实施）

1. 策略层本地止损（scalping `state["stop_loss"]` 动态 trailing / trend 族）同样未同步交易所——
   复用 `tighten_stop_loss` 钩子接线，先补「策略→执行层」的档位上报口径。
2. TP 部分成交重挂的 cancel-first（TP 段）同型治理（依赖 `place_take_profit` 增加同类 replace 参数）。
3. `update_stop_loss_after_tp` 的净仓口径对手动仓的兼容量（XRP 0.06 手动 never_touch 场景）——
   与「数量继承 bot 覆盖量」口径统一。
4. 交易所侧 move_stop（callbackRatio）与 exit_arbiter 的兼容性：不建议启用，维持文档结论。
