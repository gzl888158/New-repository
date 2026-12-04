# -*- coding: utf-8 -*-
"""台账#494（第 113 轮）：24h 波动率门对「高风险 regime 下的趋势类策略」定向豁免。

运营者签字口径（2026-12-04）：仅豁免 r112 政策面（services.regime_gate 的
HIGH_RISK_REGIMES × TREND_FOLLOWING_STRATEGIES）；均值回归/网格仍受
execution.no_trade_volatility_threshold=0.1 限制，阈值本身不动。

链路（同一进程内信号字典传递）：
signal_processor._check_strategy_priority 在 r112 放行分支把
regime_trend_allowance=<归一化 regime> 盖到 signal_dict →
_signal_handling.handle_signal 透传进 order_data →
_executor._check_no_trade_volatility 见戳放行（无戳照旧拒单）。
"""
import ast
from pathlib import Path

from execution.order_executor import OrderExecutor
from services.signal_processor import SignalProcessor

ROOT = Path(__file__).resolve().parents[2]

HIGH_VOL_TICKER = {"high24h": "117.0", "low24h": "100.0"}  # 17%
LOW_VOL_TICKER = {"high24h": "105.0", "low24h": "100.0"}   # 5%


class _FakeOkx:
    async def get_ticker_async(self, symbol):
        raise AssertionError("预取 ticker 存在时不应再发 REST")


def _mk_executor(threshold=0.1):
    ex = object.__new__(OrderExecutor)
    ex._no_trade_volatility_threshold = threshold
    ex.okx_client = _FakeOkx()
    ex.reject_attempts = []
    ex.reject_orders = []
    ex._reject_attempt = lambda order_data, layer, reason_code, reason, is_close=False: (
        ex.reject_attempts.append((layer, reason_code)))

    async def _reject_order_async(order_id, order_data, status="failed"):
        ex.reject_orders.append((order_id, status))

    ex._reject_order_async = _reject_order_async
    return ex


class _FakeRegimeEngine:
    def __init__(self, factor=0.63, regime="extreme_volatility"):
        self.factor = factor
        self.regime = regime
        self.calls = []

    def get_strategy_recommendation(self, strategy_name):
        self.calls.append(strategy_name)
        return {
            "strategy": strategy_name,
            "adjustment_factor": self.factor,
            "regime": self.regime,
        }

    def get_regime(self, include_fusion=True):
        return {"regime": self.regime, "strength": 0.9, "confidence": 0.9}


def _make_sp(engine):
    sp = object.__new__(SignalProcessor)
    sp._priority_map = {}
    sp._consecutive_blocks = {}
    sp._max_consecutive_blocks = 5
    sp._last_signal_time = {}
    sp._cooldown_map = {}
    sp._regime_engine = engine
    return sp


# ── 执行器侧：波动率门见戳放行 ─────────────────────────────

async def test_trend_allowance_stamp_waives_vol_gate():
    ex = _mk_executor()
    order = {"symbol": "BTC-USDT-SWAP", "strategy_name": "ema_trend",
             "regime_trend_allowance": "extreme_volatility"}

    blocked = await ex._check_no_trade_volatility(
        order, "BTC-USDT-SWAP", "ema_trend", "open", HIGH_VOL_TICKER, "oid-1")

    assert blocked is False
    assert ex.reject_attempts == []
    assert ex.reject_orders == []


async def test_without_stamp_vol_gate_still_blocks():
    ex = _mk_executor()

    blocked = await ex._check_no_trade_volatility(
        {}, "BTC-USDT-SWAP", "ema_trend", "open", HIGH_VOL_TICKER, "oid-2")

    assert blocked is True
    assert ex.reject_attempts == [("volatility_24h", "volatility_block")]
    assert ex.reject_orders == [("oid-2", "failed")]


async def test_empty_stamp_does_not_waive():
    ex = _mk_executor()
    order = {"regime_trend_allowance": ""}

    blocked = await ex._check_no_trade_volatility(
        order, "SUI-USDT-SWAP", "trend", "open", HIGH_VOL_TICKER, "oid-3")

    assert blocked is True
    assert ex.reject_attempts == [("volatility_24h", "volatility_block")]


async def test_low_volatility_not_blocked_even_without_stamp():
    ex = _mk_executor()

    blocked = await ex._check_no_trade_volatility(
        {}, "BTC-USDT-SWAP", "ema_trend", "open", LOW_VOL_TICKER, "oid-4")

    assert blocked is False
    assert ex.reject_attempts == []


async def test_nonpositive_threshold_disables_gate():
    ex = _mk_executor(threshold=0)

    blocked = await ex._check_no_trade_volatility(
        {}, "BTC-USDT-SWAP", "ema_trend", "open", HIGH_VOL_TICKER, "oid-5")

    assert blocked is False
    assert ex.reject_attempts == []


# ── 信号侧：只在 r112 政策面（高风险 × 趋势类）盖戳 ─────────

def test_allowance_stamps_regime_for_downstream():
    sp = _make_sp(_FakeRegimeEngine(factor=0.63, regime="extreme_volatility"))
    sig = {"symbol": "BTC-USDT-SWAP"}

    out = sp._check_strategy_priority("BTC-USDT-SWAP", "ema_trend", "long", 0.9, None, sig)

    assert out == (True, "")
    assert sig["regime_trend_allowance"] == "extreme_volatility"


def test_alias_regime_is_normalized_in_stamp():
    sp = _make_sp(_FakeRegimeEngine(factor=0.31, regime=" HIGH_VOL "))
    sig = {}

    ok, _ = sp._check_strategy_priority("BTC-USDT-SWAP", " EMA_TREND ", "long", 0.9, None, sig)

    assert ok is True
    assert sig["regime_trend_allowance"] == "extreme_volatility"


def test_stamp_minted_even_when_factor_above_penalty_gate():
    """豁免看政策表（高风险 regime × 趋势类），不取决于 0.7 罚分是否实际触发。"""
    sp = _make_sp(_FakeRegimeEngine(factor=0.9, regime="extreme_volatility"))
    sig = {}

    ok, reason = sp._check_strategy_priority("BTC-USDT-SWAP", "trend", "long", 0.9, None, sig)

    assert (ok, reason) == (True, "")
    assert sig["regime_trend_allowance"] == "extreme_volatility"


def test_mean_reversion_not_stamped_and_blocked():
    sp = _make_sp(_FakeRegimeEngine(factor=0.5, regime="extreme_volatility"))
    sig = {}

    ok, reason = sp._check_strategy_priority("SUI-USDT", "spot_grid", "long", 0.6, None, sig)

    assert ok is False
    assert reason.startswith("regime_gate:spot_grid@extreme_volatility")
    assert "regime_trend_allowance" not in sig


def test_non_high_risk_trend_not_stamped():
    sp = _make_sp(_FakeRegimeEngine(factor=0.63, regime="range_bound"))
    sig = {}

    ok, reason = sp._check_strategy_priority("BTC-USDT-SWAP", "ema_trend", "long", 0.9, None, sig)

    assert ok is False
    assert reason.startswith("regime_gate:ema_trend@range_bound")
    assert "regime_trend_allowance" not in sig


def test_without_signal_dict_five_arg_call_still_allowed():
    sp = _make_sp(_FakeRegimeEngine(factor=0.63, regime="extreme_volatility"))

    assert sp._check_strategy_priority("BTC-USDT-SWAP", "ema_trend", "long", 0.9, None) == (True, "")


# ── 接线门禁（AST）：三端必须真的接上，防止「实现了没人用」 ──

def _load(path: Path):
    return ast.parse(path.read_text(encoding="utf-8"))


def _fn(tree, name, async_ok=True):
    types_ = (ast.AsyncFunctionDef, ast.FunctionDef) if async_ok else (ast.FunctionDef,)
    return next((n for n in ast.walk(tree) if isinstance(n, types_) and n.name == name), None)


def test_call_site_passes_signal_dict_to_priority_gate():
    fn = _fn(_load(ROOT / "services" / "signal_processor.py"), "_process_signal")
    assert fn is not None, "未找到 _process_signal"
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "_check_strategy_priority"]
    assert calls, "未找到 _check_strategy_priority 调用"
    assert any(len(c.args) >= 6 and isinstance(c.args[5], ast.Name) and c.args[5].id == "signal_dict"
               for c in calls), "调用点未把 signal_dict 传给罚分门，戳无法落到信号上"


def test_order_data_carries_stamp_to_executor():
    fn = _fn(_load(ROOT / "execution" / "order_executor" / "_signal_handling.py"), "handle_signal")
    assert fn is not None, "未找到 handle_signal"
    keys = [k.value for n in ast.walk(fn) if isinstance(n, ast.Dict)
            for k in n.keys if isinstance(k, ast.Constant)]
    assert "regime_trend_allowance" in keys, "order_data 未透传 regime_trend_allowance 戳"


def test_vol_gate_reads_stamp_from_order_data():
    fn = _fn(_load(ROOT / "execution" / "order_executor" / "_executor.py"), "_check_no_trade_volatility")
    assert fn is not None, "未找到 _check_no_trade_volatility"
    reads = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
             and n.args and isinstance(n.args[0], ast.Constant)
             and n.args[0].value == "regime_trend_allowance"]
    assert reads, "波动率门未读取 regime_trend_allowance 戳"
