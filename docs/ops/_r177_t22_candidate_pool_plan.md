# r177（T2.2 方案）：多币候选池 + 影子/暂停安全窗口 —— 先报方案，未动代码

日期：2026-12-14　｜　阶段：2（自适应调度）第二子项　｜　依据：用户拍板「T2.2 多币候选池需要
影子/暂停安全窗口——我先出方案再动」与主任务「T2.2 先报方案」
　｜　状态：**方案稿**。未改任何代码、config、`.env`；未下单/撤单/划转。

## 一、现场实据（只读勘察）

### 1. 现行聚焦门（`core/capital_adaptive_allocator.py`，692 行）

- 判定本体 `_evaluate_open_core`（L641–677），顺序：饥饿旁路（L648，`FocusStarvationBreaker`
  900s idle→300s 旁路）→ `no_eligible_strategy` → 死锁防御（held 币放行 symbol 门，L663–666）
  → **`symbol_not_focused`（L669–670，非聚焦币一律拒绝）** → `strategy_not_focused`（L671–672）
  → `single_position_limit`（L673–674）→ 放行 `note_allow()`。
- `focus_symbol: XRP` 显式锁定（L66、L519–521），当前不走 AUTO 候选轮换；`focus_strategy: auto`；
  `single_position: true`；`nano_equity_threshold: 500.0`（当前权益 ≈30.8U，聚焦模式生效）。
- 100% 决策落盘 `data/allocation_decisions.jsonl`（r140，schema `allocation_decision.v1`）。

### 2. 决策重放（`docs/ops/_r177_pool_replay_20261214.json` 冻结基线）

窗口 2026-12-10T12:28 → 2026-12-14T11:26（≈3.96 天），共 **3019 条**，mode 全 focused：

| reason | 条数 | 占比 |
|---|---|---|
| allow | 899 | 29.8% |
| symbol_not_focused | 1754 | 58.1% |
| strategy_not_focused | 357 | 11.8% |
| single_position_limit | 9 | 0.3% |

symbol_not_focused 按币：ETH 887 / XRP 266 / BTC 258 / SUI 209 / ARB 134。

**反事实池放行**（仅放开 symbol 门，策略门/单仓上限不变，属增量上界）：

| 池 | 可放行总数 | 增量 | 增量按策略（scalping/grid/trend/spot_grid） |
|---|---|---|---|
| {XRP, SUI, ARB}（推荐） | 1508（50.0%） | +609 | 336 / 243 / 26 / 4 |
| +ETH | 2395（79.3%） | +1496 | 其中 ETH ema_trend 726 |
| 全 5 币 | 2653（87.9%） | +1754 | — |

注：`single_position` 仍限 1 仓、`strategy_not_focused` 357 条（SUI/scalping 196 最多）不受池影响、
饥饿旁路已覆盖部分拒绝场景 → **实际增量 ≤ 上界 609**。

### 3. 合约口径可行性（12-01 以来实盘成交，`trade_records`）

| 币 | 笔数 | 保证金 min/avg/max（U） | 结论（对齐单笔 5–6U 名义口径） |
|---|---|---|---|
| XRP-USDT-SWAP | 22 | 0.14 / 1.63 / 2.77 | 可交易（7 张 ≈5.5U 名义） |
| SUI-USDT-SWAP | 10 | 0.55 / 1.51 / 2.61 | 可交易（9–10 张 ≈5.2–5.8U） |
| ARB-USDT-SWAP | 5 | 1.00 / 1.41 / 1.87 | 可交易（30–61 张 ≈3–5.9U） |
| ETH-USDT-SWAP | 18 | 0.85 / 16.94 / 164.7 | **超口径**（近期成交均值 16.9U 保证金） |
| BTC-USDT-SWAP | 21 | 0.89 / 8.24 / 139.5 | **超口径**（近期成交均值 8.2U 保证金） |

同窗限幅空耗佐证：micro_trade 拒绝 XRP 190 / ETH 91 / SUI 87 / ARB 38；below_min_notional
拒绝（含现货）BTC 420 / ETH 280 / XRP 120 / SUI 44 / ARB 20。ETH/BTC 在当前 30.8U 权益、
5–6U 单笔口径下最小合约即难以落位，入池只会把拒绝从 symbol 门搬到名义门（空耗不变、审计变噪声）。

### 4. 不变量（本方案明确不动）

`focus_strategy` 门、`single_position`、死锁防御、饥饿断路器、下游 exposure/min-notional/risk
全部闸门、仓位算法、D5 手动仓 never_touch（含当前 XRP manual_override 仓与交易所侧 SL）、
shadow off / L0 off / paused=False 运行态、r176 regime 归一链。

## 二、目标与范围

- **目标**：symbol 门从「单币硬锁」放宽为「聚焦币优先 + 显式候选池白名单」，降低 XRP 无信号
  时段的空转（T0 审计利用率 20.7% vs 目标 33–36% 的成因之一），为后续 T4 组件提供更宽的信号面。
- **范围**：仅 `_evaluate_open_core` 的 symbol 判定一处。池成员仍须过策略门、单仓上限及全部下游闸门。

## 三、机制设计（拍板后实施）

- **config**（`trading.focused_allocation` 段新增两键，默认关，缺省行为逐字节不变）：

  ```yaml
  candidate_pool_mode: false   # 显式开关；Phase 1 装载时置 true
  candidate_pool: [XRP, SUI, ARB]   # 裸币名，与 focus_symbol 同风格
  ```

- **新模块 `kernel/focus_candidate_pool.py`**（core→kernel 边已在基线，allocator 已 import
  `kernel.focus_starvation`）：
  - `CandidatePool.from_config(cfg, blacklist_provider)`：解析上述两键；mode off / 池空 / 解析
    异常 → `allows()` 恒 False（fail-closed 回旧行为）。
  - `allows(base) -> bool`：base ∈ 池 且 不在**实时**黑名单（复用 allocator `_active_blacklist_base()`，
    每调用活取，杜绝缓存竞态）。
- **allocator 最小接线**（净增 ≈3 行；该文件在复杂度基线内属既有条目，数值平移、违规集
  46=46 不变）：`__init__` 一行构造 policy；symbol 门条件追加 `and not self._candidate_pool.allows(base)`；
  池放行时返回 `(True, "allow_pool")`。
- **审计**：`allocation_decisions.jsonl` 现有字段即可分辨池放行（`allowed=true & reason=allow_pool`），
  **不改 schema**；`scripts/ops/allocation_decision_audit.py` 按 `allowed` 布尔计数（已核对），
  `signal_processor` 仅在拒绝时消费 reason（已核对 L1137–1142）→ 无兼容风险。
- **预期门禁**：复杂度 [B] 集合 46=46 不变（allocator 数值平移）；架构 PASS；新模块 <60 行。

## 四、影子/暂停安全窗口协议（本方案核心；含用户必须动手的步骤）

### Phase 0（已完成 = 本方案）

静态重放（§一.2）与口径可行性（§一.3），冻结基线 `_r177_pool_replay_20261214.json`。

### Phase 1：全局影子窗口 24h（建议时长，备选 12h）

1. **用户操作**：把 `.env` 的 `OKXQT_SHADOW_MIRROR=off` 改为 `shadow`（仅你本人编辑；密钥不出聊天）。
2. **代理操作**（收到发令后）：最小停机窗（`stop.py` → config 备份+diff → `candidate_pool_mode: true`
   → `start.py`），一个停机窗同时生效 .env 与 config。
3. **影子语义**：全局 shadow = 引擎照常跑策略与全部门控，但**交易所零委托**（orders 落
   `REJECTED(shadow_mode)`，意图落 `data/shadow_mirror.jsonl` / `shadow_intents.jsonl`）。
   期间真实开仓暂停 24h；当前引擎无自有仓，手动 XRP 仓 SL 在交易所侧不受影响。
4. **验收**（24h 后出具对比报告）：
   - 交易所只读探针：零新增委托；持仓变化仅手动仓；挂单 0 维持。
   - `allow_pool` 行出现且按策略分布与重放同量级（scalping/grid 为主）；池内币种覆盖 XRP/SUI/ARB。
   - 影子意图单笔名义 5–6U 合规率 ≥95%，**0 笔 >8U**。
   - 零 Traceback；paused=False、L0 off、kill_switch off；回撤口径不变；无新增 reason 异常。
5. **中止条件**（任一即回滚：`.env` 回 off + 最小停机窗重启 + 报告）：出现任何真实委托、
   暂停/L0/kill_switch 触发、池相关连续 ERROR、单笔影子意图名义 >8U。

### Phase 2：实盘放开（需再次拍板）

1. **用户操作**：`.env` 改回 `off`；代理最小停机窗重启（pool 保持 true）。
2. **首日观察窗**：逐笔复盘池内成交（来源/名义/滑点/结果），沿用 24h 复盘规程。
3. **回滚阈值**（任一触发 → `candidate_pool_mode: false` + 重启 + 立即报告）：
   ① 池内来源当日亏损 ≥1.0U 或连续 3 笔池内亏损；② 池内单笔名义 >8U 或保证金超单笔上限；
   ③ 池内币种进入 FAST-BLOCK 后仍被放行；④ paused/L0/kill_switch 触发或回撤异常；
   ⑤ 任何与池相关且未解释的 ERROR/CRITICAL。
4. **快速回滚**：config 单键改 false + 最小停机窗重启（≤2 分钟），代码与状态无残留。

## 五、测试与回归清单（r177 实现批次，先红后绿）

新增 `tests/unit/test_r177_candidate_pool.py`（≈10 项）：

1. mode=false → `_evaluate_open_core` 返回值与旧实现逐字节等价（symbol_not_focused 不变）；
2. mode=true + 池内未聚焦币 → `(True, "allow_pool")`；
3. 池外未聚焦币 → 仍 `symbol_not_focused`；
4. 池内币在黑名单 → 拒绝（fail-closed，symbol_not_focused）；
5. 池内币策略不聚焦 → 仍被 `strategy_not_focused` 拦截（顺序不变）；
6. 池内币 + `open_position_count ≥ 1` → 仍 `single_position_limit`；
7. held 币死锁防御不变（与池无关）；
8. 空池/坏类型/解析异常 → 回旧行为；
9. `allocation_decisions` 出现 `reason=allow_pool` 行，audit 脚本按 allowed 计数不变；
10. 生产配置约束测试（`focus_strategy ∈ {auto,trend,spot_grid}`、`focus_switch_unproductive_sec>0`）
    不受新键影响。

回归范围：focus 域 + allocator + signal_processor + 开仓链路 + config 测试；门禁：复杂度
[B] 46=46、架构 PASS；装载验收沿用 r176 口径（指纹/pid 三处/探针/零异常）。

## 六、风险与缓解

- **唯一仓位被池内先手挤占**（single_position 仍 1）：风险 = 低质量先手挤掉 XRP 高质量信号。
  缓解：影子窗口看拒绝/放行分布；Phase 2 首日逐笔复盘；必要时把池收窄为 {XRP, SUI}。
- **SUI/ARB 流动性与滑点**：5–6U 小单影响有限；影子窗无真实成交测不到滑点，以 Phase 2
  回滚阈值②（名义/保证金上限）与逐笔复盘兜底。
- **黑名单竞态**：`allows()` 每次活取黑名单，fail-closed。
- **审计新 reason 码**：`allow_pool` 为放行侧新码；audit 脚本与 dashboard 按 allowed 布尔统计
  不受影响（已核对）。
- **与 AUTO 焦点轮换混淆**：池是「并行白名单」，AUTO 是「串行单币轮换」，语义不同；池放行不写
  `_signal_seen_at` 的粘滞逻辑（该逻辑仅聚焦策略信号触发，维持原样）。

## 七、需拍板项（单列）

1. **池组成**：推荐 `{XRP, SUI, ARB}`（三币近 30 天均有 1–6U 保证金活成交；ETH/BTC 暂不入池）。
   备选：`{XRP, SUI}`（更保守）或全 5 币（不建议，见 §一.3）。
2. **影子窗时长**：推荐 24h；备选 12h。期间全局 shadow、真实开仓暂停。
3. **放行语义**：推荐仅放开 symbol 门；同时放开策略焦点（如 SUI/scalping 196 条）属超范围，另立批次。
4. **Phase 2 回滚阈值**：是否采用 §四.Phase 2 的 5 条阈值。
5. **执行顺序**：批准后我先交付 r177 代码+测试并提交（**不动运行态**）；随后等你改 `.env` 并发令，
   再进 Phase 1 装载。

## 八、与其他挂起项的关系（不阻塞本方案）

- `engine_peak_equity` 残留 55.31：建议保留（仅诊断，`effective_peak` 已作处置分母），清零属另一批次。
- D1 子账户迁移：子账户列表 0 条、USDT 可用 20.19U，36.5U 预算当前不可行；建议待资金到位后按
  r169 手册执行，或按实际 ≤20U 重标定（需明确发令），不得设 total_capital=50。
- XRP manual_override 停栈间隙仓：建议保留交易所侧 SL（0.07 @0.7938），去留由用户决定（D5 只告警）。
