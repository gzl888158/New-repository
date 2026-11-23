"""#250 position_boost 禁用放大测试。

验证资金利用率引擎的 position_boost 被硬编码为 1.0，不再放大仓位。
"""
import pytest
from unittest.mock import MagicMock


class TestPositionBoostDisabled:
    """测试 position_boost 禁用放大行为。"""

    def test_cap_position_boost_returns_one(self):
        """_cap_position_boost_by_risk_budget 硬编码返回 1.0。"""
        from risk._adaptive_signal_relaxation import AdaptiveSignalRelaxationMixin

        class TestController(AdaptiveSignalRelaxationMixin):
            def __init__(self):
                self.config = {"risk_budget": {"max_position_boost": 2.0}}

        controller = TestController()

        # 无论输入什么值，输出都应该是 1.0
        assert controller._cap_position_boost_by_risk_budget(2.0) == 1.0
        assert controller._cap_position_boost_by_risk_budget(1.5) == 1.0
        assert controller._cap_position_boost_by_risk_budget(3.0) == 1.0
        assert controller._cap_position_boost_by_risk_budget(0.5) == 1.0
        assert controller._cap_position_boost_by_risk_budget(1.0) == 1.0

    def test_cap_position_boost_ignores_config(self):
        """即使 config 里有 max_position_boost，也返回 1.0。"""
        from risk._adaptive_signal_relaxation import AdaptiveSignalRelaxationMixin

        class TestController(AdaptiveSignalRelaxationMixin):
            def __init__(self, config):
                self.config = config

        # 测试不同的配置
        configs = [
            {"risk_budget": {"max_position_boost": 5.0}},
            {"risk_budget": {"max_position_boost": 1.0}},
            {"risk_budget": {"enabled": False}},
            {},
        ]

        for config in configs:
            controller = TestController(config)
            assert controller._cap_position_boost_by_risk_budget(2.0) == 1.0

    def test_get_position_boost_default_one(self):
        """get_position_boost 默认返回 1.0（未设置时）。"""
        from risk._adaptive_signal_relaxation import AdaptiveSignalRelaxationMixin

        class TestController(AdaptiveSignalRelaxationMixin):
            pass

        controller = TestController()
        assert controller.get_position_boost() == 1.0

    def test_position_boost_applied_to_capital_utilization(self):
        """position_boost 被应用到 _capital_utilization 字典时也是 1.0。"""
        from risk._adaptive_signal_relaxation import AdaptiveSignalRelaxationMixin

        class TestController(AdaptiveSignalRelaxationMixin):
            def __init__(self):
                self.config = {"risk_budget": {"max_position_boost": 2.0}}
                self._capital_utilization = {}
                self._idle_cash_position_boost = 1.0

        controller = TestController()

        # 模拟 _apply_position_size_boost 的逻辑
        boost = 2.0  # 引擎建议的放大值
        capped_boost = controller._cap_position_boost_by_risk_budget(boost)
        controller._idle_cash_position_boost = capped_boost
        controller._capital_utilization["position_boost"] = capped_boost

        # 验证最终值是 1.0，不是 2.0
        assert controller._idle_cash_position_boost == 1.0
        assert controller._capital_utilization["position_boost"] == 1.0
        assert controller.get_position_boost() == 1.0
