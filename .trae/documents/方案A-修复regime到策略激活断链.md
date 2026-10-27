# 方案 A：修复 regime → 策略激活断链，让 `enabled: auto` 真正生效

## Context（为什么做这件事）

`config.yaml` 中 `strategies.grid / scalping / trend` 均为 `enabled: auto`（见 [config.yaml](file:///e:/新建文件夹/okx_quant_trading/config.yaml#L411-L412)、[L474-L475](file:///e:/新建文件夹/okx_quant_trading/config.yaml#L474-L475)、[L600-L601](file:///e:/新建文件夹/okx_quant_trading/config.yaml#L600-L601)），语义是「由运行时 regime 裁决是否启用」。

但实盘取证表明这条闭环是**断的**：

1. `IntelligentAgent` 的全局 `_strategy_active` 初值全 False（fail-closed，[intelligent_agent.py L332-L334](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L332-L334)），且 `_load_state()` **不恢复**该字段（持久化文件 [data/intelligent_agent_state.json](file:///e:/新建文件夹/okx_quant_trading/data/intelligent_agent_state.json) 中无 `strategy_active` 键）。
2. 它只能被 `_select_active_strategies_impl` 的两条分支写入：融合分支 [L607-L613](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L607-L613) 或 旧版回退分支 [L682-L688](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L682-L688)。
3. **融合分支进不去**：入口 [\_get_fused_regime_data L488-L490](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L488-L490) 在 `regime == "unknown"` 时直接 `return None`。实盘 regime 确为 `unknown`——证据是决策统计里的拒绝理由 `未知 regime 不放行 grid（fail-closed）`（×3，[state json L265](file:///e:/新建文件夹/okx_quant_trading/data/intelligent_agent_state.json#L265)）以及 `/api/analysis/intelligent` 的实测输出。
4. **旧版回退分支也进不去**：它依赖 `_market_snapshots[symbol]` ≥ 5（[L624-L626](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L624-L626)），唯一写入方 `update_market_state` 在生产**无调用方**——证据：state json 中 `last_market_update: null`（[L270](file:///e:/新建文件夹/okx_quant_trading/data/intelligent_agent_state.json#L270)）。
5. **调度侧接线存在但无观测**：`_compute_feedback_loop`（注册于 [scheduler.py L3300](file:///e:/新建文件夹/okx_quant_trading/core/scheduler.py#L3300)，每 10s × 7 symbol）已调用 `refresh_strategy_weights`（[L3984-L3992](file:///e:/新建文件夹/okx_quant_trading/core/scheduler.py#L3984-L3992)，属**未提交**的工作区改动），但整段被 `except Exception: pass` 吞掉。
6. 结果：**全部留存的日志里 `P32: Strategy switch` 出现 0 次**，`core.intelligent_agent` 模块产出 0 行日志；而 `StrategyManager: auto-started grid/scalping/trend` 在每次重启后都触发（最近 16:49:58）——说明 auto 判定事实上**没有可解释的 regime 依据**，且整条链路**不可观测**。
7. 附带量纲错误：调度侧把 `trend_strength`（0~1）当作 `adx` 传入（[scheduler.py L3986-L3988](file:///e:/新建文件夹/okx_quant_trading/core/scheduler.py#L3986-L3988)），而旧版 ADX 分支按 0~100 与 25/20 比较（[L655-L660](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L655-L660)）——即使回退分支可达，趋势也永远无法被激活。
8. 激活映射自身不一致：`active` 默认**全 True**（[L567](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L567)），任何一条可达路径一旦写入就会 fail-open 全放行；而"无数据"时又是 fail-closed 全 False。

**目标**：用**生产可用的真实数据**（引擎已提供 per-symbol ADX/DI 明细，`get_symbol_trend_detail`，由 `/api/analysis/intelligent` 实测存活）把 auto 判定接地；无证据时保持 fail-closed 且**必须留日志**；并让 `P32: Strategy switch` 可被取证。

## 改动清单

### 1. `core/intelligent_agent.py` — 让融合数据在 "unknown regime" 下仍可用
- 修改 `_get_fused_regime_data`（[L476-L511](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L476-L511)）：
  - 先把 `get_symbol_trend_detail(symbol)` 取到手（**提前到 unknown 判定之前**，复用已有 [L494-L499](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L494-L499) 逻辑）。
  - `regime == "unknown"` 时不再无条件 `return None`：若 detail 中存在可用 ADX（`adx > 0`），则**用真实 ADX/DI 合成** `regime_str`（`trend_up / trend_down / range_bound`，按 ADX 阈值 + `direction` 定向），`trend_strength` 由 `adx_strength` 归一化，`confidence` 取一个"数据可用但不虚高"的确定性值（不伪造 1.0）。
  - 只有「regime 未知 **且** 无可用 ADX 明细」时才返回 `None`。
- 异常路径保持 fail-closed：任何 `except` 仍返回 `None`，但日志级别由 `debug` 提到可取证级别。

### 2. `core/intelligent_agent.py` — 消除静默 no-op 与 fail-open 不一致
- `_select_active_strategies_impl` 的 `fused is None` 回退分支（[L623-L626](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L623-L626)）：当前 `snapshots` 不足时**静默 return**。改为：先尝试用**传入的 adx/atr 实值**（来自调度侧真实 ADX）判断，只有连 adx/atr 都缺失时才走 fail-closed，并**输出一条明确 INFO/WARNING**说明"无 regime 证据 → auto 保持禁用 + symbol"。
- 激活映射一致性：`fused is None` 的 fail-closed 路径**不得**用默认全 True 的 `active` 去覆盖 `_strategy_active`；只在有真实证据时写入 per-symbol 视图。（`active` 默认全 True 的 fail-open 行为须受证据门控）

### 3. `core/scheduler.py` — 修正量纲 + 可观测
- `_compute_feedback_loop` 的 `refresh_strategy_weights` 调用（[L3984-L3992](file:///e:/新建文件夹/okx_quant_trading/core/scheduler.py#L3984-L3992)）：
  - `adx` 改为传**真实 ADX**（来自 `market_regime_engine.get_symbol_trend_detail(symbol)` 的 `adx`，已实测存活），而不是 `trend_strength`；`atr` 传与旧版分支期望口径一致的 ATR 比例。
  - `except Exception: pass` → 记录 `debug/warning`（约 1 行，保持异常不影响交易）。

### 4. `risk/adaptive_controller.py` — 统一 auto 语义
- `_is_strategy_enabled` / `_auto_strategy_active`（[L1804-L1823](file:///e:/新建文件夹/okx_quant_trading/risk/adaptive_controller.py#L1804-L1823)）与 `get_active_strategies_for_symbol`（[intelligent_agent L717-L722](file:///e:/新建文件夹/okx_quant_trading/core/intelligent_agent.py#L717-L722)）：确保**存在 symbol 上下文时统一走 per-symbol 视图**，避免「分配侧判开 / 策略侧判关」分裂。仅做必要的最小改动，不重构调用约定。

### 5. 测试（钉住行为，不新增生产文件）
在 [tests/unit/test_auto_strategy_mode.py](file:///e:/新建文件夹/okx_quant_trading/tests/unit/test_auto_strategy_mode.py) 内补充：
- regime=`unknown` + 有真实 ADX 明细 → 合成 regime 生效 → per-symbol 视图被写入 → `_auto_strategy_active(name, symbol)` 为 True。
- regime=`unknown` + 无 ADX 明细 → 返回 `None` → **fail-closed False**，且不覆盖既有视图。
- 调度侧量纲：传入真实 ADX（>25）能触发趋势激活；传 `trend_strength`(0~1) 不再能误触发（回归防护）。
- `_select_active_strategies_impl` 的 no-op 路径必须产出日志（用 `caplog` 断言）。

## 验证

1. 定向单测：`.\\.venv\\Scripts\\python.exe -m pytest tests/unit/test_auto_strategy_mode.py -q`
2. 全量回归：`.\\.venv\\Scripts\\python.exe -m pytest -q`（基线 3907 passed）
3. 复杂度冻结门：`.\\.venv\\Scripts\\python.exe scripts\\complexity_freeze.py`
   - **硬约束**：生产 LOC 基线 234207，当前 234193（仅 14 行余量）；**存量文件行数不得增加**，`core/intelligent_agent.py` / `core/scheduler.py` / `risk/adaptive_controller.py` 的净增行必须用等量删减化解（优先删注释/死代码）。
4. **需要用户明确授权后重启**（`stop.py` + `start.py`，见 production-restart 技能），然后：
   - `logs\\trading_YYYY-MM-DD.log` 中 `P32: Strategy switch` 出现（当前为 0 次）；
   - `core.intelligent_agent` 模块日志不再为 0 行；
   - `据实核对` auto 判定依据：`/api/analysis/intelligent` 的 per-symbol ADX 与激活结果一致；
   - 无新增 c 持续高频 ERROR/CRITICAL、无新 Traceback。

## 已知待解观测（重启后一并取证）

当前存在一处未能静态解释的现象：auto 门判定为 True（三策略每轮重启都被 auto-start），但任何日志里都没有对应的 `P32: Strategy switch`。第 3/2 步加入的观测日志将在重启后直接判定：到底是「走了一条不落日志的路径」，还是「该模块日志未落地」。这会决定是否还需要追加第 6 步之外的修补。
