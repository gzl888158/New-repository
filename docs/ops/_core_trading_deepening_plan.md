# 核心交易模块深化 —— 总体计划（r128）

> 状态：**待运营者审核**（本文件为只读分析产物；批次 1 尚未开工，任何实施都等签字）
> 日期：2026-12-08
> 制定：r128 计划轮（只读分析＋文档；未启动引擎、未改交易代码、未触碰用户手动持仓）
> 关联：`docs/ops_action_ledger.md` r128 行；`docs/ops/daily_report_2026-12-08.md` §三
> 用户重心原话：「深化交易核心，我需要全局能够快速分析趋势，验证量化开单」

---

## 0. 一页速览

- **长期任务**：核心交易模块按批次持续深化；本文件是总纲，每批开工前从台账再核对债务编号。
- **第一批（B1）＝两项观测能力**：
  - **1a 全局快速趋势分析**：USDT 永续多币种扫描（快照＋排序＋可决策趋势状态），只读展示，默认不接交易判定；
  - **1b 量化开单验证**：每笔开单「信号→决策→门禁→意图→下单→回报→结果」全链路证据，一条 trace 时间线 + 意图对照成交。
- **批次路线**：B1 观测层 → B2 执行链/生命周期 → B3 TP/SL 出场体系 → B4 风控与对账 → B5 信号调度与监控告警（按依赖排序，可穿插小修）。
- **本轮边界**：引擎不启动（运营者未点头）；不动 ETH-USDT-SWAP 手动空单 1.73 与外部挂单；不改策略方向/杠杆；密钥红线不变；只读分析＋文档，不改交易代码。
- **待拍板 5 项**（详见 §7）：B1 范围与参数、审计链补 trace_id＋新增观测事件、1a 是否接入聚焦/regime（默认 off）、装载时机、纸面镜像是否进 B1。

---

## 1. 背景与现状（只读证据摘要，2026-12-08）

- 实盘栈自 12-07 13:36 人为 hard-stop 后未再启动（成因见 `docs/ops/_stack_outage_20261207_1336.txt` §6）；本仓当前无引擎/看板进程。
- 交易所仅剩 1 笔用户手动仓位：`ETH-USDT-SWAP 空 1.73（cross 50x，均价 1432.19）`＋同尺寸 reduce-only 限价买 1427（09:11 外部单，clOrdId 空）。**本计划全程不触碰。**
- 代码面：r127 启动同步崩溃修复已入库未装载（`add7384`）；r121/r122（TP/SL 与提现不计入）已入库（`4b269fb`）并曾装载；r125 现货目录缓存形状守卫待下次看板重启；r126 趋势相位门已入库未装载（`b79eef7`）。
- 工作树仍有并行 r118 未提交的 9 个 `orchestration/*`（净 +415 行，复杂度门禁已知外来红）＋ `config.yaml` give_back hunk。**本计划不 touch、不代提交。**
- 数据面存量（`data/trading.db`、`data/orders.db`、`data/events/`）：
  - `order_attempts` **210,981 行**（signal_rejected 83,060／order_rejected 4,995／order_placed 1,632／order_filled 1,128／order_cancelled 348／REGIME_SWITCH 119,818），18 个门禁层已可归因；
  - `fill_quality` 559 行（理论价 vs 成交价滑点）；
  - `trades` 266 行（含 trace_id 259 非空、signal_id 仅 16 非空、mfe_usdt/mae_usdt/decision_context 列已存在）；
  - `orders.db` 16,545 行，但 **filled 1,964 行里 1,520 行 `filled_quantity=0`（77%，#426/#432 仍在）**；
  - 决策审计链 `data/decision_audit_chain.json` 6,060 条、哈希链完整；`agi_decision_lineage.json` 400 条。

---

## 2. 模块地图

| 模块 | 核心职责 | 主要代码锚点 |
|---|---|---|
| M1 执行链/订单生命周期 | 信号入执行器→门禁→报单→跟踪→成交/撤单→对账；启动同步与巡检 | `execution/order_executor/`（_executor/_signal_handling/_order_placement/_order_tracking/_partial_fill/_reconciliation/_tp_sl_management/_ghost_cleanup）、`execution/order_queue.py`、`execution/order_persistence.py`（OrderStore/OrderStartupSynchronizer/OrderPatrolService）、`execution/order_synchronizer.py`、`execution/stale_order_manager.py`、`execution/fill_quality_tracker.py`、`execution/execution_monitor.py`、`execution/pretrade_guard.py`、`execution/order_intent.py`、`execution/order_attempt_tracker.py` |
| M2 TP/SL 与出场体系 | 自适应 SL/TP、分段止盈（staged TP）、保本/追踪（ProfitLock）、条件单、动态止损、离场原因 | `core/adaptive_tp_sl_engine.py`、`core/conditional_order_manager.py`、`execution/order_executor/_tp_sl_management.py`、`core/stop_loss_manager`（utils.helpers 价格函数）、config `adaptive_tp_sl`/`profit_lock`/`reversal_take_profit`/`trailing_take_profit` |
| M3 风控与对账 | L0 熔断/暂停门/tier 回撤、限额、保证金地板、敞口、对外划转隔离、对账器 | `risk/global_risk.py`、`risk/risk_limits.py`、`risk/risk_budget_engine.py`、`risk/portfolio_rebalancer.py`、`risk/pnl_reconciler.py`、`risk/black_swan_protection.py`、`core/kill_switch.py`、`kernel/external_flow.py`、`core/risk_adjudicator.py`、`core/equity_monitor.py` |
| M4 信号与调度 | 信号生成→加工链（去重/质量/regime 门/优先级/聚焦/敞口/CBA/决策验证）→调度器；聚焦分配与饥饿旁路 | `core/signal_generator.py`、`services/signal_processor.py`、`services/regime_gate.py`、`services/market_regime_engine.py`、`services/regime_arbiter.py`、`services/signal_quality_engine.py`、`core/capital_adaptive_allocator.py`、`kernel/focus_starvation.py`、`decision/intelligent_decision_engine.py`、`orchestration/scheduler/` |
| M5 监控告警与运维 | 告警分级/升级、健康分、自动恢复、watchdog/栈监督、看板 45 个路由模块、台账与日报 | `monitoring/alert_manager.py`、`monitoring/health_scorer.py`、`monitoring/auto_recovery.py`、`core/notification_dispatcher.py`、`watchdog.py`、`dashboard_api.py`＋`dashboard/*_routes.py`、`docs/ops_*` |
| M6 行情与全局感知 | REST/WS 行情、ticker/kline 缓存、现货目录（r125）、合约衍生面（r123）、regime 因子、趋势阶段 | `core/okx_client.py`、`services/market_data_service.py`、`core/okx_spot_client.py`、`core/okx_contract_derivatives.py`、`analysis/trend_phase.py`、`analysis/trend_context_provider.py`、`core/indicator_engine.py` |
| M7 AGI/编排层（旁路） | 资金编排、学习、诊断（并行 r118 在途） | `orchestration/quant_agi_orchestrator/*`（**本计划不动**） |

---

## 3. 现状盘点（每模块：已知问题 / 技术债 / 风险）

### 3.1 M1 执行链/订单生命周期

**已有能力**：trace_id 全链路贯穿（信号层生成 → `agi_order_context()` 透传进 `order_data` → 执行器/订单库/事件总线同 ID，实测 12-07 09:09 一笔 ETH 空单的 9 条事件同 evt id）；18 个门禁层拒因（919 个原因码）结构化落 `order_attempts`；`pretrade_guard` 陈旧价重验（生产实测信号→报单 p50 4.2s/p90 13.3s，山寨漂移 0.58%–1.34% 超 grid 盈亏平衡 0.14%）＋post_only 穿越重挂；`OrderStartupSynchronizer` 启动恢复（r127 修复两处张数换算崩溃，未装载）；`OrderPatrolService` 巡检（patrol_api_timeout 20s，`gate CLOSED patrol_api_failed` 事件可观测）；`order_intent` 幂等键；`fill_quality` 滑点库；`execution_monitor` 阶段耗时。

**已知问题/技术债**：
- **#426/#432**：`orders.db` filled 行 `filled_quantity` 仍大面积 0（1,520/1,964，77%）——本地账成交数量不可信，对账/验证必须绕道 `order_attempts`/交易所；P2 长期未修。
- **#498**：`qbot/live_runner.py` 存在 L0 熔断状态第二写点（P2 未签），常驻回归红。
- **#471/#472/#473（r104 登记）**：boot 权益同步在循环线程阻塞等 REST、`EventStore.append` 锁内同步写、条件单撤单就地 REST——均属"循环上同步 IO"族，未排期。
- **r127 未装载**：启动恢复崩溃修复已入库，下一次引擎启动才生效；当前本地未完结订单 0 行，启动不会命中该分支（但恢复路径在非正常停机后必然经过）。
- 队列/工作树里还有 `_regression_20261205_2049_chunked_*` 等未提交证据文件（历史会话遗留，不代提交）。

**风险**：执行路径的正确性依赖"大量单测＋散点修补"，缺少**单一状态机视图**（INIT→PENDING→PARTIAL→FILLED/CANCELLED/REJECTED 的本地-交易所对账在 3 处实现：startup sync / patrol / reconciler）。

### 3.2 M2 TP/SL 与出场体系

**已有能力**：`AdaptiveTpSlEngine` 多因子融合（ATR/regime/表现/回撤）＋EMA 平滑/棘轮/可解释 breakdown；staged TP（60%/40%、100%/50%、150%/10%）＋小资金最小张数降档（r121，`4b269fb`）；profit_lock（保本 0.9%/部分落袋 1.2%/追踪 0.7%/深化 1.6x）；条件单管理器＋`stop_loss_audit`/`profit_lock_audit`/`profit_lock_state` 落盘；r122 参数重调（base_tp 4.8%、atr_tp_ratio 2.4、min_tp_cost_mult 3×费用门槛）。

**已知问题/技术债**：
- **结构性**：265 笔样本 MFE p50 仅 0.37%、成本占 44%——TP "难触发"是结构问题，不是参数问题；r121 §5 的四项建议（staged 档位随波动率动态化；ProfitLock 与策略层 TP 去重；成本模型前置进期望值门槛；TP 触发率/MFE 捕获率指标）**均未实施**。
- 止损独大：92 笔 −63.11，TP 侧总盈利 ~+35；入场质量不足的拖累大于出场。
- `reversal_take_profit`/`trailing_take_profit` 与 profit_lock 三套语义重叠，无统一"本笔为什么在这里出"的归因输出。

**风险**：出场参数改动直接改变实盘盈亏分布，任何调整需回放＋小步装载；B3 前必须有"每笔出场归因"观测面，否则无法评估改动。

### 3.3 M3 风控与对账

**已有能力**：`GlobalRisk`（L0 熔断、tier 回撤、engine_peak 持久化、外部划转隔离 external_flow 水位回放）；暂停门（r122 #511：adjudicator/gate 放行也不能越过 `can_trade`）；保证金地板/敞口/相关性/黑天鹅；`PnLReconciler`；manual_override 白名单＋孤儿持仓保护（`orphan_position_auto_close=false` 时自动登记，当前 18 条，含 12-08 登记的 JCT）；kill switch＋control_audit。

**已知问题/技术债**：
- **#368**：boot fingerprint `dirty=151/203` 长期 CRITICAL（工作树不干净启动），污点影响所有"装载即代码"背书的可读性；根因是共享树并行 WIP（本轮 r118 +415 即其一）。
- **#486**：启动首 tick 权益不可信（跳过 1 次才确认），`risk_status.json` 时效无守卫——12-07 15:03 的 `is_paused=false` 在停栈 18 小时后仍"看起来可交易"。
- 提现峰值下移（r122）已入库，但"峰值跨重启连续性＋外部资金变动"只在单测与被动作证下验证过，缺可重复的回放脚本。
- 手动仓位生命周期：白名单登记/失效判定（`manual_override_liveness`）已上膛，但**登记来源分散**（自动登记＋人工 JSON 编辑），无审计视图。

**风险**：风控改动一旦失误直接触发平仓/暂停（12-06 23:03 提现误判强平 BTC 0.02 为实据）——B4 任何改动须红证＋回放＋签字＋装载窗观察。

### 3.4 M4 信号与调度

**已有能力**：五层加工链（去重→AGI 上下文/高价值/黑名单→regime 门 L0→冲突/质量/优先级→聚焦分配/组合敞口/CBA/引擎 → 执行器）；`RegimeGate` 策略族白名单（趋势 vs 均值回归 vs 平仓放行）；`CapitalAdaptiveAllocator` 单持仓聚焦（当前 focus=spot_grid/SUI，TTL 60s，300s 无产出轮换，slippage 阻塞轮换）；`FocusStarvationBreaker`（900s 空闲/300s 旁路）；感知闭环感知→门→质→决→反思（fail-closed）；决策审计链＋异常检测＋自适应阈值。

**已知问题/技术债**：
- **交易宇宙只有 5 个币**（tier1/2/3 = BTC/ETH/XRP/ARB/SUI，`get_all_symbols()`），regime 观察 7 个；**没有任何全市场扫描/排序能力**——"全局分析趋势"当前只能靠人工看 7 个 watched_symbols 的 regime 快照。这正是 B1/1a 的缺口。
- 拒因分布显示漏斗极窄：signal_rejected 83k（其中 `high_value_symbol_low_equity` 11,279、`capital_focus_symbol_not_focused` 8,785、regime 类 ~20k）对 placed 1,632——绝大多数候选在信号层被拦，聚焦分配是第二大拦截源；聚焦是否"拦对了"没有回看指标。
- 决策审计链 6,060 条中 `executed/outcome` 永远 false/pending（§5.2 实证：`record_decision_execution`/`record_decision_outcome` **零调用方**）——决策因果回路是断的。
- `#515` 候选（r72 skip 分支缺 `import pytest`）等测试债常驻。

**风险**：扩宇宙/改聚焦 = 改变交易行为，必须在 1a 提供"扫描→候选→聚焦"证据链之后小步放量，且单独签字。

### 3.5 M5 监控告警与运维

**已有能力**：告警分级/冷却/升级（WARNING→CRITICAL 600s 升级）；健康分（health_scorer，压力测试判词曾 blocked）；auto_recovery；watchdog＋stack supervisor（start.py 拉起/监控/`hard_stop` 四轮 Stop-Process）；dashboard 45 个路由模块（含开单漏斗面板 `order_attempts` 聚合、执行监控、OPS 三卡、现货页签）；台账 ledger_row_gate（255 条引用全存在且被跟踪）。

**已知问题/技术债**：
- 12-07 13:36 停产＝**人为 hard-stop**（start.py 菜单 2 路径），期间无任何"人为下栈"的显式留痕项——运维动作与告警/台账脱节（人停了栈，台账 18 小时后才知道）。
- `risk_status.json`/`heartbeat` 无时效守卫（#486 族）；看板对"引擎不在"只有间接表现。
- 未提交证据文件堆积（历史会话遗留 `docs/ops/_regression_20261205_*` 等），ledger 引用面靠 gate 兜底。

**风险**：观测面分散（日志 grep＋SQLite＋JSON 快照），一次事故取证要拼 5 个来源——B1/1b 的"单 trace 时间线"就是要把这条缝补上。

### 3.6 M6 行情与全局感知

**已有能力**：`OKXClient`（REST 客户端限速 5 req/s；ticker 单币缓存＋服务器时效校验；get_kline/get_klines 1m–4h；WS 订阅 `subscribe_market_data`）；`MarketDataService` 质量检查；`MarketRegimeEngine` 7 币 × 60s 因子采集（ticker/funding/1h/4h kline → trend/vol/funding/liquidity/momentum/sentiment）；r125 现货目录 1258 对＋买卖价差/流动性分层＋只读三端点（缓存形状 v2 守卫待装载）；r123 合约衍生面（交割/资金费/基差/OI 只读）。

**已知问题/技术债**：
- 无批量 ticker 接口封装（`/api/v5/market/tickers?instType=SWAP` 未接入），全市场扫描需新增 1 个客户端方法；
- 无"最近 N 个 K 线历史回放"通用脚本（`backtest/atr_trend_runner_replay.py` 为单策略专用）；
- regime 因子采集与策略指标计算各自取数，存在重复 REST（7 币 × 2 周期 × 60s 已 ≈14 次/分钟，扩到 24 币将 ≈48 次/分钟，需共享缓存）。

**风险**：扩扫描面最容易撞限频/拖慢主循环——1a 必须走异步＋限速池＋快照降级，禁止在事件循环上同步 REST。

---

## 4. 批次路线（3–5 批，按依赖排序）

| 批次 | 主题 | 范围摘要 | 风险级别 | 主要触碰 |
|---|---|---|---|---|
| **B1** | **趋势扫描＋开单验证（观测层）** | 1a 全市场 USDT 永续趋势扫描（快照/排序/回放验证）＋1b 单笔开单全链路时间线与意图-成交对照；审计链补 trace_id、决策执行/结果回写接线（观测语义） | **低**（只读展示；不改任何交易判定） | `services/market_trend_scanner.py`(新)、`core/okx_client.py`(+2 只读方法)、`dashboard/trend_scan_routes.py`(新)、`dashboard/verification_routes.py`(新)、`decision/intelligent_decision_engine.py`(context+trace_id、回写调用)、`services/signal_processor.py`(1 行)、`execution/order_attempt_tracker.py`(可选订阅)、config(+只读段) |
| **B2** | 执行链与订单生命周期 | #426/#432 filled 数量落账修复；启动同步/巡检/对账三处状态机收敛到单一口径；报单延迟预算化（p50 4.2s/p90 13.3s 基线，分段计时）；post_only 重挂与撤单时序加固 | 中（执行路径，需签字） | `execution/order_persistence.py`、`execution/order_executor/_order_tracking.py`、`execution/order_synchronizer.py`、`execution/stale_order_manager.py`、`execution/fill_quality_tracker.py` |
| **B3** | TP/SL 与出场体系 | 每笔出场归因（TP/SL/profit_lock/trailing/手动）；TP 触发率与 MFE 捕获率指标；staged 档位动态化；ProfitLock 与策略 TP 去重；成本前置门槛 | 中（直接改盈亏分布，需回放＋小步装载） | `core/adaptive_tp_sl_engine.py`、`core/conditional_order_manager.py`、`execution/order_executor/_tp_sl_management.py`、config `adaptive_tp_sl`/`profit_lock` |
| **B4** | 风控与对账 | #498 单写者收口；risk_status 时效守卫与"引擎不在"显式态；峰值/权益跨重启连续性回放脚本；manual_override 登记审计视图；对账 SLA 与失配告警 | 中高（动风控，需签字＋装载窗） | `core/kill_switch.py`、`risk/global_risk.py`、`kernel/external_flow.py`、`risk/pnl_reconciler.py`、`execution/order_persistence.py` |
| **B5** | 信号调度与监控告警 | 聚焦分配"拦对了吗"回看指标；基于 B1 扫描的 universe 扩量（默认 off→放量需单独签字）；死信/告警降噪；健康分完善；运维动作（启停栈）强制留痕 | 中 | `services/signal_processor.py`、`core/capital_adaptive_allocator.py`、`kernel/focus_starvation.py`、`monitoring/alert_manager.py`、`start.py`/`stop.py`(留痕)、`dashboard/*` |

依赖关系：B1 的 trace/时间线是 B2/B3/B4 取证底座；B1 的扫描排名是 B5 扩宇宙的输入；B2 的 filled 数量修复让 B3/B4 的 PnL 口径可信。B4 中 #498 与 risk_status 时效互不依赖，可穿插成小批提前做。

---

## 5. 批次 1 详细设计（1a 趋势扫描 / 1b 开单验证）

### 5.1 1a 全局快速趋势分析

**目标**：60 秒级给出全市场（USDT 永续为主）可决策趋势状态与排序，支撑"看全局→选标的"，并具备回放验证与性能预算。

**数据源**（全部只读公开行情，不下单）：
- `GET /api/v5/market/tickers?instType=SWAP`（新增 1 个客户端方法，1 次调用拿全市场 24h 涨跌/成交额/买一卖一）；
- `GET /api/v5/public/instruments?instType=SWAP`（1 次调用拿 ctVal/lotSz/tickSz/state/上币时间）；
- 每标的 `get_kline_async` 1h×120 根、4h×60 根（复用现有方法，异步＋信号量限速）；
- 可选增强（B1 不做，留接口）：funding-rate、OI 变化（r123 只读面）。

**宇宙与筛选**：
- 默认：`instId 以 -USDT-SWAP 结尾`、`state=live`、24h 成交额 ≥ 500 万 USDT、买卖价差 ≤ 20bp，取前 24 个；**恒包含当前交易 5 币**（BTC/ETH/XRP/ARB/SUI）；
- 全部参数进 config `trend_scan.*`，默认 `enabled: true`（只读），`top_n: 24`，`interval_sec: 60`，`concurrency: 3`。

**计算口径**（纯函数，便于单测/回放）：
- 趋势方向：EMA20/50/200 排列＋ADX(14)＋DI±；输出 `trend_state ∈ {up, up_weak, range, down_weak, down}`；
- 趋势强度：ADX 归一（15→0，60→1）＋MTF 一致度（1h vs 4h）→ `trend_score ∈ [0,1]`；
- 波动率：ATR14/价格（`atr_pct`）；流动性：24h 成交额分位＋价差 bp → `liquidity_tier ∈ {A,B,C}`；
- 可交易标记：`tradeable = state=live ∧ turnover≥阈值 ∧ spread≤阈值`（纯展示语义）；
- 排序：`rank_score = w1·trend_score + w2·momentum_24h + w3·liquidity_score`（权重进 config）。

**输出与集成**：
- 快照：`data/trend_scan_snapshot.json`（原子写，含 schema_version/ts/universe/rows/coverage/stale 标记）；
- 历史：`data/trend_scan_history.jsonl`（每日滚动）或 trading.db 表（二选一，开工时按写入量定）；
- 只读 API：`GET /api/trend/scan`（最新快照＋排序＋筛选参数）、`GET /api/trend/scan/history?symbol=`（B1 可后置）；
- 看板：新页签"全局趋势"（表格：币种/方向/强度/ATR%/价差/成交额/rank；颜色分层）；
- 与现有系统衔接（B1 只做"并列展示＋对比"）：
  - regime_gate：把扫描的 `trend_state` 与 `MarketRegimeEngine` 的 regime 输出并列展示差异（不改判定）；
  - 聚焦分配：只提供候选排序 API，**默认不接入** `focused_allocation`（接入＝改交易行为，B5 单独签字）；
  - MarketRegimeEngine：B2+ 可将 watch 列表扩到扫描 Top N 并复用同一 K 线缓存（B1 不动）。

**性能预算**（N=24）：
- 每轮调用：1 tickers + 1 instruments + 24×2 klines = 50 次，客户端限速 5 req/s、并发 3 ⇒ 理论 10–12s；
- 验收：**单轮墙钟 p95 ≤ 15s、周期 60s（占空比 ≤ 25%）**；快照端到端延迟（最新 K 线收盘→快照落盘）≤ 20s；覆盖率 ≥ 95%（失败标的带 `stale/error` 字段，不拖垮整轮）；REST 错误率 < 2% 且触发告警；
- 禁止项：不得在事件循环同步 REST；不得挤占执行器/风控的限速预算（独立 Semaphore＋优先级低于交易类调用）。

**回放验证**（离线脚本 `scripts/validate_trend_scan.py`，B1 交付）：
- 用 30 天历史 1h/4h K 线回放扫描口径，统计：`trend_state` 对未来 4h 收益的方向命中率（up 组均值收益 > 0 的比例）、状态翻转频率、覆盖率与各档 rank 的前瞻收益分位差；
- 验收门槛（写死开工时定，示例）：up/down 组方向命中 ≥ 55%、Top decile 与 Bottom decile 的 4h 中位收益差 > 0、单币状态日均翻转 ≤ 6 次；
- 不承诺盈利；只验证"扫描输出的趋势状态不是噪声"。

**1a 验收清单**：红证先行（先写失败测试）→ 单测（计算纯函数/筛选/限额/降级）→ 只读证明（路由全 GET、无 trade 方法、不进交易池）→ 全量 20 桶回归（BelowNormal，2h 上限）→ 运行时证明（本地长跑 30min：0 异常、p95 达标、快照 schema 稳定）→ 台账/日报登记。

**1a 触碰文件（预估）**：`services/market_trend_scanner.py`(新)、`core/okx_client.py`(+`get_swap_tickers`/`get_swap_instruments` 2 个只读方法)、`dashboard/trend_scan_routes.py`(新)、`config.yaml`(+`trend_scan` 段)、`tests/unit/test_<round>_trend_scan*.py`(新)、`scripts/validate_trend_scan.py`(新)。

### 5.2 1b 量化开单验证

**目标**：任何一笔量化开单（或"为什么没开成一笔单"）都能用**一个 trace_id** 拉出完整证据链，并给出"该不该开、开得对不对"的可审计结论。

**现有资产（已实证）**：
- trace_id 从信号层贯穿到执行层（`agi_order_context()` 把 `trace_id`/`signal_id`/`decision_context` 注入 `order_data`，实测同一 evt id 出现在 decision_validated / decision_approved / risk_adjudicated / order_placed / order_filled / signal_rejected 事件与 `order_attempts`、`orders.db`、`trades.trace_id`）；
- `order_attempts` 18 层拒因（regime_gate 20.5k、risk_gate 17.9k、signal_processor 16.7k、capital_allocation 13.6k、strategy_priority 6.1k、signal_conflict 3.7k、intelligent_agent 2.5k、decision_validation 1.7k、trade_cost 1.6k、pnl_projection 1.4k、execution_gate 1.3k、volatility/stale/min_notional/price_freshness…）；
- `fill_quality`（order_id=交易所单号 → orders.db.exchange_order_id → trace_id）；`trades.trace_id`（259/266）；`decision_audit_chain`（6,060 条，哈希链）；`data/events/events_YYYY-MM-DD.jsonl`（逐事件可 grep）。

**已实证的三个断点**（B1 修复对象）：
1. **决策审计链无 trace_id**：条目只有 `decision_id`（多数＝signal_id 形如 `symbol:strategy:direction:bucket`），无法与订单/成交直连；
2. **因果回路死**：`record_decision_execution()` / `record_decision_outcome()` **全仓零调用**（仅测试引用）→ 6,060 条条目 `executed` 恒 false、`outcome` 恒 pending；「决策→结果」回写从未发生；
3. **成交数量口径不可信**：`orders.db` filled 行 77% `filled_quantity=0`（#426/#432）——验证页必须从 `order_attempts.order_filled`＋`fill_quality`＋交易所回读取数，同时把该缺陷列入 B2 修复。

**设计（三层验证）**：
- **事前"该不该开"**：决策链（信号来源/置信度/CTA 成本收益/异常检测/自适应阈值）＋门禁证据（18 层通过/拒绝摘要＋regime authorization）；
- **事中"开得对不对"**：订单意图（方向/数量/价格/类型/杠杆/触发条件）vs 交易所回报（ordId/成交价/成交张数/滑点/延迟分段）；
- **事后"结果如何"**：trades 的 pnl/费用/滑点/资金费/MFE/MAE＋exit_reason 归因。

**落盘与接口**：
- 审计链补链（1 处，最小）：`DecisionContext` 增 `trace_id: str = ""` 字段；`signal_processor` 记录审计条目前把 `signal_dict["trace_id"]` 填入 context（进入哈希内容，旧条目哈希不受影响——字段默认空、旧条目已固化）；
- 决策回写接线（观测语义，不改判定）：REJECTED/PLACED 事件侧调用 `record_decision_execution(signal_id, latency_ms, success)`；平仓成交（trade close）侧调用 `record_decision_outcome(pnl, was_win, signal_id)`；**全部 fire-and-forget、异常静默**，热路径仅 1 次内存操作/事件；
- 只读 API：
  - `GET /api/verification/trace/<trace_id>` → 时间线 JSON（decision → gates → intent → placed → fill(s) → cancel/close → trade 结果；缺环显式 null＋原因）；
  - `GET /api/verification/recent?limit=` → 最近开单验证列表（成功/拒绝/悬空）；
  - `GET /api/verification/summary?date=` → 日汇总（意图→下单→成交→撤单转化、Top 拒因、滑点 p50/p90/p99、延迟分段、对账失配数）；
- 看板：新页签"开单验证"（搜索 trace/币种/策略；单笔时间线；日汇总卡）。

**纸面镜像/干跑**（用户提到的验证方式）：
- B1 交付"意图对照成交"（上述）已能回答"开得对不对"；
- **纸面镜像**（同一信号在 sandbox 虚拟账本镜像一笔、与实盘成交对照）依赖 `sandbox/paper_trading_bridge`，建议作为 **B1 可选项（stretch）或 B2 首项**——它需要镜像执行器接线与独立资金曲线，工作量大于只读时间线；待拍板（§7-5）。

**1b 验收**：
- 7 天窗内 **≥99% 的已成交订单**能用 trace_id 拉出完整时间线（缺环显式为 null 并注明来源缺失原因）；
- 18 层拒因 100% 可在时间线归因（拒因/层/时间戳）；
- 页面单笔时间线 p95 < 1s（本地 SQLite/JSON，10k 行量级）；
- 不改任何交易判定：红证证明修复前"审计条目无 trace_id / executed 恒 false"，修复后新条目带 trace、拒单/成交后 `executed/outcome` 正确回写；
- 全量回归无新增红（外来 +415 与 #498 照旧归因）。

**1b 触碰文件（预估）**：`decision/intelligent_decision_engine.py`(+1 字段、2 个回写接口已有)、`services/signal_processor.py`(1–2 行)、`execution/order_executor/_order_tracking.py`/`_executor.py`(回写调用点 2 处)、`execution/order_attempt_tracker.py`(订阅表可不变)、`dashboard/verification_routes.py`(新)、`tests/unit/test_<round>_order_verification*.py`(新)。

### 5.3 第一批工作项与优先级

| 优先级 | 工作项 | 说明 | 工作量 |
|---|---|---|---|
| P0 | 1b-a 审计链补 trace_id＋决策回写接线 | 最小改动、直接补齐"验证底座"；红证先行 | S |
| P0 | 1b-b trace 时间线 API＋看板页 | 只读聚合（事件＋attempts＋orders＋fill_quality＋trades） | M |
| P0 | 1a-a 扫描器骨架＋快照/降级/限速 | tickers/instruments/klines 采集＋纯函数计算 | M |
| P1 | 1a-b 看板"全局趋势"页＋排序/筛选 | 只读展示 | S–M |
| P1 | 1a-c 回放验证脚本＋30 天回放报告 | 验收"不是噪声" | M |
| P1 | 1b-c 日汇总验证报告 | 转化/拒因/滑点/延迟/失配 | S |
| P2 | 1b-d 纸面镜像可行性 spike | 仅调研＋设计（不实施） | S |
| P2 | 1a-d regime 并列对比视图 | 扫描 vs MarketRegimeEngine 差异表 | S |

建议实施顺序：1b-a → 1b-b → 1a-a → 1a-b → 1a-c → 1b-c →（P2）。

### 5.4 第一批验收指标汇总

| 指标 | 目标 |
|---|---|
| 扫描周期 | 60s（可配 30–300s），单轮墙钟 p95 ≤ 15s @ N=24 |
| 端到端延迟 | 最新 K 线收盘 → 快照落盘 ≤ 20s |
| 覆盖率 | ≥ 95% 宇宙/轮，失败项带 stale/error 不拖垮整轮 |
| 回放验证 | 30 天样本：up/down 方向命中 ≥ 55%，Top vs Bottom decile 的 4h 中位收益差 > 0，日均状态翻转 ≤ 6 |
| 验证覆盖率 | 7 天窗 ≥ 99% 成交单有完整 trace 时间线；拒因 100% 可归因 |
| 审计链 | 新条目 100% 带 trace_id；拒单/成交后 executed/outcome 正确回写（旧条目不受影响） |
| 只读证明 | 新路由全 GET、无下单/撤单方法引用、不进交易池 |
| 回归 | 全量 20 桶 0 error；红全部可归因（外来 +415／#498） |

---

## 6. 执行纪律与边界（每批沿用）

1. **范围**：每批开工前从台账核对该批债务编号与在途变化；只做该批范围，不顺手扩面。
2. **红证先行**：先写失败测试/失败证据，再最小实现；证据入 `docs/ops/_rNNN_*`。
3. **验证链**：单测 → 定点相邻面 → 全量 20 桶回归（BelowNormal，显式 2h 上限）→ mutation guard CLEAN → 复杂度门禁（净增行数最小，不 `--update` 除非签字）。
4. **实盘边界**：引擎启动/装载一律等运营者签字；手动持仓（ETH 空 1.73/外部挂单/JCT 类登记仓）不撤不改；不改策略方向与杠杆；密钥不明文外泄；提现不计入。
5. **提交纪律**：只暂存本批文件（`git add` 点名）；并行 r118 的 9 个 `orchestration/*` 与 `config.yaml` give_back hunk 不代提交；证据 `docs/ops/` 文件与代码同批入库，ledger 引用过 `scripts/ledger_row_gate.py --evidence`。
6. **装载纪律**（未来获批时）：停栈→快照→rotate→boot→三把尺（lineage/行为尺/行号尺）→观察窗；装载窗内不改阈值/资金/杠杆。

---

## 7. 待运营者拍板事项

1. **B1 范围**：确认"1a 扫描只读展示＋1b 验证时间线"作为第一批，1a 默认参数（top_n=24、60s、1h/4h、1 USDT 永续）。**建议：批准。**
2. **审计链补字段**：允许在 `DecisionContext` 增加 `trace_id`（新条目进入哈希、旧条目零影响）＋新增决策执行/结果回写调用（观测语义、fire-and-forget）。**建议：批准（1b 的前提）。**
3. **1a 输出是否接入交易判定**：`focused_allocation`/regime 是否消费扫描排名。**建议：B1 阶段不接入（默认 off），待回放报告出来后在 B5 单独拍板。**
4. **装载时机**：B1 代码可先入库不装载（与 r127/r126 同口径）；引擎启动与 B1 观测上岗等运营者对"恢复自动交易"点头后按装载纪律执行。**需明确。**
5. **纸面镜像**：是否把 sandbox 纸面镜像纳入 B1 末期（stretch）或推迟到 B2。**建议：B1 只做可行性 spike，实施放 B2。**

---

## 附录 A 可复用资产清单（B1 直接使用，不新造轮子）

- 事件与 trace：`kernel/event_id.py`（EventContext/EventIDGenerator）、`execution/agi_signal_guard.py::agi_order_context`、`core/event_store.py`（events jsonl）、`kernel/domain_events.py`（事件类型）。
- 观测库：`execution/order_attempt_tracker.py`（order_attempts，含迁移/静默纪律）、`execution/fill_quality_tracker.py`、`core/pipeline_latency`（信号链分段，`_pipe_ctx`）、`data/signal_flow_stats.json`。
- 行情：`core/okx_client.py`（限速/缓存/kline）、`services/market_data_service.py`、`core/okx_contract_derivatives.py`（r123 只读衍生面）。
- 分析：`analysis/trend_phase.py`（ADX/RSI 相位纯函数）、`services/market_regime_engine.py`（多因子 regime 模板）、`core/indicator_engine.py`（Wilder ADX/RSI/ATR 实现）。
- 展示：`dashboard/ops_routes.py`（漏斗面板 SQL 聚合）、`dashboard/execution_routes.py`（滑点/订单同步）、`dashboard/spot_routes.py`（r125 只读页签范式）、`dashboard/__init__.py` 注册范式。
- 审计链：`decision/intelligent_decision_engine.py`（哈希链/持久化/回写接口已存在）。

## 附录 B 只读证据索引（本计划引用的 2026-12-08 查询）

- 栈与持仓：`docs/ops/_r127_live_probe_20261208.txt`（无引擎进程；ETH 空 1.73＋外部 reduce-only 单；JCT 已不在场）。
- 停摆成因：`docs/ops/_stack_outage_20261207_1336.txt` §6（人为 hard-stop）。
- 回归/归因：`docs/ops/_regression_20261208_0914_chunked_final.txt`（8417P/3F，外来 +415＋#498）。
- 本计划新建的数据查询（可复现）：`order_attempts` 事件分布/18 层拒因、`orders.db` filled_quantity 计数、`trades` trace/signal 覆盖、`fill_quality` 行数、审计链条目字段与 `record_decision_*` 零调用（grep 全仓＋测试引用）、`agi_order_context` 透传 trace_id/signal_id。
