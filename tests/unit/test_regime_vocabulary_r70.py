"""
第 70 轮「市场分析 → 自适应策略」全链路深化：regime 词表断裂的反证测试
================================================================================
覆盖两条「保护方向」的可达路径（探针证据 docs/ops/_r70_probe_preboot.txt）：

  #267  Kelly regime 乘数：生产 sizing 路径（orchestration/scheduler/_risk_monitor.py
        :108-116 取 market_regime_engine.get_regime()["regime"]，即引擎口径）把
        extreme_volatility 一类的串喂给 core/adaptive_position_sizer._normalize_regime
        → utils.helpers.map_market_state_to_regime。旧映射不认引擎口径 ⇒ 恒落
        "unknown"(0.80)，而高波动本应 0.50（1.6× 超配）。修复后必须命中 0.50，
        且默认钳制在 unknown 基线之下（绝不因修 bug 放大下单量，口径同 #250「选B 禁用放大」）。

  #268  风险预算「高波动全局 −20%」分支：原判据 `market_regime == "high_volatility"`
        拿旧词表比对引擎口径，实测从未触发。改为双词表集合判据，断言用**数值**
        （adjustments 的 −0.20）而不是文案（#279 教训：反证锚点必须打在谓词上）。

这些用例在修复前必须为红（改前红证见本轮日报）。
"""
import pytest

from utils.helpers import map_market_state_to_regime
from core.adaptive_position_sizer import _normalize_regime
from risk.dynamic_allocator import AdaptiveKelly

# 引擎口径（MarketRegime 枚举的 value）→ Kelly 合法 regime（AdaptiveKelly._regime_multipliers 的 key）
ENGINE_TO_KELLY = [
    ("extreme_volatility", "high_volatility"),
    ("funding_crush", "high_volatility"),
    ("liquidity_crisis", "high_volatility"),
    ("trend_bullish", "trending_up"),
    ("trend_bearish", "trending_down"),
    ("range_bound", "ranging"),
    ("breakout", "trending_up"),
    ("breakdown", "trending_down"),
    # 已经是 Kelly 口径的字符串必须原样可用（不能被映射成别的桶）
    ("high_volatility", "high_volatility"),
    ("trending_up", "trending_up"),
    ("ranging", "ranging"),
    ("unknown", "unknown"),
]

UNKNOWN_BASELINE = 0.80


class TestRegimeVocabularyMapping:
    """#267 前置：翻译层认得引擎口径"""

    @pytest.mark.parametrize("engine_value,kelly_value", ENGINE_TO_KELLY)
    def test_map_recognizes_engine_vocab(self, engine_value, kelly_value):
        assert map_market_state_to_regime(engine_value) == kelly_value

    @pytest.mark.parametrize("engine_value,kelly_value", ENGINE_TO_KELLY)
    def test_normalize_regime_recognizes_engine_vocab(self, engine_value, kelly_value):
        """生产 sizing 走的是 _normalize_regime，不是裸 map"""
        assert _normalize_regime(engine_value) == kelly_value

    @pytest.mark.parametrize("junk", ["", None, "totally_unknown_state", "volatility"])
    def test_unrecognized_stays_conservative(self, junk):
        """不可识别 ⇒ unknown（保守），绝不猜测成进攻性桶"""
        assert _normalize_regime(junk) == "unknown"


class TestKellyRegimeMultiplier:
    """#267：高波动终于能把 Kelly 压下来，且默认不可能放大"""

    def _kelly(self, **cfg):
        return AdaptiveKelly(cfg)

    @pytest.mark.parametrize(
        "engine_value,expected",
        [
            ("extreme_volatility", 0.50),
            ("funding_crush", 0.50),
            ("liquidity_crisis", 0.50),
            ("trend_bearish", 0.60),
        ],
    )
    def test_high_vol_engine_string_shrinks_kelly(self, engine_value, expected):
        """反证锚点：修复前这些一律返回 unknown 基线 0.80（词表不认）"""
        mult = self._kelly().compute_regime_kelly_multiplier(
            _normalize_regime(engine_value)
        )
        assert mult == pytest.approx(expected)

    @pytest.mark.parametrize(
        "engine_value",
        ["trend_bullish", "breakout", "range_bound", "extreme_volatility", "unknown", "junk_state"],
    )
    def test_never_amplifies_above_unknown_baseline_by_default(self, engine_value):
        """默认（kelly_allow_regime_amplify 未开）：任何 regime 的乘数 ≤ unknown 基线
        ⇒ 词表修复只能缩小下单量，不能放大。"""
        mult = self._kelly().compute_regime_kelly_multiplier(_normalize_regime(engine_value))
        assert mult <= UNKNOWN_BASELINE + 1e-12

    def test_amplify_requires_explicit_opt_in(self):
        """显式开启才允许 trend_bullish→1.10；默认关闭时同一输入只能是 0.80"""
        regime = _normalize_regime("trend_bullish")
        assert self._kelly().compute_regime_kelly_multiplier(regime) == pytest.approx(UNKNOWN_BASELINE)
        assert self._kelly(
            kelly_allow_regime_amplify=True
        ).compute_regime_kelly_multiplier(regime) == pytest.approx(1.10)

    def test_amplify_flag_is_a_declared_config_key(self):
        """#158/#197 家族：未在 settings 声明的键会被 model_dump 静默吞掉"""
        from configs.settings import AdaptiveKellyConfig

        cfg = AdaptiveKellyConfig()
        assert cfg.kelly_allow_regime_amplify is False
        assert "kelly_allow_regime_amplify" in cfg.model_dump()

    def test_kelly_summary_exposes_the_gate_state(self):
        """可见性：口径本身可被审计，不需要猜"""
        s = self._kelly().get_kelly_summary()
        assert s["regime_amplify_allowed"] is False
        assert s["regime_multiplier_baseline_unknown"] == pytest.approx(UNKNOWN_BASELINE)

    def test_unknown_baseline_follows_config_not_hardcode(self):
        """钳制基线取自配置（kelly_unknown），改配置即改钳制点"""
        k = AdaptiveKelly({"kelly_unknown": 0.70})
        assert k.compute_regime_kelly_multiplier(_normalize_regime("trend_bullish")) == pytest.approx(0.70)


class TestHighVolatilityRegimePredicate:
    """#268 前置：双词表高波动族判据"""

    @pytest.mark.parametrize("v", ["high_volatility", "extreme_volatility", "funding_crush", "liquidity_crisis"])
    def test_positive_members(self, v):
        from utils.helpers import is_high_volatility_regime

        assert is_high_volatility_regime(v) is True

    @pytest.mark.parametrize("v", ["range_bound", "ranging", "trend_bullish", "unknown", "", None, "high_vol"])
    def test_negative_members(self, v):
        from utils.helpers import is_high_volatility_regime

        assert is_high_volatility_regime(v) is False

    def test_accepts_enum_like_objects(self):
        """引擎侧传的是 MarketRegime 枚举时也认（getattr(value,'value') 口径）"""
        from types import SimpleNamespace

        from utils.helpers import is_high_volatility_regime

        assert is_high_volatility_regime(SimpleNamespace(value="extreme_volatility")) is True


class TestRiskBudgetGlobalShrinkReachability:
    """#268：风险预算的全局收缩分支终于可达（数值断言，非文案断言）"""

    def _plan(self):
        from risk.risk_budget_engine import RiskBudget, RiskBudgetPlan

        plan = RiskBudgetPlan(total_equity=1000.0)
        for name in ("scalping", "grid"):
            plan.strategy_budgets[name] = RiskBudget(
                strategy_name=name, budget_pct=0.5, budget_amount=500.0, remaining=500.0
            )
        return plan

    def _adjust(self, market_regime):
        from risk.risk_budget_engine import RiskBudgetEngine

        eng = RiskBudgetEngine({})
        plan = self._plan()
        eng._adjust_budgets(
            plan,
            ["scalping", "grid"],
            {"scalping": {}, "grid": {}},
            market_regime,
            {"scalping": 0.0, "grid": 0.0},
        )
        return plan

    def test_engine_vocab_triggers_minus_20_percent(self):
        """反证锚点：修复前 extreme_volatility 走不进该分支，adjustments 为空"""
        plan = self._adjust("extreme_volatility")
        assert plan.adjustments.get("scalping") == pytest.approx(-0.20)
        assert plan.adjustments.get("grid") == pytest.approx(-0.20)

    def test_legacy_vocab_still_triggers(self):
        """旧口径不能被这次修复弄丢（向后兼容）"""
        plan = self._adjust("high_volatility")
        assert plan.adjustments.get("grid") == pytest.approx(-0.20)

    @pytest.mark.parametrize("regime", ["trend_bullish", "range_bound", "unknown", ""])
    def test_non_high_vol_regimes_do_not_shrink(self, regime):
        """保护方向单向：非高波动绝不因该分支被削减"""
        plan = self._adjust(regime)
        assert "scalping" not in plan.adjustments
        assert "grid" not in plan.adjustments

    def test_shrink_composes_with_strategy_specific_reduction(self):
        """已有削减时全局收缩叠加而不是覆盖（连续亏损 5 次 → −0.50，再 −0.20）"""
        from risk.risk_budget_engine import RiskBudgetEngine

        eng = RiskBudgetEngine({})
        plan = self._plan()
        eng._adjust_budgets(
            plan,
            ["scalping", "grid"],
            {"scalping": {"consecutive_losses": 5}, "grid": {}},
            "extreme_volatility",
            {"scalping": 0.0, "grid": 0.0},
        )
        assert plan.adjustments["scalping"] == pytest.approx(-0.50 - 0.20)
        assert plan.adjustments["grid"] == pytest.approx(-0.20)
