# r141 B3-P1：单一出场仲裁器（ExitArbiter）——勘察与红证设计

日期：2026-12-09。批次：B3 P1（r134 §4 方案落地）。关联：`docs/ops/_r134_b3_tpsl_exits.md`。
状态：勘察完成；实现红证先行；**不装载**（装载等签字）。约束不变：不重启引擎/看板/watchdog；暂停/L0/交易所手动仓不动；不下单/撤单/划转；外来 r118 WIP 不触碰。

## 1 出场路径勘察（生产代码全量清点）

出场决策最终归集到 **3 个本地闸门 + 1 个观察点**（file:line 均为 HEAD=fce9dcc 实测）：

| # | 出路 | 通道 | 关键字段（strategy/signal_type/exit_reason） | P1 归类 |
|---|---|---|---|---|
| 1 | profit_lock 保本/分批/移动 `_risk_monitor.py:640-762` | handle_signal | profit_lock / take_profit / profit_lock_{breakeven,partial,trailing} | 保护性（仲裁） |
| 2 | 策略自有 TP/平仓 `signal_processor.py:1835` | handle_signal | 策略名 / take_profit·close / tp_tp1… | TP 族仲裁，纯 close 旁路 |
| 3 | AGI 落袋 `_agi_orchestrator.py:377` | handle_signal | agi_profit_take / take_profit | 保护性 |
| 4 | 反转落袋 `stop_loss_manager.py:900-936` | handle_signal | 策略名 / take_profit / reversal_* | 保护性 |
| 5 | 阶梯 TP1/TP2/时间止盈 `_signal_handling.py:490-529` | **直排 `_order_queue.add_order`** | 策略名 / tp_tp1·tp_tp2 / tp_time_exit | 保护性 |
| 6 | 动态止损触发 `_signal_handling.py:464-486` | **直排 `_order_queue.add_order`** | 策略名 / dynamic_{tp1_breakeven,tp2_sl_uplift,breakeven,trailing}_stop | **安全旁路**（止损执行不可延迟） |
| 7 | 止损管理 `stop_loss_manager.py:944-1010` | handle_signal | 策略名 / stop_loss | 安全旁路 |
| 8 | L3 减仓/全平 `_risk_monitor.py:386,438` | handle_signal | risk_l3 / stop_loss·reduce_position | 安全旁路＋锚 |
| 9 | 黑名单平仓 `_risk_gate_sync.py:252-272` | handle_signal | blacklist / stop_loss | 安全旁路＋锚 |
| 10 | L5 紧急全平 `_task_infra.py:137` | handle_signal | system / emergency_close | 安全旁路＋锚 |
| 11 | 风险缩仓30% `_signal_pipeline.py:296` | handle_signal | system / reduce_position | 安全旁路＋锚 |
| 12 | 会话排空 `trading_session.py:870` | handle_signal | session_drain / emergency_close | 安全旁路＋锚 |
| 13 | 仓位驱逐 `_position_eviction.py:335,443` | `execute_order` | 策略名 / close | 旁路（housekeeping） |
| 14 | AGI 决策下单 `_decision_loops.py:413` | `execute_order` | 视决策 | 按分类 |
| 15 | **交易所条件单成交** `conditional_order_manager.py:507-637` | `_persist_algo_fill` 观察 | actual_side tp/sl | **观察锚（最高优先）** |
| 16 | 孤儿仓 TP/SL `_signal_handling.py:339-352` | 直连 `close_position` | — | 框架外仓，不纳入（注明） |

闸门收口：G1=`handle_signal`（挂 `_signal_handling.py:37-51` 既有 3s 突发去重之后）；G2=动态止损直排前（:484）；G3=阶梯 TP 直排前（:528）；G4=`execute_order`（`_executor.py:428-463`，平仓判定逻辑已存在）；O1=`_persist_algo_fill`。

## 2 现状缺口（为什么 46.2%）

30d 基线实测复现 r134 §2.1（`trades` 只读）：保本族 30/117＝25.6%（**dynamic_tp1_breakeven_stop 26** ＋ profit_lock_breakeven 4）＋分批 13/117＝11.1%＋移动 11/117＝9.4% ＝ **54/117＝46.2%**。

- 既有去重只有 `_close_signal_guard` 3s 盲去重（`_signal_handling.py:41-48`，首到先得、无优先级、不出日志）；
- profit_lock 引擎冷却只约束自身相位（`profit_lock_engine.py:459`），跨层（交易所条件单成交→本地保本/策略TP）无锚点；
- 直排队列的两条出路（阶梯TP、动态止损）完全绕过 handle_signal 的全部去重——全期同 symbol
  60s 内连续两笔出场 15 对，其中 **14 对为 tp_tp1→tp_tp1**（本地阶梯TP直排，3s 突发去重
  覆盖不到，相距 13–53s）；另 1 对后笔为 take_profit（交易所条件单成交，仲裁器不可及）。

## 3 设计（纯本地协调层，不改交易所条件单结构）

新增 `kernel/exit_arbiter.py`（执行修复：初版误放 core/，触发 execution→core 反向依赖与包级环，按门禁指引下沉 kernel/；execution 的 fan_out 已含 kernel，零新增边）：

- `EXIT_SOURCE_PRIORITY`：exchange_conditional(1) > breakeven(2) > partial(3) > trailing(4) > strategy_tp(5)；safety(0, 永久旁路)。
- 分类 `classify_exit_signal()`：安全旁路＝strategy_name∈{risk_l3,risk_l5,system,blacklist,session_drain} 或 signal_type 含 stop_loss/stop/emergency/liquidation/margin_call/hedge，或纯 close/exit/reduce（保损平仓不仲裁）；profit_lock 按 exit_reason 映射三级；其余含 tp/take_profit/trailing → strategy_tp；未知 → 安全旁路（保守）。
- 冷却：按 `(symbol:pos_side)` 维度，保护性出场距上一次任何减仓锚（本地保护性出场 / 安全减仓 / 交易所条件单成交）< `cooldown_seconds`(默认60) 即拒（首到先得，拒绝不移动锚）。安全信号永远放行但设锚。
- 日志 `exit_decision.v1` JSONL（默认 `data/exit_decisions.jsonl`，data/* gitignored）：每次仲裁判定一行（含 allow/deny、source、priority、anchor_source、anchor_age_s、trace_id）；IO 失败 fail-open 不阻塞。
- fail-open：仲裁器任何内部异常 → 放行（宁可重复不可错锁）；`enabled:false` → 全放行零日志（回滚杠杆）。
- 接线：G1-G4 调用统一 `SignalHandlingMixin._exit_arbiter_pass()`（懒创建、fail-open）；O1 `ConditionalOrderManager.set_exit_arbiter()` 注入（`_config_builder.py:453-457` 处接线），tp/sl 成交设锚。
- config.yaml 新增 `exit_arbiter: {enabled: true, cooldown_seconds: 60, decision_log: data/exit_decisions.jsonl}`（选择性暂存，避开外来 give_back hunk）。

## 4 红证设计（先红后绿）

`tests/unit/test_r141_b3p1_exit_arbiter.py`，对 HEAD 应为红：

1. 优先级表精确钉死（5源+safety）；profit_lock 三 exit_reason 映射＋未知回退。
2. 分类矩阵：动态止损/止损/紧急/风控 → safety；tp_tp1/agi_profit_take/反转/take_profit → strategy_tp；纯 close → safety。
3. 首笔保护性放行；60s 内第二笔拒（reason=cooldown_active、锚源正确）；61s 放行；拒绝不移动锚。
4. 键隔离（symbol 与 long/short 互不影响）。
5. 安全永远放行且设锚（L3 减仓后 10s 保本被拒）。
6. 交易所条件单成交设最高优先锚（成交后 5s 保本拒，61s 放行）。
7. 日志 100% 覆盖（每次判定一行、schema 字段钉死）；不可写路径 fail-open。
8. enabled=false 零行为变化；cooldown=0 永拒为零。
9. 布线 AST 门：handle_signal 内 `_exit_arbiter_pass` 位于 is_close 分支且 3s 突发去重之后；动态止损/阶梯TP 直排前调用；execute_order 出场闸门调用；`_config_builder` 接线 `set_exit_arbiter`。
10. 运行时布线：`_persist_algo_fill` 以 fake arbiter 断言 note_exchange_fill(symbol,pos_side,kind)；pos_side 缺失时按 side 推导。
11. config 漂移门：exit_arbiter 块存在且 enabled/cooldown 值符合（r140 同款）。
12. 审计脚本 `scripts/ops/exit_arbiter_audit.py`（只读 DB）：族映射在真实 30d 数据复现 54/117＝46.2%；dup60 检测；baseline/verify rc 0/1/2。

## 5 验收对照（装载后观察窗）

| 项 | 现状 | 目标 | 测量 |
|---|---|---|---|
| 保护性提前退出占比 | 46.2%（30d，本文件复现） | ≤25% | `exit_arbiter_audit.py verify --days 30` |
| 同一持仓 60s 重复减仓 | 全期 15 对（14 对本地 tp_tp1→tp_tp1；30d 窗 0） | =0（观察窗） | 同上 dup60 检测（后笔为本地保护性出场） |
| 日志覆盖 | 3s 去重无日志 | 100% 仲裁判定入 JSONL | JSONL↔通道计数互证（同 r140 verify 口径） |

装载前测试只证结构/语义（仲裁表、冷却、旁路、日志、布线）；占比指标为装载后观察值，不在本批伪造。

## 6 边界、回滚、复杂度

- 未重启/未下单/未改交易所条件单结构；行为变更仅在下次装载后生效。
- 回滚杠杆：config `exit_arbiter.enabled:false`（零行为变化）；或 revert 本批提交。
- 复杂度：新增 `kernel/exit_arbiter.py`（[A] 类）；`_signal_handling.py`/`conditional_order_manager.py`/`_config_builder.py` 小接线；c04 冻结门禁预计维持已知红，按 numstat 归因。
