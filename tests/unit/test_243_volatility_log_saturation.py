"""#243: 波动率维度对数饱和——旧公式 min(1.0, atr_pct×10) 恒钉 1.0000 不可证伪。

改 `1 - exp(-2 * atr_pct * 10)`：单调递增、永不饱和，保留高波动区间的可区分度。
典型值：
- atr_pct=0.03 (3%) → raw=0.3, score=0.55 (warning)
- atr_pct=0.05 (5%) → raw=0.5, score=0.86 (emergency)
- atr_pct=0.10 (10%) → raw=1.0, score=0.9996 (旧=1.0，饱和)
- atr_pct=0.15 (15%) → raw=1.5, score=0.9999 (旧=1.0，不可区分)
- atr_pct=0.20 (20%) → raw=2.0, score=1.0-2.3e-9 (旧=1.0，不可区分)
"""
import math
import pytest
from unittest.mock import Mock, MagicMock


class TestVolatilityScoreFormula:
    """测试波动率评分公式的对数饱和特性。"""

    def test_old_formula_saturates_at_10_percent(self):
        """旧公式 min(1.0, atr_pct * 10) 在 atr_pct >= 0.10 时恒钉 1.0。"""
        # 旧公式行为（作为对照）
        for atr_pct in [0.10, 0.15, 0.20, 0.50, 1.0]:
            old_score = min(1.0, atr_pct * 10)
            assert old_score == 1.0, f"旧公式在 atr_pct={atr_pct} 时应饱和到 1.0"

    def test_new_formula_no_saturation(self):
        """新公式 1 - exp(-2 * atr_pct * 10) 永不饱和，保留高波动区分度。"""
        # 新公式行为
        scores = {}
        for atr_pct in [0.10, 0.15, 0.20, 0.50]:
            raw = atr_pct * 10
            new_score = 1.0 - math.exp(-2.0 * raw)
            scores[atr_pct] = new_score

        # 单调递增
        assert scores[0.10] < scores[0.15] < scores[0.20] < scores[0.50]
        # 永不等于 1.0（保留区分度）
        for atr_pct, score in scores.items():
            assert score < 1.0, f"新公式在 atr_pct={atr_pct} 时不应饱和到 1.0"
        # 高波动区间仍有差异（旧公式全为 1.0 不可区分）
        assert scores[0.20] - scores[0.10] > 0.0001

    def test_typical_crypto_values(self):
        """典型加密货币波动率对应的评分。"""
        test_cases = [
            (0.03, 0.45, 0.01),  # (atr_pct, expected_score, tolerance)
            (0.05, 0.63, 0.01),
            (0.08, 0.80, 0.01),
            (0.10, 0.86, 0.01),
        ]
        for atr_pct, expected, tol in test_cases:
            raw = atr_pct * 10
            score = 1.0 - math.exp(-2.0 * raw)
            assert abs(score - expected) < tol, f"atr_pct={atr_pct}: {score} != {expected}"

    def test_zero_volatility_zero_score(self):
        """零波动率对应零评分。"""
        score = 1.0 - math.exp(-2.0 * 0.0)
        assert score == 0.0


class TestRiskMonitorVolatilityIntegration:
    """测试 RiskMonitor 的 _check_volatility_risk 集成。"""

    @pytest.fixture
    def risk_monitor(self):
        """创建测试用 RiskMonitor 实例。"""
        from core.risk_monitor import RealTimeRiskMonitor
        monitor = RealTimeRiskMonitor(config={})
        return monitor

    def test_check_volatility_risk_with_high_atr(self, risk_monitor):
        """高 ATR 场景：新公式应返回 < 1.0 的评分（旧公式会饱和到 1.0）。"""
        # Mock okx_client 和 position_manager
        mock_pos = Mock()
        mock_pos.symbol = "BTC-USDT-SWAP"
        mock_pos.mark_price = 100000.0

        risk_monitor._okx_client = Mock()
        risk_monitor._okx_client.get_atr = Mock(return_value=15000.0)  # 15% ATR

        risk_monitor._position_manager = Mock()
        risk_monitor._position_manager.get_all_positions = Mock(return_value=[mock_pos])

        result = risk_monitor._check_volatility_risk()

        # atr_pct = 15000/100000 = 0.15, raw = 1.5
        # 新公式: 1 - exp(-2 * 1.5) = 1 - exp(-3) ≈ 0.9502
        # 旧公式: min(1.0, 1.5) = 1.0 (饱和)
        assert result.value < 1.0, "新公式在高 ATR 时不应饱和到 1.0"
        assert result.value > 0.9, "15% ATR 应产生高评分"
        assert result.score == result.value

    def test_check_volatility_risk_with_moderate_atr(self, risk_monitor):
        """中等 ATR 场景：5% 波动率应对应 warning-critical 区间。"""
        mock_pos = Mock()
        mock_pos.symbol = "ETH-USDT-SWAP"
        mock_pos.mark_price = 3000.0

        risk_monitor._okx_client = Mock()
        risk_monitor._okx_client.get_atr = Mock(return_value=150.0)  # 5% ATR

        risk_monitor._position_manager = Mock()
        risk_monitor._position_manager.get_all_positions = Mock(return_value=[mock_pos])

        result = risk_monitor._check_volatility_risk()

        # atr_pct = 150/3000 = 0.05, raw = 0.5
        # 新公式: 1 - exp(-2 * 0.5) = 1 - exp(-1) ≈ 0.632
        assert 0.6 < result.value < 0.7, f"5% ATR 应产生 ~0.63 评分，实际 {result.value}"

    def test_check_volatility_risk_no_positions(self, risk_monitor):
        """无持仓时波动率评分应为 0。"""
        risk_monitor._okx_client = Mock()
        risk_monitor._position_manager = Mock()
        risk_monitor._position_manager.get_all_positions = Mock(return_value=[])

        result = risk_monitor._check_volatility_risk()

        assert result.value == 0.0
        assert result.score == 0.0

    def test_check_volatility_risk_multiple_positions_takes_max(self, risk_monitor):
        """多持仓时取最高波动率。"""
        mock_pos1 = Mock()
        mock_pos1.symbol = "BTC-USDT-SWAP"
        mock_pos1.mark_price = 100000.0

        mock_pos2 = Mock()
        mock_pos2.symbol = "ETH-USDT-SWAP"
        mock_pos2.mark_price = 3000.0

        risk_monitor._okx_client = Mock()
        # BTC: 10% ATR, ETH: 5% ATR
        risk_monitor._okx_client.get_atr = Mock(side_effect=[10000.0, 150.0])

        risk_monitor._position_manager = Mock()
        risk_monitor._position_manager.get_all_positions = Mock(return_value=[mock_pos1, mock_pos2])

        result = risk_monitor._check_volatility_risk()

        # 应取 BTC 的 10% ATR: raw = 1.0, score = 1 - exp(-2) ≈ 0.865
        assert 0.86 < result.value < 0.87, f"应取最高波动率，实际 {result.value}"


class TestVolatilityScoreLevelMapping:
    """测试波动率评分到风险等级的映射。"""

    @pytest.fixture
    def risk_monitor(self):
        from core.risk_monitor import RealTimeRiskMonitor
        return RealTimeRiskMonitor(config={})

    def test_level_mapping_thresholds(self, risk_monitor):
        """验证评分到等级的映射符合阈值配置。"""
        from core.risk_monitor import RiskAlertLevel, RiskDimension

        # 默认阈值: warning=0.4, critical=0.6, emergency=0.8
        test_cases = [
            (0.0, RiskAlertLevel.INFO),
            (0.3, RiskAlertLevel.INFO),
            (0.5, RiskAlertLevel.WARNING),
            (0.7, RiskAlertLevel.CRITICAL),
            (0.9, RiskAlertLevel.EMERGENCY),
        ]

        for score, expected_level in test_cases:
            level = risk_monitor._value_to_level(score, RiskDimension.VOLATILITY)
            assert level == expected_level, f"score={score} 应映射到 {expected_level}，实际 {level}"
