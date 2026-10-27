"""#12 黑名单触发纯策略（risk/blacklist_policy.py）单元测试。

实盘缺陷：114U 账户旧规 5 笔/-0.30U（占权益 0.26%）即封唯一交易币 1 天。
新规：阈值=-权益×2%（约 -2.28U），时长按严重度 2h/6h/24h 分级。
"""
from risk.blacklist_policy import (
    DEFAULT_TIER_HOURS,
    graded_blacklist_days,
    small_account_loss_threshold,
)


class TestSmallAccountLossThreshold:
    def test_114u_account_threshold(self):
        """生产账户 114U × 2% ≈ -2.28U（旧规 -0.30U 的 7.6 倍）。"""
        t = small_account_loss_threshold(114.0, 0.02)
        assert t is not None
        assert -2.29 < t < -2.27

    def test_negative_value(self):
        assert small_account_loss_threshold(100.0, 0.02) == -2.0

    def test_zero_or_negative_equity_rejected(self):
        assert small_account_loss_threshold(0, 0.02) is None
        assert small_account_loss_threshold(-50, 0.02) is None

    def test_zero_or_negative_pct_rejected(self):
        assert small_account_loss_threshold(100, 0) is None
        assert small_account_loss_threshold(100, -0.1) is None

    def test_garbage_inputs(self):
        assert small_account_loss_threshold(None, 0.02) is None
        assert small_account_loss_threshold("abc", 0.02) is None
        assert small_account_loss_threshold(float("nan"), 0.02) is None


class TestGradedBlacklistDays:
    def test_under_2x_short_cooldown_2h(self):
        # 阈值 -2.28U；亏损 -3U ≈ 1.32x → 2 小时
        d = graded_blacklist_days(-3.0, -2.28)
        assert abs(d - 2.0 / 24.0) < 1e-9

    def test_real_arb_case_1_54u_gets_2h(self):
        """实盘案例：ARB -1.54U 对新阈值 -2.28U 根本不触发拉黑（-1.54 > -2.28）；
        即便阈值边缘触发，0.68x 也只落 2h 短冷却而非旧规的 1 天。"""
        d = graded_blacklist_days(-1.54, -2.28)
        assert abs(d - 2.0 / 24.0) < 1e-9

    def test_2x_to_5x_mid_cooldown_6h(self):
        d = graded_blacklist_days(-7.0, -2.28)  # 3.07x
        assert abs(d - 6.0 / 24.0) < 1e-9

    def test_over_5x_full_day(self):
        d = graded_blacklist_days(-12.0, -2.28)  # 5.26x
        assert abs(d - 1.0) < 1e-9

    def test_boundary_2x(self):
        assert abs(graded_blacklist_days(-4.56, -2.28) - 6.0 / 24.0) < 1e-9

    def test_boundary_5x(self):
        assert abs(graded_blacklist_days(-11.4, -2.28) - 1.0) < 1e-9

    def test_non_negative_pnl_failsafe_longest(self):
        """盈利/零亏不应走分级，fail-safe 返回最长档（调用方语义保护）。"""
        assert graded_blacklist_days(1.0, -2.28) == 1.0
        assert graded_blacklist_days(0.0, -2.28) == 1.0

    def test_positive_threshold_failsafe(self):
        assert graded_blacklist_days(-5.0, 1.0) == 1.0

    def test_garbage_inputs_failsafe_longest(self):
        assert graded_blacklist_days("x", -2.28) == 1.0
        assert graded_blacklist_days(-5.0, None) == 1.0

    def test_custom_tier_hours(self):
        d = graded_blacklist_days(-3.0, -2.0, tier_hours=(1, 4, 12))
        assert abs(d - 1.0 / 24.0) < 1e-9

    def test_malformed_tier_falls_back_default(self):
        assert abs(graded_blacklist_days(-3.0, -2.0, tier_hours=(1, 2)) - DEFAULT_TIER_HOURS[0] / 24.0) < 1e-9
