# -*- coding: utf-8 -*-
"""r176（T2.1）—— main / detector / arbiter 三套 regime 判定归一。

勘察结论（2026-12-14）：
1. 三条消费链各自解析 regime，且口径可互相矛盾：
   - `MarketRegimeEngine.get_regime/get_symbol_regime`：arbiter → detector（经
     `_coerce_detector_regime` 归一到主引擎词表）→ 主引擎原生；
   - `RegimeGate._resolve_regime_info`：arbiter → **检测器原始输出（未归一）** →
     主引擎；检测器词表（如 high_volatility/low_volatility）漏映射时，门控看到的
     regime 与引擎不同（high_volatility 在门控词表里不属任何风险档 → 默认放行，
     而引擎同刻已归一为 extreme_volatility → 应只平不开）；
   - `RegimeArbiter.arbitrate`：自己融合两路，但输出没有来源字段，事后无法从
     REGIME_SWITCH/conflicts.jsonl 分辨该次判定出自 consensus / 加权 / 接管 / 回退。
2. `log_regime_switch` 的 reason 只有 regime/confidence/phase，无来源，审计断链。

本组测试锁定：
  A. arbiter 每个分支输出 `regime_source` + `regime_components`（main/detector/mapped）；
  B. engine 的所有路径（arbiter 融合 / detector 直出 / 原生）都带 `regime_source`；
  C. gate 与 engine 同一时刻解析结果一致（engine 在 gate 链中先于原始检测器），
     且 arbiter 失效时 gate 不再把检测器原始词表直接喂给门控；
  D. `log_regime_switch` 把来源写入 reason，`_agent_market` 透传 regime_source。
"""
import json
import sqlite3
from datetime import datetime
from types import SimpleNamespace

import pytest

from services.market_regime_engine import MarketRegime, MarketRegimeEngine
from services.regime_arbiter import RegimeArbiter
from services.regime_gate import RegimeGate

SYMBOL = "XRP-USDT-SWAP"


def _arbiter(main_engine, detector, cfg=None):
    conf = {"conflict_log": "", "repeat_suppress_seconds": 0.0}
    conf.update(cfg or {})
    if not conf.get("conflict_log"):
        import tempfile, os
        conf["conflict_log"] = os.path.join(tempfile.mkdtemp(), "conflicts.jsonl")
    return RegimeArbiter(main_engine=main_engine, detector=detector, config=conf)


def _main_out(regime="range_bound", confidence=0.55, strength=0.30):
    return {
        "regime": regime,
        "normalized_regime": regime,
        "state": regime,
        "subtype": "moderate",
        "strength": strength,
        "confidence": confidence,
        "factor_scores": {},
        "factor_weights": {},
        "last_update": "2026-12-14T10:00:00",
    }


def _main_stub(regime="range_bound", confidence=0.55, strength=0.30, symbol_level=True):
    out = _main_out(regime, confidence, strength)
    e = SimpleNamespace()
    e.get_regime = lambda include_fusion=True: dict(out)
    if symbol_level:
        e.get_symbol_regime = lambda symbol, include_fusion=True: {**out, "symbol_specific": True}
    else:
        e.get_symbol_regime = lambda symbol, include_fusion=True: {**out, "symbol_specific": False}
    e._base_symbol = "BTC-USDT-SWAP"
    return e


def _detector_stub(regime="ranging", confidence=0.80, reversal_prob=0.05, reversal_direction=None):
    det = SimpleNamespace()
    payload = {
        "symbol": SYMBOL,
        "regime": regime,
        "probabilities": {"reversal": reversal_prob, regime: confidence},
        "confidence": confidence,
        "early_warnings": [],
        "detected_at": "2026-12-14T10:00:00",
    }
    if reversal_direction:
        payload["reversal_direction"] = reversal_direction
    det.get_regime = lambda symbol=None: dict(payload)
    return det


# ── A. arbiter 分支来源字段 ─────────────────────────────────────

class TestArbiterSourceFields:
    def test_consensus_source(self):
        r = _arbiter(_main_stub(), _detector_stub()).arbitrate(SYMBOL)

        assert r["regime"] == "range_bound"
        assert r["regime_source"] == "arbiter_consensus"
        assert r["regime_components"] == {
            "main": "range_bound", "detector": "ranging", "detector_mapped": "range_bound",
        }

    def test_weighted_detector_wins_source(self):
        r = _arbiter(
            _main_stub("range_bound", confidence=0.40),
            _detector_stub("trending_up", confidence=0.95),
        ).arbitrate(SYMBOL)

        assert r["regime"] == "trend_bullish"
        assert r["regime_source"] == "arbiter_weighted_detector"
        assert r["regime_components"]["detector_mapped"] == "trend_bullish"

    def test_weighted_main_retained_source(self):
        r = _arbiter(
            _main_stub("trend_bullish", confidence=0.95),
            _detector_stub("ranging", confidence=0.30),
        ).arbitrate(SYMBOL)

        assert r["regime"] == "trend_bullish"
        assert r["regime_source"] == "arbiter_weighted_main"

    def test_detector_reversal_override_source(self):
        r = _arbiter(
            _main_stub("trend_bullish"),
            _detector_stub("reversal", confidence=0.70, reversal_prob=0.80),
            {"reversal_threshold": 0.55},
        ).arbitrate(SYMBOL)

        assert r["regime"] == "reversal"
        assert r["regime_source"] == "arbiter_detector_reversal"

    def test_unmapped_detector_falls_back_with_source(self):
        r = _arbiter(_main_stub(), _detector_stub("volatile")).arbitrate(SYMBOL)

        assert r["regime"] == "range_bound"
        assert r["regime_source"] == "arbiter_main_fallback"
        assert r["regime_components"]["detector"] == "volatile"

    def test_main_unavailable_source(self):
        broken = SimpleNamespace()
        broken.get_regime = lambda include_fusion=True: (_ for _ in ()).throw(RuntimeError("down"))
        broken.get_symbol_regime = lambda symbol, include_fusion=True: (_ for _ in ()).throw(RuntimeError("down"))
        r = _arbiter(broken, _detector_stub()).arbitrate(SYMBOL)

        assert r["regime"] == "unknown"
        assert r["regime_source"] == "arbiter_unavailable"


# ── B. engine 全路径来源字段 ────────────────────────────────────

class TestEngineSourceFields:
    def _engine(self):
        eng = MarketRegimeEngine({"market_regime": {"watched_symbols": []}})
        eng._current_regime = MarketRegime.RANGE_BOUND
        eng._current_strength = 0.30
        eng._regime_confidence = 0.55
        eng._last_update = datetime.now()
        return eng

    def test_native_source(self):
        eng = self._engine()

        assert eng.get_regime()["regime_source"] == "main_engine_native"

    def test_symbol_specific_native_source(self):
        eng = self._engine()
        eng._symbol_regimes[SYMBOL] = {
            "regime": "range_bound", "strength": 0.3, "confidence": 0.55,
            "factor_scores": {"volatility": 0.02},
        }

        assert eng.get_symbol_regime(SYMBOL)["regime_source"] == "main_engine_symbol"

    def test_global_fallback_source(self):
        eng = self._engine()

        assert eng.get_symbol_regime("ARB-USDT-SWAP")["regime_source"] == "main_engine_global"

    def test_detector_direct_source(self):
        eng = self._engine()
        eng.set_detector(_detector_stub("trending_up", confidence=0.9))

        out = eng.get_regime()

        assert out["regime"] == "trend_bullish", "detector 直出必须先经主引擎词表归一"
        assert out["regime_source"] == "detector_direct"

    def test_arbiter_fused_source(self):
        eng = self._engine()
        arb = _arbiter(eng, _detector_stub())
        eng.set_regime_arbiter(arb)

        out = eng.get_regime()

        assert out["regime"] == "range_bound"
        assert out["regime_source"] == "arbiter_consensus"


# ── C. 同一时刻三处一致 + gate 不再直食检测器原始词表 ──────────

class TestSameInstantConsistency:
    def _wired(self):
        eng = MarketRegimeEngine({"market_regime": {"watched_symbols": []}})
        eng._current_regime = MarketRegime.RANGE_BOUND
        eng._current_strength = 0.30
        eng._regime_confidence = 0.55
        eng._last_update = datetime.now()
        eng._symbol_regimes[SYMBOL] = {
            "regime": "range_bound", "strength": 0.3, "confidence": 0.55,
            "factor_scores": {"volatility": 0.02},
        }
        det = _detector_stub()
        arb = _arbiter(eng, det)
        eng.set_regime_arbiter(arb)
        gate = RegimeGate(eng, regime_arbiter=arb, detector=det)
        return eng, arb, gate

    def test_three_reads_agree_consensus(self):
        eng, arb, gate = self._wired()

        a = arb.arbitrate(SYMBOL)
        e = eng.get_symbol_regime(SYMBOL)
        g = gate._resolve_regime_info(SYMBOL)

        assert a["regime"] == e["regime"] == g["regime"] == "range_bound"
        assert e["regime_source"] == g["regime_source"] == "arbiter_consensus"

    def test_three_reads_agree_weighted_detector(self):
        eng = MarketRegimeEngine({"market_regime": {"watched_symbols": []}})
        eng._current_regime = MarketRegime.RANGE_BOUND
        eng._current_strength = 0.30
        eng._regime_confidence = 0.40
        eng._last_update = datetime.now()
        eng._symbol_regimes[SYMBOL] = {
            "regime": "range_bound", "strength": 0.3, "confidence": 0.40,
            "factor_scores": {"volatility": 0.02},
        }
        det = _detector_stub("trending_up", confidence=0.95)
        arb = _arbiter(eng, det)
        eng.set_regime_arbiter(arb)
        gate = RegimeGate(eng, regime_arbiter=arb, detector=det)

        a = arb.arbitrate(SYMBOL)
        e = eng.get_symbol_regime(SYMBOL)
        g = gate._resolve_regime_info(SYMBOL)

        assert a["regime"] == e["regime"] == g["regime"] == "trend_bullish"
        assert a["regime_source"] == e["regime_source"] == g["regime_source"] == "arbiter_weighted_detector"

    def test_gate_prefers_engine_fused_over_raw_detector(self):
        """arbiter 缺席时，gate 必须走引擎融合（词表归一），不得把检测器原始
        high_volatility 直接当门控口径（门控词表无此档 → 默认放行，与引擎矛盾）。"""
        eng = _main_stub("range_bound")
        det = _detector_stub("high_volatility", confidence=0.9)
        gate = RegimeGate(eng, detector=det)

        info = gate._resolve_regime_info(SYMBOL)

        assert info["regime"] == "range_bound", \
            "检测器原始 high_volatility 未归一，与引擎同刻 extreme_volatility 口径矛盾"
        assert info["regime_source"] == "main_engine"

    def test_gate_detector_last_resort_is_tagged(self):
        gate = RegimeGate(None, detector=_detector_stub("ranging", confidence=0.8))

        info = gate._resolve_regime_info(SYMBOL)

        assert info["regime"] == "ranging"
        assert info["regime_source"] == "gate_detector_raw"


# ── D. 来源字段进入审计链路 ────────────────────────────────────

class TestSourceAuditTrail:
    def test_log_regime_switch_records_source(self, tmp_path):
        from execution.order_attempt_tracker import log_regime_switch, OrderAttemptTracker
        from core.unified_layer import LocalEventBus

        db = str(tmp_path / "trading.db")
        OrderAttemptTracker(LocalEventBus(), db_path=db)

        log_regime_switch(SYMBOL, "range_bound", 0.65, "continuing", db_path=db,
                          source="arbiter_consensus")

        conn = sqlite3.connect(db)
        try:
            row = conn.execute(
                "SELECT reason FROM order_attempts WHERE event_type='REGIME_SWITCH'"
            ).fetchone()
        finally:
            conn.close()
        assert row is not None and "source=arbiter_consensus" in row[0]

    def test_agent_market_fused_data_carries_source(self):
        from core._agent_market import AgentMarketMixin

        obj = AgentMarketMixin()
        eng = SimpleNamespace()
        eng.get_symbol_regime = lambda symbol, include_fusion=True: {
            "regime": "range_bound", "confidence": 0.7, "strength": 0.3,
            "volatility": 0.02, "trend_strength": 0.2, "data_stale": False,
            "regime_source": "arbiter_consensus",
        }
        obj._regime_engine = eng

        fused = obj._get_fused_regime_data(SYMBOL)

        assert fused is not None and fused["regime_source"] == "arbiter_consensus"

    def test_agent_market_adx_synthesis_is_tagged(self):
        from core._agent_market import AgentMarketMixin

        obj = AgentMarketMixin()
        eng = SimpleNamespace()
        eng.get_symbol_regime = lambda symbol, include_fusion=True: {"regime": "unknown"}
        eng.get_symbol_trend_detail = lambda symbol: {"adx": 30.0, "direction": 1.0}
        obj._regime_engine = eng

        fused = obj._get_fused_regime_data(SYMBOL)

        assert fused is not None and fused["regime_source"] == "adx_synthesized"
        assert fused["regime_str"] == "trend_bullish"

    def test_agent_market_passes_source_to_log_regime_switch(self, monkeypatch):
        from core import _agent_market as mod
        import execution.order_attempt_tracker as tracker_mod

        rec = []

        def fake_log(symbol, regime_str, confidence, phase="", db_path=None, source=""):
            rec.append({"symbol": symbol, "source": source})

        monkeypatch.setattr(tracker_mod, "log_regime_switch", fake_log)

        obj = mod.AgentMarketMixin()
        obj._EMERGENCY_REGIMES = ("extreme_volatility", "funding_crush", "liquidity_crisis")
        obj._strategy_switch_cooldown = 0
        obj._last_strategy_switch_by_symbol = {}
        obj._strategy_active_by_symbol = {}
        obj._strategy_weights_by_symbol = {}
        obj._strategy_weights = {"grid": 0.25, "trend": 0.25, "scalping": 0.25, "arbitrage": 0.25}
        obj._confidence_gate = 0.5
        obj._get_fused_regime_data = lambda symbol: {
            "regime_str": "range_bound", "local_regime": None, "trend_strength": 0.2,
            "volatility": 0.02, "strength": 0.3, "confidence": 0.8,
            "adx": 30.0, "adx_strength": 0.5, "trend_direction": 1.0, "di_dir": 1.0,
            "regime_source": "arbiter_consensus",
        }
        obj._apply_regime_hysteresis = lambda symbol, regime_str, emergency: regime_str
        obj._select_regime_target_weights = lambda symbol, regime, strength, fused, active: {
            "grid": 0.4, "trend": 0.3, "scalping": 0.2, "arbitrage": 0.1,
        }
        obj._apply_emergency_recovery = lambda symbol, now, emergency, active: None
        obj._compute_smoothing_alpha = lambda confidence, emergency: 0.0

        def _commit(symbol, now, weights, active):
            obj._strategy_weights_by_symbol[symbol] = dict(weights)

        obj._commit_strategy_weights = _commit

        obj._select_active_strategies_impl(SYMBOL)

        assert rec and rec[0]["source"] == "arbiter_consensus", \
            "REGIME_SWITCH 的 reason 必须携带 regime 来源，事后才能审计口径"
