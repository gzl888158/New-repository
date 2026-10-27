"""D1-a：币种级行情新鲜度透传 — 引擎判定 + RegimeGate 门控。

背景：门控原先只消费基准币种（BTC）regime 的 data_stale，目标币种采集失败时其
regime 标签仍是上一次成功采集的陈旧读数，据此放行的开仓信号会被下游（ADX/单边
行情判定）必然否决，形成「看似有信号、实际零成交」的假象。本文件覆盖：

  P0  MarketRegimeEngine.is_symbol_data_fresh 的宽限期口径与未监控币种语义
  P0  _collect_factor_data 成功采集时刷新币种级时间戳
  P0  RegimeGate 对陈旧币种的开仓信号 fail-closed 拒绝（含 arbiter 来源）
  P0  平仓信号不受影响、开关关闭时保持历史行为、旧引擎接口不改变行为
"""

import time
from datetime import datetime

from services.market_regime_engine import MarketRegime, MarketRegimeEngine
from services.regime_arbiter import RegimeArbiter
from services.regime_gate import RegimeGate


# ═══════════════════════════════════════════════════════════════
# 引擎侧：is_symbol_data_fresh
# ═══════════════════════════════════════════════════════════════

def _engine(watched=("BTC-USDT-SWAP", "XRP-USDT-SWAP"), grace=120.0) -> MarketRegimeEngine:
    return MarketRegimeEngine({"market_regime": {
        "watched_symbols": list(watched),
        "stale_grace_seconds": grace,
    }})


class TestSymbolDataFreshness:
    def test_unwatched_and_empty_symbol_are_fresh(self):
        """未监控币种 / 空 symbol：无币种级依据 → 新鲜，保持历史行为。"""
        eng = _engine()
        assert eng.is_symbol_data_fresh("ARB-USDT-SWAP") is True
        assert eng.is_symbol_data_fresh("") is True

    def test_successful_collection_is_fresh(self):
        eng = _engine()
        eng._data_collection_ok = {"BTC-USDT-SWAP": True, "XRP-USDT-SWAP": True}
        eng._symbol_last_ok_time = {"XRP-USDT-SWAP": time.time()}
        assert eng.is_symbol_data_fresh("XRP-USDT-SWAP") is True

    def test_never_collected_watched_symbol_is_stale(self):
        """监控范围内但从未成功采集过 → 无任何可供 regime 计算的行情，判定陈旧。"""
        eng = _engine()
        eng._data_collection_ok = {"BTC-USDT-SWAP": True, "XRP-USDT-SWAP": False}
        assert eng.is_symbol_data_fresh("XRP-USDT-SWAP") is False

    def test_single_failed_cycle_within_grace_is_fresh(self):
        """宽限期内的单次采集失败不算陈旧（与基准币种同口径，避免网络抖动误杀）。"""
        eng = _engine(grace=120.0)
        eng._data_collection_ok = {"BTC-USDT-SWAP": True, "XRP-USDT-SWAP": False}
        eng._symbol_last_ok_time = {"XRP-USDT-SWAP": time.time() - 30.0}
        assert eng.is_symbol_data_fresh("XRP-USDT-SWAP") is True

    def test_failed_beyond_grace_is_stale(self):
        eng = _engine(grace=120.0)
        eng._data_collection_ok = {"BTC-USDT-SWAP": True, "XRP-USDT-SWAP": False}
        eng._symbol_last_ok_time = {"XRP-USDT-SWAP": time.time() - 300.0}
        assert eng.is_symbol_data_fresh("XRP-USDT-SWAP") is False

    async def test_collect_factor_data_refreshes_symbol_timestamp(self):
        """成功采集的币种刷新时间戳；失败币种不刷新（供宽限期判定）。"""
        eng = _engine()
        eng.okx_client = object()

        async def _fake_collect(symbol):
            return symbol == "BTC-USDT-SWAP"

        eng._collect_symbol_data = _fake_collect
        eng._symbol_last_ok_time = {}

        await eng._collect_factor_data()

        assert eng._data_collection_ok == {"BTC-USDT-SWAP": True, "XRP-USDT-SWAP": False}
        assert "BTC-USDT-SWAP" in eng._symbol_last_ok_time
        assert "XRP-USDT-SWAP" not in eng._symbol_last_ok_time


def test_symbol_regime_respects_failure_grace_in_regime_gate():
    eng = _engine()
    eng._current_regime = MarketRegime.RANGE_BOUND
    eng._data_collection_ok = {"BTC-USDT-SWAP": True, "XRP-USDT-SWAP": False}
    eng._symbol_last_ok_time = {"XRP-USDT-SWAP": time.time() - 30.0}
    arbiter = RegimeArbiter(main_engine=eng, detector=None)
    gate = RegimeGate(eng, regime_arbiter=arbiter)

    result = gate.evaluate("XRP-USDT-SWAP", "grid", "open", "long", 0.70)

    assert result.allowed is True
    assert eng.get_symbol_regime("XRP-USDT-SWAP", include_fusion=False)["data_stale"] is False


def test_symbol_regime_fails_closed_after_failure_grace_in_regime_gate():
    eng = _engine()
    eng._current_regime = MarketRegime.RANGE_BOUND
    eng._data_collection_ok = {"BTC-USDT-SWAP": True, "XRP-USDT-SWAP": False}
    eng._symbol_last_ok_time = {"XRP-USDT-SWAP": time.time() - 300.0}
    arbiter = RegimeArbiter(main_engine=eng, detector=None)
    gate = RegimeGate(eng, regime_arbiter=arbiter)

    result = gate.evaluate("XRP-USDT-SWAP", "grid", "open", "long", 0.70)

    assert result.allowed is False
    assert "data stale" in result.reason
    assert eng.get_symbol_regime("XRP-USDT-SWAP", include_fusion=False)["data_stale"] is True


# ═══════════════════════════════════════════════════════════════
# 门控侧：币种级陈旧 → 拒绝开仓信号
# ═══════════════════════════════════════════════════════════════

class _StubEngine:
    """门控测试用最小引擎：base regime 固定，币种新鲜度可注入。"""

    def __init__(self, regime="range_bound", stale_symbols=(), base_stale=False):
        self._regime = regime
        self._stale = set(stale_symbols)
        self._base_stale = base_stale
        self.freshness_calls = []

    def get_regime(self, include_fusion=True):
        return {
            "regime": self._regime,
            "strength": 0.30,
            "confidence": 0.50,
            "last_update": datetime.now().isoformat(),
            "data_stale": self._base_stale,
        }

    def get_symbol_regime(self, symbol, include_fusion=True):
        return {"regime": self._regime, "strength": 0.30, "volatility": 0.02}

    def is_symbol_data_fresh(self, symbol):
        self.freshness_calls.append(symbol)
        return symbol not in self._stale


class _LegacyEngine:
    """仅有历史接口的引擎（无 is_symbol_data_fresh）→ 门控不得改变行为。"""

    def get_regime(self, include_fusion=True):
        return {
            "regime": "range_bound",
            "strength": 0.30,
            "confidence": 0.50,
            "data_stale": False,
        }

    def get_symbol_regime(self, symbol, include_fusion=True):
        return {"regime": "range_bound", "strength": 0.30, "volatility": 0.02}


class TestGateSymbolStalenessReject:
    def test_stale_symbol_open_rejected(self):
        engine = _StubEngine(stale_symbols={"XRP-USDT-SWAP"})
        gate = RegimeGate(engine)

        result = gate.evaluate("XRP-USDT-SWAP", "grid", "open", "long", 0.70)

        assert result.allowed is False
        assert result.action == "reject"
        assert "data stale" in result.reason
        assert engine.freshness_calls == ["XRP-USDT-SWAP"]

    def test_fresh_symbol_open_allowed(self):
        gate = RegimeGate(_StubEngine())

        result = gate.evaluate("XRP-USDT-SWAP", "grid", "open", "long", 0.70)

        assert result.allowed is True

    def test_close_signal_allowed_even_when_symbol_stale(self):
        """平仓/止损信号始终放行——风险由 RiskGate 管理，不因行情陈旧卡住平仓。"""
        gate = RegimeGate(_StubEngine(stale_symbols={"XRP-USDT-SWAP"}))

        result = gate.evaluate("XRP-USDT-SWAP", "grid", "close_long", "long", 0.70)

        assert result.allowed is True

    def test_base_stale_reason_unchanged(self):
        """基准币种陈旧时拒绝理由保持原样（不附加币种后缀）。"""
        gate = RegimeGate(_StubEngine(base_stale=True))

        result = gate.evaluate("XRP-USDT-SWAP", "grid", "open", "long", 0.70)

        assert result.allowed is False
        assert result.reason == "market regime data stale; reject open signal"

    def test_switch_disabled_keeps_legacy_behavior(self):
        """开关关闭 → 不查询币种新鲜度，保持「只看基准币种」的历史行为。"""
        engine = _StubEngine(stale_symbols={"XRP-USDT-SWAP"})
        gate = RegimeGate(engine, config={"per_symbol_staleness_reject_enabled": False})

        result = gate.evaluate("XRP-USDT-SWAP", "grid", "open", "long", 0.70)

        assert result.allowed is True
        assert engine.freshness_calls == []

    def test_legacy_engine_without_freshness_api_unchanged(self):
        """旧引擎（无 is_symbol_data_fresh）行为不变，且不抛异常。"""
        gate = RegimeGate(_LegacyEngine())

        result = gate.evaluate("XRP-USDT-SWAP", "grid", "open", "long", 0.70)

        assert result.allowed is True

    def test_arbiter_source_also_gets_symbol_freshness(self):
        """arbiter 输出同样补齐币种新鲜度（arbiter 缺失时其 data_stale 未必反映目标币种）。"""
        engine = _StubEngine(stale_symbols={"XRP-USDT-SWAP"})

        class _Arbiter:
            def arbitrate(self, symbol=None):
                return {
                    "regime": "range_bound",
                    "strength": 0.30,
                    "confidence": 0.50,
                    "last_update": datetime.now().isoformat(),
                    "data_stale": False,
                }

        gate = RegimeGate(engine, regime_arbiter=_Arbiter())

        result = gate.evaluate("XRP-USDT-SWAP", "grid", "open", "long", 0.70)

        assert result.allowed is False
        assert engine.freshness_calls == ["XRP-USDT-SWAP"]
