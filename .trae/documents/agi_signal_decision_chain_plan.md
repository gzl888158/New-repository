# AGI 入场信号、方向判断与全链路风控增强计划

## Context

目标是增强 AGI 对**逐笔入场信号**的判断和复盘能力，并让方向证据、校准、成本期望、订单与成交结果真正贯穿生产链路。验证充分之前不放大杠杆。

现状核查：

- 生产主链是 `services/signal_processor.py::_process_signal → _route_signal → OrderExecutor.handle_signal`；`decision/decision_coordinator.py` 是实验代码，独立 pipeline/DecisionExecutor 属另一套装配，不能误当成生产主链。
- `MLDecisionEngine` 已注入 SignalProcessor，但主要修正置信度；AGI orchestrator 主要做账户级分配/动作建议，并未完成逐信号方向裁决。
- `execution/order_executor/_signal_handling.py` 重组 `order_data` 时未透传 `trace_id/signal_id`，下游只能另起 ID，证据链断裂。
- `ConfidenceCalibrator` 未拟合时返回原分数且 reliability=1，不能将该值描述为“校准后概率”。
- `TradeJournal` 已有 5 秒 mark 循环和开平仓记录，但未保存 MFE/MAE 与方向证据，无法区分“方向正确但成本亏损”和“方向判断错误”。
- 近期研究已证伪 15m/4H 突破、日线趋势及 8 品种分散的发布价值，本轮不复活这些策略、不新增未经验证的入场 alpha。

账户约 858 USDT、可用保证金近零；2000 USDT 高价值币门槛、extreme_volatility、L0/L1、成本/净收益、最小下单与现有杠杆上限全部保留。

## 推荐方案

### 1. 新增逐信号 DecisionContext 纯契约

新增 `decision/signal_decision_context.py`，避免与现有微观结构 `DecisionContext` 重名。上下文包含：

- `schema_version / trace_id / signal_id / symbol / strategy / created_at / expires_at`；
- 请求方向与裁决方向（`long / short / neutral`）；
- 1H、4H 证据：方向分数、ADX、各投票分量、数据时间、是否陈旧；
- regime、原始 confidence、校准状态、校准样本数与版本；
- `calibrated_probability`：未校准时必须为 `None`，禁止填 0.5 冒充；
- TP/SL 毛收益/毛亏损、手续费、滑点、资金费、点差及 `net_ev_usdt`；
- 风险标记、规则/模型版本、可机读原因码。

纯函数提供：多周期方向共识、上下文校验、成本后 EV、序列化/反序列化。NaN/Inf、缺方向、缺时效、成本字段缺失只能标记 `degraded`，不能静默填默认值。平仓只要求链路 ID，并始终穿透既有平仓风控。

### 2. 在真实生产链生成、定稿并传递

- `services/signal_processor.py`：完成 normalizer 与 `trace_id/signal_id` 后创建上下文；死信统一附上下文和拒绝原因。
- 方向证据复用 `services/trend_vote.py::compute_trend_vote` 与 `MarketRegimeEngine` 的缓存/时效数据，不为每个信号新增无界 REST 请求。
- 在 ML 修正、动态 sizing 完成后再定稿概率和 EV，避免数量/成本变化后 EV 过期。
- `execution/order_executor/_signal_handling.py`：重组 `order_data` 时透传 `trace_id/signal_id/decision_context`；成交跟踪与 journal 继续携带同一组 ID。
- `orchestration/scheduler/_config_builder.py`：注入独立的方向校准器，不与现有 confidence 校准样本混用。

新增 `agi_signal` 配置，默认 `mode:shadow`、`enforce_strategies:[]`：只计算、记录和告警，不拦截现有开仓。后续 enforce 也必须逐策略开启，首轮候选仅限 `trend`，且需再次用户确认。

### 3. 方向判断与入场约束

- 1H/4H 必须同向且达到冻结的方向分数/ADX 门槛；必需周期缺失、陈旧、中性或相互冲突时裁决为 `neutral/no-trade`，**只放弃，不反向开仓**。
- 使用独立 `ConfidenceCalibrator` 将确定性方向分数校准为方向兑现概率；样本不足时 `calibrated_probability=None`，shadow 可记录，enforce 必须拒绝。
- 成本后 EV 统一为：`p×TP毛收益 - (1-p)×SL毛亏损 - 手续费 - 滑点 - 资金费 - 点差`。EV 非有限、概率未校准或 EV≤0 时，enforce 拒绝并记录明确原因。
- 入场侧新增可审计检查：`signal_stale`、`entry_chased`、`extreme_volatility`、`path_evidence_insufficient`。其中追价/路径阈值只能由 MFE/MAE 回放证据确定，首轮 shadow 只观测，不写死未经验证的阈值。
- 不把 ML 输出当方向真值；ML 仅作为附加证据。实验 coordinator 不接入生产。

### 4. 风控职责与反馈闭环

- 信号层：方向、时机、概率与成本后 EV。
- 账户层：继续独占 L0/L1、Kill Switch、敞口、保证金、极端波动与资金门禁。
- 执行层：契约防伪、方向一致性、现有成本和最小下单检查；不重复放宽或覆盖上游结果。
- `data/trade_journal.py::PositionSnapshot` 增加 MFE/MAE、方向毛结果和 decision context；现有 5 秒 mark 循环更新有利/不利偏移。
- 平仓分别保存“方向是否兑现”和“成本后 PnL”；按 symbol/regime/direction/strategy 聚合方向准确率、Brier/ECE、PF、净 EV、MFE/MAE 与近期漂移。
- 只有上下文完整且可追溯的平仓才进入校准/晋级样本。重启后无法恢复上下文的历史仓允许平仓，但不喂样本。

### 5. 杠杆仅做只读晋级报告

在 `eval/decision_quality_evaluator.py` 增加只读报告，不提供自动改杠杆入口。只有同时满足以下条件才输出“可人工评审”：

- 生产链路完整率 100%，样本≥100，各 symbol/regime/direction 分桶样本充足；
- 样本外成本后净 EV 的 95% 置信下限>0、PF>1，且 walk-forward 各窗口方向一致；
- 校准/Brier 不劣化，PBO 低于预先冻结阈值，MFE/MAE 未恶化；
- 回撤、波动、L0/L1、成本及可用资金门禁全部通过；
- 最终仍需用户单独确认。

按当前资金与既有负面研究，报告应输出 **NOT_ELIGIBLE**。本轮不修改任何杠杆配置。

## 关键文件

- 新增：`decision/signal_decision_context.py`、对应单元测试。
- 修改：`services/signal_processor.py`、`services/market_regime_engine.py`、`execution/order_executor/_signal_handling.py`、必要的订单跟踪小改、`data/trade_journal.py`、`decision/confidence_calibrator.py`、`orchestration/scheduler/_config_builder.py`、`eval/decision_quality_evaluator.py`、`config.yaml`。
- 不修改任何策略文件，不接入实验 coordinator，不新建平行执行链。

## 验证与发布

1. 单测：缺字段/NaN、陈旧证据、方向分歧 neutral、未校准不伪造概率、EV 边界、平仓穿透、trace 不断链、shadow 零拦截、部分成交、重启恢复与反馈分桶。
2. point-in-time 回放 + walk-forward；不得以现有 MA-cross 简化回测代替本决策链验证。
3. shadow 全量记录后再评估 enforce；链路完整率低于 100% 立即保持/退回 shadow。样本≥100 后若近期 Brier 较早期恶化>30%，停止 enforce 并告警，保留平仓。
4. 工程闭环：备份/提交 → 语法导入 → 复杂度冻结与架构门禁 → 全量回归：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -q --ignore=tests/integration/test_capital_integration.py
```

5. 默认 shadow 的启用/重启仍需用户确认；失败回滚为移除 enforce 并保留原有执行与风控行为。台账记录链路完整率、样本量、校准、EV、MFE/MAE 和 `NOT_ELIGIBLE` 结论。

## 明确不做

不自动跟单、不复活已证伪策略、不放宽任何保护门禁、不自动提升杠杆、不把未校准分数当概率、不用少量样本宣称 AGI 已具备盈利能力。
