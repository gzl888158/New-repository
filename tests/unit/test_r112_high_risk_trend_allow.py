# -*- coding: utf-8 -*-
"""台账#351（第 112 轮）：第二道 0.7 regime 罚分门与 RegimeGate 高风险政策对齐。

改前任何 ``adjustment_factor < 0.7`` 都否决；高风险 regime 下 trend/ema_trend 等
趋势跟随策略因此被误杀，而 ``services.regime_gate`` 对同一组合明确放行
（高风险 regime 只拒均值回归/未知策略）。本文件先钉住窄口径：
高风险 regime + TREND_FOLLOWING_STRATEGIES 放行；均值回归、未知策略、非高风险
regime、优先级压制、判据异常全部保持原行为；仓位仍由 ``_apply_dynamic_sizing`` 缩量。
"""
import ast
from datetime import datetime
from pathlib import Path

import pytest

from services.regime_gate import (
    HIGH_RISK_REGIMES,
    MEAN_REVERSION_STRATEGIES,
    TREND_FOLLOWING_STRATEGIES,
)
from services.signal_processor import SignalProcessor

ROOT = Path(__file__).resolve().parents[2]
HIGH_RISK = sorted(HIGH_RISK_REGIMES)
TREND = sorted(TREND_FOLLOWING_STRATEGIES)
MEAN_REVERSION = sorted(MEAN_REVERSION_STRATEGIES)
POLICY_NAMES = {"HIGH_RISK_REGIMES", "TREND_FOLLOWING_STRATEGIES", "REGIME_ALIASES"}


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


class _RaisingRegimeEngine:
    def get_strategy_recommendation(self, strategy_name):
        raise RuntimeError("regime engine unavailable")

    def get_regime(self, include_fusion=True):
        return {"regime": "extreme_volatility"}


def _make_sp(engine, priority_map=None, last_signal_time=None):
    sp = object.__new__(SignalProcessor)
    sp._priority_map = priority_map or {}
    sp._consecutive_blocks = {}
    sp._max_consecutive_blocks = 5
    sp._last_signal_time = last_signal_time or {}
    sp._cooldown_map = {}
    sp._regime_engine = engine
    return sp


def _check(engine, strategy="ema_trend", symbol="BTC-USDT-SWAP", direction="long"):
    sp = _make_sp(engine)
    return sp._check_strategy_priority(symbol, strategy, direction, 0.9, None)


@pytest.mark.parametrize("regime", HIGH_RISK)
@pytest.mark.parametrize("strategy", TREND)
def test_high_risk_trend_following_allowed(regime, strategy):
    engine = _FakeRegimeEngine(factor=0.63, regime=regime)
    assert _check(engine, strategy=strategy) == (True, "")
    assert engine.calls == [strategy]


def test_high_risk_trend_allowed_at_observed_low_factor():
    engine = _FakeRegimeEngine(factor=0.31, regime="extreme_volatility")
    assert _check(engine, strategy="trend") == (True, "")


def test_high_risk_trend_alias_and_whitespace_allowed():
    engine = _FakeRegimeEngine(factor=0.31, regime=" HIGH_VOL ")
    assert _check(engine, strategy=" EMA_TREND ") == (True, "")


@pytest.mark.parametrize("regime", HIGH_RISK)
@pytest.mark.parametrize("strategy", MEAN_REVERSION)
def test_high_risk_mean_reversion_still_blocked(regime, strategy):
    engine = _FakeRegimeEngine(factor=0.50, regime=regime)
    ok, reason = _check(engine, strategy=strategy)
    assert ok is False
    assert reason.startswith(f"regime_gate:{strategy}@")
    assert f"<0.50|main={regime}" in reason


def test_high_risk_unknown_strategy_still_blocked():
    engine = _FakeRegimeEngine(factor=0.63, regime="extreme_volatility")
    ok, reason = _check(engine, strategy="mystery_strategy")
    assert ok is False
    assert reason.startswith("regime_gate:mystery_strategy@extreme_volatility<0.63")


@pytest.mark.parametrize("regime", ["reversal", "range_bound", "trend_bullish", "unknown"])
def test_non_high_risk_trend_still_blocked(regime):
    engine = _FakeRegimeEngine(factor=0.63, regime=regime)
    ok, reason = _check(engine, strategy="ema_trend")
    assert ok is False
    assert reason.startswith(f"regime_gate:ema_trend@{regime}<0.63")


def test_priority_block_precedes_regime_allowance():
    engine = _FakeRegimeEngine(factor=0.31, regime="extreme_volatility")
    now = datetime.now()
    sp = _make_sp(
        engine,
        priority_map={"scalping": 1.0, "ema_trend": 0.1},
        last_signal_time={"BTC-USDT-SWAP:scalping:long": now},
    )
    ok, reason = sp._check_strategy_priority("BTC-USDT-SWAP", "ema_trend", "long", 0.9, None)
    assert (ok, reason) == (False, "strategy_priority_blocked")
    assert engine.calls == []


def test_recommendation_error_fail_closed():
    sp = _make_sp(_RaisingRegimeEngine())
    ok, reason = sp._check_strategy_priority("BTC-USDT-SWAP", "ema_trend", "long", 0.9, None)
    assert (ok, reason) == (False, "regime_gate:recommendation_unavailable")


def test_source_gate_uses_shared_policy_tables():
    source = (ROOT / "services" / "signal_processor.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "services.regime_gate":
            imported.update(alias.name for alias in node.names)
    assert POLICY_NAMES <= imported, f"缺少共享政策表导入: {POLICY_NAMES - imported}"

    gate = next(
        (node for node in ast.walk(tree)
         if isinstance(node, ast.FunctionDef) and node.name == "_check_strategy_priority"),
        None,
    )
    assert gate is not None, "未找到 _check_strategy_priority"
    used = {node.id for node in ast.walk(gate) if isinstance(node, ast.Name)}
    assert POLICY_NAMES <= used, f"罚分门未使用共享政策表: {POLICY_NAMES - used}"
