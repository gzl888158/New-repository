# r171 资金分配与利用率强化（只读分析 + 单笔绝对帽）

- 日期：2026-12-12
- 状态：**分析完成；仅落地一项不改变现行配置的代码安全帽**。未改 config、未重启/装载、未下单/撤单/划转。**16:33 现场变化：引擎 pid 22788 已停止，启动器卡在交互提示；系统当前为停机态（非暂停），详见第八节。**
- 关联：r168 P1-4/P1-3、r169 R1-1 手册、r160 5–6U 签字带、R4 6→9U 门槛。

## 一、结论（先看）

1. **看到的 2.8% 利用率不是“策略不想用钱”，而是四层口径互相打架**：账户混用导致对账失败（优化器全天关闭）＋单笔比例帽随权益放大＋利用率目标按保证金口径定得不可达＋grid 实际不受 adaptive 6U 帽约束。
2. **50U 下最危险的不是利用率低，而是单笔会无声放大**：grid 单笔上限=`权益×0.3×0.95`。21U 时≈6.01U（签字带），50.3U 时日志实测 **14.34U**（16:03–16:32 `capped qty ... nominal 21.38>14.34`）。若在未重标定时 reset 暂停，首笔网格就是 2.4 倍敞口。
3. **本轮已修这一点**：新增 `strategies.grid.max_order_notional_usdt` 绝对帽，缺省回退 `adaptive_position_sizing.max_order_usdt`（当前 6.0）；跨权益恒定。16 个新测试 + 150 个既有 grid 测试全绿。**配置文件未改，下次装载生效。**
4. **利用率要“强化”，正确顺序是先对账/隔离，再谈加仓**：R1-1 子账户完成后，手动 12U 挂单不再污染引擎对账；在此之前提高任何 boost/并发都建立在错误分母上。
5. **加仓必须绑定证据**：30 天只有 grid 正期望（+1.938U，费/毛利≈9%）；trend/ema/donchian≈0 或负；grid 内 ARB −0.791U/11 笔。先把钱集中到 grid XRP/SUI，再按 R4 门槛放大；不靠调高不可达目标“制造”利用率。

## 二、只读取证

### 2.1 账户与占用（16:12–16:33）

| 项 | 数值 | 说明 |
|---|---|---|
| 交易账户 USDT eq | 50.30 | 实盘主账户 |
| availBal | 36.55 | 可新开仓部分 |
| frozenBal | 13.74 | 手动挂单 imr 12.00 + 系统残仓保证金≈1.45 + 费用/浮亏≈0.29 |
| 系统策略账本占用 | 2.03 | 仅系统残仓可归因 |
| 对账 delta | **−11.72** | 账户 used 13.75 − 策略 2.03 − framework external 0；**manual snapshot=0 keys** |
| 手动挂单（不碰） | SUI 卖 1022 @0.5871 | clOrdId 空，冻结 12.00U |
| 系统残仓 | SUI 空 −5 @0.5818 | notional≈2.93U，margin≈1.45U |

对账失败日志每 ~30s 重复（16:32:28 / 16:33:01 / 16:33:41），结论恒为
`skipping offensive optimization` → `_reset_idle_cash_optimizations()`，boost 归 1.0。
**利用率引擎的“进攻档”在当前混用账户上全天不可用。**

### 2.2 利用率引擎实测

- 13:29：`utilization=2.8%, target=36%, action=boost_aggressive, boost=3.60, relax=+0.100, equity=51.92, used=1.45`
- 14:26：`utilization=2.9%, target=33%, action=boost_conservative, boost=2.10`
- 引擎口径 = **used_margin / equity**；目标 = base 60% × 波动率/时段/权益/回撤调节，高波动+周末降到 33–36%。
- boost 先被 `risk_budget.max_position_boost: 2.0` 封顶，再被单笔帽裁剪；即使 3.6→2.0，6U×2 也到不了目标。**加仓信号存在，但落不了地。**

### 2.3 单笔上限的三层口径（关键错配）

| 层 | 公式/位置 | 21U 时 | 50.3U 时 | 性质 |
|---|---|---|---|---|
| grid 自身比例帽 | `权益 × max_symbol_position_ratio 0.3 × 0.95`（`_grid_order.py`，名义） | 6.01U | **14.34U** | 实际决定 grid 单笔 |
| 统一仓位器 | `adaptive_position_sizing.max_order_usdt`（名义） | 6.0U | 6.0U | 只作用于信号路径，**grid 不走** |
| risk_gate 单笔 | `max(max_single_order_usd 8, 权益 × max_single_order_ratio 0.4)` | 8.4U | **20.1U** | 兜底，不构成 5–6U 约束 |
| risk_gate 单币 | `权益 × max_symbol_position_ratio 0.3`（**保证金**口径） | 6.3U | 15.1U | 与 grid 的**名义**口径不同名不同义 |

证据：
- 21U：`capped qty 28.1800->6.8900 (nominal 22.10>6.01)`（00:02:20）
- 50.3U：`capped qty 27.4200->16.5500 (nominal 21.38>14.34)`（16:03:47，且 16:32 仍重复）
- 50.3U：`ARB ... nominal 17.10>14.34`、`SUI ... nominal 21.35>14.34`

### 2.4 分配层级现状（谁真正管钱）

| 层 | 当前值 | 实际效果 |
|---|---|---|
| `focused_allocation`（nano<500） | grid/XRP、single_position=true | 只拦信号路径；grid 走自身路径，**不受 single_position/单币约束**（r168 P1-4 已证） |
| AdaptiveController 基础分配 | 启动后按已注册 descriptor 重归一化：grid **0.4667**、trend 0.2、ema_trend 0.1667、donchian 0.1667 | grid `_get_allocation()` 取 0.4667，再被 tier `position_limit 0.25` 截断。原 r171 的 0.4118/0.1765/0.1471 + funding/vol 各 0.0588 是**未过滤前的理论值**；`set_strategy_manager` 每次启动都会剔除无 descriptor 的组件并记 `Excluded non-strategy config entries...`（2026-12-12 复核，见第十节） |
| risk_budget | strategy_budgets grid 0.5 / trend 0.3 / scalping 0.2；max_position_boost 2.0 | 只封顶 boost |
| capital_pool | base 0.7 / add_reserve 0.25 / risk_isolation 0.05 | 旧资金池层，与统一仓位器并存 |
| 全局并发 | `max_concurrent_positions: 2` | 两个仓位上限 |
| 币种层级 | tier1 BTC/ETH、tier2 XRP/ARB、tier3 SUI；position_limit 0.25 | grid 扫描全 5 币，**包括 30d 亏损的 ARB/ETH/BTC** |

注：`funding_rate_enhancer`、`volatility_breakout_filter` 虽是增强/过滤组件，但 `set_strategy_manager` 启动时已按 descriptor 过滤并重归一化（日志 `Excluded non-strategy config entries...`），**实盘不会占用 11.8% 预算**；r171 初稿把未过滤权重当成了现行分配，r172 复核已更正（见第十节）。

### 2.5 30 天证据（r168，未变）

- 家族：grid **+1.938U**（费用 0.257，费/毛利≈9%）；trend +0.060；ema_trend −0.001（费用 0.334）；spot_grid −0.385；scalping +0.243（5 笔）；sync −1.831。
- grid 分币：SUI +1.456/7 笔；XRP +0.920/13；ETH +0.354/2；**ARB −0.791/11**。
- 全策略费/毛利 36.7%（>30% 验收线）；盈亏平衡胜率≈52.2%，实际 52.3% → 期望≈0。
- 结论：**当前成本结构下，只有 grid 值得分配增量资金；ARB/ETH/BTC 与趋势族不应用“提高利用率”的名义加钱。**

## 三、诊断：五个错配

| # | 错配 | 后果 |
|---|---|---|
| M1 | 单笔帽是**权益比例**而非绝对值 | 充值后 grid 6.01→14.34U，无声突破签字带；若 reset 暂停即真实放大 |
| M2 | 利用率目标按**保证金/权益**（33–36%），单笔/并发帽按名义与保证金混算 | 目标需 ~33–36U 名义（≈5.5–6 仓×6U），与 2 仓上限差 3 倍；引擎永久 boost，日志失真 |
| M3 | 分配权重（grid 0.7/trend 0.3、grid 0.5/trend 0.3）与 30d 证据（trend≈0/负、ARB 负）相反；grid 扫描含亏损币 | 钱会流向负期望组合。**更正：非策略组件已被启动时过滤，不占预算**（见 2.4 注） |
| M4 | 聚焦/单仓只在信号路径生效，grid 自身路径另有一套 | “单仓/单币”语义不端到端；实际并发与配置声明不一致 |
| M5 | 手动 12U 挂单与引擎同账户，且不被 manual snapshot 归因 | 对账恒失败 → 优化器全天关闭；真实系统利用率无法计算（R1-1 隔离是正解） |

## 四、强化方案（分阶段）

### S0 本轮已落地（代码，不改配置）

- `strategies/grid_strategy/_grid_order.py` 新增：
  - `resolve_grid_order_notional_cap(config)`：显式 `strategies.grid.max_order_notional_usdt` > `adaptive_position_sizing.max_order_usdt` > 0（旧行为）。
  - `cap_quantity_to_notional(...)`：向下取整到最小手数，**绝不越帽**；裁剪后不足一手/最小名义则 fail-closed 跳过。
- 在比例帽之后、趋势模式之前接入；日志 `Grid <symbol>: per-order notional cap A->B (cap C)`。
- 测试：`tests/unit/test_r171_grid_order_notional_cap.py` **16 passed**；既有 grid 6 文件 **150 passed**。
- 生效时点：下次引擎装载。当前进程仍跑旧代码；因已暂停，无即时敞口。

### S1 装载窗口（与 R1-1 合并；待用户发令）

**先决**：`qtengine21` 创建、36.5U 到账、`.env` 切换完成、对账 delta ≤0.1U。否则不装载。

| 配置键 | 现值 | S1 建议 | 理由 |
|---|---|---|---|
| `strategies.grid.max_order_notional_usdt` | 缺省（=adaptive 6） | **6.0 显式落盘** | 跨权益守住 5–6U；Stage 1 不加单笔 |
| `adaptive_position_sizing.max_order_usdt` | 6.0 | **6.0** | R4 未达，维持 |
| `trading.max_concurrent_positions` | 2 | **2（先跑 2 周）** | 2×6U=12U；36.5U 时 32.9% 名义、16.4% 保证金 |
| `trading.grid_allocation` | 0.7 | **1.0（D3 发令后）** | grid 唯一正期望；需同时停 trend 族，否则归一化仍稀释 |
| `trading.trend_allocation` | 0.3 | **0.0（D3）** | trend 族 30d≈0/负；<27.8U 本就过不了 5U 地板 |
| `strategies.trend/ema_trend/donchian_breakout.enabled` | auto/true/true | **false（D3）** | 停止负期望信号与 REST/CPU 消耗 |
| grid 扫描币种 | BTC/ETH/XRP/ARB/SUI | **仅 XRP/SUI（D3）** | ARB −0.791/11；ETH/BTC 受 min lot/成本约束 |
| `trading.target_utilization` | 0.6 | **暂不改；先双口径观测** | 引擎动态目标 33–36% 是保证金口径，与 2 仓帽不可比 |
| `risk.max_symbol_position_ratio` | 0.3→0.19（手册） | **0.19** | risk_gate 为保证金口径，0.19×50≈9.5U，足够 3 层 6U 的 3U 保证金 |
| `risk.max_single_order_usd` | 8→9（手册） | **8（9 不构成约束）** | 实际 cap=max(8,20)=20U；真正约束是 grid 绝对帽 |
| `risk.max_single_order_absolute_usd` | 缺省（0=关闭） | **6.0** | 开仓端到端硬帽（min 语义、平仓豁免）；0.4→0.12 仅到 8U，不达 6U |
| `strategies.grid.max_daily_loss_usdt` | 0.4 | **1.0** | 50U×2%，与 trading.daily_max_loss 同口径 |

**S1 预期利用率（必须双口径报告）**：

| 口径 | 36.5U 子账户 | 50U | 说明 |
|---|---|---|---|
| 名义部署/权益（2×6U） | 32.9% | 24.0% | 主口径（与 5–6U 算术一致） |
| 保证金/权益（≈2x） | 16.4% | 12.0% | 引擎日志口径；不追 33–36% |
| 名义部署/权益（3×6U，S1b） | 49.3% | 36.0% | 2 周观察通过后再发令 |

### S1b（可选，2 周观察后）
若 grid 实盘 ≥20 笔、净>0、费/毛利≤30%、SL-never≤40%、保证金拒<5%、回撤≤10%，可把并发 2→3（18U 名义）。**不加单笔。**

### S2（R4 达标后，二选一，不得同时）
- A：单笔 6→9U × 2 仓 = 18U；
- B：单笔 6U × 3 仓 = 18U（优先，冲击更小、分散更好）。
两者名义部署相同；按真实成交滑点/层数瓶颈选择。

### S3（权益>500U）
退出 nano 聚焦，恢复多策略分配；前提是 S2 连续 30 天净>0 且费/毛利≤30%。

## 五、验收指标（S1 起每日）

1. `deployed_notional/equity` 与 `used_margin/equity` 双口径落盘；名义版目标 24–33%（2 仓）。
2. grid 单笔 100% 落在 5–6U；无 `>6U` 成交。
3. 对账 `|account_used − strategy_ledger − external| ≤0.1U`（R1-1 后）。
4. grid 费/毛利 ≤30%；日笔 ≤8；SL-never ≤40%；保证金拒 <5%。
5. 20 笔滚动净>0；最大回撤 ≤10%；无 L0/EXTREME 复发。
6. `capital_utilization` 日志中 `boost_aggressive` 不再以“目标 36%”名义空转；目标与帽的差距在日报中解释。

## 六、待用户决策

> 2026-12-12 17:17 用户「按序执行」：五项已按推荐顺序落档，见第九节。

1. **D3 分配收敛**：是否按 S1 停 trend 族、grid 只扫 XRP/SUI、grid_allocation=1.0？（推荐是；这是“资金分配强化”的核心。）
2. **并发**：S1 先 2 仓（推荐），还是直接 3 仓（36% 名义/50U）？
3. **利用率目标口径**：接受“名义为主、保证金为辅、目标按帽钳制”，还是继续用引擎 33–36% 保证金目标（不可达）？
4. **端到端单笔兜底**：是否把 `risk.max_single_order_ratio 0.4→0.12`（6U）作为第二道锁？当前依赖 grid 绝对帽，风险路径仍可下 20U 单（其他策略若启用）。
5. **S2 选 A 还是 B**（R4 达标时再定）。

## 七、边界

- 本轮未改 `.env`/`config.yaml`，未重启/装载，未下单/撤单/划转；未触碰暂停/L0/shadow/手动仓。
- R1-1 仍阻塞在用户网页步骤（子账户不存在、未划转、`.env` 未切换）；装载窗口未开。
- 代码改动仅在下次装载生效；系统当前为停机态，无新增敞口。

## 八、16:53 现场复核（引擎已停，非暂停）

- 16:33:26–16:33:53，Dashboard、watchdog、引擎（pid 22788）先后停止写日志；进程表中已无 main.py/22788。
- 16:33:49 `启动交易系统.bat`（cmd 29920）拉起 `.venv` 启动器 12660 → base Python 32508；两进程至 16:53 累计 CPU≈0.2s、无监听端口、无子进程（未起 watchdog/main.py）→ 特征与卡在 `input()` 提示一致（很可能是启动时旧引擎未退完，命中“系统已在运行中”菜单），未执行到 [4/5]。
- 只读交易所核对（16:53）：USDT eq=53.73、avail=39.98、frozen=13.75；持仓仅系统残仓 SUI 空 −5（upl −0.004）；挂单仅手动 SUI 卖 1022 @0.5871（clOrdId 空）；交易所条件单 TP 2 @0.569、SL 7 @0.6005 均 live。
- 权益 50.30→53.73 已核实：16:41–16:43 手动 EDEN-USDT-SWAP 两笔平仓 pnl +3.50U（费 0.037），非系统交易。再次验证主账户手动交易会改变系统权益分母，R1-1 隔离是利用率统计的前置。
- 代理未重启、未停止该启动器；是否恢复由用户发令。旧 `risk_status.json`（16:33:39，eq 50.32、peak 51.95、EXTREME 暂停）为死进程快照；若直接重启会沿用该暂停态，正式装载仍按 r169 手册先归档再启动。

## 九、决策落档（2026-12-12 17:17，用户「按序执行」）

- **① D3 收敛：采纳**。停用 trend/ema_trend/donchian、grid 仅扫 XRP/SUI、`grid_allocation=1.0`、`trend_allocation=0`——全部属配置项，按 r169 手册在 S1 装载窗口与 R1-1 合并落盘；当前未改配置。
- **② 并发：S1=2 仓**（现行值，无需变更）；2 周验收达标后再发令 3 仓。
- **③ 利用率口径：采纳“名义为主、保证金为辅、目标按帽钳制”**。S1 起双口径落盘（`deployed_notional/equity` 与 `used_margin/equity`），不再把 33–36% 保证金目标当作可达目标。
- **④ 第二道锁：改用代码绝对帽，不执行 `0.4→0.12`**。原因：现公式为 `max(max_single_order_usd 8, 权益×ratio)`，53.7U 时 0.12 仅得 max(8, 6.45)=8U；且单笔帽当前对平仓也生效，可能误拦大额减仓。本轮新增 `risk.max_single_order_absolute_usd`（开仓取 min、平仓豁免、0/缺省=关闭）：`core/risk_gate.py` 两处改动 + `tests/unit/test_r171_risk_gate_absolute_cap.py` **7 passed**，风险相关既有回归 **102 passed**。配置未写，**默认不生效**；S1 装载时建议显式 6.0，R4 达标后随单笔 6→9 一起放开。
- **⑤ S2：R4 达标后再定**；等名义下优先 3×6U（B 方案），不新增单笔。
- **边界**：未改 config/.env、未重启/装载、未下单/撤单/划转；引擎仍停机（启动器卡在输入提示），R1-1 网页步骤未完成，S1 装载窗口未开。代码帽与绝对帽均在下次装载生效。

## 十、r172 落地：四层口径矛盾的代码解（2026-12-12，未装载）

用户判据：利用率只有 2.8% 而目标 33–36%，原因不是“策略不想用钱”，而是四层口径互相矛盾。
本节按四层逐条给出代码落点、只读复算与测试；**未改 config/.env、未重启/装载、未下单/撤单/划转**。

### 10.1 矛盾 → 落点

| 层 | 矛盾 | r172 落点 | 现有测试锁定 |
|---|---|---|---|
| L1 对账 | 手动 12U 挂单计入账户 `used_margin`，但不在 `trade_records`，旧口径 delta=−11.72 恒超容差 → 优化器全天关闭 | 新增 `risk/pending_order_margin.py`：按 `clOrdId` 前缀（默认 `okxqt`）把 `/trade/orders-pending` 拆成系统/外部挂单桶；`split_margin_attribution` 增加 `pending_*` 参数并计入对账。拿不到面值/价格/杠杆 → `unknown`，不进任何桶，继续 fail-closed | `test_r172_pending_order_margin.py` 23 项 |
| L2 帽 | 五因子目标 33–36% 按保证金口径需 5.5–6 仓×6U，与 2 仓×6U（≈11–16% 保证金）结构性不可达，引擎永远 boost | `kernel/capital_utilization_engine.py` 新增帽感知：`capacity_target = 并发 × 单笔帽 / max_total_leverage / 权益`（min 1%、max 95%）；`dynamic_target = min(五因子目标, capacity_target)`，`uncapped_target` 单独留档；达到可达上限返回 `HOLD` 而非 BOOST | `test_r172_cap_aware_target.py` 18 项 |
| L3 分配 | 疑似非策略组件占 11.8% 预算、与 30d 证据相反 | 复核结论：`set_strategy_manager` 启动即按 descriptor 过滤并重归一化（grid 0.4667/trend 0.2/ema 0.1667/donchian 0.1667），**无需新增代码**；D3（停 trend、grid 只扫 XRP/SUI）仍是装载窗口配置项 | 既有 controller 测试保持绿 |
| L4 双口径 | 只有 `used/equity` 一个指标，无法区分“账户被手动仓占满”与“策略部署不足” | 引擎/状态/摘要新增 `capacity_target`、`uncapped_target`、`max_deployable_notional`、`per_order_notional_cap`、`deployed_notional`、`deployed_notional_ratio`、`strategy_margin_ratio`、`capacity_notional_target`；`target_basis=cap_clamped_margin`，名义为主、保证金为辅 | 同上 + `get_utilization_summary` 断言 |

### 10.2 挂单口径（与实盘 imr 对齐）

- 实盘 2026-12-12 17:44 只读：挂单 1 笔 SUI 卖 1022 张 @0.5871、lever 50、`clOrdId` 空、state=live；
  账户 detail `imr`=12.000324。复算 `1022 × 0.5871 / 50 = 12.000324`，**与交易所完全一致**，故用该公式；
  OKX `/trade/orders-pending` 不返回 `imr`/`notionalUsd`，缺字段时宁可 `unknown` 也不猜。
- 跳过 `reduceOnly=true`、`isTpLimit=true`、`tdMode=cash`；部分成交按 `sz − accFillSz` 剩余张数估算。
- 面值查询失败时 `_contracts_to_coins_for_pending` 直接抛错计入 `unknown`——不用现货缺省 `ctVal=1.0` 放大名义。

### 10.3 只读复算（主账户当前数据，假设装载本代码）

- 对账：`strategy_used 2.03 + external_pending 12.000324 − used 13.7629 = +0.267`，容差 `max(5, 10%)` → **ok**；
  旧口径 `2.03 − 13.7629 = −11.73` → fail-closed。
- 利用率：`13.7629 / 55.2949 = 24.9%`；帽目标 `2×6/2/55.2949 = 10.85%` → `utilization ≥ target` ⇒ `HOLD`，
  状态 `at_capacity`（≥90% 帽目标，不再发 low 告警）。
- 若先按 R1-1 在 36.5U 子账户运行：帽目标 16.4%（名义部署目标 32.9%）；50U 时 11.9%；
  三组权益下 2.8% 仍低于帽目标，引擎会正常 BOOST 到帽，而不是追 33–36% 的不可达值。
- 已知遗留（不属 r172）：账本 SUI 残仓 margin=2.03 vs 交易所持仓 margin=1.4546（qty 7 vs 5），
  属 r171 已记的账本/去重缺口；r172 把它作为策略桶如实计入，对账差额由外部挂单解释。

### 10.4 变更文件

- 新增：`risk/pending_order_margin.py`、`tests/unit/test_r172_pending_order_margin.py`、`tests/unit/test_r172_cap_aware_target.py`。
- 修改：`risk/margin_attribution.py`（默认兼容的挂单/名义字段）、`kernel/capital_utilization_engine.py`（帽钳制 + 双口径）、
  `risk/_adaptive_capital_utilization.py`（挂单抓取、失败 fail-closed、状态 `at_capacity`、双口径落盘）、
  `risk/adaptive_controller.py`（`_pending_margin_split`/`_last_margin_split` 初始化）。
- `core/capital_utilization_engine.py` 为 shim，无独立改动。

### 10.5 回归

- 新增：**41 passed**（挂单归属 23 + 帽感知/状态 18）。
- 既有定向回归：资金利用率引擎/归属/快照/现货 5 文件 **241 passed**；对账与保护链 6 文件 **59 passed**；
  r171 grid/risk + capital/adaptive 8 文件 **59 passed**。
- 合计 **400 passed / 0 failed**（引擎停机态，普通优先级定向测试；未跑全量）。
- 生效时点：下次装载。当前引擎停机、配置未动，**无任何行为变化**；R1-1 仍是装载前置。
