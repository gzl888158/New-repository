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
