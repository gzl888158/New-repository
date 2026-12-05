"""r115: 智能体层接入签字豁免戳（regime_trend_allowance）单元测试。

背景：r112/r113（2026-12-04 签字件）按 L0 `services.regime_gate` 高风险政策
放行趋势类信号，但 `IntelligentAgent._check_regime_compatibility` 的 deep3
紧急 regime 硬拒仍是最后一道门，把签字政策 100% 抵消（2026-12-05 00:00-00:35
BTC ema_trend 29/29 被拦）。r115 让携带豁免戳的趋势单在紧急 regime 通过审计，
无戳信号保持 fail-closed。

守护：
1. 无戳 → 紧急 regime 继续 fail-closed；
2. 有戳且戳 ∈ 紧急集合 → 放行（与 L0/r112/r113 对齐）；
3. 戳值不在紧急集合（如 range_bound）→ 不生效；
4. 戳只作用于趋势分支，grid 硬拒不被撬开；
5. 预过滤链路径 `_build_pre_filter_state` 透传戳；
6. 执行器调用点把 order_data 里的戳传给 audit_signal。
"""
import ast
from pathlib import Path

from core.intelligent_agent import (
    IntelligentTradingAgent as IntelligentAgent,
    MarketRegime,
)

ROOT = Path(__file__).resolve().parents[2]


def _make_agent(fused_data=None):
    agent = object.__new__(IntelligentAgent)
    agent._get_fused_regime_data = lambda symbol: fused_data
    return agent


class TestEmergencyTrendAllowance:
    """`_check_regime_compatibility` 紧急 regime 趋势放行语义。"""

    def test_emergency_trend_without_stamp_fail_closed(self):
        """无签字戳 → 紧急 regime 继续硬拒趋势（行为不变）。"""
        agent = _make_agent({"regime_str": "extreme_volatility", "confidence": 0.80})
        ok, reason = agent._check_regime_compatibility(
            "ema_trend", MarketRegime.HIGH_VOLATILITY, "short", "BTC-USDT-SWAP",
        )
        assert ok is False
        assert "fail-closed" in reason

    def test_emergency_trend_with_stamp_allowed(self):
        """带签字戳 → 紧急 regime 放行趋势（r115 对齐 L0/r112/r113）。"""
        agent = _make_agent({"regime_str": "extreme_volatility", "confidence": 0.80})
        ok, reason = agent._check_regime_compatibility(
            "ema_trend", MarketRegime.HIGH_VOLATILITY, "short", "BTC-USDT-SWAP",
            trend_emergency_allowance=True,
        )
        assert ok is True
        assert "签字" in reason

    def test_stamp_does_not_open_grid(self):
        """签字戳只作用于趋势分支，grid 在 HIGH_VOL 仍硬拒。"""
        agent = _make_agent({"regime_str": "extreme_volatility", "confidence": 0.80})
        ok, _ = agent._check_regime_compatibility(
            "grid", MarketRegime.HIGH_VOLATILITY, "long", "BTC-USDT-SWAP",
            trend_emergency_allowance=True,
        )
        assert ok is False

    def test_sideways_confidence_gate_unaffected_by_stamp(self):
        """range_bound/sideways 置信度门不受签字戳影响（ETH 维持 0.55）。"""
        agent = object.__new__(IntelligentAgent)
        agent._config = {"range_bound_trend_confidence_threshold": 0.55}
        agent._get_fused_regime_data = lambda symbol: {"regime_str": "range_bound", "confidence": 0.52}
        ok, reason = agent._check_regime_compatibility(
            "ema_trend", MarketRegime.SIDEWAYS, "short", "ETH-USDT-SWAP",
            trend_emergency_allowance=True,
        )
        assert ok is False
        assert "conf>=0.55" in reason


class TestAllowanceNormalization:
    """签名戳归一化：仅 HIGH_RISK 集合内的值生效。"""

    def test_high_risk_stamps_true(self):
        agent = object.__new__(IntelligentAgent)
        for stamp in ("extreme_volatility", "funding_crush", "liquidity_crisis"):
            assert agent._trend_emergency_allowance(stamp) is True, stamp

    def test_other_stamps_false(self):
        agent = object.__new__(IntelligentAgent)
        for stamp in ("", None, "range_bound", "trend_bearish", "breakout"):
            assert agent._trend_emergency_allowance(stamp) is False, stamp


class TestPreFilterStatePlumbing:
    """统一过滤链路径：戳必须透传到 regime_ok。"""

    def _make_state_agent(self, fused):
        agent = object.__new__(IntelligentAgent)
        agent._config = {}
        agent._strategy_performance = {}
        agent._symbol_performance = {}
        agent._symbol_blacklist = {}
        agent._strategy_pause = {}
        agent._debounce_engine = None
        agent._get_fused_regime_data = lambda symbol: fused
        agent.get_market_regime = lambda symbol: MarketRegime.HIGH_VOLATILITY
        agent._get_adaptive_confidence_threshold = lambda strategy: 0.0
        agent._resolve_blacklist_hit = lambda symbol, strategy: (False, "", None, "")
        agent._resolve_strategy_pause_hit = lambda strategy: (False, "")
        agent._resolve_trend_alignment = lambda symbol, direction: {
            "opposing": False, "regime_str": None, "strength": 0.0,
        }
        agent._pack_trend_confirmation = lambda symbol: {}
        agent._get_dynamic_consecutive_loss_threshold = lambda strategy: 3
        agent._get_hour_risk_level = lambda: "low"
        agent._get_volatility_for_symbol = lambda symbol: 0.0
        agent._get_current_drawdown = lambda: 0.0
        agent._get_account_tier_for_debounce = lambda: "small"
        return agent

    def _state(self, agent, allowance):
        return agent._build_pre_filter_state(
            "BTC-USDT-SWAP", "ema_trend", "ema_trend_entry", "short",
            0.0, 0.0, False, trend_emergency_allowance=allowance,
        )

    def test_regime_ok_false_without_stamp(self):
        agent = self._make_state_agent({"regime_str": "extreme_volatility", "confidence": 0.80})
        state = self._state(agent, False)
        assert state["regime_ok"] is False

    def test_regime_ok_true_with_stamp(self):
        agent = self._make_state_agent({"regime_str": "extreme_volatility", "confidence": 0.80})
        state = self._state(agent, True)
        assert state["regime_ok"] is True


class TestExecutorWiring:
    """执行器调用点源码守护（AST）。"""

    def test_audit_signal_accepts_stamp_param(self):
        tree = ast.parse((ROOT / "core" / "_agent_signal_audit.py").read_text(encoding="utf-8"))
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "audit_signal")
        arg_names = [a.arg for a in fn.args.args] + [a.arg for a in fn.args.kwonlyargs]
        assert "regime_trend_allowance" in arg_names, "audit_signal 未接收 regime_trend_allowance"

    def test_executor_passes_stamp_to_audit_signal(self):
        tree = ast.parse(
            (ROOT / "execution" / "order_executor" / "_executor.py").read_text(encoding="utf-8")
        )
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and n.name == "_run_intelligent_agent_audit")
        reads = [
            n for n in ast.walk(fn)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
            and n.args and isinstance(n.args[0], ast.Constant)
            and n.args[0].value == "regime_trend_allowance"
        ]
        assert reads, "执行器未读取 order_data 的 regime_trend_allowance 戳"
        kwargs = [k for k in ast.walk(fn) if isinstance(k, ast.keyword)
                  and k.arg == "regime_trend_allowance"]
        assert kwargs, "执行器未把戳传给 audit_signal"
