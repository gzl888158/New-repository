# 对齐 P32 与 RegimeGate 的 regime 口径（原「regime 源冲突」修正版）

## Context（为什么做、以及与原方案的出入）

用户指令是「按这个方案修复 regime 源冲突」；在勘察推翻前提后已确认**按本修正版范围执行**
（先做一致性对齐，不放宽 RegimeGate 对网格的拦截）。原方案假定：P32 读 `market_regime_engine.get_symbol_regime()`，
RegimeGate 读 `regime_arbiter.arbitrate()`，两个 regime 权威对 ARB 给出 `range` vs `breakout/breakdown` 的矛盾结论，
因此要「把 RegimeArbiter 注入 intelligent_agent，令两者共用同一权威」。

**勘察后发现原方案的前提不成立，实施它将是 no-op**，依据如下：

1. `services/market_regime_engine.py#L1250-L1256` `get_symbol_regime(symbol, include_fusion=True)` 在默认
   `include_fusion=True` 时先走 `_get_fused_regime(symbol)`
   （[L1187-L1208](file:///e:/新建文件夹/okx_quant_trading/services/market_regime_engine.py#L1187-L1208)），
   而后者在 `self._regime_arbiter is not None` 时**直接返回 `arbiter.arbitrate(symbol)` 的结果**。
2. `core/scheduler.py#L1113` 已执行 `self.market_regime_engine.set_regime_arbiter(self.regime_arbiter)`
   （[L1105-L1116](file:///e:/新建文件夹/okx_quant_trading/core/scheduler.py#L1105-L1116)）。
3. 因此 P32 的 `_get_fused_regime_data`（[L475-L485](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L475-L485)）
   与 RegimeGate 的 `_resolve_regime_info`（[L149-L161](file:///e:/新建文件夹/okx_quant_trading/services/regime_gate.py#L149-L161)）
   读的**是同一个 arbiter 调用**。log 中「P32 说 range / gate 说 breakout」不是两个源打架，而是**下游解释差异 + 日志文案误导**。

### 真实缺陷（两处，均在 P32 侧）

**缺陷 1（行为/口径不一致）**：`_select_active_strategies_impl`
（[L569-L686](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L569-L686)）的分支只按
`abs(fused["trend_strength"])` 选路（>0.35 TREND / <0.1 GRID）。当 `regime_str` 为
`breakout / breakdown / reversal` 时：
- `_map_engine_regime_to_local`（[L456-L473](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L456-L473)）
  无对应分支 → 落 `MarketRegime.UNKNOWN`；
- 走 `abs_trend < 0.1` 分支（[L607-L610](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L607-L610)）→
  **把 grid/scalping 置为 active**，并打出误导性日志。

而同一状态下的两处「真闸」都是拒绝 grid/scalping 的：
- P32 自身审计 `_check_regime_compatibility`（[L1408-L1412](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L1408-L1412)）：
  UNKNOWN regime 对 grid/trend **fail-closed 拒绝**；
- `services/regime_gate.py#L32 BREAKOUT_REGIMES = {"breakout","breakdown","reversal"}` +
  [L456-L471](file:///e:/新建文件夹/okx_quant_trading/services/regime_gate.py#L456-L471) 拒绝 mean-reversion。

即「准入」早已一致（都被拒），不一致的是**对外宣告的激活视图与权重**——它经
`_strategy_active_by_symbol` → `_rebuild_strategy_active_global`（[L687-L706](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L687-L706)）
外溢到 `risk/adaptive_controller` 的分配权重，并制造了「系统在反复生成注定被拒的网格信号」的假象。

**缺陷 2（可观测性）**：融合分支日志里 `"range"` 是**硬编码字面量**
（[L610](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L610)，实际 regime_str 不打印）；
RegimeGate 的拒绝文案前缀 `"breakout/breakdown"` 同样是硬编码
（[services/regime_gate.py#L456-L471](file:///e:/新建文件夹/okx_quant_trading/services/regime_gate.py#L456-L471)），
不含真实 regime 值 → 无法事后区分 breakout / breakdown / reversal。

### 顺带澄清：ARB 的 grid 被拦是**合规**的，不是误拦

`services/market_regime_engine.py#L980-L1008`：`breakdown_strength = max(-directional_score, -raw_momentum) > 0.68 + hyst`
且 `directional_score < -0.18` 才判 BREAKDOWN。该判定允许 `trend` 因子分为 0.00 而由 momentum 主导
（这解释了 log 中 ARB `|trend|=0.00` 却仍被 gate 判入 BREAKOUT_REGIMES）。
线上 ARB 的 grid 方向为 `short`（`[FUNNEL] reject ... direction=short`），
即「下跌破位中做多方向均值回归」，正是应拦截的形态。

## 改动清单

### 1. `core/intelligent_agent.py` — 给 breakout/breakdown/reversal 加显式分支（缺陷 1）

在 `_select_active_strategies_impl` 的融合分支内、`abs_trend > 0.35` 之前插入一条平行分支，
口径对齐 RegimeGate 的 `BREAKOUT_REGIMES`：

```python
elif regime_str in ("breakout", "breakdown", "reversal"):
    # 突破/破位/反转：均值回归（网格/剥头皮）显式停用，与 RegimeGate BREAKOUT_REGIMES 口径一致
    target = {"grid": 0.10, "trend": 0.55, "scalping": 0.10, "arbitrage": 0.25}
    active["grid"] = False
    active["scalping"] = False
```

- 权重取值与既有极端态分支（[L598-L600](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L598-L600)）
  同风格：非激活策略保留小权重。
- **不改** `_map_engine_regime_to_local`：其返回值经 `get_market_regime()` 外溢到
  `audit_signal`（[L869](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L869)）、
  `_build_pre_filter_state`（[L1146](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L1146)）与
  `execution/order_executor.py#L3079`（喂给 `trade_auditor.pre_open_audit`）。
  把 breakout 映射成 `HIGH_VOLATILITY` 会新增这些消费方的拒绝面，风险不可控；保持 UNKNOWN 的最小爆炸半径。

### 2. `core/intelligent_agent.py` — 修日志口径（缺陷 2）

[L610](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L610) 的 `"range"` 字面量改为打印真实
`regime_str`（同行替换，LOC 不变）。

### 3. `services/regime_gate.py` — 拒绝文案带上真实 regime（缺陷 2）

[L456-L471](file:///e:/新建文件夹/okx_quant_trading/services/regime_gate.py#L456-L471) 的
`"breakout/breakdown regime blocks ..."` 改为含实际 `regime` 值（同行替换，LOC 不变），
使事后取证可区分 breakout / breakdown / reversal。已核对该区间唯一相关断言
（`tests/unit/test_regime_arbiter.py#L850` 断言 `"range regime blocks"`）属 RANGE 分支，不受影响；
`tests/unit/test_signal_flow_stats.py#L79` 仅为夹具字符串。

### 4. 测试补钉 — `tests/unit/test_auto_strategy_mode.py`

新增用例（该文件为测试文件，不受冻结门的存量文件规则约束）：
- `regime_str="breakdown"` + `trend_strength≈0.0` → `get_active_strategies_for_symbol(symbol)` 中
  `grid=False`、`scalping=False`，`trend=True`；
- 同输入下 `caplog` 断言日志含真实 regime 字样（钉住缺陷 2 的修复）；
- 回归保护：`regime_str="range_bound"` + `|trend|=0.02` 仍是 GRID mode、`grid=True`（防止过度收紧）。

## LOC 约束（硬约束）

`scripts/complexity_freeze.py` 规则 B（[L132-L141](file:///e:/新建文件夹/okx_quant_trading/scripts/complexity_freeze.py#L132-L141)）：
存量文件行数不得增加；规则 C 软上限 150 行（[L43](file:///e:/新建文件夹/okx_quant_trading/scripts/complexity_freeze.py#L43)）。

- `core/intelligent_agent.py`：基线 3926 行，当前 3925 行 → **净增必须 ≤ 0**。
  新增 6 行分支，须在该文件内等量压缩注释/空行（候选：L478-480 三行 docstring 合并、
  L491/L507 冗余注释、L626/L640-L641 注释）。
- `_select_active_strategies_impl` 当前约 118 行，新增 6 行后 124 行 < 150 → 规则 C 不触发。
- `services/regime_gate.py`、`scripts/complexity_baseline.json` 均无新逻辑、只改字面量 → 行数不变。
- 收尾执行 `python scripts/complexity_freeze.py`，要求 PASS 且总 LOC ≤ 234616。

## 验证

1. 定向单测：
   `.\.venv\Scripts\python.exe -m pytest tests/unit/test_auto_strategy_mode.py tests/unit/test_regime_arbiter.py tests/unit/test_signal_quality_regime_alignment.py -q`
2. 全量回归：`.\.venv\Scripts\python.exe -m pytest -q`（本轮基线 3913 passed / 1 deselected；
   已有 1 例 `test_recovery_purity_allows_when_clean` 因读取线上 `data/agi_orchestrator_state.json`
   而隔离污染，与本改动无关）
3. 冻结门：`.\.venv\Scripts\python.exe scripts\complexity_freeze.py` → PASS
4. **重启需用户明确授权**，之后按 `.trae/skills/production-restart/SKILL.md` 执行并复核：
   - `logs\trading_YYYY-MM-DD.log` 中 ARB 不再出现
     `P32: Strategy switch -> GRID mode for ARB-USDT-SWAP`，应出现 breakout/breakdown 分支的留痕；
   - `[FUNNEL] reject ... gate=regime_gate reason=<真实 regime> regime blocks grid mean-reversion`
     能显示具体 regime 值；
   - `risk/adaptive_controller` 的 grid 分配权重不再对 ARB 高配；
   - 无新增持续高频 ERROR/CRITICAL、无新 Traceback。

## 明确不做（避免误导）

- **不做** RegimeArbiter 注入 `intelligent_agent`：已证实是 no-op（§Context 1-3）。
- **不改** `_map_engine_regime_to_local` 的 UNKNOWN 语义。
- **不放宽** RegimeGate 对 breakout/breakdown 下 grid 的拦截：该拦截符合用户「不追涨杀跌、只在趋势确认后
  高抛低吸」的既定策略取向；线上 ARB 被拦的是 `direction=short` 的下跌破位中网格，属正确拦截。
- **不做**引擎侧 breakout/breakdown 判定的「误判」复核：现有全部证据（`breakdown_strength>0.68` 且
  `directional_score<-0.18`，momentum 主导）支持该判定成立，暂无证据表明误判。若重启后仍出现
  「同一个 symbol 在同一分钟既被 gate 判 breakout、又在 P32 落 range_bound 分支」的**同刻**矛盾，
  再单列引擎侧取证任务。

## 预期效果（诚实口径）

本改动**不会直接增加开单量**（ARB 的 grid 准入此前已被 P32 自身 fail-closed 与 RegimeGate 双重拒绝）。
它消除的是：误导性日志、以及 per-symbol 激活视图与分配权重对 grid 的高配。
若用户期望的是「让 ARB/山寨层重新开网格」，那需要的是放宽 `BREAKOUT_REGIMES` 的拦截口径（策略决策），
而非修口径一致性——两者不可混淆。
