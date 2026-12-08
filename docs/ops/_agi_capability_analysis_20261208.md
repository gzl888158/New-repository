# AGI 能力分析与强化方向（r130，只读分析＋文档，未改代码）

> 2026-12-08 11:0x–11:5x。代码基线＝HEAD `9a2f65c`（实盘 boot `29cddfc`，运行树另含外来 r118 未提交 8 个 AGI 文件 +422 行，见 §8）；运行时证据窗＝2026-12-05 18:03 → 12-08 11:30。
> 本轮未改任何代码/配置/参数，未下单/撤单/划转，未触碰手动仓位；只读 SQL/JSON/日志＋源码走读。

## 0. 结论摘要

| 能力面 | 判定 | 一句话证据 |
|---|---|---|
| 编排器 QuantAGIOrchestrator | **真手（经受限通道）** | 11 mixin / 14,721 行，300s 周期；历史窗 deployed 77＝reallocate 62＋param_adjust 10＋pause 3＋resume 2；今日 11:03/11:09 仍在自动降权 |
| 受限执行通道 | **真手＋两处账漏** | HIGH/LOW 分流真实生效；但 `processing` 终态泄漏（11:1x 读 205/1,410＝14.5%，179 条陈旧）＋`pending` 2 条自 2026-10-16 无 TTL（#521） |
| 信号侧审计代理 | **最硬护栏（只拦不放）** | 7d 拒 1,834 单：94.6% 的 order 阶段事件被拦（对 placed 104）；64.6% 来自 #496 regime fail-closed；7d `order_filled` 仅 100（§3.3） |
| 动作有效性闭环 | **有计量、低成效、无消费方闭环** | 300 样本 improve 16%（48/300）；param_adjust **0/48 改善、18 恶化**；param_restore 已被 efficacy 抑制（日志实例） |
| 权重→仓位资金链 | **代码通路成立，当前被专一模式旁路** | `allocation` 乘入 `risk_fraction`（`core/adaptive_position_sizer.py:312`）；但 equity 18.7≤500 ⇒ `is_focused_mode` 覆盖为 spot_grid=1.0/其余=0（#524） |
| TopLevelAGI 联动 | **账面联动（无引擎消费者）** | 60s 循环，今日 linkage_actions 偶发 1；消费者仅 `_monitoring.py` 导出与看板 `/api/top_level_agi/status`（#526） |
| 学习面 | **进程内真学习＋持久化审计只写不读** | `_decision_memory` 10 条跨重启恢复并参与诊断/归因；`data/agi_decision_lineage.json`（400 条/2.9 MB）仅 `scripts/ops/` 读取（#526） |

三条最重要的「能力现实」：

1. **AGI 没有主动开仓手，也没有直接平仓手**：唯一可能产生订单的动作是 `profit_take_close`（`_close_position_deployer`），历史窗 2 次尝试均未部署（原因未入账）；其余动作为权重/杠杆/暂停/恢复与通知，真实开仓仍由策略信号→六层风控决定。所谓「自主交易」= 自动化**防守与配置**，不是自动打单。
2. **护栏很强、反馈很弱**：信号侧 7d 拦掉 1,834 单（主打 #496 fail-closed），但被拦信号没有「拦对了吗」的回看指标；动作成功与否只落状态不落原因（#522/#525）。
3. **实盘配置偏离代码缺省**：`config.yaml` 设 `agi_orchestrator.autonomous: true` 且 `always_require_confirmation: []`，使 HIGH 风险 `reallocate` 绕过人工确认自动执行（代码缺省 `["reallocate"]`）。当前 77 次 deployed 全为降风险方向（decrease），增权方向另被 `capital_reconciliation_failed` 拦截；但该偏离本身必须显式在册，任何调整须签字。

## 1. 方法与证据口径

- 源码：HEAD `9a2f65c` 走读（编排器 11 mixin、通道、deployer、信号闸门、sizer、allocator、strategy_manager）。
- 运行面：`data/agi_orchestrator_state.json`（cycle 5909）、`data/agi_decision_lineage.json`（400 条）、`data/agi_pending_actions.json(.history.json)`、`data/risk_status.json`、`data/strategy_manager/state.json`、`data/equity_monitor_state.json`、`logs/trading_2026-12-06/07/08.log(+zip)`、`data/trading.db:order_attempts`（`ts` 为 ISO `T` 分隔文本，按字符串比较）。
- 动作库存读数时间线（同一文件被滚动重写，必须带时间戳引用）：11:1x 读＝1,410 条（deployed 77：reallocate 62／param_adjust 10／pause 3／resume 2；processing 205，其中 179 条早于当日）；11:30 一轮写入后重读＝**1,008 条（notified 924／deployed 69／rejected 11／processing 4，四条例 processing 均为 11:30:14 当轮在途）**，窗口起点 12-05T18:03:11。

## 2. 四层能力地图

| 层 | 入口/节拍 | 权限面 | 消费面 |
|---|---|---|---|
| ① QuantAGIOrchestrator（规则引擎，非 LLM；全仓无 LLM 调用） | `_agi_orchestrator_loop` 300s（`cooldown_seconds: 300`） | 感知→诊断→归因→投影→决策（异常 fail-closed 清空动作）→经受限通道执行→反思；`_decision_memory` 跨重启 | 动作→通道；报告→state/lineage/看板 |
| ② RestrictedExecutionChannel | 随动作即时 | HIGH={reallocate, allocation_auto_action, allocation_recommendation} 排队待确认；LOW={idle_cash_deploy, profit_take_close, param_adjust, strategy_pause, strategy_resume} 自动 deployer | 两阶段账本（processing→deployed/notified/rejected）＋事件 |
| ③ 信号侧 IntelligentTradingAgent＋regime 门 | 每单审计（fast-path 黑名单＋全量审计 2.0s 超时） | 只拦不放：reject／reduce／delay；bear-case 开仓门（投影<-5%×equity 拦策略开新仓）；AGI-Enh1 网格负期望否决 | ORDER_REJECTED 事件＋`order_attempts`；2 次拒绝→焦点池 300s 排除 |
| ④ TopLevelAGI | 60s | 四闭环聚合，只发低风险联动旗标（`_is_low_risk_auto_executable`；"绝不自动执行改参/暂停"） | 仅看板/观测导出 |

## 3. 逐层证据

### 3.1 编排器：动作构成与噪声

- 近 200 周期动作计数：`alert_action` **2,623**（87.4%）／`reallocate` 519／`param_adjust` 403／`allocation_auto_action` 79／`allocation_recommendation` 41／`profit_take_close` 6／`strategy_pause` 3／`strategy_resume` 2。
- 今日 cycles 5905–5909（11:03→11:25，5–6 动作/周期）：每周期 1–2 条 `reallocate`（`spot_hold_guard`：spot_grid→0.1；`drawdown_acceleration_guard`：trend 17%→10%，见 5906/5907）＋5 条 `alert_action`；部署日志 11:03:55（spot_grid shift -0.0667）、11:09:26（trend -0.1500＋spot_grid -0.0667）。
- 重复性：`_reallocate_deployer` 每周期按 `shift=target-current` 重新计算（`orchestration/scheduler/_agi_orchestrator.py:252–279`）；`_apply_allocation_shift` 归一化会把已被压低的权重重新抬回目标之上（`risk/_adaptive_signal_relaxation.py:494–560`，`min_alloc=0.02`、`max_alloc=0.60`、900s 新策略宽限）⇒ 同一 guard 每周期重复施压，动作不幂等。`target_allocation=0.0`（give_back_critical「清仓止血」）受 `min_alloc=0.02` 钳制，**实际只能压到 2% 权重且不产生平仓单**。
- 状态告警（11:25）：`capital_reconciliation_failed`(critical)、`low_capital_utilization 0.0%`、`strategy_health_insufficient ema_trend`、`near_drawdown_limit`（文本「回撤 10.7% 接近约束 8.0%」，已超阈仍称接近）、`spot_overweight`（持币 74 种）、`action_inefficacy 16%`。

### 3.2 受限执行通道：真手与账漏

- 动作历史（11:1x 窗 1,410 条）：`deployed` 77＝reallocate 62／param_adjust 10／strategy_pause 3／strategy_resume 2；`notified` 1,128（其中约 924 条为 `alert_action` 纯通知）；`processing` **205（14.5%）**，179 条为更早遗留——两阶段认领后未收敛到终态即泄漏。
- 11:30 重读 1,008 条窗口：notified 924／deployed 69／rejected 11／processing 4（当轮在途）→ 旧泄漏记录被**滚动截断**丢弃（文件同一路径被重写），泄漏从「可审计」变成「不可审计」。
- `data/agi_pending_actions.json`：2 条 `reallocate`（spot_grid/spot_martingale→0.1，`spot_hold_guard`）自 **2026-10-16T07:38 cycle 3506** 挂起至今 53 天，无 TTL/清理/对账提示。
- 失败不可归因：`status=notified` 的低风险动作不落失败原因（记录 `reason` 为空）。实证：12-05 18:08–20:45 每 5 分钟 3–4 条重复 `param_adjust`（ema_trend/trend，同一时间戳重复入账），全部未部署且原因不可见；2 条 `profit_take_close`（close_ratio=0.3，12-05 19:18/20:09）同样未部署、原因不可见——无法区分「无浮盈可平」与「执行失败」。
- 安全偏离在册：`orchestration/scheduler/_config_builder.py:1492` 以 `agi_cfg.get("always_require_confirmation", ["reallocate"])` 装配，实盘 config 为 `[]`＋`autonomous: true` ⇒ HIGH 风险 reallocate 自动执行（否决项只剩 `kill_switch` 与增权时的 `capital_reconciliation_failed`）。

### 3.3 信号侧闸门：7d 漏斗（order_attempts，2026-12-01→12-08）

| 事件 | 数量 | 备注 |
|---|---|---|
| REGIME_SWITCH（regime 层） | 37,226 | `extreme_volatility` 29,955＝80.5%，市场长期极端态 |
| signal_rejected | 19,816 | regime_gate 8,612／risk_gate 6,122（L1 2,727＋L0 kill switch 2,579）／signal_processor 3,603／signal_conflict 825／decision_validation 492／execution_gate 112／strategy_priority 52 |
| order_rejected | 1,877 | **intelligent_agent 1,834**（97.7%）／trade_cost 29／stale_price 5／volatility 4／fast_path 2／margin 2／risk_gate 1 |
| order_placed / order_filled / cancelled | **104 / 100 / 7** | trend 57/56、ema_trend 30/29、profit_lock 6/6、risk_l3 6/6、donchian 4/2、global_risk 1/1 |

- Agent 拒绝构成（1,834）：紧急 regime（extreme_volatility）不放行趋势 **845（46.1%）**；未知 regime fail-closed ema_trend/trend **325+15（18.5%）**——两者即 **#496** 两段，合计 1,185＝**64.6%**；sideways 趋势 conf<0.55 **645（35.2%）**；2s 超时 4。
- 拦截强度：同窗 `order_placed=104`，order 阶段被 agent 拦 1,834 ⇒ 拦截:放行 ≈ **17.6:1**（口径说明：两者非严格串行分母，但 agent 层为 order 前最后一道全量审计）。
- 配套护栏：bear-case 开仓门（`_lifecycle_reflection.py:295` → `services/signal_processor.py:295/1689`）12-01 以来 `bear_case_*` 拒绝 **102** 条；AGI-Enh1 网格负期望否决本窗 0 命中（现货网格不走 signal_processor，见 #404）；agent 2 次拒绝/300s → `capital_adaptive_allocator.record_execution_rejection` 将 symbol×strategy 移出 AUTO 焦点池（TTL 按 regime 置信度）——7d ema_trend 1,799 次拒绝即此反馈的主输入。

### 3.4 动作有效性闭环（`_action_efficacy.py`，208 行）

- 状态实测：samples 300，improved **48（16%）**、unchanged 155、deteriorated 97、pending 32；按类型：`alert_action` 208（17.31%）、**`param_adjust` 48（0 改善／18 恶化）**、`profit_take_close` 1。
- 机制：动作登记基线→3 个周期后按容差 0.05 复核（策略类看 strategy_health，组合类看 portfolio_health）；v1 仅内存态（重启丢 pending，与 #521 同族）。
- 已有真实拦截实例：日志 `[AGI] param_restore suppressed: action efficacy too`（11:03/11:09）——efficacy 已用于抑制「恢复参数」动作，但**未用于抑制生成端**（0% 成效的 param_adjust 仍每周期生成并重复入账）。

### 3.5 TopLevelAGI 与学习面

- TopLevelAGI（`core/top_level_agi.py`，572 行）：60s 循环；今日 `cycle=1..13`，`linkage_actions=1` 仅 cycle 5/10；`_linkage_state` 无任何引擎消费者，仅 `_monitoring.py:316` 导出与 `dashboard/ops_routes.py:290` 状态查询 ⇒ 联动为账面联动。
- 学习面：`_decision_memory`（10 条，10:57:06 恢复）参与诊断决策质量（今日 0.54）、按 regime 归因与反思追加；`data/agi_decision_lineage.json` 400 条（cycle 5909，2.9 MB）**无引擎读侧**，仅 `scripts/ops/agi_judgment_scoreboard.py` 与探针读取 ⇒ 持久化审计「只写不读」。

## 4. 资金链正证：AGI 权重到底动没动钱

代码链（逐段有据）：

1. `_reallocate_deployer`（`orchestration/scheduler/_agi_orchestrator.py:252`）：`shift=target-current`；`shift>0` 且 `capital_reconciliation_failed` ⇒ 拒（今日即此态，`margin_reconciliation_ok=False`）。
2. `AdaptiveController._apply_allocation_shift`（`risk/_adaptive_signal_relaxation.py:494`）：单步 clamp ±0.15、区间 [0.02, 0.60]、启用策略归一化、900s 宽限负向抑制 → 写 `_dynamic_allocations`（内存态：`risk/adaptive_controller.py:119` 初始化、`:385` 重置；磁盘 `data/allocation_state.json` mtime=11-16，引擎无读侧，仅 `scripts/client.py` 与临时脚本引用）。
3. 消费点：`_compute_unified_position_size`（`orchestration/scheduler/_risk_monitor.py:146–158`）取 `ac.get_allocation()`（`risk/adaptive_controller.py:904`，`_strategy_deployability` 为 0 时返回 0）→ `adaptive_position_sizer.compute(allocation=...)` → **`risk_fraction = kelly_fraction × position_multiplier × allocation`（`core/adaptive_position_sizer.py:312`）**。通路成立。
4. 两个旁路：
   - **专一模式覆盖**（`_risk_monitor.py:160–165`）：`capital_adaptive_allocator.is_focused_mode()`＝`0<equity≤nano_equity_threshold`；config `nano_equity_threshold: 500`（`config.yaml:1147`）、`focus_strategy: spot_grid`（`:1148`）。当前 AGI equity 读数 18.33–20.92 ⇒ **专一模式 ON**，sizing 的 allocation 被 `get_strategy_allocation()` 覆盖为 spot_grid=1.0、其余 0.0 ⇒ AGI 今日对 trend/spot_grid 的降权**不触达 sizing**。
   - 重启归零：`_dynamic_allocations` 不落盘，重启回落到 `_base_allocations`（`risk/adaptive_controller.py:119`）⇒ 每次 boot AGI 权重从头再来（与「10-16 陈旧 allocation_state.json」无关）。
- 结论：**reallocate 是「条件真手」**——非专一模式下按乘子影响下单规模；专一模式（equity≤500，当前）下只影响内存权重与 `capital_base` 类指标（`risk/adaptive_controller.py:812`），不影响实际 sizing。`spot_grid` 出价本就不走 signal_processor（#404），其权重的 sizing 消费方为空。

## 5. 运行现场异常（12-08 boot 后）

1. **权益口径跨重启切换**：AGI 同源 `AccountManager.get_total_equity()` 读数——12-06 23:31=611.51 → 12-08 11:03=20.92 → 11:25=18.67（lineage 日末值：12-04 726.99／12-05 774.54／12-06 611.51／12-08 18.67）。同期 `risk_status`：current_equity 19.81、effective_peak 21.33、engine_peak 461.22、peak 759.35、`is_paused=true`（存量峰值 759 未校正，daily_report §五已记）；`equity_monitor` peak 21.87。多分母并存（#502 同族），停机期无成交，611→19 的切换归因**未做**，登记 #524。
2. **`paused_strategies` 与引擎不一致**：`data/agi_orchestrator_state.json` paused=['ema_trend']（10:57:06 恢复该集合）；`data/strategy_manager/state.json`（11:27）六策略全 `running`（含 ema_trend）。`strategy_manager._lifecycle_states` 为内存态（`core/strategy_manager.py:143`），`persist_state` 只写不读（`:1604–1642`，boot 无生命周期恢复）⇒ 真实暂停跨重启丢失，AGI 集合反被持久化。12-07 当日 pause/resume 5 次（00:07 resume／03:32 pause／03:37 resume／06:36 pause／07:01 resume），07:01 之后无 pause 部署日志而集合仍在 13:36 落盘＝**构造期 add 未与落地关联**（`_action_dispatch.py:841`、`_guard_actions.py:2511`；discard 仅 `_guard_actions.py:2539` resume 生成处），可被后续过滤/去重截断而不回滚。今日 `strategy_health_insufficient`(ema_trend) 告警在场、`resume_recovered: true`，但**未生成 resume 动作**——原因未定，登记 #523。
3. **重复动作不幂等**（§3.1）：同日同目标反复 deploy（spot_grid -0.0667 ×≥2、trend -0.15 ×2），归一化抬回权重是机制性原因。
4. **告警文本与阈值矛盾**：`near_drawdown_limit`「回撤 10.7% 接近约束 8.0%」——已超阈仍报「接近」，与 `action_inefficacy 16%<30%` 文本同属「口径文本」问题（#502 族，不单列）。

## 6. 新登记（本仓账本截至 #520，新登记 #521–#526）

| 编号 | 级别 | 现象 | 核心证据 | 修法方向 | 签字边界 |
|---|---|---|---|---|---|
| **#521** | P2 | 动作生命周期账本无终态保证：processing 泄漏＋陈旧 pending 无 TTL＋失败无原因 | 11:1x 窗 processing 205/1,410（14.5%，179 陈旧）；11:30 滚动重写后旧泄漏被截掉；pending 2 条自 10-16；notified 不落 reason（12-05 param_adjust 重复失败 132 次原因不可见） | finalize 幂等＋启动对账（processing→终态/超时置 stale）＋pending TTL 告警＋history 保留失败 reason | 纯账务/观测，不动交易面；红证单测 |
| **#522** | P3 | 动作噪声与重复：alert_action 87.4%；param_adjust 同周期重复 3–4 条、0/48 改善；profit_take 2 次未部署；efficacy 只抑制 restore 不抑制生成端 | §3.1/§3.2/§3.4 数字；日志 `param_restore suppressed` | ①param_adjust 逐周期去重＋生成端加 efficacy 门槛（先测量后改）②alert_action 合并/降级为纯告警③profit_take 失败原因入账 | 改生成端＝交易行为（降杠杆频次），须签字 |
| **#523** | P2 | `_paused_strategies` 与 strategy_manager 生命周期不一致：AGI 记暂停、引擎实际 running；resume 今日未触发 | state vs strategy_manager/state.json；boot 日志 `paused strategies restored: ['ema_trend']`；12-07 五次 pause/resume | add/discard 绑定 deploy 结果（事务关联）＋boot 时与 manager 对账（只告警不自动恢复） | 恢复策略＝增加开仓，须签字；对账告警可先做 |
| **#524** | P2 | 权益分母多口径且跨 boot 切换：AGI 611.5→18.67；risk peak 759/engine_peak 461/effective_peak 21.3；nano 500 使专一模式当前 ON 并旁路 AGI 权重 | §4/§5 数据链；`config.yaml:1147` | 统一权益来源与分母（`AccountManager` 单一权威读侧）＋状态页文本显式标注口径；权重消费点复核 | 改口径＝改 sizing 基准，须签字（并入 #502 对账族） |
| **#525** | P3 | 信号闸门不可回看：1,834 拒/7d（#496 占 64.6%）无「拦对了吗」指标；#496 放宽无签名依据 | §3.3 构成表 | 扩展 `scripts/ops/agi_judgment_scoreboard.py`：被拒信号 T+30m/T+4h 逆向收益采样（只读回放），按拒因分层 | 纯观测，不接交易门；#496 放宽仍须签字 |
| **#526** | P4 | 持久化审计只写不读＋TopAGI 无消费者：lineage 400 条仅 scripts 读取；TopAGI linkage 仅看板 | §3.5 | lineage 加月度离线复盘脚本入口（只读）；TopAGI 旗标接入看板告警或标记为展示面 | 纯观测 |

## 7. 强化方向排序（S1–S6）

- **S1＝#521 生命周期闭环（先做）**：两阶段终态保证＋陈旧项 TTL＋失败原因入账。红证：注入「deploy 抛异常」「finalize 丢失」两场景，断言终态收敛/告警；不动交易面，无签字项；装载随下次重启。
- **S2＝#523 一致性对账**：deploy 结果驱动 add/discard；boot 只读对账告警（AGI 集合 vs manager lifecycle）。恢复自动化须签字，先交付告警面。
- **S3＝#522 噪声与重复治理**：先测量（param_adjust 前后杠杆/回撤采样）→ 再决定是否生成端限流；alert_action 数量预算（如每周期 ≤2、同类合并）。任何生成端改动须签字。
- **S4＝#524 权益口径**：并入 #502 对账族，先写「口径矩阵」文档与看板标注；分母统一或 nano 阈值调整＝sizing 级变更，须签字。
- **S5＝#525 闸门可回看**：只读回放脚本，按拒因分层算「被拒后 30m/4h 逆向收益」；为 #496 放松提供数据依据（放松本身仍须签字）。
- **S6＝#526 消费面补齐**：lineage 月度复盘＋TopAGI 旗标展示化；纯观测，优先级最低。

## 8. 与其他在办事项的关系与边界声明

- **r118 WIP 影响面**：实盘 boot `29cddfc` 的 `boot_fingerprint.dirty_py` 列 8 个 AGI 文件在工作区被修改（`_action_dispatch/_config_init/_config_schema/_diagnostic_account_plugins/_learning_state/_orchestrator/_perception`＋`scheduler/_agi_orchestrator`，共 +422 行，含 `tests/unit/test_r118_agi_giveback_arbitrage.py` 未跟踪）——本分析按 HEAD 源码判定；**r118 落地后需按本文口径复核 §3/§4 结论**（尤其 give_back 与 pause/resume 路径）。
- **#520（审计链回写）** 与本轮 #521–#526 无重叠：前者修 decision 审计链 executed/outcome，后者修动作账本/闸门观测。
- **#502 族**：本轮 #524 与其同根（分母/文本），不另起修复；#498/#515 无关。
- 边界：本轮 docs-only；未重启/未装载；未动 `config.yaml`、阈值、资金、杠杆、委托；未触碰手动仓位与外部挂单；外来 r118 WIP 与 `config.yaml` give_back hunk 不触碰、不代提交。

## 9. 复现命令（只读）

```text
python -X utf8 - <<'PY'   # 动作历史状态与类型（注意文件会滚动重写，引用需带时间）
import json, collections
recs=[json.loads(l) for l in open('data/agi_pending_actions.json.history.json',encoding='utf-8') if l.strip()]
print(len(recs), collections.Counter(r.get('status') for r in recs))
PY

python -X utf8 - <<'PY'   # 7d 漏斗（ts 为 ISO 'T' 文本）
import sqlite3
db=sqlite3.connect('data/trading.db')
for r in db.execute("SELECT event_type, layer, COUNT(*) c FROM order_attempts WHERE ts>='2026-12-01T00:00:00' GROUP BY event_type, layer ORDER BY c DESC"): print(r)
PY
```
