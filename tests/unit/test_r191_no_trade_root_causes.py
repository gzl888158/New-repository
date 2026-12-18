# -*- coding: utf-8 -*-
"""r191：不开单根因四修（P0 指纹掩盖精度/价格带、P0-P1 range 置信度口径、
P1 回撤历史与外部仓隔离、P1-P2 reversal 主干置信度与方向）。

背景（2026-12-18 实盘根因分析）：
1. ARB/SUI 等低价币不在 SYMBOL_PRECISION，price_step 落到 DEFAULT 0.01：
   0.1056 被 jitter 舍入成 0.1100（+4.2%）→ 交易所 51006（越过价格带）；
2. RegimeGate range_bound 用信号 confidence（0.55 线）放行趋势单，
   IntelligentAgent 却用融合 regime confidence（0.46）否决 → 上游放行下游必拒；
3. CircuitBreakers.set_equity_adjustment 只改当前调整量，_equity_history 残留
   外部手动仓盈亏虚高（≈504.44）→ 4h 回撤 1.83% 每 10 分钟 minor 冷却到期重触发；
4. 主引擎 symbol=reversal（conf 0.85+）而 detector_reversal_prob=0.00 时，
   RegimeGate reversal 概率门恒拒（ETH/XRP/SUI/ARB 当日 424 次）。
"""
import ast
import asyncio
import json
import random
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from kernel.order_fingerprint_masker import OrderFingerprintMasker

ROOT = Path(__file__).resolve().parents[2]


# ══════════════════════════════════════════════════════════════════════
# 1. 指纹掩盖：低价币 price_step 与价格带守卫
# ══════════════════════════════════════════════════════════════════════

def _masker(**overrides):
    cfg = {
        "anti_targeting": {
            "order_fingerprint_masker": {
                "enabled": True,
                "mode": "standard",
                "price_jitter_enabled": True,
                "quantity_jitter_enabled": True,
                "split_enabled": False,
                "type_rotation_enabled": False,
                **overrides,
            }
        }
    }
    return OrderFingerprintMasker(cfg)


def _tick_aligned(price: float, tick: float) -> bool:
    return abs(round(price / tick) * tick - price) <= tick * 1e-6


class TestR191MaskerLowPrice:
    def test_arb_sui_static_precision_uses_exchange_tick(self):
        arb = OrderFingerprintMasker.SYMBOL_PRECISION["ARB-USDT-SWAP"]
        sui = OrderFingerprintMasker.SYMBOL_PRECISION["SUI-USDT-SWAP"]
        assert arb["price_step"] == pytest.approx(0.00001)
        assert arb["qty_step"] == pytest.approx(1.0)
        assert sui["price_step"] == pytest.approx(0.0001)
        assert sui["qty_step"] == pytest.approx(1.0)

    def test_arb_limit_jitter_never_jumps_to_default_cent_step(self):
        """实盘复现：0.1056 不得被 DEFAULT 0.01 舍入成 0.1100（51006）。"""
        m = _masker()
        random.seed(7)
        for _ in range(200):
            out = m.mask_order(symbol="ARB-USDT-SWAP", side="buy", order_type="limit",
                               price=0.1056, quantity=279.72)
            assert len(out) == 1
            o = out[0]
            assert o.price != pytest.approx(0.11, abs=1e-9)
            assert abs(o.price - 0.1056) / 0.1056 <= 0.005
            assert _tick_aligned(o.price, 0.00001)
            assert o.quantity <= 279.72

    def test_sui_limit_jitter_stays_within_guard_and_tick(self):
        m = _masker()
        random.seed(11)
        for _ in range(200):
            out = m.mask_order(symbol="SUI-USDT-SWAP", side="sell", order_type="limit",
                               price=1.4321, quantity=73.0)
            o = out[0]
            assert abs(o.price - 1.4321) / 1.4321 <= 0.005
            assert _tick_aligned(o.price, 0.0001)
            assert o.quantity <= 73.0

    def test_unknown_low_price_symbol_falls_back_to_original_not_inflated(self):
        """未知币种仍落 DEFAULT 步长，但越界（>0.5%）时回退原价，不再抬价。"""
        m = _masker()
        for _ in range(50):
            out = m.mask_order(symbol="NEW-USDT-SWAP", side="buy", order_type="limit",
                               price=0.1056, quantity=200.0)
            assert out[0].price == pytest.approx(0.1056)

    def test_dynamic_instrument_precision_from_okx_fields(self):
        """tickSz/lotSz/minSz/ctVal 动态推导币本位精度（不依赖静态表）。"""
        m = _masker()
        info = {"instType": "SWAP", "instId": "ARB-USDT-SWAP",
                "tickSz": "0.00001", "lotSz": "0.1", "minSz": "0.1", "ctVal": "10"}
        random.seed(5)
        for _ in range(100):
            out = m.mask_order(symbol="ARB-USDT-SWAP", side="buy", order_type="limit",
                               price=0.1056, quantity=280.0,
                               context={"instrument_info": info})
            o = out[0]
            assert _tick_aligned(o.price, 0.00001)
            assert abs(o.price - 0.1056) / 0.1056 <= 0.005
            # qty_step(币) = lotSz × ctVal = 1.0
            assert abs(o.quantity - round(o.quantity)) < 1e-9
            assert o.quantity <= 280.0

    def test_dynamic_precision_for_symbol_missing_from_static_table(self):
        m = _masker()
        info = {"instType": "SWAP", "instId": "NOT-USDT-SWAP",
                "tickSz": "0.0000001", "lotSz": "1", "minSz": "1", "ctVal": "100"}
        random.seed(9)
        for _ in range(100):
            out = m.mask_order(symbol="NOT-USDT-SWAP", side="sell", order_type="limit",
                               price=0.00231, quantity=1200.0,
                               context={"instrument_info": info})
            o = out[0]
            assert abs(o.price - 0.00231) / 0.00231 <= 0.005
            assert _tick_aligned(o.price, 1e-7)
            # qty_step(币) = 1 × 100 = 100
            assert abs(o.quantity / 100.0 - round(o.quantity / 100.0)) < 1e-9
            assert o.quantity <= 1200.0

    def test_price_band_blocks_buy_jitter_above_exchange_buy_max(self):
        m = _masker()
        band = {"price_band": {"buy_max": 0.10561, "sell_min": 0.10559}}
        random.seed(3)
        for _ in range(150):
            out = m.mask_order(symbol="ARB-USDT-SWAP", side="buy", order_type="limit",
                               price=0.1056, quantity=279.72, context=band)
            p = out[0].price
            assert p <= 0.10561 + 1e-12, f"买单越过交易所 buy_max: {p}"
            assert abs(p - 0.1056) / 0.1056 <= 0.005

    def test_price_band_blocks_sell_jitter_below_exchange_sell_min(self):
        m = _masker()
        band = {"price_band": {"buy_max": 0.10561, "sell_min": 0.105591}}
        random.seed(4)
        for _ in range(150):
            out = m.mask_order(symbol="ARB-USDT-SWAP", side="sell", order_type="limit",
                               price=0.1056, quantity=279.72, context=band)
            p = out[0].price
            assert p >= 0.105591 - 1e-12, f"卖单越过交易所 sell_min: {p}"
            assert abs(p - 0.1056) / 0.1056 <= 0.005

    def test_split_sub_prices_also_guarded_and_tick_aligned(self):
        m = _masker(split_enabled=True, split_min_notional=500.0,
                    split_min_parts=2, split_max_parts=3)
        random.seed(13)
        for _ in range(40):
            out = m.mask_order(symbol="ARB-USDT-SWAP", side="buy", order_type="limit",
                               price=0.1056, quantity=6000.0)
            total = sum(o.quantity for o in out)
            assert total <= 6000.0 + 1e-9
            for o in out:
                assert _tick_aligned(o.price, 0.00001)
                assert abs(o.price - 0.1056) / 0.1056 <= 0.01

    def test_executor_and_okx_client_wire_dynamic_precision_and_price_limit(self):
        ex = (ROOT / "execution" / "order_executor" / "_executor.py").read_text(encoding="utf-8")
        assert "instrument_info" in ex and "price_band" in ex
        assert "get_price_limit_async" in ex
        okx = (ROOT / "core" / "okx_client.py").read_text(encoding="utf-8")
        assert "def get_price_limit_async" in okx
        plc = (ROOT / "core" / "price_limit_cache.py").read_text(encoding="utf-8")
        assert "/api/v5/public/price-limit" in plc

    def test_price_limit_cache_parse_ttl_and_fail_open(self):
        import threading
        from core import price_limit_cache

        class _Cli:
            def __init__(self, resp):
                self.resp = resp
                self.calls = 0
                self._instrument_cache_lock = threading.Lock()

            async def _async_make_request(self, method, path):
                self.calls += 1
                return self.resp

        cli = _Cli({"code": "0", "data": [{"buyLmt": "0.10798", "sellLmt": "0.10478"}]})
        band = asyncio.run(price_limit_cache.get_price_limit_async(cli, "ARB-USDT-SWAP"))
        assert band["buy_max"] == pytest.approx(0.10798)
        assert band["sell_min"] == pytest.approx(0.10478)
        band2 = asyncio.run(price_limit_cache.get_price_limit_async(cli, "ARB-USDT-SWAP"))
        assert band2 == band and cli.calls == 1  # TTL 命中不再请求
        bad = _Cli(None)
        assert asyncio.run(price_limit_cache.get_price_limit_async(bad, "ARB-USDT-SWAP")) is None


# ══════════════════════════════════════════════════════════════════════
# 2. range_bound：RegimeGate 与 IntelligentAgent 置信度口径统一
# ══════════════════════════════════════════════════════════════════════

from core.intelligent_agent import (  # noqa: E402
    IntelligentTradingAgent as IntelligentAgent,
    MarketRegime,
)
from services.regime_gate import RegimeGate  # noqa: E402


class _RangeEngine:
    """gate/agent 同源 stub：全局 range_bound（融合 conf=0.46），symbol 级原生趋势可配。"""

    def __init__(self, sym_regime="range_bound", sym_strength=0.30, global_conf=0.46):
        self._sym = {"regime": sym_regime, "strength": sym_strength}
        self._global_conf = global_conf

    def get_regime(self, include_fusion=True):
        return {"regime": "range_bound", "strength": 0.35, "confidence": self._global_conf,
                "data_stale": False}

    def get_symbol_regime(self, symbol, include_fusion=True):
        return dict(self._sym)

    def is_symbol_data_fresh(self, symbol):
        return True


def _agent(fused_conf=0.46, engine=None, config=None):
    agent = object.__new__(IntelligentAgent)
    agent._config = config or {"range_bound_trend_confidence_threshold": 0.55,
                               "trend_counter_direction_strength": 0.60}
    agent._get_fused_regime_data = lambda symbol: {"regime_str": "range_bound",
                                                   "confidence": fused_conf}
    if engine is not None:
        agent._regime_engine = engine
    return agent


def _gate(engine, extra=None):
    cfg = {"range_bound_trend_confidence_threshold": 0.55,
           "trend_counter_direction_strength": 0.60,
           "range_bound_volatility_check_enabled": False}
    if extra:
        cfg.update(extra)
    return RegimeGate(engine, config=cfg)


class TestR191RangeConfidenceUnification:
    def test_agent_honors_same_signal_confidence_as_gate(self):
        """融合 confidence 0.46<0.55 时，信号 confidence≥0.55 应放行（与 gate 同口径）。"""
        a = _agent(fused_conf=0.46)
        ok, reason = a._check_regime_compatibility(
            "ema_trend", MarketRegime.SIDEWAYS, "long", "ETH-USDT-SWAP",
            signal_confidence=0.65,
        )
        assert ok is True and "放行" in reason
        ok2, reason2 = a._check_regime_compatibility(
            "ema_trend", MarketRegime.SIDEWAYS, "long", "ETH-USDT-SWAP",
            signal_confidence=0.50,
        )
        assert ok2 is False and "conf>=0.55" in reason2

    def test_agent_respects_symbol_direction_aligned_override(self):
        """gate 对方向对齐的原生币种趋势放行（strength≥0.6）→ agent 同口径放行。"""
        eng = _RangeEngine(sym_regime="trend_bearish", sym_strength=0.72)
        a = _agent(fused_conf=0.46, engine=eng)
        ok, reason = a._check_regime_compatibility(
            "ema_trend", MarketRegime.SIDEWAYS, "short", "XRP-USDT-SWAP",
            signal_confidence=0.40,
        )
        assert ok is True and "trend_bearish" in reason
        ok2, _ = a._check_regime_compatibility(
            "ema_trend", MarketRegime.SIDEWAYS, "long", "XRP-USDT-SWAP",
            signal_confidence=0.40,
        )
        assert ok2 is False

    def test_weak_symbol_low_confidence_rejected_both_layers(self):
        eng = _RangeEngine(sym_regime="range_bound", sym_strength=0.30)
        g = _gate(eng)
        a = _agent(fused_conf=0.46, engine=eng)
        assert g.evaluate("ETH-USDT-SWAP", "ema_trend", "open", direction="long",
                          confidence=0.45).allowed is False
        assert a._check_regime_compatibility(
            "ema_trend", MarketRegime.SIDEWAYS, "long", "ETH-USDT-SWAP",
            signal_confidence=0.45,
        )[0] is False

    def test_gate_allow_implies_agent_allow_same_signal_confidence(self):
        """同一信号 confidence：gate 放行 ⇔ agent 放行（消除上游放行、下游必拒）。"""
        cases = [
            (_RangeEngine("range_bound", 0.30), "long", 0.65),
            (_RangeEngine("range_bound", 0.30), "long", 0.45),
            (_RangeEngine("trend_bearish", 0.72), "short", 0.45),
            (_RangeEngine("trend_bearish", 0.72), "long", 0.45),
            (_RangeEngine("trend_bullish", 0.80), "long", 0.80),
        ]
        for eng, direction, conf in cases:
            gate_ok = _gate(eng).evaluate("SUI-USDT-SWAP", "ema_trend", "open",
                                          direction=direction, confidence=conf).allowed
            agent_ok = _agent(fused_conf=0.46, engine=eng)._check_regime_compatibility(
                "ema_trend", MarketRegime.SIDEWAYS, direction, "SUI-USDT-SWAP",
                signal_confidence=conf,
            )[0]
            assert gate_ok == agent_ok, (
                f"gate={gate_ok} agent={agent_ok} dir={direction} conf={conf}"
            )

    def test_pre_filter_state_threads_signal_confidence(self):
        agent = object.__new__(IntelligentAgent)
        agent._config = {"range_bound_trend_confidence_threshold": 0.55}
        agent._strategy_performance = {}
        agent._symbol_performance = {}
        agent._symbol_blacklist = {}
        agent._strategy_pause = {}
        agent._debounce_engine = None
        agent._get_fused_regime_data = lambda symbol: {"regime_str": "range_bound",
                                                       "confidence": 0.46}
        agent.get_market_regime = lambda symbol: MarketRegime.SIDEWAYS
        agent._get_adaptive_confidence_threshold = lambda strategy: 0.0
        agent._resolve_blacklist_hit = lambda symbol, strategy: (False, "", None, "")
        agent._resolve_strategy_pause_hit = lambda strategy: (False, "")
        agent._resolve_trend_alignment = lambda symbol, direction: {
            "opposing": False, "regime_str": None, "strength": 0.0}
        agent._pack_trend_confirmation = lambda symbol: {}
        agent._get_dynamic_consecutive_loss_threshold = lambda strategy: 3
        agent._get_hour_risk_level = lambda: "low"
        agent._get_volatility_for_symbol = lambda symbol: 0.0
        agent._get_current_drawdown = lambda: 0.0
        agent._get_account_tier_for_debounce = lambda: "small"

        base = ("ETH-USDT-SWAP", "ema_trend", "ema_trend_entry", "long", 0.0, 0.0, False)
        state_hi = agent._build_pre_filter_state(*base, signal_confidence=0.65)
        state_none = agent._build_pre_filter_state(*base)
        assert state_hi["regime_ok"] is True
        assert state_none["regime_ok"] is False

    def test_legacy_audit_dim_regime_active_passes_signal_confidence(self):
        agent = object.__new__(IntelligentAgent)
        agent._config = {"range_bound_trend_confidence_threshold": 0.55}
        agent._strategy_active_by_symbol = {}
        agent._get_fused_regime_data = lambda symbol: {"regime_str": "range_bound",
                                                       "confidence": 0.46}
        recorded = []
        agent._record_decision = lambda d, s, st, c: recorded.append(d)
        decision = agent._audit_dim_regime_active(
            "d1", "ETH-USDT-SWAP", "ema_trend", "long", 0.65, False, MarketRegime.SIDEWAYS,
        )
        assert decision is None, f"legacy 路径应传入信号 confidence 放行: {decision}"

    def test_pre_filter_state_signature_and_caller_gate(self):
        src = (ROOT / "core" / "_agent_signal_audit.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                  and n.name == "_build_pre_filter_state")
        names = [a.arg for a in fn.args.args] + [a.arg for a in fn.args.kwonlyargs]
        assert "signal_confidence" in names
        assert "signal_confidence=confidence" in src


class TestR191ReversalAgentCompatibility:
    """反转/突破态本地枚举映射为 UNKNOWN：agent 尊重上游 regime_gate 放行，不二次硬拒。"""

    def _agent(self, regime_str):
        a = object.__new__(IntelligentAgent)
        a._config = {"range_bound_trend_confidence_threshold": 0.55}
        if regime_str is None:
            a._get_fused_regime_data = lambda symbol: None
        else:
            a._get_fused_regime_data = lambda symbol: {
                "regime_str": regime_str, "confidence": 0.8}
        return a

    def test_agent_allows_gate_owned_reversal_for_trend_grid_hls(self):
        for strat in ("ema_trend", "trend", "grid", "high_leverage_scalp"):
            ok, reason = self._agent("reversal")._check_regime_compatibility(
                strat, MarketRegime.UNKNOWN, "short", "ETH-USDT-SWAP",
                signal_confidence=0.72,
            )
            assert ok is True, f"{strat} 在 reversal 下仍被 agent 硬拒: {reason}"

    def test_agent_allows_breakout_and_breakdown(self):
        assert self._agent("breakout")._check_regime_compatibility(
            "ema_trend", MarketRegime.UNKNOWN, "long", "BTC-USDT-SWAP")[0] is True
        assert self._agent("breakdown")._check_regime_compatibility(
            "trend", MarketRegime.UNKNOWN, "short", "BTC-USDT-SWAP")[0] is True

    def test_agent_unknown_without_fused_data_still_fail_closed(self):
        ok, reason = self._agent(None)._check_regime_compatibility(
            "ema_trend", MarketRegime.UNKNOWN, "long", "BTC-USDT-SWAP")
        assert ok is False and "fail-closed" in reason
        ok2, _ = self._agent("unknown")._check_regime_compatibility(
            "grid", MarketRegime.UNKNOWN, "long", "BTC-USDT-SWAP")
        assert ok2 is False


# ══════════════════════════════════════════════════════════════════════
# 3. rapid_drawdown：外部仓调整量变化时重锚 _equity_history
# ══════════════════════════════════════════════════════════════════════

from risk.global_risk import CircuitBreakers  # noqa: E402


def _cb_config():
    return {"risk": {"circuit_breakers": {
        "btc_movement_threshold": 0.05, "btc_movement_window": 300,
        "liquidation_volume_threshold": 1000000, "liquidation_window": 300,
        "api_timeout": 5, "network_timeout": 10,
        "rapid_drawdown_threshold": 0.03,
    }}}


class _AM:
    def __init__(self, eq):
        self.eq = eq

    def get_total_equity(self):
        return self.eq


def _seed_history(cb, values, age_s=120):
    base = datetime.now() - timedelta(seconds=age_s)
    cb._equity_history = [
        {"equity": float(v), "timestamp": base + timedelta(seconds=i)}
        for i, v in enumerate(values)
    ]


def _fresh_breaker(eq, adjustment=0.0):
    cb = CircuitBreakers(_cb_config(), okx_client=None, account_manager=_AM(eq))
    cb._circuit_breaker_warmup_seconds = 0
    cb._start_time = datetime.now() - timedelta(seconds=10)
    cb._equity_adjustment = adjustment
    return cb


class TestR191RapidDrawdownReanchor:
    def test_stale_phantom_peak_would_retrigger_without_reanchor(self):
        """旧行为复现：外部盈亏虚高 504.44 留在 4h 窗口，当前 495.24 → 1.82%>1.68% minor。"""
        cb = _fresh_breaker(eq=504.44, adjustment=9.2)
        _seed_history(cb, [504.44] * 10)
        res = asyncio.run(cb._check_rapid_drawdown())
        assert res.get("triggered") is True
        assert res.get("severity") == "minor"

    def test_adjustment_change_clears_equity_history_and_resets_level(self):
        cb = _fresh_breaker(eq=505.0, adjustment=0.0)
        _seed_history(cb, [495.0] * 3 + [504.44] * 7)
        cb._last_drawdown_level = 0.0183
        cb._last_drawdown_time = datetime.now()
        # stale adjustment 修正为 9.2（外部浮盈计入）→ 实质变化 → 重锚
        cb._account_manager = _AM(504.44)
        cb.set_equity_adjustment(9.2)
        assert cb._equity_history == []
        assert cb._last_drawdown_level == 0.0
        assert cb._last_drawdown_time is None
        assert cb._equity_reanchor_count == 1
        assert cb.get_drawdown_status() == {"has_data": False}
        # 重锚后稳定样本不再被残影高点触发
        for _ in range(12):
            res = asyncio.run(cb._check_rapid_drawdown())
            assert res.get("triggered") is False
        st = cb.get_drawdown_status()
        assert st["has_data"] is True
        assert max(st["window_drawdowns_pct"].values()) == 0.0

    def test_small_adjustment_drift_keeps_history(self):
        cb = _fresh_breaker(eq=500.0, adjustment=0.0)
        _seed_history(cb, [500.0] * 10)
        cb._last_drawdown_level = 0.01
        cb.set_equity_adjustment(0.02)  # < epsilon(0.05)
        assert len(cb._equity_history) == 10
        assert cb._last_drawdown_level == pytest.approx(0.01)
        assert cb._equity_reanchor_count == 0
        assert cb._current_equity_source() == pytest.approx(499.98)

    def test_same_adjustment_noop_keeps_history(self):
        cb = _fresh_breaker(eq=500.0, adjustment=3.0)
        _seed_history(cb, [497.0] * 10)
        cb.set_equity_adjustment(3.0)
        assert len(cb._equity_history) == 10
        assert cb._equity_reanchor_count == 0


# ══════════════════════════════════════════════════════════════════════
# 4. reversal 门控：主引擎反转置信度 + 动量方向（ETH/XRP/SUI/ARB 解封）
# ══════════════════════════════════════════════════════════════════════

from services.regime_arbiter import RegimeArbiter  # noqa: E402
from services.regime_provenance import main_reversal_direction  # noqa: E402


def _main_symbol_out(regime="reversal", confidence=0.90, momentum=-0.55, strength=0.80,
                     symbol_specific=True):
    return {
        "regime": regime, "normalized_regime": regime, "state": regime,
        "subtype": "moderate", "strength": strength, "confidence": confidence,
        "momentum": momentum, "trend_strength": 0.2,
        "factor_scores": {"trend": 0.2, "momentum": momentum},
        "factor_weights": {"trend": 0.3, "momentum": 0.3},
        "symbol_specific": symbol_specific,
        "data_stale": False, "last_update": datetime.now().isoformat(),
    }


class _MainStub:
    def __init__(self, symbol_out, global_out=None):
        self._symbol = symbol_out
        self._global = global_out if global_out is not None else symbol_out
        self._base_symbol = "SUI-USDT-SWAP"

    def get_symbol_regime(self, symbol=None, include_fusion=True):
        return dict(self._symbol)

    def get_regime(self, include_fusion=True):
        return dict(self._global)


class _DetStub:
    def __init__(self, regime, probabilities, confidence, reversal_direction=None):
        self.regime = regime
        self.probs = dict(probabilities)
        self.confidence = confidence
        self.reversal_direction = reversal_direction

    def get_regime(self, symbol=None):
        out = {"symbol": symbol, "regime": self.regime, "probabilities": dict(self.probs),
               "confidence": self.confidence, "early_warnings": []}
        if self.reversal_direction:
            out["reversal_direction"] = self.reversal_direction
        return out


def _arbiter(tmp_path, main_out, det_stub, threshold=0.55):
    return RegimeArbiter(
        main_engine=_MainStub(main_out),
        detector=det_stub,
        config={"reversal_threshold": threshold,
                "conflict_log": str(tmp_path / "conflicts.jsonl")},
    )


def _live_gate(arbiter=None, engine=None, extra=None):
    cfg = {"reversal_probability_threshold": 0.50,
           "reversal_signal_confidence_threshold": 0.60,
           "reversal_signal_confidence_threshold_default": 0.70,
           "extra_trend_strategies": ["high_leverage_scalp"]}
    if extra:
        cfg.update(extra)
    return RegimeGate(engine, config=cfg, regime_arbiter=arbiter)


class TestR191ReversalMainConfidence:
    def test_weighted_main_reversal_carries_main_confidence_and_momentum_direction(self, tmp_path):
        """实盘形态：main=reversal@0.90(动量-0.55)，detector=trending_down(reversal prob 0)。"""
        arb = _arbiter(
            tmp_path,
            _main_symbol_out("reversal", 0.90, momentum=-0.55),
            _DetStub("trending_down", {"trending_down": 0.60, "reversal": 0.0}, 0.60),
        )
        resolved = arb.arbitrate("SUI-USDT-SWAP")
        assert resolved["regime"] == "reversal"
        assert resolved["regime_source"] == "arbiter_weighted_main"
        assert resolved["detector_reversal_prob"] == pytest.approx(0.0)
        assert resolved["main_confidence"] == pytest.approx(0.90)
        assert resolved["reversal_direction"] == "short"

        gate = _live_gate(arbiter=arb)
        # 同行/顺反转方向：trend、网格、HLS 均放行
        for strat in ("ema_trend", "trend", "grid", "high_leverage_scalp"):
            r = gate.evaluate("SUI-USDT-SWAP", strat, "open", direction="short", confidence=0.72)
            assert r.allowed is True, f"{strat} 应放行: {r.reason}"
        # 逆反转方向拒绝
        r_long = gate.evaluate("SUI-USDT-SWAP", "ema_trend", "open", direction="long", confidence=0.72)
        assert r_long.allowed is False and "matching direction confirmation" in r_long.reason
        # 信号置信度不足仍拒绝（门槛未被绕过）
        r_low = gate.evaluate("SUI-USDT-SWAP", "grid", "open", direction="short", confidence=0.55)
        assert r_low.allowed is False and "confirmation insufficient" in r_low.reason
        assert "probability=0.90" in r_low.reason

    def test_hls_extra_trend_allowed_only_when_configured(self, tmp_path):
        arb = _arbiter(
            tmp_path,
            _main_symbol_out("reversal", 0.90, momentum=-0.55),
            _DetStub("trending_down", {"trending_down": 0.60, "reversal": 0.0}, 0.60),
        )
        gate_no_extra = RegimeGate(None, config={
            "reversal_probability_threshold": 0.50,
            "reversal_signal_confidence_threshold": 0.60,
        }, regime_arbiter=arb)
        r = gate_no_extra.evaluate("SUI-USDT-SWAP", "high_leverage_scalp", "open",
                                   direction="short", confidence=0.72)
        assert r.allowed is False
        assert "adaptive+AGI" in r.reason or "approved strategy" in r.reason

    def test_consensus_main_reversal_uses_main_confidence_and_direction(self, tmp_path):
        """双方都 reversal 但检测器滞回导致其 probabilities['reversal']≈0。"""
        arb = _arbiter(
            tmp_path,
            _main_symbol_out("reversal", 0.88, momentum=0.45),
            _DetStub("reversal", {"reversal": 0.0}, 0.0),
        )
        resolved = arb.arbitrate("ETH-USDT-SWAP")
        assert resolved["regime"] == "reversal"
        assert resolved["regime_source"] == "arbiter_consensus"
        assert resolved["main_confidence"] == pytest.approx(0.88)
        assert resolved["reversal_direction"] == "long"
        gate = _live_gate(arbiter=arb)
        assert gate.evaluate("ETH-USDT-SWAP", "ema_trend", "open",
                             direction="long", confidence=0.72).allowed is True
        assert gate.evaluate("ETH-USDT-SWAP", "grid", "open",
                             direction="long", confidence=0.72).allowed is True
        assert gate.evaluate("ETH-USDT-SWAP", "ema_trend", "open",
                             direction="short", confidence=0.72).allowed is False

    def test_detector_direction_takes_precedence_over_main_momentum(self, tmp_path):
        arb = _arbiter(
            tmp_path,
            _main_symbol_out("reversal", 0.88, momentum=0.45),
            _DetStub("reversal", {"reversal": 0.30}, 0.30, reversal_direction="bearish"),
        )
        resolved = arb.arbitrate("ETH-USDT-SWAP")
        assert resolved["regime"] == "reversal"
        gate = _live_gate(arbiter=arb)
        # 检测器给 bearish→short：做空放行，做多拒绝（不被主动量方向覆盖）
        assert gate.evaluate("ETH-USDT-SWAP", "grid", "open",
                             direction="short", confidence=0.72).allowed is True
        assert gate.evaluate("ETH-USDT-SWAP", "grid", "open",
                             direction="long", confidence=0.72).allowed is False

    def test_main_reversal_without_momentum_keeps_unconfirmed_semantics(self, tmp_path):
        arb = _arbiter(
            tmp_path,
            _main_symbol_out("reversal", 0.86, momentum=0.0),
            _DetStub("trending_down", {"trending_down": 0.60, "reversal": 0.0}, 0.60),
        )
        resolved = arb.arbitrate("XRP-USDT-SWAP")
        assert resolved["regime"] == "reversal"
        assert not resolved.get("reversal_direction")
        gate = _live_gate(arbiter=arb)
        grid = gate.evaluate("XRP-USDT-SWAP", "grid", "open", direction="long", confidence=0.72)
        trend = gate.evaluate("XRP-USDT-SWAP", "trend", "open", direction="long", confidence=0.72)
        assert grid.allowed is True and "without confirmable direction" in grid.reason
        assert trend.allowed is False and "unconfirmed" in trend.reason

    def test_detector_weighted_reversal_stays_strict(self):
        """检测器胜出的 reversal 不放宽：main_confidence 不参与，低 prob 仍拒。"""
        eng = MagicMock()
        eng.get_regime.return_value = {
            "regime": "reversal",
            "regime_source": "arbiter_weighted_detector",
            "detector_regime": "reversal",
            "detector_reversal_prob": 0.20,
            "main_confidence": 0.95,
            "confidence": 0.50,
            "reversal_direction": "short",
            "data_stale": False,
        }
        gate = _live_gate(engine=eng)
        r = gate.evaluate("BTC-USDT-SWAP", "grid", "open", direction="short", confidence=0.90)
        assert r.allowed is False
        assert "confirmation insufficient" in r.reason
        assert "probability=0.20" in r.reason

    def test_detector_reversal_override_still_uses_detector_probability(self, tmp_path):
        arb = _arbiter(
            tmp_path,
            _main_symbol_out("trend_bullish", 0.90, momentum=0.5),
            _DetStub("reversal", {"reversal": 0.70}, 0.70, reversal_direction="short"),
        )
        resolved = arb.arbitrate("SUI-USDT-SWAP")
        assert resolved["arbiter_strategy"] == "detector_reversal_override"
        gate = _live_gate(arbiter=arb)
        assert gate.evaluate("SUI-USDT-SWAP", "grid", "open",
                             direction="short", confidence=0.72).allowed is True
        assert gate.evaluate("SUI-USDT-SWAP", "grid", "open",
                             direction="long", confidence=0.72).allowed is False

    def test_main_engine_direct_reversal_uses_native_confidence_and_factor_momentum(self):
        eng = MagicMock()
        eng.get_regime.return_value = {
            "regime": "reversal",
            "confidence": 0.86,
            "factor_scores": {"momentum": -0.6, "trend": 0.1},
            "data_stale": False,
        }
        gate = _live_gate(engine=eng)
        assert gate.evaluate("ARB-USDT-SWAP", "ema_trend", "open",
                             direction="short", confidence=0.72).allowed is True
        assert gate.evaluate("ARB-USDT-SWAP", "high_leverage_scalp", "open",
                             direction="short", confidence=0.72).allowed is True
        assert gate.evaluate("ARB-USDT-SWAP", "ema_trend", "open",
                             direction="long", confidence=0.72).allowed is False

    def test_main_reversal_direction_helper(self):
        assert main_reversal_direction({"momentum": -0.4}) == "short"
        assert main_reversal_direction({"momentum": 0.4}) == "long"
        assert main_reversal_direction({"factor_scores": {"momentum": 0.3}}) == "long"
        assert main_reversal_direction({"factor_scores": {"momentum": 0.0}}) is None
        assert main_reversal_direction({}) is None

    def test_main_fallback_reversal_carries_main_confidence_and_direction(self, tmp_path):
        # 检测器缺失 → main_fallback；主引擎 symbol 级反转同样解封
        main_out = _main_symbol_out("reversal", 0.87, momentum=-0.5)
        arb = RegimeArbiter(
            main_engine=_MainStub(main_out),
            detector=type("D", (), {"get_regime": lambda self, symbol=None: None})(),
            config={"conflict_log": str(tmp_path / "conflicts.jsonl")},
        )
        resolved = arb.arbitrate("SUI-USDT-SWAP")
        assert resolved["arbiter_strategy"] == "main_fallback"
        assert resolved["regime"] == "reversal"
        assert resolved["main_confidence"] == pytest.approx(0.87)
        assert resolved["reversal_direction"] == "short"
