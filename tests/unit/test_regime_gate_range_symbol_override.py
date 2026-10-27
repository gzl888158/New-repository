"""range_bound 全局标签下 trend 跟随策略的币种级 regime 豁免。

实证背景（2026-10-18）：BTC 4H 震荡（trend_score=+0.04）而 XRP 强空头趋势
（trend_score=-0.62，ADX=46.8），引擎以基准币种输出全局 range_bound，RegimeGate
range 分支原逻辑不查币种 regime，trend 信号一刀切拦截 → 顺势做空信号被误杀；
同时生产接线未传 regime_arbiter，_get_symbol_regime_info 恒回退全局标签。
修复后 range 分支直查 engine.get_symbol_regime：币种 trend regime 强度 >= 阈值
且方向一致时放行；逆势/弱趋势维持原拦截，高置信度豁免与均值回归路径不变。
"""

from services.regime_gate import RegimeGate


class _StubEngine:
    def __init__(self, global_regime="range_bound", global_strength=0.35, symbols=None):
        self._global = {"regime": global_regime, "strength": global_strength}
        self._symbols = symbols or {}

    def get_regime(self):
        return dict(self._global)

    def get_symbol_regime(self, symbol, include_fusion=True):
        return self._symbols.get(symbol, {})

    def is_symbol_data_fresh(self, symbol):
        return True


def _gate(symbols):
    return RegimeGate(_StubEngine(symbols=symbols), config={})


BEAR_STRONG = {"XRP-USDT-SWAP": {"regime": "trend_bearish", "strength": 0.72}}


class TestRangeSymbolTrendOverride:
    def test_symbol_bearish_allows_trend_short(self):
        r = _gate(BEAR_STRONG).evaluate("XRP-USDT-SWAP", "trend", "open", "short", 0.45)
        assert r.allowed and "sym=trend_bearish" in r.reason

    def test_symbol_bearish_blocks_counter_trend_long(self):
        r = _gate(BEAR_STRONG).evaluate("XRP-USDT-SWAP", "trend", "open", "long", 0.45)
        assert not r.allowed and r.action == "reject"

    def test_counter_direction_high_confidence_escape_hatch(self):
        r = _gate(BEAR_STRONG).evaluate("XRP-USDT-SWAP", "trend", "open", "long", 0.65)
        assert r.allowed

    def test_weak_symbol_trend_still_blocked(self):
        g = _gate({"SUI-USDT-SWAP": {"regime": "trend_bearish", "strength": 0.30}})
        r = g.evaluate("SUI-USDT-SWAP", "trend", "open", "short", 0.45)
        assert not r.allowed and r.action == "reject"

    def test_missing_symbol_data_falls_back_to_confidence_hatch(self):
        r = _gate({}).evaluate("ARB-USDT-SWAP", "trend", "open", "short", 0.65)
        assert r.allowed

    def test_missing_symbol_data_low_confidence_blocked(self):
        r = _gate({}).evaluate("ARB-USDT-SWAP", "trend", "open", "short", 0.45)
        assert not r.allowed and r.action == "reject"

    def test_engine_without_symbol_api_keeps_legacy_behavior(self):
        class _LegacyEngine:
            def get_regime(self):
                return {"regime": "range_bound", "strength": 0.35}

            def is_symbol_data_fresh(self, symbol):
                return True

        r = RegimeGate(_LegacyEngine(), config={}).evaluate("XRP-USDT-SWAP", "trend", "open", "short", 0.45)
        assert not r.allowed and r.action == "reject"

    def test_mean_reversion_path_unaffected(self):
        r = _gate(BEAR_STRONG).evaluate("XRP-USDT-SWAP", "grid", "open", "long", 0.50)
        assert r.allowed
