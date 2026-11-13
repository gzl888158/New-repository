"""DecisionValidator 合约规格口径测试：现货与合约必须各用各的 minSz/lotSz。

背景（2026-11-13 实盘）：_fetch_contract_specs_dynamic 把 instId 强制拼成 `-USDT-SWAP`，
动态缓存又按 base_symbol 存，于是用合约（张）规格校验现货（币）数量——
现货网格 ETH-USDT 平仓 0.008597 ETH < 合约 minSz 0.01 张 → QUANTITY_TOO_SMALL，
止盈止损信号在 signal_processor 层被丢弃，仓位永远平不掉（策略侧却已把状态清掉）。
"""
import types

import pytest

from decision.decision_validator import DecisionValidator, is_spot_inst

# OKX 真实返回（经代理核对）：现货 ctVal 为空串，minSz 单位是币；合约 minSz 单位是张
SPOT_ETH = {"instType": "SPOT", "ctVal": "", "lotSz": "0.000001", "minSz": "0.0001", "tickSz": "0.01"}
SWAP_ETH = {"instType": "SWAP", "ctVal": "0.1", "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.01"}
SPOT_XRP = {"instType": "SPOT", "ctVal": "", "lotSz": "0.000001", "minSz": "1", "tickSz": "0.0001"}
SWAP_XRP = {"instType": "SWAP", "ctVal": "100", "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.0001"}


class _Client:
    def __init__(self, table=None, fail=False):
        self.table = table or {}
        self.fail = fail
        self.seen = []

    async def get_instrument_info_async(self, symbol):
        self.seen.append(symbol)
        if self.fail:
            raise RuntimeError("rest timeout")
        return self.table.get(symbol)


def _decision(symbol, price, quantity, direction="sell"):
    return types.SimpleNamespace(
        data={
            "symbol": symbol,
            "price": price,
            "quantity": quantity,
            "direction": direction,
            "confidence": 0.9,
            "leverage": 1,
        }
    )


def _codes(errors):
    return [err.code for err in errors]


async def test_spot_quantity_uses_spot_minsz_not_swap():
    client = _Client({"ETH-USDT": SPOT_ETH})
    validator = DecisionValidator({}, client)

    errors = await validator._validate_business_rules(_decision("ETH-USDT", 1959.52, 0.008597))

    assert "QUANTITY_TOO_SMALL" not in _codes(errors)
    assert client.seen == ["ETH-USDT"]  # 不再被强制改写成 ETH-USDT-SWAP


async def test_swap_quantity_still_uses_swap_minsz():
    validator = DecisionValidator({}, _Client({"ETH-USDT-SWAP": SWAP_ETH}))

    errors = await validator._validate_business_rules(_decision("ETH-USDT-SWAP", 1959.52, 0.0086))

    assert "QUANTITY_TOO_SMALL" in _codes(errors)  # 0.0086 张 < 0.01 张，仍应拦


async def test_spot_and_swap_specs_do_not_share_cache():
    client = _Client({"ETH-USDT": SPOT_ETH, "ETH-USDT-SWAP": SWAP_ETH})
    validator = DecisionValidator({}, client)

    await validator._validate_business_rules(_decision("ETH-USDT", 1959.52, 0.008597))
    await validator._validate_business_rules(_decision("ETH-USDT-SWAP", 1959.52, 0.02))

    assert validator._dynamic_specs["ETH-USDT"]["min_qty"] == pytest.approx(0.0001)
    assert validator._dynamic_specs["ETH-USDT-SWAP"]["min_qty"] == pytest.approx(0.01)
    assert validator._dynamic_specs["ETH-USDT"]["ct_val"] == 1.0  # 空串 ctVal 不得抛错
    assert validator._dynamic_specs["ETH-USDT-SWAP"]["ct_val"] == pytest.approx(0.1)


async def test_spot_min_qty_blocks_below_exchange_minimum():
    """现货侧的拦截能力没有被削弱：低于交易所 minSz 的现货单照样报错。"""
    validator = DecisionValidator({}, _Client({"XRP-USDT": SPOT_XRP}))

    small = await validator._validate_business_rules(_decision("XRP-USDT", 2.4, 0.5))
    big = await validator._validate_business_rules(_decision("XRP-USDT", 2.4, 500.0))

    assert "QUANTITY_TOO_SMALL" in _codes(small)  # 0.5 XRP < 现货 minSz 1
    assert "QUANTITY_TOO_SMALL" not in _codes(big)


async def test_spot_without_spec_fails_open_instead_of_swap_fallback():
    """API 不可用时：现货放行（由交易所兜底拒单），不能拿合约张口径拦死平仓。"""
    validator = DecisionValidator({}, _Client(fail=True))

    errors = await validator._validate_business_rules(_decision("ETH-USDT", 1959.52, 0.008597))

    assert "QUANTITY_TOO_SMALL" not in _codes(errors)


async def test_swap_without_spec_keeps_hardcoded_fallback():
    validator = DecisionValidator({}, _Client(fail=True))

    errors = await validator._validate_business_rules(_decision("ETH-USDT-SWAP", 1959.52, 0.005))

    assert "QUANTITY_TOO_SMALL" in _codes(errors)


async def test_expired_spot_spec_is_refetched():
    client = _Client({"ETH-USDT": SPOT_ETH})
    validator = DecisionValidator({}, client)
    await validator._validate_business_rules(_decision("ETH-USDT", 1959.52, 0.008597))
    assert client.seen == ["ETH-USDT"]

    validator._dynamic_specs_ts["ETH-USDT"] -= validator._dynamic_specs_ttl + 1
    await validator._validate_business_rules(_decision("ETH-USDT", 1959.52, 0.008597))

    assert client.seen == ["ETH-USDT", "ETH-USDT"]  # 过期后按 instId 刷新


def test_invalidate_spec_cache_handles_base_and_instid():
    validator = DecisionValidator({}, _Client())
    validator._dynamic_specs.update({"ETH-USDT": {}, "ETH-USDT-SWAP": {}, "BTC-USDT": {}})
    validator._dynamic_specs_ts.update({"ETH-USDT": 1.0, "ETH-USDT-SWAP": 1.0, "BTC-USDT": 1.0})

    validator.invalidate_spec_cache("ETH")
    assert set(validator._dynamic_specs) == {"BTC-USDT"}

    validator.invalidate_spec_cache("BTC-USDT")
    assert validator._dynamic_specs == {}

    validator._dynamic_specs["SUI-USDT"] = {}
    validator.invalidate_spec_cache()
    assert validator._dynamic_specs == {}


@pytest.mark.parametrize(
    "symbol,expected",
    [
        ("ETH-USDT", True),
        ("BTC-USDT", True),
        ("XRP-USDT", True),
        ("ETH-USDT-SWAP", False),
        ("BTC-USDT-260327", False),
        ("BTC-USD", True),
        ("", False),
    ],
)
def test_is_spot_inst(symbol, expected):
    assert is_spot_inst(symbol) is expected
