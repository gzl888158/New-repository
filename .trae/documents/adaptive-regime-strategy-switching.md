# 多市场环境自适应开单逻辑

## Context

系统 P0+P1+P2 修复后重启 75 分钟零成交。根因：当前市场被判定为 SIDEWAYS/range_bound（震荡），而唯一启用的策略是 trend（grid/scalping 全部 disabled）。IntelligentAgent._check_regime_compatibility 硬编码 `regime == SIDEWAYS → 拒绝趋势策略`，导致所有趋势信号在临门一脚被否决。

系统已有 `_select_active_strategies`（regime 驱动策略权重切换）和 `RegimeGate`（高置信度放行开关），但两套机制被 config.enabled 硬开关阻断——config 层直接禁用了 grid/scalping，即使 IntelligentAgent 判定"该用 grid 了"也不执行。

**目标**：让系统按 regime 自适应启停策略——震荡市启用 grid/scalping，趋势市切回 trend，同时保留用户紧急关停权（false）和 grid 单边行情安全约束。

## 方案：config "auto" 模式 + 高置信度放行

### 1. config.yaml：trend/grid/scalping 改 `enabled: auto`

```yaml
grid:
  enabled: auto  # P2-fix: false→auto 震荡市自适应启用，强趋势由 _check_regime_compatibility 硬拒
scalping:
  enabled: auto  # P2-fix: false→auto 温和震荡启用，低波动由 _check_regime_compatibility 硬拒
trend:
  enabled: auto  # P1-fix: true→auto 趋势市启用，震荡市高置信度放行
```

`auto` = 显式授权 regime 驱动启停；保留 `true`（强制启用）/`false`（紧急关停）语义。

### 2. AdaptiveController._is_strategy_enabled（risk/adaptive_controller.py:1651-1657）

扩展为类型感知：
```python
def _is_strategy_enabled(self, strategy_name: str) -> bool:
    val = self.config.get("strategies", {}).get(strategy_name, {}).get("enabled", True)
    if isinstance(val, bool):
        return val
    if val == "auto":
        return self._auto_strategy_active(strategy_name)
    return bool(val)  # fail-closed
```

新增 `_auto_strategy_active(name)`：
```python
def _auto_strategy_active(self, name: str) -> bool:
    """auto 模式：查 IntelligentAgent 运行时策略激活状态。"""
    if self._intelligent_agent is None:
        return False  # fail-closed
    try:
        active = self._intelligent_agent.get_active_strategies()
        return active.get(name, False)
    except Exception:
        return False
```

同步更新 `_get_enabled_strategy_names`（L331-347）：auto 策略也需包含在列表中供调度执行。

### 3. IntelligentAgent._strategy_active 初值改全 False（core/intelligent_agent.py:324-326）

```python
self._strategy_active: Dict[str, bool] = {
    "grid": False, "trend": False, "scalping": False, "arbitrage": False
}
```

原全 True 会导致首启无 regime 数据时全策略放行。改全 False 强制依赖 `_select_active_strategies` 首跑刷新——fail-closed。

### 4. IntelligentAgent._check_regime_compatibility 高置信度放行（core/intelligent_agent.py:1275-1279）

对齐 RegimeGate `range_bound_trend_allow_high_confidence=True` 口径：
```python
if "trend" in strategy_lower and regime == MarketRegime.SIDEWAYS:
    fused = self._get_fused_regime_data(symbol)
    conf = fused.get("confidence", 0.0) if fused else 0.0
    if conf >= 0.60:  # 对齐 RegimeGate._range_trend_confidence_threshold
        return True, f"趋势高置信度放行 (conf={conf:.2f})"
    return False, f"震荡市趋势需 conf>=0.60 (now {conf:.2f})"
```

LOW_VOLATILITY 分支同理加高置信度放行（避免一刀切禁用）。

grid + STRONG_TREND 硬拒（L1269-1273）保持不变——这是 SOL 18.83U 亏损的安全约束。

### 5. StrategyManager 适配 auto 模式

搜索 `StrategyManager.get_enabled_strategy_names()` 实现（risk/adaptive_controller.py:331-347 已查到），确保 auto 模式策略被包含在启用列表中。如 StrategyManager 也硬读 config.enabled，需同步扩展。

## 安全双保险

| 防护层 | 机制 | 文件:行 |
|--------|------|---------|
| config 层 | `false` 紧急关停 | config.yaml |
| IntelligentAgent | grid + STRONG_TREND/HIGH_VOL 硬拒 | intelligent_agent.py:1269-1273 |
| IntelligentAgent | 极端状态 grid active=False | intelligent_agent.py:557-562 |
| _select_active_strategies | confidence<0.5 不切换 | intelligent_agent.py:553 |
| _select_active_strategies | 5 分钟冷却期 | intelligent_agent.py:328 |
| RegimeGate | range_bound 趋势需 conf>=0.60 | regime_gate.py:92-94 |

## 验证

1. **单元测试**（新增 `tests/unit/test_auto_strategy_mode.py`）：
   - config `enabled: auto` → `_is_strategy_enabled` 查 `_strategy_active`
   - `_strategy_active` 全 False 初值 → auto 策略首启禁用
   - `_select_active_strategies` 切换后 → auto 策略启用
   - `_check_regime_compatibility` SIDEWAYS + conf>=0.60 → 放行
   - `_check_regime_compatibility` SIDEWAYS + conf<0.60 → 拒绝
   - grid + STRONG_TREND → 仍硬拒
2. **回归**：`pytest tests/` 确保 3553+ tests pass
3. **手动验证**：重启后看日志确认策略按 regime 切换（`P32: Strategy switch -> GRID mode`）
