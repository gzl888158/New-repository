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


class TestIdleCashBoostBypass:
    """#250 兜底路径旁路：_apply_position_size_boost（report is None 时调用）也必须经统一封顶。

    主路径 (_adaptive_capital_utilization.py:335) 走封顶；兜底路径 (signal_relaxation
    line 290) 若直接赋值会绕过「禁用放大」。本类锁死兜底路径同样恒 1.0。
    """

    def _make_controller(self):
        from risk._adaptive_signal_relaxation import AdaptiveSignalRelaxationMixin

        class TestController(AdaptiveSignalRelaxationMixin):
            def __init__(self):
                self.config = {"risk_budget": {"enabled": True, "max_position_boost": 5.0}}
                self._capital_utilization = {"equity": 1000.0}  # >500 USDT → max_boost=5.0
                self._idle_cash_position_boost = 1.0
                self._get_enabled_strategy_names = lambda: []

        return TestController()

    def test_apply_position_size_boost_respects_cap(self):
        """severity=1.0, utilization=0 时旧逻辑会算出 boost=5.0，封顶后必须回 1.0。"""
        controller = self._make_controller()
        controller._apply_position_size_boost(severity=1.0, utilization=0.0)
        # 未经统一封顶时 raw=min(1+min(4,5)=5, max_boost=5.0)=5.0
        assert controller._idle_cash_position_boost == 1.0
        assert controller._capital_utilization["position_boost"] == 1.0
        assert controller.get_position_boost() == 1.0

    def test_apply_position_size_boost_zero_severity_still_one(self):
        """severity=0 时 raw=1.0，封顶后仍 1.0。"""
        controller = self._make_controller()
        controller._apply_position_size_boost(severity=0.0, utilization=1.0)
        assert controller.get_position_boost() == 1.0

