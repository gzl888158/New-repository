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
