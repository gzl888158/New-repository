"""#134 第二半：利用率现货计入——现货部署不算空闲现金。

解除 fail-closed（#134/#116 现货排除+外部残差）后，`available = total_equity - used_margin`
仍把现货部署（SUI 9.0864）当空闲现金，闲置资金加仓会过度投放。修法：`available` 再减
现货部署名义。

改前必红：`_spot_deployment` 不存在（AttributeError）。
"""
import pytest

from risk._adaptive_capital_utilization import AdaptiveCapitalUtilizationMixin


class _Store:
    def get_trade_records_by_status(self, status):
        return [
            {"symbol": "SUI-USDT", "margin": 9.0864, "filled_price": 0.72, "quantity": 12.62},
            {"symbol": "ETH-USDT-SWAP", "margin": 3.24, "filled_price": 1801.71, "quantity": 0.008},
        ]


def test_spot_deployment_sums_spot_notional_only():
    mixin = AdaptiveCapitalUtilizationMixin.__new__(AdaptiveCapitalUtilizationMixin)
    mixin.sqlite_storage = _Store()
    assert mixin._spot_deployment() == pytest.approx(9.0864)


def test_spot_deployment_falls_back_to_qty_times_price():
    mixin = AdaptiveCapitalUtilizationMixin.__new__(AdaptiveCapitalUtilizationMixin)
    mixin.sqlite_storage = type("S", (), {"get_trade_records_by_status": lambda self, s: [
        {"symbol": "SUI-USDT", "margin": 0.0, "filled_price": 0.72, "quantity": 2.0},
    ]})()
    assert mixin._spot_deployment() == pytest.approx(2.0 * 0.72)


def test_spot_deployment_empty_when_no_store():
    mixin = AdaptiveCapitalUtilizationMixin.__new__(AdaptiveCapitalUtilizationMixin)
    mixin.sqlite_storage = None
    assert mixin._spot_deployment() == 0.0
