"""kernel.contracts 统一合约面值换算入口回归测试（P0-5）。

固定纯函数口径：
- ctVal 安全解析（缺失/非法/非正 → 1.0 现货口径）
- 币数 ↔ 张数双向换算与兜底
- lot 取整：开仓向下（可选 R71 保底 1 lot）/ 平仓向上
- 名义价值 = 价格 × 张数 × ctVal
"""
import pytest

from kernel import contracts


class TestParseFaceValue:
    def test_normal(self):
        assert contracts.parse_face_value({"ctVal": "0.01"}) == pytest.approx(0.01)

    @pytest.mark.parametrize("info", [None, {}, {"ctVal": ""}, {"ctVal": None},
                                      {"ctVal": "0"}, {"ctVal": "-1"}, {"ctVal": "abc"}])
    def test_fallback_to_one(self, info):
        assert contracts.parse_face_value(info) == 1.0


class TestCoinsContractsConversion:
    def test_coins_to_contracts(self):
        # XRP ctVal=100：100 币 = 1 张
        assert contracts.coins_to_contracts(100.0, 100.0) == pytest.approx(1.0)

    def test_contracts_to_coins(self):
        assert contracts.contracts_to_coins(2.0, 100.0) == pytest.approx(200.0)

    def test_roundtrip(self):
        back = contracts.contracts_to_coins(contracts.coins_to_contracts(1.234, 0.01), 0.01)
        assert back == pytest.approx(1.234)

    def test_invalid_ct_val_returns_original(self):
        assert contracts.coins_to_contracts(5.0, 0.0) == 5.0
        assert contracts.contracts_to_coins(5.0, -1.0) == 5.0


class TestRoundToLot:
    def test_round_down(self):
        assert contracts.round_to_lot(1.2345, 0.001) == pytest.approx(1.234)

    def test_round_up(self):
        assert contracts.round_to_lot(1.2345, 0.001, round_up=True) == pytest.approx(1.235)

    def test_min_one_lot_floor(self):
        # R71：开仓量 > 0 但不足 1 lot 时保底 1 lot
        assert contracts.round_to_lot(0.0005, 0.001, min_one_lot=True) == pytest.approx(0.001)

    def test_min_one_lot_disabled_returns_zero(self):
        assert contracts.round_to_lot(0.0005, 0.001, min_one_lot=False) == pytest.approx(0.0)

    def test_zero_qty_no_floor(self):
        assert contracts.round_to_lot(0.0, 0.001, min_one_lot=True) == pytest.approx(0.0)

    def test_round_up_below_min_returns_lot(self):
        assert contracts.round_to_lot(0.0005, 0.001, round_up=True) == pytest.approx(0.001)

    def test_exact_multiple_unchanged(self):
        assert contracts.round_to_lot(2.0, 0.001) == pytest.approx(2.0)

    def test_invalid_lot_returns_original(self):
        assert contracts.round_to_lot(1.2345, 0.0) == pytest.approx(1.2345)


class TestNotional:
    def test_notional_from_contracts(self):
        # 50000 × 2 张 × 0.01 = 1000 USD
        assert contracts.notional_from_contracts(50000.0, 2.0, 0.01) == pytest.approx(1000.0)


class TestLotDecimals:
    """lotSz → 数量小数位；必须兼容 OKX 现货返回的科学计数（旧实现按 '.' 数位数会返回 0）。"""

    @pytest.mark.parametrize("lot_sz, expected", [
        ("0.000001", 6),      # ETH-USDT 现货实测值
        ("0.00000001", 8),    # BTC-USDT 现货实测值
        ("0.0001", 4),        # SUI/ARB-USDT
        ("0.001", 3),
        ("1", 0),             # 整数量 lot
        ("0.5", 1),
        (1e-06, 6),           # 已被转成 float 的路径
        (0.00000001, 8),
        ("1E-8", 8),
    ])
    def test_decimal_count(self, lot_sz, expected):
        assert contracts.lot_decimals(lot_sz) == expected

    @pytest.mark.parametrize("lot_sz", [None, "", "abc", "0", 0, -0.001])
    def test_invalid_or_zero_falls_back_to_default(self, lot_sz):
        assert contracts.lot_decimals(lot_sz) == 3
        assert contracts.lot_decimals(lot_sz, default=4) == 4

    def test_small_quantity_is_not_zeroed(self):
        # 回归：ETH 现货 0.05 币按 lotSz=0.000001 取整后必须仍可下单
        assert round(0.05, contracts.lot_decimals("0.000001")) == pytest.approx(0.05)
        assert round(0.00012345, contracts.lot_decimals("0.00000001")) == pytest.approx(0.00012345)
        # 旧实现等价写法：str(1e-06) 无小数点 → 0 位 → 数量被抹成 0
        legacy = len(str(float("0.000001")).split(".")[1]) if "." in str(float("0.000001")) else 0
        assert legacy == 0 and round(0.05, legacy) == 0.0
