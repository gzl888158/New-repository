"""#11 陈旧信号重验（execution/pretrade_guard.py）单元测试。

生产实据：2026-10-11 重启后 6 次开仓尝试在执行链中发生 0.58%-1.34% 信号价漂移
（执行链 p90=13.3s），而 grid 盈亏平衡成本仅约 0.14%。重验须在开仓路径严格
拦截超限漂移，同时对平仓/止损 fail-open。
"""
import math

from execution.pretrade_guard import (
    post_only_crossed,
    requote_post_only,
    signal_price_drift,
    stale_drift_if_reject,
)


class TestSignalPriceDrift:
    def test_basic_drift(self):
        assert math.isclose(signal_price_drift(0.20, 0.201), 0.005, rel_tol=1e-9)

    def test_direction_symmetric(self):
        """多空对称：上涨/下跌相同幅度的漂移绝对值一致。"""
        up = signal_price_drift(0.20, 0.202)
        down = signal_price_drift(0.20, 0.198)
        assert math.isclose(up, down, rel_tol=1e-9)

    def test_real_case_arb_drift(self):
        """实盘案例：信号 0.1997 → 执行时 0.1970，漂移约 1.35%。"""
        d = signal_price_drift(0.1997, 0.1970)
        assert 0.013 < d < 0.014

    def test_zero_or_negative_prices_return_none(self):
        assert signal_price_drift(0, 0.19) is None
        assert signal_price_drift(0.19, 0) is None
        assert signal_price_drift(-1, 0.19) is None

    def test_garbage_inputs_return_none(self):
        assert signal_price_drift(None, 0.19) is None
        assert signal_price_drift("0.19", object()) is None
        assert signal_price_drift(float("nan"), 0.19) is None


class TestStaleDriftIfReject:
    def test_drift_over_threshold_rejected(self):
        d = stale_drift_if_reject(0.1997, 0.1970, is_close_signal=False, max_drift=0.005)
        assert d is not None and d > 0.005

    def test_drift_under_threshold_passes(self):
        assert stale_drift_if_reject(0.19, 0.1902, is_close_signal=False, max_drift=0.005) is None

    def test_drift_equal_threshold_passes(self):
        """恰等阈值放行（仅严格超限才拒），避免边界抖动。用二进制精确值 0.25 规避浮点尾差。"""
        assert stale_drift_if_reject(1.0, 1.25, is_close_signal=False, max_drift=0.25) is None

    def test_close_signal_fail_open(self):
        """平仓/止损即使漂移巨大也必须放行（风控动作不被阻塞）。"""
        assert stale_drift_if_reject(0.20, 0.18, is_close_signal=True, max_drift=0.005) is None

    def test_disabled_when_max_drift_zero(self):
        assert stale_drift_if_reject(0.20, 0.18, is_close_signal=False, max_drift=0) is None

    def test_disabled_when_max_drift_negative(self):
        assert stale_drift_if_reject(0.20, 0.18, is_close_signal=False, max_drift=-1) is None

    def test_invalid_prices_pass_open(self):
        """价格数据非法时不拦截（宁可不拒，交由后续新鲜度/其他门禁 fail-closed）。"""
        assert stale_drift_if_reject(0, 0.19, is_close_signal=False, max_drift=0.005) is None

    def test_threshold_005_catches_observed_drifts(self):
        """实测 6 笔漂移 0.58%/1.11%/1.34% 全部应被 0.5% 阈值拦住。"""
        for now in (0.1997 * (1 - x) for x in (0.0058, 0.0111, 0.0134)):
            assert stale_drift_if_reject(0.1997, now, is_close_signal=False, max_drift=0.005) is not None

    def test_normal_maker_offset_not_caught(self):
        """正常 maker/盘口内偏移（<=0.05%）不被误伤。"""
        assert stale_drift_if_reject(0.19, 0.19005, is_close_signal=False, max_drift=0.005) is None


class TestPostOnlyCrossed:
    """#16 post_only 盘口穿越检测。"""

    def test_sell_crossed_when_price_below_bid(self):
        assert post_only_crossed(109.78, "short", 109.79, 109.81) is True

    def test_sell_not_crossed_when_above_bid(self):
        assert post_only_crossed(109.80, "short", 109.79, 109.81) is False

    def test_sell_equal_bid_is_crossed(self):
        # price == bid：会以 taker 成交，post_only 必被撤
        assert post_only_crossed(109.79, "sell", 109.79, 109.81) is True

    def test_buy_crossed_when_price_above_ask(self):
        assert post_only_crossed(109.81, "long", 109.79, 109.80) is True

    def test_buy_not_crossed_when_below_ask(self):
        assert post_only_crossed(109.79, "buy", 109.78, 109.80) is False

    def test_garbage_input_fail_open(self):
        assert post_only_crossed("x", "short", 1, 2) is False
        assert post_only_crossed(1, "short", None, 2) is False
        assert post_only_crossed(1, "short", 0, 0) is False
        assert post_only_crossed(float("nan"), "short", 1, 2) is False

    def test_unknown_direction_fail_open(self):
        assert post_only_crossed(1, "", 1, 2) is False


class TestRequotePostOnly:
    def test_sell_crossed_requotes_to_ask(self):
        assert requote_post_only(109.78, "short", 109.79, 109.81) == 109.81

    def test_buy_crossed_requotes_to_bid(self):
        assert requote_post_only(109.81, "long", 109.79, 109.80) == 109.79

    def test_not_crossed_returns_none(self):
        assert requote_post_only(109.80, "short", 109.79, 109.81) is None
        assert requote_post_only(109.79, "long", 109.78, 109.80) is None

    def test_garbage_returns_none(self):
        assert requote_post_only(1, "short", None, 2) is None
        assert requote_post_only(1, "", 1, 2) is None
