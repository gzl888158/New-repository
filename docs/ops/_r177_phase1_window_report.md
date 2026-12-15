# r177 Phase 1 影子窗（截断口径）验收对照报告

- 日期：2026-12-15（统计时点 12:42；全程只读，不写任何 `data/` 文件）
- 窗口：**2026-12-14 12:07:07 → 2026-12-15 10:48:56**（22h41m49s＝24h 的 **94.57%**；原定 12-15 12:07:07 截断于 10:48:56，10:50:57 装载 `10fa1b1`）
- 依据：`docs/ops/_r177_phase1_shadow.md` §十、`docs/ops/_r177_t22_candidate_pool_plan.md` §四
- 数据源（只读）：`data/shadow_intents.jsonl`、`data/allocation_decisions.jsonl`、`data/orders.db`、`logs/trading_2026-12-14.log.zip` + `logs/trading_2026-12-15.log`、`data/risk_status.json`、`data/kill_switch_state.json`、`data/boot_fingerprint.json`、`data/manual_override_positions.json`、`docs/ops/_r179_load_boot.out`、`docs/ops/_r179_load_pre_probe.out`
- 统计原文：`docs/ops/_r177_phase1_window_report.out`
- 窗口内运行代码：`357d8d5`（r177 候选池，**无 r177.1**；饥饿旁路在池门之前且返回空串 reason→落盘映射 `"allow"`）；10:50:57 起运行 `10fa1b1`（r177.1 旁路只放池内并打 `allow_pool` 标签 ＋ r177.2 ＋ r179 P0/P1）。全链 `OKXQT_SHADOW_MIRROR=shadow` 未变。

## 一、结论摘要

| 验收项（方案 §四） | 要求 | 实测（截断窗） | 判定 |
|---|---|---|---|
| ① 影子意图名义合规 | 5–6U 合规率 ≥95%；**0 笔 >8U** | open 1946 笔：min 5.4081 / p50 5.4860 / max 6.000233；严格 ≤6.0 为 1618/1946＝83.14%，含 6.0 帽浮点容差（≤6.0005）为 **1946/1946＝100.00%**；>6.0 的 328 笔全部落在 6.000002–6.000233（浮点乘尾差，幅度 ≤0.000233U＝0.004%）；**>8U＝0 笔**；2 笔 close（0.7087/0.4186）属平仓不适用开仓口径 | **PASS**（按 6.0U 帽含浮点容差；严格字面 83.14% 系浮点尾差，见 §三） |
| ② allow_pool 产出与分布 | 出现 `allow_pool`；策略分布与重放同量级（预期 +609 量级、scalping/grid 为主）；池内币覆盖 XRP/SUI/ARB | 仅 **2 行**（均 SUI grid：10:08:12、10:41:15，op=0 时段）；策略仅 grid、币种覆盖 1/3、量级≈0 vs 重放上界 +609 | **未达标（严格口径）**；功能正常（池内 153 笔通过分配器，其中 112 笔穿透前置闸门到达提交层、全部被 shadow 抑制）；根因＝窗口 96% 时间 op=1 单仓门 ＋ 旁路旧语义 ＋ r177.1 装载晚于截断。装载后窗口外 10:53→12:42 已产出 `allow_pool` **10 行**（SUI grid 8 / ARB grid 1 / ARB trend 1） |
| ③ 零委托 / 零 Traceback / 运行态 | 零新增委托、持仓变化仅手动仓、挂单 0；Traceback 0；paused=False、L0 off、kill_switch off、回撤口径不变、无新增 reason 异常 | orders 窗口 709 行全 `rejected`、`exchange_order_id` 非空 **0**；`shadow_mode` 339 ↔ 日志 `[shadow] suppressed` **339**；filled 1994 / cancelled 572 自启动不变；只读探针 pre(10:49:12)/post(10:52:55)：positions 0/0、pending 0/0、conditional 0/0；Traceback **0**；paused=False、kill_switch enabled=False、回撤分母 `effective_peak` 未变；reason 仅既有 5 码 | **PASS（附留痕）**：CRITICAL/ERROR 全部为既有已知族、无池相关；**shadow 下 prelude 仍调交易所 `set_leverage` 172 次成功（2x isolated，非委托、不改仓位/资金）＋45 次 degraded；transfer 仅 Skip 1 次、窗口内无划转**（e7079ba 装载台账已列待加固） |

**总判定**：安全侧 ①③ 达标；② 未达重放量级基线（原因清楚、非功能缺陷）。Phase 2 实盘放开仍需用户再次拍板；建议先按 `10fa1b1` 续观 `allow_pool` 产出（选项见 §七）。

## 二、口径说明

- 截断：用户 10:48 发令装载 `10fa1b1`；10:50:57 ready（startup 10s）；窗口截断于 10:48:56（`_r179_load_boot.out`）。10:48:56 之后（10:50:57 起 `10fa1b1`）的数据只作「截断后参考」，**不计入验收**。
- 时间：本地 naive；日志取自 12-14 zip（内含 `trading_2026-12-14.log`）与 `trading_2026-12-15.log`，按行首时间戳过滤窗口。
- `open_position_count` 指分配器决策行携带的当前持仓计数；窗口内 1860/1939 行为 1（用户手动 XRP 仓在仓，10:04:42 手动平仓后 10:06:09 起为 0）。

## 三、验收①：shadow_intents 名义合规

- 总量：1948 intent ＋ 1948 verdict（全 `mode=shadow`、`phase=pre_risk_gate`；配对 1948、orphan 0）。verdict：passed 1943 / blocked 5（`risk_gate_blocked:L1_pre_trade` 3、`L2_in_trade` 2）。opens 1946 / closes 2。
- 方向/策略/币种：intent 方向 short 1608 / long 340；策略 ema_trend 1543 / grid 395 / trend 10；opens 按币+策略：ETH ema_trend 917、BTC ema_trend 626、SUI grid 145、ARB grid 125、XRP grid 125、XRP trend 4、SUI trend 2、ARB trend 2。池内 opens 403（20.7%，SUI 147 / XRP 129 / ARB 127）vs 非池 1543（ETH 917 / BTC 626）。首/末 intent：12-14 14:13:57.721 → 12-15 10:47:55.356。
- 名义（price×quantity）：
  - opens n=1946：min 5.4081、p50 5.4860、p95 6.0001、p99 6.0002、max **6.000233**。
  - 严格 in[5,6] 1618（83.14%）；≤6.0005 1946（100.00%）；>6.0 328；>6.0005 0；>8U **0**。
  - 分币：ARB 127（5.4253–5.533964，in[5,6] 100%）、SUI 147（5.4215–5.579778，100%）、XRP 129（5.4265–5.529252，100%）；BTC 626（min 5.4081 / max 6.000233，in[5,6] 505＝80.7%，>6 121）、ETH 917（min 5.4088 / max 6.000007，in[5,6] 710＝77.4%，>6 207）。
  - passed opens 1941：max 6.000233，>8＝0。
  - closes 2 笔：XRP trend long 00:47:44 notional 0.7087、06:32:48 notional 0.4186（平仓不适用 5–6U 开仓口径）。
- 判读：名义硬上限 6.0U＋滑点已生效；328 笔 >6.0 全部是 6.0 帽的浮点乘尾差（6.000002–6.000233），无任何真实超帽；按 6.0U 帽含浮点容差合规率 100.00%（≥95% 达标）、0 笔 >8U。**PASS**。

## 四、验收②：allocation_decisions / allow_pool

- 1939 行（全 `focused`，窗口 14:13:57.724 → 10:47:55.364）；allowed 709 / denied 1230。
- reason 分布（仅 5 个既有码，无新增异常 reason）：`symbol_not_focused` 983（ETH 578 / BTC 405）、`allow` 707、`single_position_limit` 176（SUI 69 / ARB 58 / XRP 49）、`strategy_not_focused` 71（SUI 27 / XRP 25 / ARB 19）、`allow_pool` **2**。
- allowed 构成：非池 556（ETH 337 / BTC 219，全为 `allow`）＋ 池内 153（XRP 52 / SUI 51 / ARB 50；其中 `allow` 151 ＋ `allow_pool` 2）。与 orders.db 窗口 709 行逐币一致（ETH 337 / BTC 219 / XRP 52 / SUI 51 / ARB 50）。
- `allow_pool` 仅 2 行：`2026-12-15T10:08:12.663 SUI-USDT-SWAP grid alloc=1.0 op=0`、`10:41:15.970 SUI-USDT-SWAP grid alloc=1.0 op=0`。策略仅 grid、币种仅 SUI（覆盖 1/3），数量 2 vs 重放基线（3.96 天 3019 条 focused：allow 899 / symbol_not_focused 1754 / strategy_not_focused 357 / single_position_limit 9；反事实池 {XRP,SUI,ARB} 可放行 1508＝50.0%，增量上界 +609，策略 scalping/grid/trend/spot_grid＝336/243/26/4）不在同一量级。
- 归因（代码＋数据均已核对）：
  1. **单仓门结构占用**：`open_position_count=1` 占 1860/1939 行（14:13 → 次日 10:06：用户手动 XRP 仓在仓）；`single_position_limit` 176 次拒全部是池内币（SUI 69 / ARB 58 / XRP 49）→ 22 小时内池币开仓被单仓门挡死；`op=0` 仅 79 行（10:06:09 → 10:47:55，10:04:42 手动平 XRP 之后），其中 allowed 13 行（ETH 5 / BTC 5 为旁路旧语义 `allow`、SUI 2 为 `allow_pool`、XRP 1 为 `allow`（非 `allow_pool` 分支））。
  2. **旁路旧语义（357d8d5）**：`if self._focus_breaker.try_bypass(): return True, ""` 在池门之前 → 旁路窗内全符号放行且丢标签（落盘映射 `"allow"`）：非池 556 全走此路（否则应 `symbol_not_focused`），池内 151 笔 `allow` 亦未带池标签（旧码正常门通过时返回 `allow_pool`，`allow` 只可能来自旁路/聚焦/持仓旁路等非池标签分支）。
  3. **r177.1 修正晚于截断**：r177.1（池开启时旁路只放池内并返回 `allow_pool`、非池旁路不生效）随 `10fa1b1` 于 10:50:57 才装载，**晚于截断点 10:48:56**，窗口内一天都未生效。窗口内 `allow_pool` 只可能来自「非旁路＋池内＋策略门/单仓门通过」分支：1860 行 `op=1` 期间池内币被 `single_position_limit`（176）与 `strategy_not_focused`（71）完全截断，仅在 `op=0` 时段产出 2 行 `allow_pool`。
  4. **功能侧并未失效**：池内币窗口内 153 笔通过分配器（XRP 52 / SUI 51 / ARB 50），其中 **112 笔**（SUI 39 / XRP 38 / ARB 35）穿透前置闸门到达提交层、全部被 shadow 抑制（`shadow_mode`、`exchange_order_id=NULL`）；其余 41 笔被提交前闸门拒绝（`''` 16、`failed` 12、`rejected_by_cost` 6、`delayed_by_agent` 6、`rejected_by_agent` 1）——全部零委托。
- 截断后参考（10:48:56 → 统计时点，运行 `10fa1b1`；**不计入验收**）：decisions 219、allowed 11（全池内）：`allow_pool` **10 行**＝SUI grid 8 / ARB grid 1 / ARB trend 1，首个 10:53:10.270 SUI grid；`symbol_not_focused` 191、`strategy_not_focused` 17、`allow` 1。说明 r177.1 上线后 `allow_pool` 标签按设计产出（约 1.8 小时 10 行，已覆盖 SUI/ARB）。
- 判读：**严格口径未达标**——「出现」满足（2 行）；「量级与重放同量级（+609 量级）」与「池内三币覆盖」不满足。原因不在功能缺陷，而在窗口条件（单仓门占用 ＋ 旁路旧语义 ＋ 修正装载晚于截断）。是否延长/以 `10fa1b1` 续观后复评由用户拍板（§七）。

## 五、验收③：零委托、日志与运行态

### 5.1 交易所零委托

- orders.db（只读）：总 rowid 1..17891；状态总量 rejected 15325 / filled 1994 / cancelled 572。窗口 709 行**全 `rejected`**、`exchange_order_id` 非空 **0**；截断后至统计时点 11 行亦全 rejected、非空 0。
- 窗口拒因：`shadow_mode` 339、`rejected_by_agent` 242、`''` 71、`delayed_by_agent` 38、`failed` 12、`rejected_by_cost` 6、`duplicate_intent` 1（均为既有拒因族，无新增异常原因）。
- `shadow_mode` 339 与日志 `[shadow] suppressed` **339 条**一一对应，且按币逐一相同（ETH 150 / BTC 77 / SUI 39 / XRP 38 / ARB 35）；其中池内 112、非池 227；首条 12-14 14:13:58.428 SUI short。
- 只读探针：`_r179_load_pre_probe.out`（10:49:12）交易所 positions 0、pending 0、conditional 0；`_r179_load_boot.out` [H]（10:52:55）pre/post 均 positions 0→0、pending 0→0、conditional 0→0；orders.db pre/post 均 `{cancelled 572, filled 1994, rejected 15314}`、max rowid 17880。→ 窗口结束时交易所侧无持仓、无挂单、无条件单；filled 1994 / cancelled 572 自 12-07 启动以来不变，窗口内交易所**零成交、零撤单**。
- 持仓变化仅手动仓：窗口内用户 10:04:42 手动市价平 XRP 0.11 张（白名单清理 26b04a8，1→0）；引擎无任何真实成交。

### 5.2 日志（窗口内，trading 12-14 zip ＋ 12-15）

- levels：INFO 52501 / DEBUG 161642 / WARNING 24050 / CRITICAL 332 / ERROR 565；Traceback **0**；`[shadow] suppressed` 339。
- CRITICAL 332 全部既有已知族：285 `manual_override_scope`（手动白名单 never_touch 跳过：条件单心跳补挂止损/止盈已跳过受保护 XRP，设计内）、30 `manual_override_liveness`（#129 豁免发布摘除无仓 symbol 保护，交易所确认无仓，设计内）、9 `[AGENT-CRITICAL]`（拒绝率阈值文案）、6 position sync degraded（3 次事件×2 行，对应网络超时）、1 `#486 权益未可信`（启动种子瞬态，12-14 12:07:18 首 tick）、1 `[ALERT-CRITICAL] account_unreachable`（01:59，网络）。**无一条与候选池相关**。
- ERROR 565 主族：TimeoutError/ServerTimeoutError 285、HTTPS/Proxy 112、Leverage set degraded 45、order_persistence patrol I/O 42、API latency circuit breaker OPEN 29、ALERT order_api_patrol_failed 13、get positions/account 失败 15、Persist loop 4、scalping not registered 4、WebSocket 重连族 ~10、对账查询失败 5、其余零散 1–2。→ 全部为网络/代理（127.0.0.1:7897 抖动）或既有非阻塞降级；**无池相关 ERROR**。
- WARNING 24050 未在本报告逐条展开（主族 slow patrol I/O、Force rebalance trigger、guard-disposition 等既有节律，观测 #2 已核）。

### 5.3 运行态与口径

- risk_status（12:42:53 快照）：is_paused=False、process_running=True、current_equity 30.052093、effective_peak 30.052097、engine_denominator=`effective_peak`（回撤口径未变）、manual_protection count 0。
- kill_switch_state：enabled=False、triggered_at=None（history 为 r150 旧事）。
- 白名单实盘：`manual_override_positions.json`＝{}（0 条）。
- boot_fingerprint：commit `10fa1b1`、pid 11028、tree_clean=true、recorded_at 2026-12-15T10:50:52。

### 5.4 shadow 期交易所写调用留痕（非委托）

- `_submit_and_finalize` 的 shadow 闸门在 prelude 之后；prelude 中 `_set_leverage` 仍真实调用交易所：窗口内日志 `Leverage set:` **172 次成功**（全部 2x isolated；ETH 49 / BTC 36 / ARB 30 / SUI 29 / XRP 28；posSide short 120 / long 52）＋ `Leverage set degraded` 45 次。
- `_ensure_trading_balance`：窗口内仅 1 次 `Skip transfer 5.0 USDT: no available balance in 6`（14:13:58），无 `transfer_to_trading` 尝试、无实际划转。
- 性质：set_leverage 为杠杆配置写调用（把该合约/posSide 的杠杆档位设为策略既定 2x，幂等），**不产生委托、不改持仓与资金**；但确属 shadow 语义之外的交易所写操作。已在 e7079ba 装载台账列为待加固项（建议：shadow 时在 prelude 之前短路；另行立批先红后绿）。窗口内未造成任何委托/资金影响。

## 六、偏离与遗留

1. `allow_pool` 量级未达重放基线（条件性，非缺陷）→ §四、§七。
2. shadow 下 prelude `set_leverage` 写调用 172 次（+45 degraded）、Skip transfer 1 次 → 加固提案（§5.4）。
3. 口径小差：7 笔 open intent（0.36%）在 ±3s 内无配对 allocation_decisions 行（XRP trend 3 笔；BTC/ETH ema_trend 4 笔＝19:45、01:04 两次成对），未产生订单行、未产生委托；留待后续审计（不影响验收）。
4. 网络/代理 7897 抖动贯穿全窗（ERROR 565 绝大多数、同步降级 CRITICAL 3 次事件）；shadow 期间无实盘后果，Phase 2 前建议评估代理稳定性或重试/降级策略。
5. 窗口内 CRITICAL 332 与 `[shadow] suppressed` 339 的逐家清单见 §五及 `.out` 原文。
6. 其他挂起项：P2（`2660bd0`）装载待发令；test_r136 隔离修复并行完成（见对应提交）。

## 七、下一步（需用户拍板）

- **建议 A（保持影子、续观再拍板）**：当前运行 `10fa1b1` ＋ shadow（env 注入，`.env` 仍 off，config 未改）；以 10:50:57 为起点续观 ≥12–24h 的 `allow_pool` 产出与名义合规，期满出「10fa1b1 影子窗报告」。窗口外 1.8 小时已产出 10 行 `allow_pool`（SUI 8 / ARB 2），`op=0` 常态下预计可接近重放量级。
- **选项 B（直接拍板 Phase 2 实盘放开）**：需要你 (1) 把 `.env` 的 `OKXQT_SHADOW_MIRROR` 改回 `off`（仅你本人编辑）；(2) 发令最小停机窗重启（`candidate_pool_mode` 保持 true）；首日逐笔复盘与回滚阈值沿用 `_r177_t22_candidate_pool_plan.md` §四 Phase 2。
- 其他待发令项：P2 装载（`2660bd0`，运行引擎仍 e7079ba/10fa1b1）；shadow 下 `set_leverage` 短路加固小批（可先提案）；代理/超时加固；L5 强平<3% 兜底（r179 P2-d，默认否）。
