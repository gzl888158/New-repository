# ATR 趋势 Runner：榜单优点与本地策略合成计划

## Context

用户希望从带单员榜单提取可取之处，结合本地趋势/突破/风控能力，形成适合当前小账户的独立量化策略，而不是镜像带单员订单。

本轮只读实采结论：

- Top20 的累计收益曲线最大回撤中位数约 **28.63%**、胜率中位数约 **52.2%**；榜单高收益不等于低风险。
- Fixed-Explorer-Auto 的 66 笔公开平仓胜率 57.58%、Profit Factor 2.30、持仓中位 46h，说明“顺势、盈亏比、让盈利奔跑”值得借鉴；但其 25x 中位杠杆、16 连亏、全空头与逆势加亏不可复制。
- IS.K、Professor Wang 等也显示 17–21h 波段与盈亏比的价值；Herzi、Exhausted 等 100x 与大量未平仓样本明确排除。
- btctangying 长周期低回撤、当前最高 5x，以及 dai 公开样本 3x 杠杆说明：真正应吸收的是风险约束，而非最高收益排名。

账户适配：当前权益约 858 USDT、可用保证金接近 0。首版不得绕过 L0/L1、2000 USDT 高价值币门槛、extreme_volatility、成本/净收益与最小下单门禁；可用资金不足时继续拒绝开仓。

## 推荐方案

新增独立策略 **ATR Trend Runner**，仅将榜单研究结论固化为本地规则。运行时不读取带单员实时仓位、不自动跟单、不给现有策略增加外部依赖。

### 1. 信号与退出规则

- **趋势 regime（4H）**：复用 `services/trend_vote.py::compute_trend_vote`，要求 ADX≥25、方向分数绝对值≥0.35；数据不足、NaN/Inf、未收盘 K 线一律跳过。
- **入场（15m）**：复用 `strategies/trend_sub_strategies.py::evaluate_donchian`，只接受与 4H 同向的 Donchian-20 突破，不使用现有策略的 reversal 模式。
- **量能确认**：突破 K 线成交量≥此前 20 根已收盘 K 线成交量中位数的 1.2 倍。
- **资金费率**：复用 `FundingRateEnhancer`；多头费率≥0.0008、空头费率≤-0.0008 时否决，其余按现有置信度调整，最终置信度需≥0.65。新策略采用 fail-closed：费率无法取得时跳过。
- **初始止损**：2×ATR(14)；信号使用 3R 参考止盈以兼容现有收益成本检查，但主要退出由趋势反转、ATR 跟踪和时间规则负责。
- **盈利保护**：达到 +1R 后，止损移动到覆盖双边手续费与预估滑点的位置；之后按持仓期间极值回退 2ATR，止损只能收紧，不能放松。
- **时间退出**：24h 仍未达到 +0.5R 则退出；96h 强制退出。避免资金长期困在无效突破中，同时保留约 2–4 天的趋势持仓能力。
- **方向**：多空对称，由本地 4H regime 决定；不永久做空、不复制任何带单员方向。

### 2. 小账户仓位模型

首笔即完整风险预算，**首版不加仓**：

`风险数量 = 可交易权益 × 0.5% ÷ |入场价 - 初始止损价|`

再同时受以下上限约束：

- 杠杆≤2x；覆盖 `_get_leverage()`，不修改其他策略的 tier 杠杆。
- 单仓保证金≤权益 10%；本策略最多 1 个持仓，同币种只允许 1 个方向。
- 数量转换为合约张数后只能向下取整；最小手数、最小名义或成本门槛不满足则跳过，**不得为凑最小单向上补量**。
- 实际可用保证金不足仍由 `core/risk_gate.py` 与执行器 fail-closed 拦截。

### 3. 代码组织与最小改动

- 新增 `strategies/atr_trend_runner_strategy.py`：继承 `TrendStrategyBase`，复用 K 线获取、信号发布、状态持久化与跨策略冲突检查；自有 `_check_signals()`、`_manage_positions()`、`_risk_quantity()`。
- 决策核使用纯函数 `evaluate_setup()`、`next_protection()`，供生产策略与回测共用，避免两套逻辑漂移。
- 不继承旧 `TrendStrategy` 的加仓/小资金补量链路；不修改 `_trend_base.py` 的公共仓位公式。
- `core/strategy_loader.py::KNOWN_STRATEGIES` 增加 `atr_trend_runner`，明确 `enabled_by_default=False`。
- `config.yaml` 增加 `strategies.atr_trend_runner`：`enabled:false`，以及 regime、量能、ATR、风险预算和时间退出参数。
- 新增 `backtest/atr_trend_runner_replay.py`：复用 `BacktestEngine.fetch_historical_klines()` 与 `CostModel`，逐 bar 调用同一决策核；下一根开盘成交，计入手续费、滑点、资金费和跳空止损。现有通用 MA-cross 回测结果不作为本策略证据。
- 新增 `tests/unit/test_atr_trend_runner_strategy.py`，覆盖决策核、仓位、退出和 shadow 零订单。

### 4. 发布顺序

1. 默认 `enabled:false` 完成代码、离线回测和全部测试，不影响当前实盘。
2. 回测同时报告交易数、胜率、Profit Factor、最大回撤、最大连亏、单品种收益贡献；样本不足或 PF≤1 时停止，不调参硬凑收益。
3. 用户另行确认后才启用 `mode:shadow`。shadow 使用独立虚拟状态与日志，**不发布真实 Redis 交易信号**，不得被交易所持仓同步误删。
4. shadow 观察至少 30 天，核对信号、理论成交、滑点和退出；之后是否实盘另走用户确认。
5. 实盘前仍需独立资金确认；当前可用保证金近零时不以任何方式释放或挪动跟单冻结资金。

## 验证

- 单测：4H/15m 同向、ADX/量能/费率过滤、未收盘 K 线与未来函数、NaN/Inf、ATR 多空止损棘轮、1R 成本保护、24h/96h 退出、最小手数跳过、2x 杠杆帽、shadow 零订单。
- 离线：BTC/ETH 至少 90 天 15m+4H 数据，采用滚动样本外窗口；禁止仅用单一上涨或下跌阶段证明有效。
- 工程闭环：备份/提交 → `py_compile` 与导入 → 复杂度冻结及架构指标 → 全量回归：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -q --ignore=tests/integration/test_capital_integration.py
```

- 重启必须再次取得用户确认；观察期出现真实信号误发、仓位放大、状态重复或新增异常即禁用新策略并回滚。
- 台账记录榜单样本、参数来源、回测局限、shadow 结果与发布状态。

## 首版明确不做

不做马丁格尔、不加亏、不自动跟随带单员、不接入其直播仓位、不建设通用多策略组合框架、不放宽任何现有风控，也不承诺复刻榜单收益。
