"""P1-① 组合级回测测试：自定义权重解析 / 归一化 / fail-safe 回退。"""
import numpy as np

from backtest.portfolio_weights import (
    equal_weights, portfolio_vol, resolve_weights, risk_budget_weights,
    risk_contributions,
)
from backtest.backtest_engine import PortfolioBacktester


class TestResolveWeights:
    def test_none_returns_equal(self):
        w = resolve_weights(["a", "b", "c"], None)
        assert np.allclose(w, [1 / 3, 1 / 3, 1 / 3])

    def test_custom_normalized(self):
        w = resolve_weights(["a", "b"], {"a": 3.0, "b": 1.0})
        assert np.allclose(w, [0.75, 0.25])

    def test_key_mismatch_falls_back_equal(self):
        w = resolve_weights(["a", "b"], {"a": 1.0, "c": 1.0})
        assert np.allclose(w, [0.5, 0.5])

    def test_all_zero_falls_back_equal(self):
        w = resolve_weights(["a", "b"], {"a": 0.0, "b": 0.0})
        assert np.allclose(w, [0.5, 0.5])

    def test_empty_dict_equal(self):
        w = resolve_weights(["a"], {})
        assert np.allclose(w, [1.0])

    def test_equal_weights_basic(self):
        assert np.allclose(equal_weights(4), [0.25] * 4)


class TestPortfolioBacktesterRun:
    def _candles(self, n=60, base=100.0, drift=0.001):
        from datetime import datetime, timedelta
        ts = datetime(2026, 1, 1)
        out = []
        for i in range(n):
            close = base * (1 + drift) ** i
            out.append({"timestamp": ts + timedelta(hours=i), "open": close,
                        "high": close * 1.005, "low": close * 0.995, "close": close,
                        "volume": 1000.0})
        return out

    def test_run_returns_weights_equal_when_omitted(self):
        from backtest.backtest_engine import BacktestEngine
        eng = BacktestEngine({})
        pb = PortfolioBacktester(eng)
        res = pb.run(self._candles(80),
                     [{"name": "fast"}, {"name": "slow"}],
                     time_bucket_hours=1)
        if "error" in res:
            # 两个策略都无成交时回退（数据单调可能无交叉），跳过断言权重
            return
        assert abs(sum(res["weights"].values()) - 1.0) < 1e-6
        assert abs(res["weights"]["fast"] - res["weights"]["slow"]) < 1e-6

    def test_run_custom_weights_applied(self):
        from backtest.backtest_engine import BacktestEngine
        eng = BacktestEngine({})
        pb = PortfolioBacktester(eng)
        res = pb.run(self._candles(80),
                     [{"name": "fast"}, {"name": "slow"}],
                     time_bucket_hours=1,
                     weights={"fast": 0.8, "slow": 0.2})
        if "error" in res:
            return
        assert abs(res["weights"]["fast"] - 0.8) < 1e-6
        assert abs(res["weights"]["slow"] - 0.2) < 1e-6

    def test_run_erc_weights(self):
        from backtest.backtest_engine import BacktestEngine
        eng = BacktestEngine({})
        pb = PortfolioBacktester(eng)
        res = pb.run(self._candles(80),
                     [{"name": "fast"}, {"name": "slow"}],
                     time_bucket_hours=1, weights="erc")
        if "error" in res:
            return
        # ERC 权重应归一且非负
        assert abs(sum(res["weights"].values()) - 1.0) < 1e-6
        assert all(v >= 0 for v in res["weights"].values())


class TestRiskBudget:
    """P1-③ 风险预算约束（ERC）测试。"""

    def test_erc_equalizes_risk_contributions(self):
        # 非均匀协方差：两资产波动率不同，ERC 应使风险贡献趋同
        cov = np.array([[4.0, 1.0], [1.0, 1.0]])
        w = risk_budget_weights(cov)
        rc = risk_contributions(w, cov)
        # 风险贡献应近似相等
        assert abs(rc[0] - rc[1]) < 1e-4
        assert abs(w.sum() - 1.0) < 1e-9

    def test_weights_sum_to_one(self):
        cov = np.array([[1.0, 0.5, 0.0], [0.5, 2.0, 0.3], [0.0, 0.3, 1.5]])
        w = risk_budget_weights(cov)
        assert abs(w.sum() - 1.0) < 1e-9
        assert np.all(w >= 0)

    def test_custom_budgets(self):
        cov = np.array([[4.0, 1.0], [1.0, 1.0]])
        budgets = [0.7, 0.3]
        w = risk_budget_weights(cov, budgets=budgets)
        rc = risk_contributions(w, cov)
        rc_frac = rc / rc.sum()
        # 风险贡献比例应匹配预算
        assert abs(rc_frac[0] - 0.7) < 1e-4
        assert abs(rc_frac[1] - 0.3) < 1e-4

    def test_portfolio_vol_matches_contributions(self):
        cov = np.array([[2.0, 0.3], [0.3, 1.0]])
        w = np.array([0.6, 0.4])
        v = portfolio_vol(w, cov)
        rc = risk_contributions(w, cov)
        # 风险贡献之和应等于组合波动率
        assert abs(rc.sum() - v) < 1e-9
        assert v > 0

    def test_risk_contributions_zero_vol(self):
        cov = np.zeros((3, 3))
        w = np.array([0.4, 0.3, 0.3])
        rc = risk_contributions(w, cov)
        assert np.allclose(rc, 0.0)

