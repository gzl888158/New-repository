"""#382 —— 漏斗归因必须区分「优先级压制」与「市场状态否决」（第 85 轮）

起因（实盘取证，2026-11-26 00:41 boot → 01:42，engine pid 69984）：
聚焦对 spot_grid × SUI-USDT 在 01:17:19 / 01:20:01 / 01:37:04 / 01:39:27 连续被
`strategy_priority_blocked` 否决，而同分钟的引擎自报 regime 是 `range_bound`
（`services.market_regime_engine:_update_regime:307`）。真正否决它的是
`_check_strategy_priority` 末尾的 regime 尾检（`adjustment=0.50`），而 0.50 恰好是
`MarketRegime.REVERSAL` 表里的 `spot_grid` 值——同窗 `[RegimeArbiter] conflict
symbol=None main=range_bound detector=reversal strategy=detector_reversal_override
resolved=reversal` 证明 `get_position_adjustment()` 读的是 **融合后** 的 regime。

⇒ 三处不可回答：
1. 漏斗把 regime 门的决定记成 `strategy_priority_blocked`（运营者看到的门名与实际否决者不符）；
2. regime 尾检的 `return False` 不经过 `_consecutive_blocks`，所以「连续阻塞 5 次强制放行」的
   防饥饿出口对这一类否决**结构上永远不会触发**（本文件用断言把这一点钉住，是否要放行留给运营者裁）；
3. 日志只渲染主引擎的 regime，不渲染门实际使用的融合 regime ⇒ 无法核对。

本测试只钉 **可见性与归因**，不钉任何放行条件的放宽：`_check_strategy_priority` 的
真值表（谁被挡、谁通过）在改动前后必须逐条一致。
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from services.signal_processor import SignalProcessor  # noqa: E402


class _Regime:
    """最小 regime 引擎替身：融合态 reversal / 主引擎态 range_bound，spot_grid 罚到 0.5。"""

    def __init__(self, adjustment=0.5, fused="reversal", main="range_bound", raises=False):
        self._adjustment = adjustment
        self._fused = fused
        self._main = main
        self._raises = raises

    def get_strategy_recommendation(self, name):
        if self._raises:
            raise RuntimeError("regime engine unavailable")
        return {
            "strategy": name,
            "adjustment_factor": self._adjustment,
            "regime": self._fused,
            "confidence": 0.62,
            "action": "decrease" if self._adjustment < 0.9 else "maintain",
        }

    def get_regime(self, include_fusion=True):
        return {"regime": self._main if not include_fusion else self._fused}


def _sp(regime_engine=None, priority_map=None):
    """绕开重型 __init__，只装配本门用到的字段。"""
    sp = object.__new__(SignalProcessor)
    sp._priority_map = priority_map if priority_map is not None else {
        "arbitrage": 4, "scalping": 2, "trend": 2, "grid": 2,
        "spot_grid": 2, "spot_martingale": 2,
    }
    sp._consecutive_blocks = {}
    sp._max_consecutive_blocks = 5
    sp._last_signal_time = {}
    sp._cooldown_map = {}
    sp._regime_engine = regime_engine
    return sp


def _call(sp, symbol="SUI-USDT", strategy="spot_grid", direction="long", confidence=0.6):
    out = sp._check_strategy_priority(symbol, strategy, direction, confidence, None)
    return out


# ── 真值表不得改变 ─────────────────────────────────────────

def test_regime_veto_still_blocks():
    """regime 罚分 <0.7 时仍然否决——本轮不放宽任何开仓条件。"""
    sp = _sp(_Regime(adjustment=0.5))
    out = _call(sp)
    ok = out[0] if isinstance(out, tuple) else out
    assert ok is False


def test_regime_friendly_still_passes():
    """range_bound 友好档（>=0.7）时放行，与改前一致。"""
    sp = _sp(_Regime(adjustment=1.0))
    out = _call(sp)
    ok = out[0] if isinstance(out, tuple) else out
    assert ok is True


def test_priority_block_still_blocks():
    """同标的更高优先级策略 60s 内出过信号 ⇒ 仍被优先级压制（真值不变）。"""
    from datetime import datetime
    sp = _sp(_Regime(adjustment=1.0))
    sp._last_signal_time["SUI-USDT:arbitrage:long"] = datetime.now()
    out = _call(sp, strategy="spot_grid", direction="long")
    ok = out[0] if isinstance(out, tuple) else out
    assert ok is False


# ── #382 归因 ─────────────────────────────────────────────

def test_returns_reason_pair():
    """门必须同时给出「是否放行」与「归因」，调用方才有可能把漏斗记对。"""
    sp = _sp(_Regime(adjustment=0.5))
    out = _call(sp)
    assert isinstance(out, tuple) and len(out) == 2, f"期望 (bool, str)，实际 {out!r}"
    ok, reason = out
    assert ok is False
    assert isinstance(reason, str)


def test_regime_veto_attributed_to_regime_gate():
    """regime 否决必须记成 regime_gate 层，而不是 strategy_priority。"""
    sp = _sp(_Regime(adjustment=0.5, fused="reversal"))
    ok, reason = _call(sp)
    assert ok is False
    layer, code = SignalProcessor._classify_reject_reason(reason)
    assert layer == "regime_gate", f"归因层应为 regime_gate，实际 {layer}（reason={reason}）"
    assert code == reason


def test_regime_veto_reason_carries_both_regimes():
    """归因串必须同时带上「门用的融合 regime」与「主引擎自报 regime」——
    只有两者并列，01:17 那种 range_bound 与 reversal 打架的情形才可核对。"""
    sp = _sp(_Regime(adjustment=0.5, fused="reversal", main="range_bound"))
    ok, reason = _call(sp)
    assert "reversal" in reason
    assert "0.50" in reason
    assert "range_bound" in reason, f"归因里看不到主引擎 regime ⇒ 冲突不可复核：{reason}"


def test_priority_veto_reason_unchanged():
    """优先级压制的归因保持 strategy_priority_blocked，避免把两个门混成一个新词。"""
    from datetime import datetime
    sp = _sp(_Regime(adjustment=1.0))
    sp._last_signal_time["SUI-USDT:arbitrage:long"] = datetime.now()
    ok, reason = _call(sp, strategy="spot_grid")
    assert ok is False
    assert reason == "strategy_priority_blocked"


def test_pass_carries_empty_reason():
    sp = _sp(_Regime(adjustment=1.0))
    ok, reason = _call(sp)
    assert ok is True
    assert reason == ""


def test_regime_engine_failure_is_attributed_and_blocks():
    """regime 引擎抛异常：过去会把异常直接抛给上层（信号静默消失、无漏斗归因）；
    现在必须「否决 + 可归因」。判据方向不变：拿不到 regime 就不放行开仓。"""
    sp = _sp(_Regime(raises=True))
    ok, reason = _call(sp)
    assert ok is False
    layer, _ = SignalProcessor._classify_reject_reason(reason)
    assert layer == "regime_gate"
    assert "unavailable" in reason


def test_regime_defer_is_countable():
    """防饥饿出口对 regime 否决永不触发（它不碰 `_consecutive_blocks`），
    所以这类否决至少要**单独计数**，否则「一直不出单」无法与「偶尔让路」区分。"""
    sp = _sp(_Regime(adjustment=0.5))
    for _ in range(4):
        _call(sp)
    assert getattr(sp, "_regime_defer_counts", None), "regime 否决没有任何计数器 ⇒ 不可归因"
    key = "SUI-USDT:spot_grid"
    assert sp._regime_defer_counts.get(key, 0) == 4
    # 钉住「结构上饿不死也放不出来」这件事本身：优先级否决进 _consecutive_blocks，
    # regime 否决不进 ⇒ 5 次强制放行救不了 regime 否决（是否要救，属运营者裁量，见 #382）。
    assert sp._consecutive_blocks.get(key, 0) == 0


def test_dead_letter_uses_returned_reason():
    """调用方必须把门返回的归因原样推给死信，不能在门外再拼一个固定字符串。"""
    src_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "services", "signal_processor.py")
    with open(src_path, encoding="utf-8") as f:
        src = f.read()
    assert 'self._push_dead_letter(signal_dict, "strategy_priority_blocked")' not in src, \
        "#382：调用方写死 reason ⇒ regime 否决仍会被记成 strategy_priority"
    assert "priority_reason" in src


@pytest.mark.parametrize("reason,layer", [
    ("regime_gate:spot_grid_regime_incompatible:reversal@0.50", "regime_gate"),
    ("strategy_priority_blocked", "strategy_priority"),
])
def test_classifier_maps_both_layers(reason, layer):
    assert SignalProcessor._classify_reject_reason(reason)[0] == layer
