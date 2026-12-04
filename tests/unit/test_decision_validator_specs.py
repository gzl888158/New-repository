"""DecisionValidator 合约规格口径测试：现货与合约必须各用各的 minSz/lotSz。

背景（2026-11-13 实盘）：_fetch_contract_specs_dynamic 把 instId 强制拼成 `-USDT-SWAP`，
动态缓存又按 base_symbol 存，于是用合约（张）规格校验现货（币）数量——
现货网格 ETH-USDT 平仓 0.008597 ETH < 合约 minSz 0.01 张 → QUANTITY_TOO_SMALL，
止盈止损信号在 signal_processor 层被丢弃，仓位永远平不掉（策略侧却已把状态清掉）。

#494（2026-12-04 实盘）：同一混用发生在合约内部——信号 quantity 是 base 币数量，
合约 minSz 的单位是「张」；最小币数 = minSz × ctVal。修复前直接拿币数量比 minSz：
BTC 0.000191 币 / ETH 0.006274 币均 < 0.01 → 假 QUANTITY_TOO_SMALL，而真实最小
base 分别为 0.0001 / 0.001，本可通过。
"""
import types

import pytest

from decision.decision_validator import DecisionValidator, is_spot_inst

# OKX 真实返回（经代理核对）：现货 ctVal 为空串，minSz 单位是币；合约 minSz 单位是张
SPOT_ETH = {"instType": "SPOT", "ctVal": "", "lotSz": "0.000001", "minSz": "0.0001", "tickSz": "0.01"}
SWAP_ETH = {"instType": "SWAP", "ctVal": "0.1", "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.01"}
SPOT_XRP = {"instType": "SPOT", "ctVal": "", "lotSz": "0.000001", "minSz": "1", "tickSz": "0.0001"}
SWAP_XRP = {"instType": "SWAP", "ctVal": "100", "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.0001"}
SWAP_BTC = {"instType": "SWAP", "ctVal": "0.01", "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.1"}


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


async def test_swap_minimum_is_minsz_times_ctval_not_minsz_alone():
    """#494：最小币数 = minSz(张) × ctVal(币/张)=0.01×0.1=0.001 ETH。

    0.0086 ETH（实盘信号量级）应放行；0.0005 ETH 低于真实下限应拦。
    """
    validator = DecisionValidator({}, _Client({"ETH-USDT-SWAP": SWAP_ETH}))

    ok = await validator._validate_business_rules(_decision("ETH-USDT-SWAP", 1959.52, 0.0086))
    assert "QUANTITY_TOO_SMALL" not in _codes(ok)

    # 价格调大以隔离 NOTIONAL 门：0.0005×100000=50 USD ≥ min_notional 5
    too_small = await validator._validate_business_rules(_decision("ETH-USDT-SWAP", 100000.0, 0.0005))
    assert "QUANTITY_TOO_SMALL" in _codes(too_small)


async def test_swap_btc_live_quantity_passes():
    """实盘 BTC 信号 0.000191 币 ≥ 0.01 张 × 0.01 = 0.0001 币。"""
    validator = DecisionValidator({}, _Client({"BTC-USDT-SWAP": SWAP_BTC}))

    errors = await validator._validate_business_rules(_decision("BTC-USDT-SWAP", 90000.0, 0.000191))

    assert "QUANTITY_TOO_SMALL" not in _codes(errors)


async def test_swap_xrp_ctval_100_defines_one_coin_minimum():
    """XRP 合约 ctVal=100：最小 0.01 张 = 1 XRP（实盘信号 11.759 XRP 可通过）。"""
    validator = DecisionValidator({}, _Client({"XRP-USDT-SWAP": SWAP_XRP}))

    ok = await validator._validate_business_rules(_decision("XRP-USDT-SWAP", 0.85, 11.759))
    assert "QUANTITY_TOO_SMALL" not in _codes(ok)

    too_small = await validator._validate_business_rules(_decision("XRP-USDT-SWAP", 0.85, 0.5))
    assert "QUANTITY_TOO_SMALL" in _codes(too_small)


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
    """回退表无 ctVal（按 1.0 处理）：ETH 回退 min_qty=0.01 保持保守拦截。"""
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
