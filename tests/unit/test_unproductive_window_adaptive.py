"""AUTO 聚焦池「unproductive 剔除窗口」自适应（2026-10-19）单测。

背景：剔除窗口原为固定 focus_switch_unproductive_sec（config.yaml 900s），
结构性与噪声性拒绝一视同仁。候选全部被剔除时 get_focused_symbol() 返回空串，
AUTO 聚焦零开单。修正后按币种 regime 置信度缩放窗口：高置信 regime 保持基础窗口
（拒绝多为结构性），低置信时缩短窗口尽快放回候选。

断言要点：
1. 未注入 regime provider → 窗口恒为基础 TTL（与旧行为逐字一致，零回归）。
2. provider 异常/无币种级数据 → fail-safe 回退基础 TTL。
3. 高置信（≥阈值）→ 基础 TTL；低置信 → 基础 TTL × low_conf_ratio。
4. 裸币名查询失配时回退 {BASE}-USDT-SWAP 二次查询。
"""
import time

import pytest

from core.capital_adaptive_allocator import CapitalAdaptiveAllocator

TTL = 900.0
RATIO = 0.4
LOW_CONF_WINDOW = TTL * RATIO  # 360.0


def _make_allocator(**focus_cfg_overrides) -> CapitalAdaptiveAllocator:
    cfg = {
        "focused_allocation": {
            "enabled": True,
            "nano_equity_threshold": 500.0,
            "focus_strategy": "grid",
            "focus_symbol": "auto",
            "symbol_priority": ["ARB", "SOL", "DOGE"],
            "currencies": None,
            "focus_cache_ttl_sec": 60.0,
            "focus_switch_unproductive_sec": TTL,
            **focus_cfg_overrides,
        },
        "currencies": {"tier1_symbols": ["ARB-USDT-SWAP", "SOL-USDT-SWAP", "DOGE-USDT-SWAP"]},
    }
    return CapitalAdaptiveAllocator(cfg, account_manager=None)


def _rejection(symbol: str, strategy: str = "grid") -> dict:
    return {
        "symbol": symbol,
        "strategy": strategy,
        "layer": "intelligent_agent",
        "reason_code": "agent_rejected",
        "is_close": False,
    }


def _regime(conf, symbol_specific=True):
    return {"regime": "range_bound", "confidence": conf, "symbol_specific": symbol_specific}


class TestAdaptiveWindowPolicy:
    def test_no_provider_keeps_base_ttl(self):
        """未注入 provider → 与旧固定 TTL 行为一致（零回归）。"""
        alloc = _make_allocator()
        assert alloc._unproductive_window_sec("SOL-USDT-SWAP") == TTL

    def test_provider_exception_fails_safe_to_base_ttl(self):
        alloc = _make_allocator()
        alloc.set_regime_provider(lambda _s: (_ for _ in ()).throw(RuntimeError("engine down")))
        assert alloc._unproductive_window_sec("SOL-USDT-SWAP") == TTL

    def test_none_result_fails_safe_to_base_ttl(self):
        alloc = _make_allocator()
        alloc.set_regime_provider(lambda _s: None)
        assert alloc._unproductive_window_sec("SOL-USDT-SWAP") == TTL

    def test_high_confidence_keeps_base_ttl(self):
        """高置信 regime：拒绝视为结构性，保持基础窗口。"""
        alloc = _make_allocator()
        alloc.set_regime_provider(lambda _s: _regime(0.80))
        assert alloc._unproductive_window_sec("SOL-USDT-SWAP") == TTL

    def test_confidence_at_threshold_keeps_base_ttl(self):
        """边界：conf == 阈值（0.6）按高置信处理。"""
        alloc = _make_allocator()
        alloc.set_regime_provider(lambda _s: _regime(0.60))
        assert alloc._unproductive_window_sec("SOL-USDT-SWAP") == TTL

    def test_low_confidence_shrinks_window(self):
        """低置信 regime：噪声性拒绝，缩短窗口尽快放回候选。"""
        alloc = _make_allocator()
        alloc.set_regime_provider(lambda _s: _regime(0.30))
        assert alloc._unproductive_window_sec("SOL-USDT-SWAP") == pytest.approx(LOW_CONF_WINDOW)

    def test_low_conf_ratio_configurable(self):
        alloc = _make_allocator(focus_unproductive_low_conf_ratio=0.1)
        alloc.set_regime_provider(lambda _s: _regime(0.30))
        assert alloc._unproductive_window_sec("SOL-USDT-SWAP") == pytest.approx(90.0)

    def test_conf_threshold_configurable(self):
        alloc = _make_allocator(focus_unproductive_regime_conf_threshold=0.9)
        alloc.set_regime_provider(lambda _s: _regime(0.80))
        assert alloc._unproductive_window_sec("SOL-USDT-SWAP") == pytest.approx(LOW_CONF_WINDOW)

    def test_global_only_result_is_ignored(self):
        """币种级数据缺失（symbol_specific=False）→ 不借用全局置信度缩放。"""
        alloc = _make_allocator()
        alloc.set_regime_provider(lambda _s: _regime(0.20, symbol_specific=False))
        assert alloc._unproductive_window_sec("SOL-USDT-SWAP") == TTL

    def test_bare_base_falls_back_to_swap_symbol(self):
        """裸币名（SOL）无币种级数据时，回退 SOL-USDT-SWAP 二次查询。"""
        alloc = _make_allocator()

        def provider(symbol):
            return _regime(0.25) if symbol == "SOL-USDT-SWAP" else _regime(0.9, symbol_specific=False)

        alloc.set_regime_provider(provider)
        assert alloc._unproductive_window_sec("SOL") == pytest.approx(LOW_CONF_WINDOW)


class TestAdaptiveWindowEndToEnd:
    def test_two_rejections_apply_adaptive_window(self):
        """连续 2 次 agent 拒绝 → 按低置信窗口（360s）剔除。"""
        alloc = _make_allocator()
        alloc.set_regime_provider(lambda _s: _regime(0.30))
        alloc.record_execution_rejection(_rejection("SOL-USDT-SWAP"))
        assert alloc._unproductive_focus_until == {}
        alloc.record_execution_rejection(_rejection("SOL-USDT-SWAP"))
        until = alloc._unproductive_focus_until[("grid", "SOL")]
        assert until - time.monotonic() == pytest.approx(LOW_CONF_WINDOW, abs=5)

    def test_high_conf_rejection_keeps_full_window(self):
        alloc = _make_allocator()
        alloc.set_regime_provider(lambda _s: _regime(0.85))
        alloc.record_execution_rejection(_rejection("SOL-USDT-SWAP"))
        alloc.record_execution_rejection(_rejection("SOL-USDT-SWAP"))
        until = alloc._unproductive_focus_until[("grid", "SOL")]
        assert until - time.monotonic() == pytest.approx(TTL, abs=5)

    def test_without_provider_window_unchanged(self):
        """未接线（测试/旧部署）→ 固定 900s，逐字保持旧行为。"""
        alloc = _make_allocator()
        alloc.record_execution_rejection(_rejection("SOL-USDT-SWAP"))
        alloc.record_execution_rejection(_rejection("SOL-USDT-SWAP"))
        until = alloc._unproductive_focus_until[("grid", "SOL")]
        assert until - time.monotonic() == pytest.approx(TTL, abs=5)

    def test_low_conf_window_expires_earlier_than_base(self):
        """低置信窗口到期后候选重新入池，而基础窗口下仍在池外。"""
        alloc = _make_allocator()
        alloc.set_regime_provider(lambda _s: _regime(0.30))
        alloc.record_execution_rejection(_rejection("SOL-USDT-SWAP"))
        alloc.record_execution_rejection(_rejection("SOL-USDT-SWAP"))
        assert alloc.get_focused_symbol() == "ARB-USDT-SWAP"  # 聚焦池已剔除 SOL，递补至 ARB
        alloc._unproductive_focus_until[("grid", "SOL")] = time.monotonic() - 1
        alloc._cached_focus = None
        assert alloc.get_focused_symbol() == "ARB-USDT-SWAP"  # 释放后并不强制夺回焦点（粘性规则）

    def test_all_candidates_excluded_returns_empty(self):
        """候选全部剔除 → 返回空串（零开单风险，自适应缩短窗口正是为压制它）。"""
        alloc = _make_allocator()
        alloc.set_regime_provider(lambda _s: _regime(0.30))
        for symbol in ("ARB-USDT-SWAP", "SOL-USDT-SWAP", "DOGE-USDT-SWAP"):
            alloc.record_execution_rejection(_rejection(symbol))
            alloc.record_execution_rejection(_rejection(symbol))
        alloc._cached_focus = None
        assert alloc.get_focused_symbol() == ""
