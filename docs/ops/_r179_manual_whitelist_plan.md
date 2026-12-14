# r179 手动白名单盲区补强方案（只读研究，代码待批准）

- 日期：2026-12-14（影子窗运行中，engine pid 20872；r177.1 / r177.2 均未装载）
- 授权：用户指令「针对『手动白名单盲区』这个短板，出一个补强方案」——本批**只写方案与取证**，不改代码、不改配置、不改运行态；代码实施按 §六 分批，须另行批准。
- 证据快照：`docs/ops/_r179_manual_whitelist_plan.out`（下文简称 `.out`，全部数据由只读脚本采集，不含 .env/密钥）。
- 一句话结论：白名单的**豁免链**已经相当坚固（9+ 处置点、提交出口复核、D5 告警、权益剔除），当前短板集中在**登记的生命周期与可见性**——文件只增不删、释放态只在内存、所有权双声称无仲裁、裸口无监控；其中 B1/B2 与 r177 Phase 2 的候选池（XRP/SUI/ARB）直接耦合，需在窗末重启**之前**处置。

---

## §一 现状机制盘点（先钉住「哪里已经没问题」）

| 环节 | 位置 | 现行行为 | 守卫测试 |
|---|---|---|---|
| 判据本体 | `kernel/manual_override_scope.py:25-27,46-56,72-86` | 进程级 frozenset，原子全量替换（r169 race 修复）；命中即 300s 限频 CRITICAL「不撤/不改/不碰，风险自担」 | `test_manual_override_scope_wiring.py`（12 项） |
| 逐条回执 | 同文件 `:63-69` | 每次跳过不限频 WARNING（#237），供审计扫描 | `test_r50_override_disposition_224.py` 等 |
| 权威路径 | 同文件 `:32-43` | 唯一路径 `data/manual_override_positions.json`；历史 `execution/data/` 旧副本事故（11-17 对用户 XRP 单 29 次误挂 SL）已封死 | `test_manual_override_whitelist_path.py`（6 项） |
| 处置点接入 | 9 模块 20+ 调用点（grep 清单见 `.out` §8） | 全局风控下单原语（`risk/global_risk.py:1777,1856`）、L3（`core/risk_gate.py:517-520`）、孤儿止损、杠杆减仓、回撤减仓、条件单心跳/同步、自适应孤儿、相关性、黑天鹅、L5 全平、会话排空 | `test_manual_override_scope_wiring.py`＋`test_global_risk_manual_override_guard.py`（5 项）＋反证探针 `_probe_guard_counterfactual.py`（把判据改恒 False 后守卫测试必须全红，实测通过） |
| 提交出口复核 | `kernel/manual_override_scope.py:108-112`＋`execution/order_executor/_executor.py:2106-2133` | 账户级风控单在 prelude 与**紧邻真实提交**两处复问归属（#124/r169：实盘 13-14s 决策→提交窗内豁免变更导致误平） | `test_l3_manual_override_race.py`（7 项） |
| 发布链 | `orchestration/scheduler/_config_builder.py:439-441`（boot 预置）→`_risk_monitor.py:349-350`（5s 全量）→`_risk_gate_sync.py:30-51`（set_protected_symbols + risk_gate + global_risk）；`_reconciliation.py:354-366` 登记当刻即时发布（#225） | 5s 全量重写；登记不入下一轮 | 接线测试＋`test_l3…` |
| 时效判据 | `kernel/manual_override_liveness.py:73-166`＋`orchestration/scheduler/_override_liveness.py:96-120` | 60s 一问交易所；连续 2 次确认无仓才释放；问不到/疑似截断/结构异常 ⇒ fail-closed 全保留；**重新出现持仓 ⇒ 立即回到保护集合**（`.out` §8）；年龄不参与判定（`0323fe8` 回退批的底线） | `test_r38_override_liveness_129.py`（16 项） |
| 可见性审计 | `kernel/manual_override_visibility.py`（启动期调用一次：`_reconciliation.py:213-214`） | 路径错/JSON 坏/键退化/碰撞/副本冲突/30 天陈旧 = CRITICAL/WARNING 留痕 | `test_manual_override_visibility.py`（23 项） |
| D5 独立告警 | `risk/manual_position_alerts.py:22-24`（浮亏/保证金≥25% 或距强平<10%），调用点 `risk/global_risk.py:1501-1505` | 只告警不处置，300s/symbol 限频 | r175 测试 |
| 权益口径 | `risk/global_risk.py:1418-1428`（#231/#497） | 手动仓 UPL / 已实现从引擎权益剔除（防跟单浮亏反复上锁）；同时意味手动亏损不进熔断 | `test_r116_external_pnl_exclusion.py` |

结论：**「处置会不会误碰手动仓」这道主命题已被系统性锁死**；下述盲区全部在**登记的时效、范围与感知**一侧。

---

## §二 盲区清单（B1–B9，按严重度排序）

### B1【高】陈旧登记「地雷化」：文件只增不删，释放态只在内存 ⇒ 引擎仓出生即继承豁免

- 证据：
  - 文件 **31 条 / 27 symbol**，最老 11-16（28.1 天），其中 **BTC/ETH/SOL/SUI** 等主力候选在列（`.out` §1、§3）；
  - 运行期 liveness 回执：`released=26 would_release=26 present=1 universe=27`（`.out` §2）——此刻只有 XRP 受保护，**其余 26 个 symbol 的保护只是「临时摘除」，条目仍在文件里**；
  - 释放态的存储是内存集合（`kernel/manual_override_liveness.py:86,164-166`），重启即清零；
  - 判据对「重新出现持仓」的方向是**恢复保护**（`:133-137` `present` ⇒ `discard(released)`）。
- 场景与后果（两个方向）：
  1. **重启过护窗**：`_config_builder.py:441` 在循环启动前全量预置 27 个 symbol；liveness 首轮查询要等一个 `sleep`（`_override_liveness.py:105` 先睡后查），连续 2 次才释放 ⇒ 重启后约 **120s** 内 27 个 symbol 全部受保护。窗末（12-15 12:07 后）装载 r177.1+r177.2 必然触发此窗；若引擎在窗内于某个 stale symbol 上开仓，交易所有仓 ⇒ 释放被撤回 ⇒ **该引擎仓永久失明**（见下条）。
  2. **平时也会中雷**：即使过了重启窗，只要用户/引擎在任一 stale symbol 上出现持仓，liveness 会把它**重新**纳入保护并一直保护到持仓消失或条目被人工删除——**引擎策略自己开的仓也一样被护**。而候选池（`config.yaml:1203-1206`）恰为 **XRP / SUI / ARB**：SUI 有 11-28 的陈旧条目，XRP 有当日登记（B2 冲突），ARB 干净。
- 现有兜底：**没有**。liveness 的判据是「交易所有没有仓」，无法区分归谁；文件清理是纯人工决定（`manual_override_staleness.py` 只打印候选，不删）。
- 补强：见 §三 P0（条目卫生，窗末重启前完成）＋P1-a（liveness 首轮即查，过护窗 120s→约 60s）。

### B2【高】同 `{symbol}:{side}` 键的所有权双声称（引擎台账 vs 白名单）——实证在案

- 证据（`.out` §4）：`data/position_state.json` 的 `XRP-USDT-SWAP:short` 为 **grid** 策略、status=active、qty=0.13；同键在豁免表为 **manual_override**、qty=-0.07、登记于 12-14 11:14。交易所侧当前持仓也确为 0.13（`.out` §3/§6）。
- 后果：这是一个**没有仲裁规则的二选一**——
  - 条目保留（现状）：若仓实为引擎 grid 所有，账户级处置对该仓全链失明；
  - 条目删除：若仓实为用户手动，引擎（grid 出场/止损）会接管并可能平掉用户仓——而 `ACCOUNT_RISK_STRATEGIES` 的提交出口复核**管不到策略自己的出场单**（`kernel/manual_override_scope.py:89-92` 的设计口径）。
- 现有兜底：无冲突检测。`liveness` 只看在场性，XRP present=1，永远不会释放；`visibility` 只审计文件自身。
- 补强：P1-b（冲突巡检 + 回执，**告警不自动择边**）；裁决动作留给用户（清理条目 or 修正 position_state 漂移），见 §七-②。

### B3【高】手动仓裸口不可见：心跳按设计不补 SL，D5 只按亏损阈值触发

- 证据：条件单心跳对白名单 symbol 直接跳过（`core/conditional_order_manager.py:2510-2512`，注释「交易所侧触发就是替用户平仓」）；D5 告警只在浮亏/保证金≥25% 或距强平<10% 时触发（`risk/manual_position_alerts.py:22-24`）；`risk_status.json` **没有任何手动仓/保护集合/裸口字段**（`.out` §5）。实况：XRP 空仓 SL 覆盖 0.08/0.13，**0.05 裸口**（`.out` §6，第十三轮监控 18:22:30）。
- 后果：裸口在闪崩中只能靠逐仓保证金兜底；且在跌破 D5 阈值之前，操作者与 dashboard 都没有任何提示。XRP 0.05 裸口正是当前挂起拍板项之一。
- 补强：P1-c（只读覆盖巡检 `MANUAL_POSITION_UNCOVERED`，绝不自动补挂）。

### B4【中】白名单文件运行期编辑不生效（只启动加载一次）

- 证据：`_load_manual_override_positions` 唯一调用点 `execution/order_executor/_executor.py:148`（init）；无 mtime 监听。
- 后果：操作者运行中**新增**条目不生效（好在 10s 对账发现新框架外仓会自动登记，`config.yaml:64`；`orphan_position_auto_close=false` 时生效）；运行中**删除**条目也不生效（方向是多保护，无资金风险，但会让「清理」必须在停机窗做——与 P0 一致）。
- 补强：P2-a（可选，merge-only 热重载：只并新增键、绝不移除）。

### B5【高-if-flipped】`orphan_position_auto_close=true` 时，未登记手动仓会被对账直接市价平

- 证据：`_reconciliation.py:343-353` 的 auto_close 分支只受「已登记键」前置（`:312`）约束；一只**尚未登记**的手动仓进入对账即被 `close_position` 市价平，全程不问 `is_protected_symbol`。`config.yaml:68` 当前为 `false`，但注释仍写着「观察期结束后回 true」。
- 后果：一旦有人按注释回 true，任何新开手动仓在 ≤10s 对账内被自动平掉（TRUMP 事故同族，2026-08-22 −832U）。
- 补强：P1-d（auto_close 前补归属复核 + 回执；boot 时若 auto_close=true 打 WARNING；注释改为「保持 false」）。**这是本清单里改动最小、防守收益最大的一个。**

### B6【低】发布链失败静默（debug 吞）

- 证据：`_risk_gate_sync.py:50-51` 全量发布失败只 `logger.debug`；5s 循环重启一轮通常自愈，但连续失败不可见。
- 补强：P2-b（连续 N 次失败 → WARNING，计数进保护状态文件）。

### B7【低】副本漂移只在启动审计

- 证据：`visibility.audit_copies` 仅由 `audit_load`（启动时）调用；`execution/data/` 历史旧副本是 11-17 事故根因。
- 补强：P2-c（周期巡检 600s 限频复用同一判据）。

### B8【噪声，不单列修复】30 天陈旧 WARNING 将于 12-16 起陆续触发

- 最老条目 28.1 天（`.out` §1）；这是 `audit_stale_entries` 的预期行为。P0 清理后自然消解；清理前属已知噪声。

### B9【政策项】L5/黑天鹅/紧急全平对白名单永久绕行

- 证据：`orchestration/scheduler/_task_infra.py:105-109` 等。政策 = never_touch，本方案不改。是否开「距强平<3% 时允许兜底平手动仓」的口子属用户拍板，默认**否**（§七-③）。

---

## §三 补强分项

总原则：**不新增任何下单/撤单/补挂/划转路径；不自动删除任何登记；D5「只告警」语义不变；一切新判据 fail-closed（问不到=不动作）；移除保护的方向仍然必须人工或「交易所确认无仓」两条路之一。**

### P0 条目卫生（无代码，窗末重启前完成；需用户执行/授权）

1. 用既有只读工具生成候选：`.venv python scripts/ops/manual_override_staleness.py`（只读 GET，不删不改；`.out` §3 为本次实跑结果：live=1 XRP，stale=30）。
2. 用户逐条确认后，在**停机窗内**（引擎停、文件无并发写）删除 30 条 stale 条目，**保留 XRP-USDT-SWAP:short**（B2 裁决前不动它），保存备份 `data/manual_override_positions.json.bak_r179_20261215`（文件名不触发副本审计）。
3. 复核：重跑工具应显示 `live=1 stale=0`；重启后首个 liveness 回执应为 `universe=1 present=1 released=0`——过护窗从 27 symbol 缩到 1（XRP 本就该保护）。
4. 同步把 `config.yaml:68` 注释改为「保持 false（回 true 会市价平未登记手动仓，见 r179/B5）」——纯注释，不改值。
- 收益：B1 的重启窗与地雷面同时拆除；r177 Phase 2 开启后 SUI 等池内标的不会再「出生即失明」。风险：0（删的是交易所已确认无仓的条目；判据、代码、配置值均不动）。

### P1 代码批（建议与 r177.1/r177.2 同窗装载；四项可独立红绿）

**P1-a liveness 首轮即查（过护窗 120s→约 60s）**
- 改动：`orchestration/scheduler/_override_liveness.py:103-106` 循环体改为「先 observe 再 sleep」；`min_absent_hits=2`、fail-closed、fail-safe 语义全部不变（首轮 observe 仍是一票，第二轮才释放）。
- 红：`test_r179_manual_whitelist_gaps.py::test_liveness_observes_on_start_before_first_sleep`（interval=0.2s，启动后 0.1s 断言 observe 已发生；今日实现为 0 次 → 红）。
- 绿：首轮+第二轮 ⇒ 释放时间约 1 个 interval；既有 `test_r38_override_liveness_129` 16 项全绿。

**P1-b 所有权冲突巡检（告警不自动择边）**
- 新增纯函数 `ownership_conflicts(protected_keys, book_rows)`（建议 `kernel/manual_override_conflicts.py`，≤80 行）：book 行 status∈{open,active} 且 strategy_name 非空且键在豁免集合 ⇒ 冲突键。
- 接线：`orchestration/scheduler/_monitoring.py::_auto_recovery_loop`（60s 节拍，r177.2 心跳看门狗同处）调用新 mixin `_manual_protection.py`；读 `data/position_state.json`（fail-safe：读不到=不报）；CRITICAL `MANUAL_OVERRIDE_OWNERSHIP_CONFLICT`（同键集 600s 限频）。
- 红：纯函数不存在（红）；`test_conflict_alert()` 以 stub 文件断言告警一次且 600s 内不重发。
- 绿：XRP 键在实盘状态下首轮即被报出；既有全部白名单测试不回归。

**P1-c 裸口覆盖巡检（只读，绝不补挂）**
- 新增 `kernel/manual_coverage.py::coverage_gaps(positions, algo_orders)` 纯函数 + `_manual_protection.py` 巡检：对每个受保护 symbol 的交易所持仓，按 SL（含 move_stop）同向覆盖量算 `uncovered = pos − Σsl_sz`；连续 5 轮（≈5min）>0 ⇒ CRITICAL `MANUAL_POSITION_UNCOVERED`（1800s/symbol 限频），文案给出 sl_cov/uncovered/mark/liqPx。
- 数据源：`okx_client.get_positions_checked()`（60s 节流复用既有原语）+ `get_algo_orders_async()`（条件单管理器同源，只读）。
- 红：`test_uncovered_position_alerts_after_sustain()`（stub 0.13 仓 / 0.08 SL ⇒ 第 5 轮告警；今日无此模块 ⇒ 红）；`test_covered_position_never_alerts()`。
- AST 门禁：新模块内不得出现 `place_order/place_reduce_market/close_position/place_stop_loss/cancel_` 令牌（只读铁律机检）。
- 绿：实盘 XRP `uncovered=0.05` 与 `_probe_trigger_distance.py` 口径一致（`docs/ops/_r179_manual_whitelist_plan.out` §6）。

**P1-d auto_close 归属复核（B5）**
- 改动：`_reconciliation.py:343` 分支内、`close_position` 之前：`if is_protected_symbol(symbol, "框架外持仓自动平仓"): guard_skip_receipt(...); continue`。另在 `_load_manual_override_positions` 结束时若 `orphan_position_auto_close=true` 打一条 WARNING（列出风险语义）。
- 红：`test_auto_close_never_closes_protected_symbol()`（auto_close=true + 白名单 symbol ⇒ `close_position` 调用 0 次；今日实现会平 → 红）。
- 绿：既有 `test_p7_4_manual_override_adoption.py`（22 项）与 `test_l3_manual_override_race.py::test_orphan_registration_publishes_exemption_immediately` 不回归。

**P1-e 可见性收口（小，随 P1 一起）**
- `risk/global_risk.py:972` `_export_risk_status` 增加 `manual_protection: {protected_symbols, count}`（来源 `protected_symbols()`，纯内存）；冲突/裸口明细写独立文件 `data/manual_protection_status.json`（writer pid + ts，格式仿 risk_status），dashboard 可读。
- 红：`test_risk_status_includes_manual_protection()`（今日 status dict 无此键 → 红）。

### P2 观察后可选（默认不做，做成一项批一次）

- **P2-a** 白名单 merge-only 热重载（mtime 60s；只加不减；INFO 回执）。不做则在运维文档明示「编辑需停机窗生效」。
- **P2-b** 发布失败连续计数（≥3 次 WARNING，计入保护状态文件）。
- **P2-c** 副本漂移周期审计（600s 限频复用 `audit_copies`）。
- **P2-d**（政策）如果用户决定给 L5 留「强平距离<3% 兜底」口子，再单独设计——默认不实施。

---

## §四 不变量（每批红绿都必须复验）

1. **never_touch**：任何自动路径不得对手动仓下单/撤单/改单/补挂；新增代码 AST 机检无交易写令牌（P1-c 已含）。
2. **D5 只告警**：本方案不改变「手动仓风险由操作者自担」的政策；新增的只有告警与可见性。
3. **fail-closed**：交易所/文件/台账任一读取失败 ⇒ 判据不推进、不释放、不告警成灾（沿用 liveness/visibility 现有口径）。
4. **释放保护只有两条路**：交易所连续确认无仓（自动，现有）；人工删除登记（P0，人工）。不存在第三条「自动判定归属」的路径。
5. **口径单一**：`position_key` 全仓唯一拼键；`protected_symbols()` 唯一发布源；不在新模块里重复读表拼键。

---

## §五 验收标准

| 项 | 量化标准 | 判定证据 |
|---|---|---|
| P0 | 文件 31→1 条目、27→1 symbol；交易所工具复核 `live=1 stale=0`；重启后首个 liveness 回执 `universe=1 present=1 released=0`；无 stale WARNING | staleness 工具输出 + 启动日志 |
| P1-a | 无可仓 symbol 在重启后 ≤70s 内被释放（2 次查询 × 60s，首轮 t≈0）；`test_r38` 16 项全绿 | 启动日志时间戳差 |
| P1-b | XRP 冲突键在启动后 ≤60s 出现在告警/状态文件；同键集 600s 内不重发 | 日志 + `manual_protection_status.json` |
| P1-c | 实盘 XRP 裸口 0.05 在 ≤5 轮内告警，数值与触发距离探针一致；模块零交易写调用（AST） | 日志 + AST 门禁 |
| P1-d | auto_close=true 时白名单仓零平仓（红→绿）；配置值仍为 false | 单测 |
| P1-e | `risk_status.json` 含 `manual_protection`，与实际保护集合一致 | 单测 + 运行态核对 |
| 全局 | 16 个既有白名单测试文件全绿；定向回归全绿；架构门禁过；复杂度无新增 [C]；冻结已知红不 `--update` | 回归/门禁 .out |

---

## §六 分期与装载计划

- **P0（今天—12-15 停机窗前，无代码）**：用户按 §三 P0 逐条确认并清理（可自行编辑，或明确发令由我代删）。完成后按既定窗末计划装载 r177.1+r177.2；装载核对项追加：`universe/released/present` 回执、`risk_status.manual_protection`（P1 后）、XRP 条目仍在。
- **P1（建议与 r177.1/r177.2 同窗，若届时红绿+门禁完成并通过用户批准）**：P1-a/b/c/d/e 各自独立提交，互不阻塞；任一未就绪即剔除出窗，不拖累 r177.1/r177.2。
- **P2（窗后观察 ≥72h 再议）**：按需单批。
- 每批节奏沿用既有模式：红证先行（.out 入库）→ 修码 → 定向绿 → 门禁（架构/复杂度冻结）→ 台账 → 提交；不碰 r118/r178 WIP；不动 `.env` 与运行态。

## §七 待用户拍板

1. **P0 清理的执行方式**：① 用户自行编辑 JSON（我提供候选清单与复核命令）；② 明确发令由我在停机窗内代删（保留 XRP + 备份）。建议窗末装载前完成，直接消掉重启过护窗与 SUI 地雷。
2. **B2 XRP 冲突裁决**：XRP:short 名义 0.13 张，引擎台账记 grid、豁免表记 manual（-0.07）。需要用户确认归属——这决定清理时 XRP 条目去留、以及 grid 对该仓是否允许出场。本方案默认**保持现状不动**。
3. **B9 政策口子**：是否允许 L5 在「距强平 <3%」时兜底平手动仓（默认否）。
4. **P2-a 热重载**：是否需要；不需要则以文档形式明示「编辑需停机窗生效」。

## §八 证据

- `docs/ops/_r179_manual_whitelist_plan.out`（本快照：豁免表全量、liveness 回执、交易所侧独立审计、台账冲突、risk_status 字段、裸口实况、配置实值、源码锚点、守卫测试清单）
- 交叉引用：`docs/ops/_r177_account_risk_deepdive.md`（r177.2 心跳看门狗与 risk_status 导出结构）、`docs/ops_action_ledger.md`（#96/#115/#117/#121/#124/#129/#166/#169/#224/#225/#237 各轮处置）。
