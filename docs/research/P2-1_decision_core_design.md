# P2-1 设计稿：策略纯决策核共用（grid / trend）

- 状态：**设计待确认**，未改任何交易系统代码、未重启服务。
- 上游依据：[开源内核对比报告](file:///e:/新建文件夹/okx_quant_trading/docs/research/open_source_kernel_benchmark_2026-11-12.md) 的 P2-1。
- 目标：让「回测」与「实盘」调用**同一份信号判定代码**，消除当前「回测用简化均线交叉、实盘用真实策略」的系统性偏差。

---

## 0. 一句话设计

把每个策略的**信号判定**抽成 `纯函数(ctx, cfg) -> Decision`：
- **入参**是一份不可变的「决策上下文快照」（行情、指标、持仓、计数、冷却、资金档位、配置）；
- **出参**是「意图 + 拒绝原因 + 建议的状态变更 + 诊断明细」；
- **IO、下单、日志、状态写入**全部留在 Adapter（实盘策略类 / 回测驱动器），决策核**零 await、零网络、零全局状态、零时间读取**。

判定标准：决策核函数体里不允许出现 `await`、`time.time()`、`datetime.now()`、`self.`、`logger.`、`okx_client`、`redis_cache`。这条是可静态检查的验收项。

---

## 1. 为什么是「抽函数」而不是「重写引擎」

| 对比项 | 抽纯函数 | 重写引擎（Nautilus 式） |
|---|---|---|
| 改动面 | 策略包内部 + 回测适配层 | 调度器、执行器、风控、数据层全线 |
| 可回滚 | 开关切回旧路径即可 | 基本不可回滚 |
| 与现有实盘共存 | 可影子双跑、逐 symbol 灰度 | 必须停机切换 |
| 收益 | 拿到「同源验证」这个核心收益 | 额外拿到确定性/低延迟，但本项目不需要 |

项目里已有一次成功先例并在生产使用：[`compute_grid_trend_direction`](file:///e:/新建文件夹/okx_quant_trading/strategies/grid_strategy/_grid_strategy.py#L29) 被实盘 `_detect_grid_trend` 与 [backtest_engine.py](file:///e:/新建文件夹/okx_quant_trading/backtest/backtest_engine.py#L23) 同时调用。P2-1 就是把这种模式从「一个趋势函数」扩展到「完整入场判定」。

---

## 2. 分层与边界

```
┌──────────────────────────── Adapter 层（有副作用）────────────────────────────┐
│  live: GridStrategy / TrendStrategy      backtest: DecisionDriver + FillSimulator │
│  职责：取数、算指标、读状态、调决策核、执行意图、写状态、打日志、发指标           │
└───────────────────────────────────┬────────────────────────────────────────────┘
                                    │   DecisionContext（不可变快照）
                                    ▼
┌──────────────────────────── Decision Core 层（纯函数）──────────────────────────┐
│  grid_decision.evaluate(ctx, cfg) -> GridDecision                              │
│  trend_decision.evaluate(ctx, cfg) -> TrendDecision                            │
│  共享：indicators/*（从现有实现搬迁，禁止复制第二份）                            │
└────────────────────────────────────────────────────────────────────────────────┘
```

**规则**
1. Decision Core 只能 import：`math/dataclasses/typing` + `indicators/*` + `strategies/*/decision_types.py`。不得 import `okx_client`、`redis_cache`、`risk`、`execution`。
2. Adapter 与 Core 之间只通过 dataclass 交互；**禁止传 `self`、dict 里塞 client**。
3. Core 返回的「建议状态变更」由 Adapter 决定是否应用（回测与实盘语义可不同，例如回测不写 `last_tick_price`）。
4. 所有时间由 `ctx.now_ms` 提供；所有随机性禁止（若未来需要，必须显式注入 seed）。

---

## 3. grid 纯函数边界设计

### 3.1 现状：一次 `_process_tick` 里混了什么

以 [\_process_tick](file:///e:/新建文件夹/okx_quant_trading/strategies/grid_strategy/_grid_strategy.py#L979-L1146) 为样本，当前一次 tick 处理里同时存在：

| 类别 | 具体内容 | 位置 |
|---|---|---|
| 时间读取 | `time.time()`、`datetime.utcnow().hour` | L988/997/1067/1073 |
| 网络/缓存取数 | `redis_cache.get_tick`、`_get_tick_rest`、`get_kline_async`、`get_ticker_async` | L1015/1020/859/678 |
| 纯计算 | 网格触发条件、阈值计算、质量评分、校验 | L1085-L1138 |
| 状态读写 | `_grids`、`_grid_pending_at`、`_last_tick_price`、`_grid_retry_count`、`_grid_rollback_cooldown`、`_coin_paused`、`_extreme_vol_until`、`_grid_stale_count` | 多处 |
| 副作用 | `_trigger_grid_order`（发信号）、`asyncio.create_task(_rebuild_stale_grid)`、`logger`、`_record_metric` | L1108/616/626 |

结论：不能整段抽，必须按「一次决策 = 一个网格层的一次触发判断」切片。

### 3.2 输入：`GridDecisionContext`

```python
@dataclass(frozen=True)
class GridDecisionContext:
    now_ms: int                      # 唯一时间来源（UTC 毫秒）
    symbol: str
    tick: TickSnapshot               # price/bid/ask/bid_vol/ask_vol/last_vol/ts_ms
    last_tick_price: float           # 0 表示首 tick
    trend_bias: Optional[TrendBias]  # direction(-1/0/1), strength, ts_ms（过期由 Adapter 置 None）
    atr_1h: float                    # 1H ATR（Adapter 算好，含 0 兜底）
    quality_inputs: QualityInputs    # vol24h、recent_5_trade_volumes、spread_pct
    minute_rebound: Optional[float]  # 分钟级反弹/急杀幅度，Adapter 预计算
    layers: Tuple[GridLayer, ...]    # 见下
    pending_count: int
    max_pending: int
    paused: bool                     # _coin_paused / 极端波动暂停 的合并结果
    daily_loss_limit_hit: bool
    capital: CapitalSnapshot         # daily_pnl、tier、relaxation（信号放松量）
    side_circuit_broken: Tuple[bool, bool]  # (buy, sell) 连续止损熔断
    risk_hour_margin: float          # 高风险时段叠加量（Adapter 按 UTC 小时算好并传入）
    medium_risk_reduce: bool

@dataclass(frozen=True)
class GridLayer:
    index: int
    price: float
    side: str                        # buy / sell
    filled: str                      # "" / "pending" / True
    retry_count: int
    retry_first_ms: int
    rollback_cooldown_until_ms: int
```

### 3.3 输出：`GridDecision`

```python
@dataclass(frozen=True)
class GridIntent:
    kind: str                        # OPEN
    symbol: str
    side: str
    grid_index: int
    grid_price: float                # 网格层价（信号 price 用）
    limit_price: float               # 实际报单价（post_only / 等位挂单）
    quality: float                   # 0..1 质量分
    confidence: float                # 写入 signal.confidence
    reason_codes: Tuple[str, ...]    # 命中/放行原因，供审计
    diagnostics: Dict[str, float]    # 分项得分、阈值、惩罚，全部可序列化

@dataclass(frozen=True)
class GridRejection:
    grid_index: int
    reason_code: str                 # 见原因码表
    detail: Dict[str, Any]

@dataclass(frozen=True)
class GridDecision:
    intents: Tuple[GridIntent, ...]
    rejections: Tuple[GridRejection, ...]
    suggested_actions: Tuple[str, ...]   # REBUILD_GRID / NONE
    state_patch: Dict[str, Any]          # 建议写回的状态（Adapter 决定是否应用）
    diagnostics: Dict[str, Any]          # 阈值、质量分解、门禁轨迹
```

**语义约束**
- 每次调用最多返回 1 个 `OPEN` 意图（对齐现有「每 tick 只触发一个网格」[L1113](file:///e:/新建文件夹/okx_quant_trading/strategies/grid_strategy/_grid_strategy.py#L1113)）。
- `rejections` 必须覆盖所有被跳过的层，且带原因码——这是影子比对的比对素材。
- `REBUILD_GRID` 只是建议；现有代码里 `_validate_grid_signal` 会 `asyncio.create_task(_rebuild_stale_grid)`【事实，L616/626】，该副作用必须搬出决策核。

### 3.4 现有函数如何迁入

| 现有函数 | 迁入方式 | 需要从 ctx 取的输入 |
|---|---|---|
| `_effective_buy_threshold` / `_effective_sell_threshold`（[\_grid_strategy.py L940-L976](file:///e:/新建文件夹/okx_quant_trading/strategies/grid_strategy/_grid_strategy.py#L940-L976)） | 原样搬为纯函数，`_get_fresh_trend_bias`→`ctx.trend_bias`，`_get_signal_relaxation`→`ctx.capital.relaxation`，`_high_risk_quality_margin`→`ctx.risk_hour_margin` | trend_bias / relaxation / risk_hour_margin / 配置阈值 |
| `_calculate_grid_signal_quality`（[\_grid_order.py L662](file:///e:/新建文件夹/okx_quant_trading/strategies/grid_strategy/_grid_order.py#L662)） | 计算主体搬入；`await get_ticker_async` 删除，改用 `ctx.quality_inputs` | vol24h、近 5 笔成交量、spread、市场状态标记 |
| `_confirm_grid_entry`（[\_grid_order.py L850](file:///e:/新建文件夹/okx_quant_trading/strategies/grid_strategy/_grid_order.py#L850)） | 计算主体搬入；`_is_side_circuit_broken`→`ctx.side_circuit_broken`，`await _check_minute_rebound`→`ctx.minute_rebound` | 熔断标记、趋势 bias、tick 买卖盘量、minute_rebound |
| `_validate_grid_signal`（[\_grid_order.py L574](file:///e:/新建文件夹/okx_quant_trading/strategies/grid_strategy/_grid_order.py#L574)） | 判定搬入；「距离过远→重建网格」改为返回 `REBUILD_GRID` 建议；`_grid_stale_count` 自增改为写入 `state_patch` | atr、层冷却、重试次数、trend_bias |
| `_process_tick` 主循环（L1061-L1143） | 循环搬入，网络/暂停/日内亏损门禁由 Adapter 提前短路（与现状等价） | 上述全部 |

### 3.5 副作用剥离清单（grid）

| 副作用 | 现在位置 | 迁移后归属 |
|---|---|---|
| `redis_cache.publish_signal` / `Signal` 构造 | `_trigger_grid_order` L411-L446 | Adapter（payload 字段保持不变） |
| `grid["filled"]="pending"`、`_grid_pending_at[symbol][i]=ts` | L1109-L1112 | Adapter 按 `state_patch` 写 |
| `_last_tick_price[symbol]=price` | L1145 | Adapter 按 `state_patch` 写 |
| `_grid_stale_count` 自增/清零 | `_validate_grid_signal` L594/631 | Core 出 `state_patch`，Adapter 写 |
| `asyncio.create_task(_rebuild_stale_grid)` | L616/626 | Adapter 依 `suggested_actions` 执行 |
| `logger.*` | 全流程 | Core 只返回原因码，Adapter 决定日志级别 |
| `_record_metric` | L881-L886、L454-L455 | Adapter |
| 写 `_trade_history` / `_position_side` / 移动止损初始化 | `_trigger_grid_order` L457+ | Adapter（不变） |

### 3.6 必须显式化的两个「隐式输入」

1. **自适应放松量**（`_get_signal_relaxation`）来自 `risk/_adaptive_signal_relaxation` 闭环。决策核必须把它当作**带时间戳的输入**；若 Adapter 无法给出新鲜值，按现状语义传 `0.0`（等价于不放松），并在 `diagnostics` 标记 `relaxation_stale=true`。
2. **趋势 bias**（`_get_fresh_trend_bias`）当前有「过期不加减」的 fail-closed 语义【事实，[L946](file:///e:/新建文件夹/okx_quant_trading/strategies/grid_strategy/_grid_strategy.py#L946) 注释】。迁移后由 Adapter 判断过期并置 `None`，Core 只处理 `None` 分支，**不在 Core 里读时钟**。

---

## 4. trend 纯函数边界设计

### 4.1 现状：三段自然缝隙

trend 比 grid 更适合拆分，因为已经存在三层：

1. `_detect_trend`（[\_signals.py L273-L406](file:///e:/新建文件夹/okx_quant_trading/strategies/trend/_signals.py#L273-L406)）：循环周期 → 取 K 线 → 算指标 → `_analyze_period_with_indicators` 打分 → 多周期聚合 → ADX/突破/回踩/共享投票加成。
2. `_check_trend_signals`（[\_signals.py L29-L126](file:///e:/新建文件夹/okx_quant_trading/strategies/trend/_signals.py#L29-L126)）：持仓数/频率/lockout 门禁 → 子策略确认（调 confidence）→ MTF/量能/ADX 三确认 → 置信度门槛 → 生成信号。
3. `_generate_trend_signal`（[\_entry.py L41+](file:///e:/新建文件夹/okx_quant_trading/strategies/trend/_entry.py#L41)）：仓位、Kelly、止损止盈、挂单价、发信号、建持仓记录。

**切法**：1 与 2 的判定部分进决策核；3 整体留在 Adapter（仓位/Kelly/下单属于资金与执行，不是信号判定）。

### 4.2 拆成 4 个纯函数

```python
def score_timeframe(ind: TimeframeIndicators, cfg: TrendConfig) -> TimeframeScore
def aggregate_timeframes(scores: Sequence[TimeframeScore], cfg: TrendConfig) -> TrendAggregate
def evaluate_gates(ctx: TrendDecisionContext, cfg: TrendConfig) -> GateTrace
def build_intent(ctx: TrendDecisionContext, agg: TrendAggregate, gates: GateTrace,
                 cfg: TrendConfig) -> TrendIntent | None
```

- `score_timeframe`：即现有 `_analyze_period_with_indicators`（13 因子打分）去掉 `self._adx_threshold`、`self._rsi_*` 等成员读取，改为传 cfg。**这段本身已接近纯函数**，改动最小、风险最低。
- `aggregate_timeframes`：50% 多周期确认、ADX 强度门槛（`*0.8`）、突破/回踩加成、共享趋势投票加权、`min(0.95, max(0.4, ...))` 全部搬入。
- `evaluate_gates`：`confirmation_count >= _min_confirmation_count`、`confidence >= _confidence_threshold`、子策略 MACD/MA/Donchian/momentum 的 ±0.05/±0.03 调整。
- `build_intent`：价格、方向、`post_only`、`pending_price` 与 `pending_spread_multiplier`、SL/TP 的计算（纯数学），输出 `TrendIntent`；**quantity 留空或只给 `quantity_hint`**，由 Adapter 结合资金/Kelly 决定。

### 4.3 输入 `TrendDecisionContext`

```python
@dataclass(frozen=True)
class TrendDecisionContext:
    now_ms: int
    symbol: str
    periods: Tuple[TimeframeIndicators, ...]   # 1H/4H/1D，含 indicators + closes/highs/lows
    sub_strategy: Optional[SubStrategySignals] # macd_axis / ma / donchian / momentum（预计算）
    mtf_agreement: Optional[Tuple[int, int]]   # (agree, total)。None = 数据不足
    volume_confirm: Optional[bool]
    adx_confirm: Optional[bool]
    position_state: PositionSnapshot           # status / direction / entry / peak/trough
    last_signal_ms: Optional[int]
    lockout_until_ms: Optional[int]
    open_positions: int
    max_concurrent: int
    account: AccountSnapshot                   # equity / available / capital tier
    cfg_version: str                           # 配置版本标识，写入诊断与成交记录
```

> `mtf_agreement` / `volume_confirm` 现在由 `_check_multi_timeframe_direction` 等函数**内部再拉一次 K 线**（[\_analysis.py L580-L633](file:///e:/新建文件夹/okx_quant_trading/strategies/trend/_analysis.py#L580-L633)），这是重复取数，也是回测无法复用的根因之一。迁移后改为 Adapter 统一取一次、把结果放进 ctx。

### 4.4 输出

```python
@dataclass(frozen=True)
class GateTrace:
    passed: bool
    reject_reason: Optional[str]      # min_confirmation / confidence / adx_strength / no_direction ...
    details: Dict[str, Any]           # 每个门的输入值与判定

@dataclass(frozen=True)
class TrendIntent:
    symbol: str
    direction: str                    # long / short
    confidence: float
    entry_price: float
    order_type: str                   # post_only / ""
    pending_price: Optional[float]
    stop_loss: float
    take_profit: float
    quantity_hint: Optional[float]
    reason_codes: Tuple[str, ...]
    diagnostics: Dict[str, Any]       # 各周期得分、加成项、门槛
```

### 4.5 趋势策略需要特别注意的现状差异

- `_detect_trend` 会在指标缓存缺失时**主动拉 K 线并算指标**（[L282-L291](file:///e:/新建文件夹/okx_quant_trading/strategies/trend/_signals.py#L282-L291)）。迁移后 Adapter 必须保证 `periods` 完整；缺失时由 Adapter 决定「跳过该 symbol」，Core 只做 `if not periods: return no_direction`。
- `_check_trend_signals` 里子策略确认失败是 `try/except` 直接吞掉（[L82-L83](file:///e:/新建文件夹/okx_quant_trading/strategies/trend/_signals.py#L82-L83)）。迁移后改为「`sub_strategy=None` → 不加不减」，语义保持一致但可观测。

---

## 5. 回测侧如何复用

### 5.1 新增组件（全部在 `backtest/` 下，不影响实盘）

| 组件 | 职责 | 关键点 |
|---|---|---|
| `DecisionDriver` | 时间推进 + 构造 `DecisionContext` + 调 Core + 驱动撮合 | 唯一时钟来源；严格 no look-ahead |
| `IndicatorProvider` | 从已收盘 bar 计算指标 | **必须 import 实盘的 `_calculate_all_indicators`**，禁止复制公式 |
| `KlineAdapter` | 统一 K 线为 OKX `list[list[str]]` 形态 | 实盘 `get_kline_async` 返回字符串数组，回测是 dict，**这是最容易出偏差的地方** |
| `MarketContextBuilder` | 生成 ATR / trend_bias / minute_rebound / vol24h / spread | 回测内用 bar 推导；spread 用配置假设并在报告标注 |
| `StateStore`（内存实现） | 网格层状态、持仓状态、计数器 | 实盘与回测共用同一接口，仅实现不同 |
| `FillSimulator` | intent → 成交（手续费、滑点、部分成交、限价队列位置） | 初期只做「下一根开盘成交」 |

### 5.2 时间推进与切片（必须写死，不能随意）

1. **主时钟 = 1m bar**。1H/4H/1D 由 1m 聚合，**禁止从 1H 反推 1m**（会丢失 tick 级触发语义）。
2. 每个 bar 的决策时刻 = `bar.close_ts + 1ms`，决策只允许读到 `<= bar.close_ts` 的数据。
3. 指标窗口固定：1H=120 根、4H=120 根、1D=100 根（对齐现有 `limit=120/100` 调用）。
4. grid 的 tick 级触发，回测里用 bar 的 `open/high/low/close` 四点序列近似，按 `(ts, seq)` 固定顺序推进；**报告里必须标注「tick 近似」**。
5. 冷启动 `warmup_bars = max(窗口) + 1`，热身期只喂数据不决策。

### 5.3 现有 `backtest_engine.py` 的过渡方案

现状【事实】：[run_with_candles L226-L229](file:///e:/新建文件夹/okx_quant_trading/backtest/backtest_engine.py#L226-L229) 注释明说「真实策略模块……无法在回测环境中直接复用，因此保留简化的均线交叉策略作为默认实现」；`run_grid_with_candles`、`run_scalping_with_candles` 各自复刻。

过渡分 4 步，**每一步都可独立回滚**：

| 步骤 | 动作 | 对外表现 |
|---|---|---|
| T0 | 新增 `backend` 参数（`legacy` 默认 / `decision_core`），`legacy` 行为一字不改 | 现状完全不变 |
| T1 | 实现 grid 的 `decision_core` 后端，`run_grid_with_candles` 内部改为「调 Core + FillSimulator」 | 同一 symbol/区间可跑两套，产出对比报告 |
| T2 | 实现 trend 的 `decision_core` 后端 | 同上 |
| T3 | 两套结果连续 N 次一致 + 影子验收通过后，把 `legacy` 标 `deprecated` 并在报告里改为默认 | 默认仍可切回 |
| T4 | 删除均线交叉默认实现与 `run_*_with_candles` 复刻体 | 仅在一整个观察周期后 |

**不建议**在 T1/T2 阶段直接删旧实现：参数寻优脚本、A/B 框架、`analysis/` 下的优化器都可能依赖旧输出格式，先并存再收敛。

---

## 6. 验收：证明「同一段行情，回测与实盘影子产生相同信号序列」

### 6.1 三条证据链（缺一不可）

| 编号 | 模式 | 比对对象 | 证明什么 |
|---|---|---|---|
| E1 | 离线重放 | 决策核（回测 driver） vs 旧策略类（LocalOKXClient 喂同一份行情） | 抽函数**没有改变语义** |
| E2 | 实盘影子 | 实盘实际发布的信号 vs 同一 tick 上的影子决策核输出 | 实盘路径与核**输入口径一致** |
| E3 | 跨模式 | 回测 driver 输出 vs 影子快照重放输出 | 回测与实盘**确实是同一份代码** |

E1 是前置条件（先证明等价），E2/E3 是上线门禁（证明长期一致）。

### 6.2 E1：离线重放具体做法

1. **数据**：从本地 SQLite / 离线快照取一段连续 1m K 线（建议 ≥ 30 天），再取同一区间的 tick 存档（若无 tick，用 bar 四点近似并标注）。
2. **旧路径**：用 `core/local_client.py`（现成的模拟客户端）预置行情，实例化真实 `GridStrategy`/`TrendStrategy`，把 `publish_signal` 重定向到**记录器**而非调度器。这样旧策略类完全脱离网络。
3. **新路径**：`DecisionDriver` 按 6.3 的推进规则跑同一份数据。
4. **比对**：按 6.4 的归一化后逐笔比对。

> 风险提示：旧策略类可能仍有隐藏的全局单例/Redis 依赖，若 `local_client` 不能完全替代，E1 退化为「对同一份**录制的输入快照**分别重放新旧两路」。这仍然成立，只是准备成本更高。实施前需要先做一次可行性验证（半天量级），结果如实记录。

### 6.3 数据切片与时间推进（断言的前置条件）

- 主时钟 1m；决策点在 `bar.close_ts + 1ms`。
- 每个 symbol 独立推进，但**同一 symbol 内严格串行**；跨 symbol 的并行不得影响单 symbol 序列。
- 同一毫秒多个事件按 `(ts, event_seq)` 排序，`event_seq` 由驱动器单调分配。
- 决策输入快照序列化为 JSONL，每行携带 `ctx_hash`（对规范化 JSON 取 sha256），用于复现。
- 冷启动热身期不计入比对。

### 6.4 断言口径（关键，必须精确）

**归一化投影**：把信号 payload 投影为比较元组，只保留「判定结果」字段：

```
key = (
  bar_close_ts,                 # 决策时刻（整数毫秒）
  symbol,
  strategy_name,                # grid / trend
  signal_type,                  # grid_trade / trend_follow ...
  direction,                    # buy/sell 或 long/short
  grid_index,                   # 仅 grid，可为 None
  round(price, price_precision),
  round(confidence, 4),
  order_type,                   # post_only / ""
  reason_codes                  # 判定原因码集合（排序后）
)
```

**明确排除**：`timestamp`（本地时钟）、`clOrdId`（含毫秒/随机）、`quantity`（受资金与滑点影响）、`stop_loss/take_profit`（价格派生，但**建议单列比对**，见下）。

**分层断言**

| 层级 | 断言 | 通过标准 |
|---|---|---|
| L1 意图序列 | 按 `bar_close_ts` 对齐后，`key` 序列完全相等 | 一致率 **100%**，首个分歧点必须为 0 |
| L2 数量级 | `quantity` 相对误差 | ≤ 0.5%（资金快照与手续费假设一致时应为 0，留容差防浮点） |
| L3 风控派生 | `stop_loss` / `take_profit` 相对误差 | ≤ 1e-6（纯数学，应严格相等；容差只用于浮点表示） |
| L4 拒绝集合 | 每根 bar 的 `rejections` 原因码多重集相等 | 100%（这是最容易暴露语义漂移的地方） |
| L5 浮点 | 所有参与比较的 float 统一 `round(x, 8)` 后再比 | 消除末位差异 |

**允许差异白名单**：只允许两类，且必须带到期日写进测试配置：
1. 日志/指标类副作用（不参与比较）；
2. 已知浮点末位（已由 L5 处理，不应再有）。

> 立场：因为两路跑的是**同一份代码**，L1 必须是 100%，不接受「95% 差不多」。任何分歧都是语义漂移或输入口径不一致，必须定位到具体字段。

**分歧报告格式**（自动产出，便于定位）：

```
first_divergence:
  bar_close_ts: 1762348800000
  symbol: SOL-USDT-SWAP
  field: confidence
  old: 0.6213   new: 0.6313
  ctx_hash: 3f9a...   # 对应快照可单独重放
  diff_inputs: {trend_bias.strength: 0.014 -> 0.015}   # 定位到输入差异
```

### 6.5 E2：实盘影子模式

- 开关：`strategy.decision_core.shadow_enabled`（默认 false）。
- 行为：实盘策略类**照常**走旧逻辑并下单；在同一 tick 上额外构造 `ctx` 调决策核，**只记录不发布**。
- 落盘：`data/shadow/decisions_{date}.jsonl`，每行含 `ctx_hash`、核输出、旧逻辑输出、是否一致。
- 告警：连续 N 次不一致（建议 N=1，因为同源必须相等）触发 `shadow_parity_mismatch` 告警，去重冷却复用现有 `AlertManager`。
- 流量控制：影子决策核只跑「当前有信号的 tick + 抽样无信号 tick」，避免 CPU 翻倍（阈值可配）。

### 6.6 门禁与放行标准

| 阶段 | 门禁 |
|---|---|
| 允许进入影子模式 | E1 的 L1/L4 在 30 天数据上 100% 一致 |
| 允许影子灰度上线 | 单测覆盖决策核全分支；`tests/unit` 新增 ≥ 60 个边界用例（含 NaN/0/负值/空列表） |
| 允许替换实盘判定 | E2 连续 **30 个交易日**、≥ 20 万次决策比对 100% 一致，且期间无 `shadow_parity_mismatch` |
| 允许切换回测默认后端 | E3 在 3 个不同市场状态（单边/震荡/极端波动）区间一致率 100% |
| 允许删除 legacy | 以上全部通过 + 一个完整观察周期 |

---

## 7. 触及下单主路径的范围

### 7.1 会碰到的文件（按风险从低到高）

| 文件 | 改动性质 | 风险 |
|---|---|---|
| `strategies/grid_strategy/decision_core.py`（新增） | 纯函数 | 极低 |
| `strategies/trend/decision_core.py`（新增） | 纯函数 | 极低 |
| `strategies/*/decision_types.py`（新增） | dataclass | 极低 |
| `backtest/decision_driver.py` 等（新增） | 独立模块 | 极低 |
| `tests/parity/*`（新增） | 测试 | 极低 |
| `strategies/grid_strategy/_grid_strategy.py` | 改为「构造 ctx → 调核 → 执行意图」 | 中（信号内容可能变） |
| `strategies/grid_strategy/_grid_order.py` | 质量/校验/阈值移出，`_trigger_grid_order` payload 保持 | 中 |
| `strategies/trend/_signals.py` | 判定移出 | 中 |
| `strategies/trend/_entry.py` | 只保留仓位与下单 | 中 |

### 7.2 明确**不碰**的文件

`execution/order_executor/*`、`core/okx_client.py`、`core/risk_gate.py`、`risk/*`、`orchestration/scheduler/*`、`services/signal_processor.py`。

理由：P2-1 的目标是「信号判定同源」，下单幂等/状态机/风控属于 P2-2/P2-3 的范畴，混在一起会让回滚边界变糊。

### 7.3 信号契约不变

`redis_cache.publish_signal` 的 payload 字段（`symbol/strategy_name/signal_type/direction/price/quantity/leverage/clOrdId/stop_loss/take_profit/confidence/order_type/pending_price/pending_spread_multiplier/timestamp`）**保持不变**。新增字段只允许「追加」，且加 `signal_schema_version`，Scheduler 侧不识别时忽略。

---

## 8. 分阶段上线与回滚

| 阶段 | 内容 | 生产影响 | 回滚方式 |
|---|---|---|---|
| S0 | 抽纯函数 + 单测 + E1 离线比对（不接生产） | 无 | 无需回滚 |
| S1 | 策略类**双跑**：旧逻辑照常执行，同时调核并把差异写日志（不切换） | 仅 CPU + 日志 | 关 `decision_core.dual_run` |
| S2 | 影子模式（E2）：核输出与旧逻辑逐笔比对，告警 | 仅 CPU + 磁盘 | 关 `shadow_enabled` |
| S3 | 灰度切流：按 symbol 白名单切到核（grid 先，trend 后），5% → 50% → 100% | 中 | 白名单一键清空 |
| S4 | 回测默认后端切到 `decision_core` | 无（离线） | `backend=legacy` |
| S5 | 清理 legacy | 无 | 依赖 git 回滚 |

**开关设计**（复用现有配置体系，新增字段，不改现有键）：

```yaml
strategy:
  decision_core:
    enabled: false            # 总开关，false 时完全走旧逻辑
    dual_run: false           # S1
    shadow_enabled: false     # S2
    rollout_symbols: []       # S3 白名单
    parity_tolerance: 1e-8
    shadow_sample_stride: 5   # 无信号 tick 抽样率
```

**回滚纪律**
1. 每个阶段独立开关，互不依赖；`enabled=false` 必须回到**字节级等价**的旧路径（旧函数不删，只是不被调用）。
2. 切流当天必须保留旧路径的完整单测；不允许「顺手清理」。
3. 任何阶段发现 L1 不一致 → 立即关开关，保留 `ctx_hash` 快照，离线复现后再决定。

---

## 9. 里程碑与确认门

| 里程碑 | 交付物 | 是否需要确认后才能继续 |
|---|---|---|
| M0 **本设计** | 本文档 | **是（当前）** |
| M1 grid 纯函数骨架 | `decision_types.py` + `decision_core.py` + 单测（不接入调用方） | 是 |
| M2 E1 可行性与比对框架 | `backtest/decision_driver.py` + `tests/parity/` + 首份一致率报告 | 是 |
| M3 grid 双跑（S1） | 策略类双跑 + 差异日志 | 是 |
| M4 trend 纯函数 + 双跑 | 同上 | 是 |
| M5 影子模式（S2） | 影子落盘 + 告警 + 每日一致率报表 | 是 |
| M6 灰度切流（S3） | 白名单灰度 + 回滚演练记录 | 是 |

**下一步（等你确认后）**：从 M1 开始，只新增文件、不修改现有策略类；Docker/服务/配置均不动。

---

## 10. 已知风险与未决项

| 编号 | 风险/未决 | 处理方式 |
|---|---|---|
| R1 | 旧策略类可能无法完全脱离网络运行，导致 E1 只能用「录制快照」而非真实类 | M2 先做可行性验证，失败则降级为快照重放并在报告注明 |
| R2 | grid 决策依赖多个自适应闭环（relaxation、capital tier、risk hour），输入快照字段可能遗漏 | 以「诊断 diff 能定位到字段」为验收，逐字段补齐 |
| R3 | 回测 intrabar 用 OHLC 近似与实盘 tick 不一致，会导致 grid 触发序列天然不同 | 明确区分「语义一致」与「输入一致」：E1/E2 只证明同输入下同输出，输入差异单独出报告 |
| R4 | `KlineAdapter` 的字段顺序/类型转换错一位，会静默产生完全不同的指标 | 用「指标输出逐字段对齐实盘」的契约测试做门禁 |
| R5 | 决策核函数变长后可能出现新的隐式 `self` 依赖 | 加静态检查（AST 扫描禁止 `self`/`await`/`now()`/`time`） |
