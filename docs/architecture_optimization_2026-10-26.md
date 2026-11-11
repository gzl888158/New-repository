# 架构与功能模块深化分析（2026-10-26）

> 口径说明：冻结门禁口径 344 个生产文件 / 221,789 LOC（不含 dashboard、backtest、tests、scripts）；
> 本文分析口径额外纳入 dashboard 与 backtest，共 380 文件 / 234,618 LOC。

## 1. 规模与分布

| 目录 | LOC | 占比 | 说明 |
|---|---:|---:|---|
| core | 91,324 | 38.9% | 调度、客户端、AGI、订单条件单、资金管理 |
| strategies | 21,939 | 9.4% | 15+ 策略 |
| risk | 20,577 | 8.8% | 风控、自适应分配、对账 |
| execution | 20,134 | 8.6% | 订单执行、持久化、对账 |
| app | 13,060 | 5.6% | 自适应学习、交易管线 |
| dashboard | 12,829 | 5.5% | Web/API/路由 |
| analysis | 11,759 | 5.0% | 归因、因子 |
| services | 10,660 | 4.5% | 信号处理、恢复 |

单文件 Top：`scalping_strategy 3959`、`trend_strategy 3735`、`okx_client 3578`、`dashboard_engine 2953`、
`conditional_order_manager 2874`、`AGI/_diagnosis 2762`、`arbitrage_strategy 2692`。

**超长函数 113 个（≥150 行）**，Top：

| 行数 | 位置 | 风险 |
|---:|---|---|
| 1539 | `execution/order_executor/_executor.py::_execute_order_impl` | 下单主路径单体，任何改动都可能影响成交 |
| 1286 | `core/scheduler/_scheduler.py::__init__` | 装配逻辑巨型化，依赖注入不可测 |
| 1140 | `AGI/_diagnosis.py::_diagnose_strategy_metrics` | 新增诊断无法插拔 |
| 1067/997/894 | `dashboard/*_routes.py::register_routes` | 路由注册巨型函数 |
| 870 | `AGI/_offensive_allocation.py::_offensive_allocation_actions` | 进攻动作耦合 |
| 853/772 | `AGI/_config_init.py` 两个初始化 | 手写配置装配 |
| 805 | `execution/order_executor/_order_tracking.py::_track_active_orders` | 订单跟踪主循环 |

## 2. 模块耦合

跨模块 import 边（次数）：`dashboard → core 47`、`core → risk 37`、`execution → core 35`、
`core → utils 35`、`dashboard → configs 17`、`core → services 13`、`strategies → core 13`。

**双向依赖 11 对**（架构环）：`core ↔ risk (37/8)`、`core ↔ execution (12/35)`、`core ↔ utils (35/2)`、
`core ↔ services (13/8)`、`core ↔ monitoring (7/3)`、`core ↔ data (4/2)`、`app ↔ core`、`configs ↔ core` 等。

**分层倒挂**：展示层 `dashboard_engine`（2953 行）放在 `core/`；`core` 同时承担基础设施（okx_client、event_id）、
业务编排（scheduler）、AGI 决策、展示引擎四种角色，是最大的"上帝模块"。

**重复实现**：同名函数出现在 ≥3 个文件的共 65 组，其中值得合并的：
`snapshot_to_dict`（11 处）、`build_strategy_metrics`（11 处）、`to_dict`（23 处）、
`restore_persistent_state`（11 处）。`register_routes`（33 处）属 Flask 注册模式，保留。

## 3. 功能模块深化分析

### 3.1 调度层（core/scheduler，9 个 mixin）
- 优点：mixin 拆分已把 2000+ 行降到单文件 2018 行以内；循环注册有 `_task_infra` 统一。
- 问题：`__init__` 1286 行仍在做全部装配；mixin 之间通过 `self.*` 隐式共享状态，无显式契约。
- 方向：`SchedulerConfig`（dataclass）+ Builder 分段装配；mixin 依赖声明化（Protocol）。

### 3.2 执行层（execution/order_executor）
- 问题：`_execute_order_impl` 1539 行串联"校验→成本→风控→下单→回报"；任何新增校验都往这里塞。
- 方向：按阶段拆 `PreTradeChecks / RiskAdjudication / OrderSubmission / PostTrade` 四个协作对象，
  主函数收敛到 150 行内；配合 contract test（mock exchange）保证行为不变。

### 3.3 AGI 决策层（core/quant_agi_orchestrator，13 个 mixin）
- 现状：诊断 100+ 告警类型、13 文件约 10 万行级；`_diagnosis` 单文件 2762 行、单函数 1140 行。
- 已在本次会话补齐：动作效果闭环（credit assignment）、reconciliation 感知、异步非阻塞守卫。
- 问题：诊断维度全部硬编码在一个函数里；`_config_init` 两个 800 行级手写装配。
- 方向：诊断器注册表（`DiagnosticPlugin` 列表，每维度独立类/文件）；配置 schema 化（pydantic）；
  告警→动作映射表驱动（现在散落在 `_guard_actions`）。

### 3.4 风控层（risk）
- 问题：`dynamic_allocator` 2505 行；与 core 双向依赖（37/8）；`notebook_fallback` 8 处阻塞调用。
- 方向：`Allocator` 接口下沉到独立包，core 只依赖接口；风控只读 core 的数据结构（DTO），不反向 import。

### 3.5 数据与账本（data/core.models）
- 已发现：流水记币数、持仓记张数（ctVal）；exit_reason 曾 6/10 为 unknown（本轮已补 grid_layer_exit）；
  16:48 ARB orphaned_cleanup 6 笔说明账本-交易所漂移仍会发生。
- 方向：`contracts.py` 统一换算入口并强制调用；平仓链路统一携带 exit_reason；对账差异事件化（已有 `pnl_reconciliation` 表可复用）。

### 3.6 展示层（dashboard + core/dashboard_engine）
- 问题：`register_routes` 三个近千行函数；dashboard_engine 放在 core；SSE 每 3s 全量重算（已用 60s 缓存缓解）。
- 方向：dashboard_engine 迁入 dashboard 包；路由按资源拆路由模块；SSE 改为增量事件（只推变化字段）。

## 4. 优化项清单

### P0（正确性/风险优先）
| # | 项 | 证据 | 收益 | 风险 |
|---|---|---|---|---|
| P0-1 | 拆 `_execute_order_impl`（1539 行）为 4 阶段 | 单函数 1539 行 | 可测性、改动安全性 | 高，需 contract test 兜底 |
| P0-2 | 拆 `scheduler.__init__`（1286 行）为 Config Builder | 单函数 1286 行 | 装配可测、启动可观测 | 中 |
| P0-3 | AGI 诊断注册表化（`_diagnose_strategy_metrics` 1140 行） | 单函数 1140 行 | 新诊断可插拔 | 低-中（有 614 个 AGI 测试） |
| P0-4 | 消除 core↔risk、core↔execution 双向依赖 | 11 对循环依赖 | 解耦、可单测 | 中（import 图重构） |
| P0-5 | 统一合约面值换算入口（`contracts.py`） | 流水/持仓两套单位 | 归因/风控口径一致 | 低 |

### P1（质量/性能）
| # | 项 | 证据 | 收益 | 风险 |
|---|---|---|---|---|
| P1-1 | 异步阻塞存量 153 处分批迁移 | blocking_rest_baseline 41 文件 | 事件循环延迟、DB 超时 | 低-中，按周期循环优先 |
| P1-2 | 合并 11 处 `snapshot_to_dict` / 11 处 `build_strategy_metrics` | 重复实现 | 减少 2 份逻辑漂移 | 低 |
| P1-3 | dashboard_engine 迁出 core | 分层倒挂 | 核心包减重 2953 行 | 中（import 面广） |
| P1-4 | 单文件 >2000 行策略拆分（scalping/trend/arbitrage） | 3 个文件 >2600 行 | 策略可维护 | 中，策略回归覆盖需补 |
| P1-5 | exit_reason 全链路 + 平仓原因统计看板 | 6/10 unknown（已修 grid 部分） | 归因可信度 | 低 |
| P1-6 | 对账漂移事件化（orphaned_cleanup 6 笔） | 16:48 事件 | 账本可信 | 低 |

### P2（长期）
| # | 项 | 收益 |
|---|---|---|
| P2-1 | AGI 配置 schema 化（替代 2 个 800 行手写装配） | 配置可校验、可热更 |
| P2-2 | 路由按资源拆分 + SSE 增量推送 | dashboard CPU 与延迟 |
| P2-3 | 复杂度门禁升级：加入 fan-in/out、循环依赖数指标 | 阻止架构继续腐化 |
| P2-4 | 执行链路 contract test（mock exchange 全流程） | 高风险重构的前置条件 |

### 不建议做
- 全量重写或微服务化：团队与资金规模不匹配，收益低于迁移风险。
- 盲目加抽象层：当前问题是巨型函数与循环依赖，不是抽象不足。

## 5. 建议路线图

1. **第 1 批（本周）**：P0-5、P1-2、P1-5、P1-6 —— 全部低风险、可独立验证。
2. **第 2 批**：P0-3（诊断注册表）→ P0-4（解耦）—— 借 614 个 AGI 测试兜底。
3. **第 3 批**：P2-4（contract test）→ P0-1（拆执行主函数）→ P0-2（拆调度装配）。
4. **第 4 批**：P1-1 异步阻塞按 41 个文件分批迁移，每批刷新守卫基线。
5. **持续**：P1-3、P1-4、P2-1～P2-3 按迭代穿插。

> 约束提醒：生产 LOC 冻结（净增长 ≤0），以上拆分类改动均为"移动而非新增"，可保持零增长；
> 需要新增文件时用删除等价冗余行数腾挪，或按政策 `--update` 留痕。

## 6. 进度记录（截至 2026-10-29）

| 项 | 状态 | 证据 |
|---|---|---|
| P0-5 合约换算入口 | ✅ | `kernel/contracts.py` + `tests/unit/test_kernel_contracts.py` |
| P1-2 重复实现合并 | ✅ | `snapshot_to_dict`/`build_strategy_metrics` 仅存于 `_serialization.py` |
| P1-5 exit_reason 全链路 | ✅ | `tests/unit/test_exit_reason_attribution.py` |
| P0-3 AGI 诊断注册表 | ✅ | `_diagnostic_plugins.py`；`_diagnosis.py` 521 行 |
| P0-4 依赖解耦 | ✅ | 反向边 45 → 0（见 `dependency_decoupling_plan.md`） |
| P2-1 AGI 配置 schema 化 | ✅ | `_config_schema.py`（103 模型/535 字段）；`_config_init.py` 2030 → 449 行 |
| P2-4 执行链路 contract test | ✅ | `tests/integration/test_executor_contract.py` 8 例（下单/幂等/风控/减仓/成交终态/挂单存活/撤单/超时） |
| P0-1 拆 `_execute_order_impl` | ✅ | 1539 → 8 行四阶段调度器（`_prelude`→`_run_pretrade_checks`→`_run_risk_adjudication`→`_run_post_risk_prechecks`→`_submit_and_finalize`） |
| P0-2 拆 scheduler `__init__` | ✅ | 1286 → 8 行，装配拆入 20+ 个 `_init_*` 段 |
| P1-1 异步阻塞迁移 | ✅ | `blocking_rest_guard` 存量 0（基线 0） |
| P2-3 门禁升级 | ✅ | `scripts/architecture_metrics.py`：包级环 / fan-out 冻结 / fan-in 报告；已入 CI |
| P2-3 持续项：包级环清零 | ✅ | 9 → 0：`trade_journal`→data、`strategy_audit`/`apm_monitor`/`numeric`→kernel、`alert_registry`→monitoring、`config_consistency_guard`→configs、`paper_trading_bridge`→sandbox、`strategy_enterprise`/`state_persistence`→strategies；kernel fan-out=0。新增 fan-out 全部指向下层（analysis→data/kernel、app→kernel/strategies、eval→data/kernel/monitoring、services→kernel、strategies→kernel），已 `--update` 留痕；复杂度 LOC 218916→218951（+35：5 个兼容 shim + `kernel/numeric` 下沉），文件 393→399；同批修正搬迁副作用：`core/strategy_loader` 自动发现会把 `strategies/state_persistence.py` 里的基类 `PersistentStrategy` 误注册成策略 `persistent`（每分钟 `not registered` ERROR），现基类标记类不再参与发现（`_is_strategy_class` 排除自身与基类标记名），生产 LOC 不变 |
| P2-2 路由拆分 + SSE 增量推送 | ✅ | 35 个资源路由模块已拆；SSE 首帧全量 + 后续仅推变化顶层字段（`_diff_dashboard_snapshot`），前端按字段合并；`tests/unit/test_dashboard_sse_delta.py` 4 例 |
| P1-3 `dashboard_engine` 迁出 core | ✅ | `dashboard/engine.py`（2953 行）；`core/dashboard_engine.py` 仅留 re-export shim；生产 LOC 221259 → 218315，超长函数 77 → 75 |
| P1-4 策略文件拆分 | ✅ | arbitrage 2692 → 109 + 6 mixin；trend 3735 → 46 + 7 mixin（`strategies/trend/`）；scalping 3959 → 46 + 9 mixin（`strategies/scalping/`），方法体原样迁移。复杂度基线 `--update`：LOC 218483→218916（+433 为 16 个模块的头/导入），文件 375→393，超长函数 75 不变（`__init__` 184/181、`_generate_signal` 370、`_generate_trend_signal` 305、`_analyze_period_with_indicators` 160 随迁移落位，未加长） |
| P1-6 对账漂移事件化 | ✅ | `_cleanup_orphaned_position` 清理孤儿持仓（账本 open 记录 / `trade_journal`）时发布 `EventType.RISK_EVENT`，载荷 `risk_type="reconciliation_drift"`、`source="position_orphan_cleanup"`、`cleaned_record_ids`、`trade_journal_cleaned`、`exit_reason="orphaned_cleanup"`，经 `_publish_event` → `LocalEventBus` → `EventStore` JSONL 落盘，供事件溯源与漂移统计；不写 `pnl_reconciliation`（避免污染账户级 baseline）。`tests/unit/test_reconciliation_drift_events.py` 3 例（完整漂移 / 无漂移不发事件 / 仅 journal 清理）。复杂度基线 `--update` 留痕：LOC 218951→218970（+19，均为采集与发布逻辑），`_position_eviction.py` 625→644 行 |
| 交易链路 O1 成本口径差异化 | ✅ | `TradeCostAnalyzer.should_open_position(is_maker=True)`：post_only 按 maker 费率 + 半额滑点，盈利门槛 1.5→1.2（`MAKER_MIN_PROFIT_MULTIPLIER`），检查1/2 统一用该门槛；`_check_trade_cost` 以 `_determine_order_type` 解析出的订单类型传 `is_maker`，使 grid 的 post_only 不再被 taker 成本误杀。历史 3 天 288 条被拦单 profit/cost 中位 0.518、p75 0.749，新门槛约为旧门槛 0.442 倍 |
| 交易链路 O2 幽灵判定挂单过滤 | ✅ | `_ghost_cleanup.py`（自 `_reconciliation` 拆出）：判 `ghost_close` 前拉取 `orders-pending`（ordId/clOrdId），仍有活动挂单的 open 记录跳过；`_reconcile_positions` 206→约 106 行 |
| 交易链路 O3 平单账单前置回填 | ✅ | `_ghost_bill_backfill.py`：判 `ghost_close` 前匹配近期平仓账单（`kernel/pnl_bill_matching` 同口径、120s 缓存 + earliest_ts 限窗、账单消费去重），命中直接写真实 `pnl/fees/close_time` 并标 `recovered_close`，未命中才落 `pnl=0` 交 PnLReconciler 兜底；`risk/pnl_bill_matching.py` 下沉为 `kernel/pnl_bill_matching.py`（消除 `execution → risk` 反向依赖）。复杂度基线 `--update` 留痕：LOC 219009→219099（+90：新增 mixin 模块 100 行，`_ghost_cleanup.py` 120→92 行），文件 400→401，超长函数 74 不变 |
| P0-4 第3步 编排层迁出 | ✅ | `orchestration/`：`core/scheduler`（11 文件）+ `core/quant_agi_orchestrator`（17 文件）整体迁出，63 个 .py 的 import 路径一次性切换（生产 9 / 测试 54），不保留 re-export shim 以维持包级环=0（`core` 不再依赖 `orchestration`）。`complexity_freeze.PRODUCTION_DIRS` 增加 `orchestration` 保证统计口径不缩水。基线 `--update` 留痕：文件 402→403、LOC 219258→219259（+1 仅 `orchestration/__init__.py`），超长函数 74 不变；架构基线 `orchestration` fan-out=15 / fan-in=1（顶层编排层）、`live` 依赖由 `core.scheduler` 改为 `orchestration`。全量回归 4757 passed，四门禁 PASS |
| 交易链路 O4a post_only 秒撤重挂 | ✅ | `_post_only_requote.py`：post_only 入场单被交易所秒撤（穿价，存活 <10s）时，用 fresh ticker 重报触价重挂 1 次；每信号限 1 次（`_o4_replaced` 标记防循环）+ 每 symbol 30s 冷却防 churn；平仓单/非 post_only/state=failed/超长存活均跳过；重挂失败回退原 cancelled 处理。近 3 天 grid 35 条秒撤单（SUI/XRP/ARB）将被挽回。复杂度基线 `--update` 留痕：LOC 219099→219258（+159：新增 mixin 约 145 行 + 接线 14 行），文件 401→402，超长函数 74 不变 |
| 交易链路 O4b live post_only 贴触价 amend | ✅ | `OKXClient.amend_order`（POST /api/v5/trade/amend-order，仅对 live 单有效、保持 ordId 不变）+ `_post_only_requote.py::_try_amend_post_only_to_touch`：入场 post_only 挂单未超时且 state=live 时取 fresh ticker，穿越按 `requote_post_only` 价、未穿越贴触价（long→bid / short→ask），触价未漂移不动；仅入场单（跳过 pending_tier / reduce_only / 平仓信号），存活 ≥5s（AMEND_MIN_AGE_SEC）+ 每 symbol 10s 冷却（AMEND_COOLDOWN_SEC）防 churn/限流；amend 被拒（如订单已终态 51400）静默回退，交 O4a 秒撤重挂与超时撤单兜底。已取消订单无法 amend，故 O4b 落地为「撤单发生前的价格跟随」，O4a 保留为秒撤后兜底。复杂度基线 `--update` 留痕：LOC 219259→219349（+90：amend_order +19 / `_post_only_requote.py` 150→220 / `_order_tracking.py` +1），文件 403 不变，超长函数 74 不变（`_track_active_orders` 811→812）。全量回归 4764 passed（新增 O4b 定向 7 例），四门禁 PASS |
| 交易链路 O4c 秒撤重挂计数放宽 | ✅ | `_post_only_requote.py`：O4a 每信号重挂上限 1→3 次（`_o4_replaced` 布尔标记改 `_o4_replace_count` 计数，新增 `MAX_REPLACE_PER_SIGNAL=3`），每 symbol 30s 冷却保留防 churn。动因：2026-11-02 实盘 SUI grid 3 笔 post_only 全部秒撤（含 O4a 重挂），震荡市连续穿价时 1 次重挂不足以等到扫单间隙。复杂度基线 `--update` 留痕：LOC 219349→219352（+3），文件 403、超长函数 74 不变。全量回归 4765 passed，四门禁 PASS |
| 稳定性 黑窗关闭杀引擎根治 | ✅ | 根因（watchdog 日志铁证，2026-11-02 三连崩 + 10-30 同日 31 崩，exit_code=3221225786 STATUS_CONTROL_C_EXIT）：watchdog 用控制台子系统 `python.exe` spawn main.py 且未加 `CREATE_NO_WINDOW`，pythonw 父进程下 Windows 强制为每个新引擎分配黑色控制台窗口，用户关窗即硬杀引擎（stderr 无异常），watchdog 30s 拉起 → 新窗 → 再关，形成崩溃循环。修复：`watchdog.py` spawn 加 `CREATE_NO_WINDOW`（引擎不再有窗口可关，代价 CTRL_BREAK 不可投递自动回退 terminate()，与 stop.py 的 Stop-Process 行为一致无回归）；`main.py` 补注册 `SIGBREAK` → 优雅停机。配套清理：删除启动文件夹坏 bat（`cd %~dp0` 指向 Startup 目录致相对路径必败 + cmd /k 常挂 3 窗）、`OKX_DailyCheck` 任务执行体改 pythonw.exe 无窗口。复杂度基线 `--update` 留痕：LOC 219352→219360（+8），文件 403、超长函数 74 不变。全量回归 4765 passed，四门禁 PASS |
| 交易链路 O5 信号深化（方向偏置+质量门自适应） | ✅ | 动因：2026-11-02 市场低波上行 drift 贴区间上沿，grid 空单 post_only 被上涨扫单秒撤（当日 3/3 全灭），且质量门拒单集中。`_grid_strategy.py`：原趋势偏置只对 bias=-1 生效（非对称），O5a 对称化——强上涨（EMA20>EMA50 1H、strength>0.015）买侧 `-directional_bias_relief`(0.03) 顺势放宽、做空溢价 `+directional_bias_penalty`(0.10) 抑制逆势空单；O5b 资本层放松量 `_get_signal_relaxation()` 对称接入买侧（原仅卖侧）并加 `buy_threshold_floor`(0.30) 下限保护。内联阈值逻辑抽取为 `_effective_buy_threshold`/`_effective_sell_threshold`（既有 bias=-1 行为逐字保留，bias 过期 fail-closed 不加减）。config.yaml grid 段新增 5 键。定向 10 例+grid 套件 110/110，复杂度基线 `--update` 留痕：LOC 219360→219394（+34），`__init__` 299→305、`_grid_strategy.py` 1183→1217。全量回归 4775 passed，四门禁 PASS |

> P2-3 历史上冻结的 9 个包级环（core↔analysis/app/configs/eval/kernel/sandbox/services/utils、
> kernel↔utils）已全部消除（2026-10-29）：底层模块按其归属下沉后，反向边归零，kernel 成为纯底层
> （fan-out=0）；门禁基线已刷新为「环=0」，后续任何新增环都会直接失败。
