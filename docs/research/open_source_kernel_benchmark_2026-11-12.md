# 开源量化交易内核调研 与 okx_quant_trading 内核对比

- 调研日期：2026-11-12
- 范围：只做调研与文档，不修改交易系统代码、不改配置、不重启服务。
- 本地对象：`E:\新建文件夹\okx_quant_trading`（单机 Windows、单账户、OKX 现货 + USDT 永续）
- 标注约定：
  - 【事实】：有代码、官方文档或仓库发行记录可直接佐证。
  - 【推断】：基于代码结构与通用工程经验作出的判断，未做运行时验证。
  - 【不确定】：拿不准，需人工复核；不用于支撑结论。

---

## 0. 结论先行

1. **本地系统的执行层与风控层，成熟度已超过绝大多数开源交易框架**（幂等键 + 死信队列 + 令牌桶 + 429 动态退避 + 订单状态机 + 持久化 KillSwitch + 配置写入网关/回滚）。这些不是本次要补的短板，改造时不要顺手拆掉。
2. **最大的真实差距只有一条：回测与实盘没有共用同一份策略决策代码**。`backtest/backtest_engine.py` 自述「真实策略模块依赖完整运行时上下文……无法在回测环境中直接复用，因此保留简化的均线交叉策略作为默认实现」【事实】。后果是：参数寻优、A/B 测试、策略上线门禁的结论，与实盘跑的逻辑不是同一套，存在系统性偏差。
3. 第二类差距是**执行路径上的「结果未知」兜底**与**状态源单一化**：网络超时/回执丢失后，是「先查后重试」还是「直接重试」，决定了会不会重复成交；订单状态目前由 executor 的内部字典与 `OrderStateMachine` 双轨维护。
4. 第三类差距是**事件总线缺少慢订阅者隔离**：`LocalEventBus.publish` 串行 `await` 每个 handler，发布方在订单热路径上，一个慢订阅者即可拉长下单延迟。
5. 其余维度（数据可靠性、可观测性、配置版本化、测试规模）本地并不落后；NautilusTrader 的 Rust 内核、LEAN 的 Alpha/Portfolio/Risk 三段式、Hummingbot 的连接器生态，**不适合本项目照搬**（理由见第 5 节）。
6. `backtrader` 已停止维护（PyPI 最后发布 2023-04-19），只能作为历史参考，不能当标杆。

---

## 1. 调研对象与活跃度基线

| 项目 | 仓库 | 定位 | 活跃度/版本（调研日事实） | 对本项目的参考价值 |
|---|---|---|---|---|
| freqtrade | https://github.com/freqtrade/freqtrade | 加密货币中低频策略机器人：策略 / 回测 / 超参优化 / 模拟盘一体 | PyPI 2026.1（2026-01-31）发布；文档提到 2026.8 仍在月度迭代；PyPI 页面显示约 5.2 万 star【事实】 | 高：策略接口「一份代码跑回测与实盘」的设计 |
| Hummingbot | https://github.com/hummingbot/hummingbot | 做市/套利机器人，连接器生态 + 订单跟踪 + 脚本策略 | v2.17.0（2026-09-22）【事实】 | 中高：连接器抽象、订单跟踪、预算检查 |
| NautilusTrader | https://github.com/nautechsystems/nautilus_trader | Rust 内核 + Python 接口的事件驱动交易平台，强调回测/实盘一致性 | v1.231.0；2.0.0rc8 需 Python 3.13/3.14【事实】 | 高：消息总线、订单状态机、determinism 思路；实现语言不适合照搬 |
| vn.py (VeighNa) | https://github.com/vnpy/vnpy | 国内期货/证券/加密通用框架：事件引擎 + gateway + 应用模块 | vnpy_ctp 于 2026-03-29 发布【事实】 | 中：gateway 抽象与事件引擎的极简范式 |
| QuantConnect LEAN | https://github.com/QuantConnect/Lean | C# 内核的开源回测/实盘引擎，插件化数据源、交易处理、风险模型 | 官方文档在维护（C# 内核，Python 3.11 可写算法）【事实】 | 高：插件化边界与回测/实盘切换方式 |
| Jesse | https://github.com/jesse-ai/jesse | Python 加密策略研究/回测/实盘 | 文档持续更新，支持多交易所与实盘面板【事实】；许可证与实盘是否有商业限制【不确定】 | 中：策略写法的可读性与回测一致性 |
| OctoBot | https://github.com/Drakkar-Software/OctoBot | 模块化（tentacles）加密机器人：evaluator → strategy → trading mode 三层 | 官方文档在维护【事实】 | 中低：评估器组合的组织方式 |
| passivbot | https://github.com/enarjord/passivbot | 网格/追踪网格 + 演化优化器，多交易所（含 OKX） | 稳定版 v8.1.0，v8 为破坏性配置变更【事实】 | 中：参数优化工程化；资金模型不适合本项目 |
| backtrader | https://github.com/mementum/backtrader | 经典 Python 回测框架 | PyPI 最后发布 1.9.78.123（2023-04-19），社区公认停止维护【事实】 | 低：仅作历史参考，不作为标杆 |
| ccxt | https://github.com/ccxt/ccxt | 100+ 交易所统一 API 层 | 4.5.62（2026-06-29）【事实】 | 中：限流器设计（漏桶/滚动窗口）可对照 |

> 说明：本项目未使用 ccxt，自研 `core/okx_client.py`【事实】。因此 ccxt 只作「限流/统一接口」的对照物，不构成迁移建议。

---

## 2. 各项目内核架构要点

### 2.1 freqtrade

- **主循环**：`freqtrade trade` 进入固定节流的轮询循环（`internals.process_throttle_secs`，默认数秒），每轮拉取持仓、计算指标、跑策略回调、处理出场【事实，官方文档 bot-basics】。
- **策略契约**：策略是一个 `IStrategy` 子类，实现 `populate_indicators` / `populate_entry_trend` / `populate_exit_trend` 等回调；**回测与实盘调用同一套回调**，差别只在数据来源与撮合器【事实，官方文档 + 策略迁移文档】。
- **优化**：`hyperopt` 以多进程重复回测搜索参数空间（entry/exit/ROI/stoploss/trailing 各为一个 space）【事实，官方文档】。
- **风控组织**：以「protections」声明式组合（如 StoplossGuard、MaxDrawdown、CooldownPeriod、LowProfitPairs），本质是「对交易对加锁一段时间」【推断，基于其 protections 文档的公开描述】。
- **持久化**：SQLAlchemy + SQLite/Postgres 存 trades；dry-run 与实盘共用同一持久化模型【推断】。
- **对本项目的启示**：它的内核复杂度远低于本项目，但「同一策略代码跑两边」这一点做得比本项目彻底。

### 2.2 Hummingbot

- **连接器（Connector）**：每个交易所实现统一的 `ConnectorBase` 子类（下单、撤单、订单跟踪、余额、行情订阅），新增交易所只加一个连接器【事实，官方架构文档】。
- **订单跟踪**：`OrderTracker` 维护 in-flight 订单，配合 WS 私有流更新；对账与「订单丢失（lost）」有专门状态【事实，公开源码结构】。
- **预算/风控**：`BudgetChecker` 在下单前检查余额与可用额度【事实】。
- **策略形态**：早期为 `StrategyBase` 脚本策略，新版本引入 self-executing 的 Position Executor（Triple Barrier）组件，现货与永续共用【事实，1.17.0 release notes】。
- **对本项目的启示**：连接器层「统一错误语义 + in-flight 订单视图」值得对照；其做市/库存管理模型与本项目趋势策略目标不一致。

### 2.3 NautilusTrader

- **内核**：Rust 实现的确定性事件驱动引擎（MessageBus、Cache、Portfolio、ExecutionEngine、RiskEngine），Python 侧只做策略编排【事实，PyPI 描述为 "Rust-native ... deterministic event-driven architecture"】。
- **订单状态机**：订单状态迁移由内核裁决，非法迁移被拒绝并记录；订单事件可回放【事实，公开文档与源码结构】。
- **回测/实盘一致性**：同一 Strategy/Actor 代码，回测时替换为模拟 venue（撮合、手续费、延迟可配），实盘时接真实 adapter【事实，官网 "Run nanosecond-resolution, event-driven simulations"】。
- **数据**：以 Parquet 数据目录（`ParquetDataCatalog`）组织历史数据，回测可精确重放【推断，基于其文档描述】。
- **对本项目的启示**：「同一引擎跑两边 + 事件可回放」是方向；「用 Rust 重写内核」不是。

### 2.4 vn.py（VeighNa）

- **EventEngine**：单线程事件队列 + 定时器，所有策略回调在该线程顺序执行；行情/交易 API 各自线程把事件投递进队列【事实，社区文档对该线程模型的说明】。
- **MainEngine + Gateway**：gateway 统一 `connect / subscribe / send_order / cancel_order / query_*`，上层应用（CTA、组合、价差等）以插件方式 `add_app` 装配【事实，官方文档】。
- **对本项目的启示**：这是「最轻的事件驱动骨架」，说明事件总线本身不需要复杂中间件；但它的撮合/风控能力弱于本项目，不宜反向对标。

### 2.5 QuantConnect LEAN

- **可替换边界**：`IDataFeed`（回测读文件 / 实盘接流）、`ITransactionHandler`（回测撮合 / 实盘下单）、风险模型、执行模型均为插件【事实，官方 getting-started 与 LEAN 插件化说明】。
- **算法框架**：Alpha（信号）→ Portfolio Construction（目标仓位）→ Risk Management（风险模型可链式组合）→ Execution（执行模型）【事实，官方文档】。
- **对本项目的启示**：「可替换边界」的划分方式值得学；四段式框架对本项目偏重，且本地已有 `portfolio_optimizer` / `risk_budget_engine`，整体替换不划算。

### 2.6 Jesse

- 策略以 `should_long / should_short / filters` 等钩子表达，回测与实盘使用同一策略类，回测函数可作纯函数调用（便于并行）【事实，官方文档】。
- 提供指标库、Monte Carlo / 显著性检验等研究工具【事实，官方文档首页】。
- 【不确定】其许可证与实盘能力是否存在商业限制，落地前需核实。

### 2.7 OctoBot

- 三层：Evaluator（把各类数据压到 -1..+1 的评分）→ Strategy（组合评分）→ Trading Mode（决定下单节奏）【事实，官方文档】。
- 以「tentacles」包做插件分发，可独立启停【事实】。
- 对本项目的启示：本项目 `decision/` 下的 Ensemble/ConfidenceCalibrator 已是同类思路且更重，不建议引入第二套评分框架。

### 2.8 passivbot

- 网格/追踪网格 + 演化算法优化器，支持 OKX 等多家交易所；v8 重构了配置与策略语义【事实】。
- 资金模型偏「持续加仓摊平」，与本项目「确认趋势后在高低位开仓、避免频繁交易」的偏好冲突【事实：用户策略偏好 + 其公开策略描述】。
- 对本项目的启示：只借鉴「优化器与回测流水线的工程化」，不借鉴资金模型。

### 2.9 backtrader / ccxt

- backtrader：`Cerebro` + `Strategy` + `Broker` 模拟器，设计经典，但 2023 年后无发布，issue 无人处理【事实】。**不作为标杆**。
- ccxt：统一 API + 内建限流（`enableRateLimit`、漏桶/滚动窗口、`rateLimit` 毫秒间隔）【事实，官方文档/包说明】。本项目自研客户端已实现令牌桶 + 429 分级退避 + 多密钥池 + 代理池，**无需迁移**。

---

## 3. 本地内核现状（事实清单）

| 能力 | 本地实现 | 证据 |
|---|---|---|
| 事件总线 | `LocalEventBus`：进程内订阅表，`publish` 串行 await 每个 handler；`publish_sync` 拒绝协程 handler；失败仅记日志 | [unified_layer.py](file:///e:/新建文件夹/okx_quant_trading/kernel/unified_layer.py#L463-L529) |
| 事件溯源 | `EventStore`：append-only JSONL，全局 `seq`、`event_id` 幂等去重、sha256 哈希链、按天滚动、保留期清理 | [event_store.py](file:///e:/新建文件夹/okx_quant_trading/core/event_store.py#L49-L101) |
| 事件重放/对账 | `EventReplayer`：重建订单生命周期，识别 `orphan_placed_no_fill` 等异常 | [event_replay.py](file:///e:/新建文件夹/okx_quant_trading/core/event_replay.py#L59-L193) |
| 领域事件 | 强类型 dataclass 事件 + 工厂（24 类） | [domain_events.py](file:///e:/新建文件夹/okx_quant_trading/kernel/domain_events.py) |
| 订单状态机 | 9 状态 + 迁移表 + 终态/活跃态 + 副作用声明 + fail-closed 抛错 | [order_state_machine.py](file:///e:/新建文件夹/okx_quant_trading/kernel/order_state_machine.py#L93-L271) |
| 状态机接入面 | 仅 `OrderLifecycleManager` 持有状态机实例；executor 内部另有 `order_info["status"]` 字符串与 OKX `state`（`live/partially_filled/filled/canceled/failed/mmp_canceled`） | [order_lifecycle_manager.py](file:///e:/新建文件夹/okx_quant_trading/execution/order_lifecycle_manager.py#L25-L50)、[order_tracking.py](file:///e:/新建文件夹/okx_quant_trading/execution/order_executor/_order_tracking.py#L94-L117) |
| 订单跟踪 | 双路径：私有 WS `orders` 频道回调 + REST 轮询 `get_order`（`asyncio.to_thread`，逐单） | [okx_client.py](file:///e:/新建文件夹/okx_quant_trading/core/okx_client.py#L2704-L2720)、[order_tracking.py](file:///e:/新建文件夹/okx_quant_trading/execution/order_executor/_order_tracking.py#L94-L105) |
| 幂等 | 意图键（strategy:symbol:side:type:qty:60s 桶，可 SQLite 持久化）+ clOrdId（纯字母数字 ≤32 位，含毫秒）+ 进程内 clOrdId 缓存（1000/1h） | [order_intent.py](file:///e:/新建文件夹/okx_quant_trading/execution/order_intent.py)、[_idempotency.py](file:///e:/新建文件夹/okx_quant_trading/execution/order_executor/_idempotency.py#L12-L75) |
| 限流/重试 | 令牌桶（订单队列）+ 全局 REST 频率窗口 + 并发信号量 + 429 分级退避(10/30/60s) + tenacity 指数重试 + 多密钥/代理池 | [order_queue.py](file:///e:/新建文件夹/okx_quant_trading/execution/order_queue.py#L11-L37)、[okx_client.py](file:///e:/新建文件夹/okx_quant_trading/core/okx_client.py#L595-L700) |
| 死信 | 内存 + JSON 文件持久化，重启保留失败订单 | [order_queue.py](file:///e:/新建文件夹/okx_quant_trading/execution/order_queue.py#L56-L64) |
| 盘口相关执行保护 | 陈旧信号价格漂移重验、post_only 穿越检测与重挂 | [pretrade_guard.py](file:///e:/新建文件夹/okx_quant_trading/execution/pretrade_guard.py) |
| 风控分层 | `RiskGate`：PreTrade / InTrade / Position / Daily / EmergencyCircuitBreaker + 独立 `risk/`（global、correlation、black_swan、kill_switch） | [risk_gate.py](file:///e:/新建文件夹/okx_quant_trading/core/risk_gate.py#L35-L99)、[kill_switch.py](file:///e:/新建文件夹/okx_quant_trading/core/kill_switch.py) |
| 数据质量 | Tick 数值/价格突变/延迟/K 线缺口校验（`max_kline_gap_intervals`） | [market_data_service.py](file:///e:/新建文件夹/okx_quant_trading/services/market_data_service.py#L15-L80) |
| 可观测性 | Prometheus/JSON 指标、健康评分、多通道告警（含去重/熔断）、8 类 JSONL 日志、执行 SLA P50/P95/P99 | [metrics_collector.py](file:///e:/新建文件夹/okx_quant_trading/monitoring/metrics_collector.py)、[execution_monitor.py](file:///e:/新建文件夹/okx_quant_trading/execution/execution_monitor.py#L64-L100) |
| 配置管理 | Pydantic 单入口校验 + `config_versions/` YAML 快照 + 参数写入网关 + 回滚守卫 | [settings.py](file:///e:/新建文件夹/okx_quant_trading/configs/settings.py)、[parameter_write_gateway.py](file:///e:/新建文件夹/okx_quant_trading/core/parameter_write_gateway.py) |
| 策略装配 | 包扫描 + 接口契约校验 + 依赖解析 + 工厂 + 磁盘缓存 | [strategy_loader.py](file:///e:/新建文件夹/okx_quant_trading/core/strategy_loader.py) |
| 回测 | `BacktestEngine`：`run_*_with_candles` 按策略分别实现；默认实现为简化均线交叉，**不复用实盘策略类**（代码内注释明确说明） | [backtest_engine.py](file:///e:/新建文件夹/okx_quant_trading/backtest/backtest_engine.py#L221-L250) |
| 测试 | 269 个 `test_*.py`，分 unit/integration/stress/perf，含 replay harness、失败场景、真实 K 线校验 | `tests/` 目录【事实】 |

---

## 4. 逐维度对比

评分口径：**值得补**＝收益明显且风险/成本可接受；**部分补**＝只取思路；**不补**＝收益不足或与现状冲突。

### 4.1 事件驱动内核与消息总线

| | 内容 |
|---|---|
| 对方 | NautilusTrader：Rust MessageBus + Cache + Engine 分层，事件顺序确定、可回放。vn.py：单线程 EventEngine + 队列，极简。freqtrade：**没有消息总线**，就是固定节流轮询循环。LEAN：插件化组件通过引擎内部事件流串联。 |
| 我们 | asyncio 多任务 + scheduler 周期循环（多个 `*_loop` 协程）+ `LocalEventBus` 进程内扇出 + 可选 `EventStore` 落盘。策略是「拉取行情缓存」而非「被动收事件」。 |
| 差距 | ① `publish` 串行 `await` handler，慢订阅者会阻塞发布方；② 无有界队列/背压/死信/优先级；③ 无「同一事件多消费者互不影响」的隔离。 |
| 判断 | **部分补**。总线本身不需要中间件（vn.py/freqtrade 证明），但**慢订阅者隔离**是实打实的延迟风险，值得做（见清单 P2-5）。不要引入 Redis/Kafka/多进程总线。 |

### 4.2 模块边界与插件化

| | 内容 |
|---|---|
| 对方 | LEAN 用可替换接口（IDataFeed/ITransactionHandler/RiskModel/ExecutionModel）切回测与实盘。Hummingbot 每个交易所一个 Connector。OctoBot 用 tentacles 包启停。vn.py 用 `add_app` 装应用。 |
| 我们 | `core/strategy_loader.py` 已实现包扫描、接口契约校验、依赖解析、工厂、磁盘缓存；`core/di_container.py` 提供容器；`core/*.py` 大量是 `kernel/` 的转发壳（如 [order_state_machine.py](file:///e:/新建文件夹/okx_quant_trading/core/order_state_machine.py) 仅 6 行 shim），说明已有解耦动作。 |
| 差距 | 策略可插拔做得不错；但**「数据源/撮合器/账户」不是可替换边界**——回测想复用实盘策略时无插槽可换，这是 4.5 节差距的根因。 |
| 判断 | **值得补**，但方式是「给策略层加纯决策接口 + 给回测加行情/撮合适配」，不是重构整个 DI。 |

### 4.3 订单生命周期状态机

| | 内容 |
|---|---|
| 对方 | Nautilus：内核裁决迁移，非法迁移拒绝并留痕，订单事件可溯源。Hummingbot：`OrderTracker` 维护 in-flight，含 lost/unknown 兜底。 |
| 我们 | 状态机（QUEUED→VALIDATION→EXECUTING→PENDING→PARTIALLY_FILLED→FILLED/CANCELLED/FAILED/TIMEOUT）已是单一规则源并有单测（[test_order_state_machine.py](file:///e:/新建文件夹/okx_quant_trading/tests/unit/test_order_state_machine.py)）。**但**：executor 的执行细节仍以 `order_info["status"]` 字符串 + OKX 原始 `state` 为准，状态机只在 `update_status` 处被动同步。 |
| 差距 | ① 双状态源：字符串状态与枚举状态可能不一致；② 无 `UNKNOWN`/`EXPIRED` 状态，交易所回 `order does not exist` 时只能落 `FAILED`/`CANCELLED`，语义丢失；③ `PARTIALLY_FILLED --CANCEL--> CANCELLED` 合法，但终态没带「已成交数量」，若下游只看终态会丢部分成交信息【推断，需结合 `accFillSz` 处理核验】。 |
| 判断 | **值得补（部分）**：状态写入收敛 + 补 `filled_qty` 随终态落库。**不建议**改迁移表结构去对齐 Nautilus 的全部状态（OKX 侧语义对不上，收益低）。 |

### 4.4 执行层：重试、限流、幂等、滑点

| | 内容 |
|---|---|
| 对方 | ccxt：统一限流器（漏桶/滚动窗口，`rateLimit` 毫秒）。Hummingbot：BudgetChecker + 连接器内建错误分类。freqtrade：依赖 ccxt，本身无订单生命周期管理。 |
| 我们 | 令牌桶 + 全局频率窗口 + 并发信号量 + 429 分级退避 + 多密钥/代理池 + tenacity 重试 + 意图幂等 + clOrdId 幂等 + 死信队列 + post_only 穿越重挂 + 成交质量与滑点统计。**这一层明显强于对照对象**。 |
| 差距 | **「结果未知」分支不闭环**：HTTP 超时/连接中断时，请求可能已在交易所生效。当前靠重试 + clOrdId 去重，但 clOrdId 内含毫秒时间戳、缓存为进程内内存，重试路径未显式复用首次 clOrdId【事实：`_generate_idempotency_key` 默认 `time.time()`；缓存 `_sent_clordids` 为内存字典】。正确姿势是：超时后先 `get_order(clOrdId=...)` 查询，再决定「重发 / 补偿 / 放弃」。 |
| 判断 | **值得补**（高收益、小改动，但涉及核心下单路径，必须配故障注入验收）。滑点/冲击成本：现有 `cost_model.py` + `slippage_optimizer.py`，缺「下单前按盘口深度估算冲击」——P3。 |

### 4.5 风控层组织方式

| | 内容 |
|---|---|
| 对方 | LEAN：RiskManagementModel 可链式组合。freqtrade：protections 声明式（连亏/回撤/冷却 → 锁对）。 |
| 我们 | `RiskGate` 内 5 个检查器 + 独立 `risk/` 包（GlobalRiskControl、CorrelationRiskControl、BlackSwan、KillSwitch、RiskBudgetEngine）。功能覆盖度高于对照对象。 |
| 差距 | **组织方式**：检查器散落在调度器多个 mixin 中，顺序为硬编码调用，新增一条风控要改多处；缺少统一的「拦截原因码 + 命中率统计」出口（部分已有，但口径不统一）。 |
| 判断 | **部分补**：做「检查器注册表 + 显式顺序 + 统一结果结构」，**只搬家不改判定逻辑**。不做 LEAN 的四段式框架替换。 |

### 4.6 回测与实盘一致性

| | 内容 |
|---|---|
| 对方 | freqtrade：同一 `IStrategy` 回调跑回测与实盘。LEAN：同一算法代码，换 IDataFeed/ITransactionHandler。Nautilus：同一 Strategy，换模拟 venue。Jesse：同一策略类。 |
| 我们 | `BacktestEngine.run_with_candles` 明确写「真实策略模块……无法在回测环境中直接复用，因此保留简化的均线交叉策略作为默认实现」；`run_grid_with_candles` / `run_scalping_with_candles` 是各自复刻；仅 `compute_grid_trend_direction` 这类纯函数被回测复用【事实，[backtest_engine.py](file:///e:/新建文件夹/okx_quant_trading/backtest/backtest_engine.py#L23-L24)】。 |
| 差距 | **本质性差距**：回测结论 ≠ 实盘逻辑。`MiniBacktester` 的输入是 `add_trade()` 写入的已成交记录（`run_backtest` 只读 `_trade_history`），本质是「事后绩效统计 + 冻结」，不是同一份策略代码的事件回放【事实，[mini_backtester.py](file:///e:/新建文件夹/okx_quant_trading/kernel/mini_backtester.py#L180-L207)】。 |
| 判断 | **最值得补，优先级第一**。实现路径不是重写引擎，而是「抽纯决策核」：`输入(K线窗口, 指标, 持仓状态, 账户约束) → 输出(意图)`，实盘与回测都调它。本项目已有成功先例（`compute_grid_trend_direction` 同时被生产 `GridStrategy` 与回测调用），照此模式逐个策略推进即可，风险可控。 |

### 4.7 数据层：补齐、时间戳、存储

| | 内容 |
|---|---|
| 对方 | freqtrade：`download-data` 落 feather/json + `--timerange` 复现。LEAN：DataFeed + universe。Nautilus：Parquet 目录 + 精确时间戳。 |
| 我们 | WS 实时 + TTL 缓存 + Tick 持久化 + 数据质量校验（异常价/延迟/K 线缺口）+ SQLite WAL + 每日备份。历史 K 线靠 `fetch_historical_klines` 现场拉取。 |
| 差距 | ① 无「离线数据快照 + 缺口回填」的统一入口，回测不可精确复现；② 时间基准混用：事件/领域事件用本地 `datetime.now()`，交易所数据用毫秒时间戳【事实，[domain_events.py](file:///e:/新建文件夹/okx_quant_trading/kernel/domain_events.py#L41)、[event_store.py](file:///e:/新建文件夹/okx_quant_trading/core/event_store.py#L108)】。 |
| 判断 | **部分补**：离线快照 + 缺口回填（P3，低风险）；时间基准统一（P3，面广、需分批，不要一次改）。 |

### 4.8 可观测性

| | 内容 |
|---|---|
| 对方 | Hummingbot：结构化日志 + 状态命令。Nautilus：富事件日志 + 可回放。freqtrade：FreqUI 指标面板。 |
| 我们 | Prometheus/JSON 指标、健康评分、多通道告警（限流/去重/熔断）、8 类 JSONL 日志、执行 SLA 分位、EventStore 哈希链。**不弱于对照对象，部分更强**。 |
| 差距 | 三套数据源（metrics / event_store / logs）口径未打通，同一笔单在三个地方的关联依赖人工拼 `trace_id`。 |
| 判断 | **部分补**：把 `trace_id` 强制贯穿（P3，低收益但低风险）。不建议引入 ELK/Prometheus 服务端（单机）。 |

### 4.9 配置、参数与策略版本化

| | 内容 |
|---|---|
| 对方 | freqtrade：策略文件 + hyperopt JSON；LEAN：算法工程。多数项目**没有**配置快照/回滚。 |
| 我们 | Pydantic 单入口 + `config_versions/` 快照（当前保留约 10 份）+ 参数写入网关 + 回滚守卫 + 优化器账本桥。**领先**。 |
| 差距 | 交易记录未绑定「当时的策略代码版本 + 配置快照 id」，事后归因只能靠时间推断。 |
| 判断 | **值得补（小改动）**：`trade_records` 增加 `strategy_version` / `config_snapshot_id`（P3）。 |

### 4.10 测试体系

| | 内容 |
|---|---|
| 对方 | freqtrade / Nautilus 均有大规模单测 + 集成测试；Nautilus 内核为 Rust，单测更彻底。 |
| 我们 | 269 个测试文件，分 unit/integration/stress/perf，含 replay harness、AGI 失败场景、真实 K 线校验、执行器契约测试（重复 clOrdId 不得产生第二笔）。 |
| 差距 | 缺**系统化的交易所故障注入**：5xx 抖动、超时但实际成交、部分成交乱序回执、WS 断连后回执补发、`order not exist`。 |
| 判断 | **值得补**（P2）：`core/local_client.py` 已是本地模拟客户端，加故障注入开关成本低、收益高（它能验证 4.3/4.4 的改动是否真的闭环）。 |

---

## 5. 优化清单（按「收益/风险/工作量」排序）

排序原则：先做「收益高 × 风险低 × 工作量小」，再做「收益高但碰核心」，最后做「收益中/长尾」。
- 等级：**P2** = 建议本季度做；**P3** = 排期做，不着急。
- 「核心」= 会改动下单/平仓/风控判定路径，必须在非交易时段做并配回归 + 故障注入。

### P2

#### P2-1 回测与实盘共用「策略纯决策核」（grid、trend 先行）
- **动机**：当前回测用简化均线交叉替代真实策略，参数寻优/AB 测试/上线门禁的结论与实盘不同源，是最容易造成资金损失的系统性偏差。
- **影响范围**：`strategies/grid_strategy/`、`strategies/trend/`、`backtest/backtest_engine.py`、`kernel/mini_backtester.py`。**不触碰**下单执行与风控判定。
- **做法**：把每个策略的「信号判定」抽成无副作用纯函数（入参：K 线窗口、指标、持仓与账户约束；出参：意图结构），实盘策略类与回测共同调用；已有先例 `compute_grid_trend_direction`。
- **验收**：
  1. 同一段历史 K 线，回测输出与「实盘策略类脱离 IO 的驱动输出」逐笔比对，意图序列一致率 100%（可用哈希）；
  2. 回测结果带数据快照 id，重跑结果完全一致（除时间戳）。
- **核心**：否（但会改策略类内部结构，需回归策略单测）。

#### P2-2 「结果未知」订单的查-重试闭环
- **动机**：HTTP 超时/断连时请求可能已生效，直接重试可能重复成交；当前 clOrdId 含毫秒且缓存仅进程内，重试路径未强制复用首次键。
- **影响范围**：`execution/order_executor/_idempotency.py`、`_order_placement.py`、`_executor.py`、`core/okx_client.py` 的 `get_order(cl_ord_id=...)`。
- **做法**：下单异常分类为「确定失败 / 结果未知」；结果未知时先按 clOrdId 查询（带短退避），查到则接管跟踪，查不到再重发同一 clOrdId；把首次 clOrdId 与订单意图绑定落盘（复用 `OrderIntentGuard` 的 SQLite）。
- **验收**：故障注入 1000 次「超时但实际成交」与「超时未成交」，重复成交数 = 0，孤儿订单数 = 0；`EventReplayer.reconcile()` 的 `orphan_placed_no_fill` 不增长。
- **核心**：**是**。

#### P2-3 执行层状态源单一化
- **动机**：executor 的字符串状态、OKX 原始 `state`、`OrderStateMachine` 枚举三处并存，长期必现不一致，影响对账与超时撤单判断。
- **影响范围**：`execution/order_executor/_order_tracking.py`、`_partial_fill.py`、`_reconciliation.py`、`execution/order_lifecycle_manager.py`。
- **做法**：所有状态写入收敛到状态机（executor 只发事件）；终态附带 `filled_qty` / `avg_price` / 终态原因码；为「交易所查不到订单」增加显式兜底分支（记录为异常而非静默）。
- **验收**：`illegal_transitions` 计数 = 0；对账周期内 `filled_qty` 与 `accFillSz` 完全一致；`EventReplayer` 重建结果与内存状态一致。
- **核心**：**是**。

#### P2-4 交易所故障注入回归套件
- **动机**：P2-2 / P2-3 的改动如果没有故障注入验证，等于没改；这是唯一能证明「兜底真的兜住」的手段。
- **影响范围**：`core/local_client.py`、`tests/integration/`、`tests/stress/`。**只加测试能力，不动生产路径**。
- **做法**：给 `LocalOKXClient` 加故障注入开关（按概率/规则）：5xx、超时后成交、部分成交乱序、重复回执、WS 断连、`order not exist`；提供固定随机种子的可复现场景。
- **验收**：新增场景全部纳入回归门禁；每次运行结果确定（固定种子）；覆盖矩阵文档化。
- **核心**：否。

#### P2-5 事件总线慢订阅者隔离
- **动机**：`publish` 串行 await 每个 handler，且发布方在订单热路径；一个慢 handler 直接拉长下单延迟。
- **影响范围**：`kernel/unified_layer.py`（`LocalEventBus`）、各 `subscribe` 调用方。
- **做法**：每个订阅者独立投递（有界队列 + 并发上限），handler 超时记录并计数，队列满时按「关键事件不丢、非关键事件丢弃并计数」策略处理；保持 `publish_sync` 语义不变以免破坏同步调用点。
- **验收**：注入 500ms 慢 handler，下单 P99 延迟变化 < 10%；`event_bus_dropped_total` / `handler_timeout_total` 指标可见。
- **核心**：**是**（总线位于订单路径上游，需灰度）。

### P3

#### P3-6 风控检查器注册表化
- 动机：新增风控要改多处调度代码，易漏；命中原因不统一。
- 范围：`core/risk_gate.py`、`orchestration/scheduler/_signal_pipeline.py`、`risk/*`。
- 做法：检查器登记为 `(name, order, check_fn)`，调度处按序调用，统一返回 `RiskCheckResult`；**判定阈值与逻辑不变**。
- 验收：改造前后同一批历史信号，拦截结果逐条一致；新增一条风控只需注册，不改调度。
- 核心：是（但纯结构性重构，判定逻辑零变更）。

#### P3-7 历史 K 线离线快照 + 缺口回填
- 动机：回测不可精确复现，且现场拉取受网络/限流影响。
- 范围：`backtest/backtest_engine.py`、`data/`、`scripts/`。
- 做法：标准化下载（按 symbol/bar/时间范围落本地）+ 缺口检测与回填 + 快照 id；回测只读快照。
- 验收：同一快照重跑，成交序列完全一致；缺口检测报告可查。
- 核心：否。

#### P3-8 交易记录绑定策略/配置版本
- 动机：事后归因缺少「当时跑的是哪版代码/哪份配置」的硬证据。
- 范围：`data/trade_journal.py`、`data/sqlite_storage.py`、`config_versions/`。
- 做法：启动时计算策略包哈希 + 配置快照 id，写订单/成交记录。
- 验收：任一历史成交可反查代码版本与配置快照，抽样 100 笔 100% 命中。
- 核心：否。

#### P3-9 时间基准统一（UTC + 交易所时间）
- 动机：本地 `datetime.now()` 与交易所毫秒时间戳混用，跨时区/夏令时/重放时会出现排序歧义。
- 范围：`kernel/domain_events.py`、`core/event_store.py`、`data/sqlite_storage.py`、回测。
- 做法：内部统一 UTC aware datetime，成交时间以交易所字段为准；分批迁移，旧字段保留只读。
- 验收：事件流按时间排序无逆序；同日跨时区重放结果一致。
- 核心：是（面广，必须分批）。

#### P3-10 下单前冲击成本估算
- 动机：现有滑点统计是事后；大单在薄盘口可能一次吃掉多档。
- 范围：`execution/slippage_optimizer.py`、`execution/cost_model.py`、`core/okx_client.py`（深度查询）。
- 做法：报单前取盘口深度，估算目标量冲击成本，超阈值则切片或将大单转算法单（项目已有 AlgoOrders）。
- 验收：模拟 5 档深度场景，冲击成本估算误差 < 20%；切片单成交均价优于一次性单（历史回放验证）。
- 核心：是。

#### P3-11 策略/交易对级 protection lock（借鉴 freqtrade protections）
- 动机：现有「连亏暂停策略」粒度是策略级；freqtrade 的「锁对 N 根 K 线」更适合局部行情失效。
- 范围：`risk/strategy_risk.py`、`services/signal_processor.py`。
- 做法：加 `(symbol 或 strategy+sym)` 维度的冷却锁，触发条件复用现有连亏/低胜率统计。
- 验收：人为构造连亏序列，锁定生效且到期自动解除；不影响平仓/止损路径。
- 核心：是（放行规则必须保证降风险路径永不被锁）。

#### P3-12 回测撮合模型升级
- 动机：当前回测假设「下一根开盘成交」，无部分成交/队列位置/延迟。
- 范围：`backtest/` 独立模块，**不影响实盘**。
- 做法：加可配置的撮合器（限价单队列位置近似、部分成交、延迟注入）。
- 验收：同一策略在不同撮合参数下的绩效敏感度报告可复现。
- 核心：否。

#### P3-13 可观测性口径统一（trace_id 贯穿）
- 动机：metrics / events / logs 三处关联靠人工。
- 范围：`monitoring/metrics_collector.py`、`core/event_store.py`、`monitoring/log_persistence.py`。
- 做法：所有产出强制带 `trace_id`，指标标签加 `strategy/symbol`，提供按 trace 聚合的只读查询。
- 验收：随机抽 20 笔订单，可用一条命令还原完整链路。
- 核心：否。

---

## 6. 不建议照搬的设计（含理由）

| 不建议项 | 出处 | 理由 |
|---|---|---|
| Rust 内核重写（消息总线/撮合引擎） | NautilusTrader | 收益是确定性与极致延迟；本项目单机单账户、以秒级趋势/网格为主，重写成本与回归风险远超收益。当前 asyncio 架构已能满足。 |
| 引入 Redis/Kafka 或多进程消息总线 | 通用误区 | 单机部署下只增加故障面与运维负担；`LocalEventBus` + `EventStore` 已足够，且更好排障。 |
| LEAN 的 Alpha/Portfolio/Risk 四段式框架整体替换 | LEAN | 本地已有 `portfolio_optimizer`、`risk_budget_engine`、`decision/` 体系，替换等于重做且无收益证据。只借鉴「可替换边界」的划分。 |
| 多市场统一 instrument / Universe 抽象 | LEAN | 只有 OKX 现货 + 永续两类，过度抽象会让 `kernel/contracts.py` 这类已收敛的换算入口重新发散。 |
| Hummingbot 的连接器插件生态与做市/库存模型 | Hummingbot | 单交易所无需连接器生态；做市库存管理与「趋势确认后高低位开仓」的策略目标不一致。 |
| passivbot 的持续加仓摊平资金模型 | passivbot | 与「避免频繁交易、确认趋势后开仓」的风格直接冲突，且尾部爆仓风险高。只借鉴其优化器工程化。 |
| freqtrade 的固定节流主循环作为主架构 | freqtrade | 本项目已有 post_only/挂单超时等亚分钟级需求，固定节流不适用；但其「可配置节流」可借鉴给非关键巡检循环。 |
| backtrader 及其衍生 fork | backtrader | 已停止维护（2023-04 最后发布），不引入新依赖、不作为设计标杆。 |
| 把 `core/` 与 `kernel/` 的 shim 反向合并 | 本地 | 现有转发壳是解耦成果（`core/order_state_machine.py` 等），「清理重复」会破坏依赖方向，得不偿失。 |
| 为追求「状态机完整」改迁移表 | Nautilus 类比 | OKX 只有 `live/partially_filled/filled/canceled/mmp_canceled` 等有限语义，硬套更细状态会产生无法回填的空状态。 |

---

## 7. 实施顺序建议（与运行中的实盘链路共存）

1. **先做只读/离线**：P2-1（纯决策核抽取，先在 grid/trend 上做）、P2-4（故障注入套件）、P3-7、P3-8。
2. **再动执行路径**：P2-2 → P2-3 → P2-5，每项独立上线，逐项用 P2-4 的套件验收，非交易时段切换。
3. **最后动风控与数据面**：P3-6 → P3-9 → P3-11 → P3-10 → P3-12/13。
4. 任何「核心 = 是」的项目，必须满足：单测 + 集成 + 故障注入全绿、灰度观察一个交易周期、保留一键回滚开关。

---

## 8. 待核实事项（本次未做运行时验证）

1. 重试路径是否始终复用首次 clOrdId（`_generate_idempotency_key` 默认取当前时间，需确认所有重试分支是否传入原时间戳）。【不确定】
2. `PARTIALLY_FILLED --CANCEL--> CANCELLED` 后，下游是否完整消费 `accFillSz`，是否会漏记部分成交PnL。【推断待核】
3. `MiniBacktester` 的输入来源已确认为「已成交记录」（`add_trade` + `_trade_history`），因此它只能用于事后绩效与冻结，不能作为回测-实盘一致性验收工具。【事实】
4. Jesse 的许可证与实盘功能是否存在商业限制，若要把其策略写法作为参考需先核实。【不确定】
5. 本地 `strategies/` 实际注册策略数量与 `docs/architecture.md` 中「15 种」是否一致（文档与代码可能漂移）。【不确定】

> 以上 5 项均不影响第 5 节清单的排序，但会影响具体实现细节，动工前建议逐条确认。
