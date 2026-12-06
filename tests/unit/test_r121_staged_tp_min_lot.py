"""r121: 小资金阶梯止盈最小张数优先近档（红证先行）。

背景：今日 BTC 0.02 张（2 lots）阶梯止盈按 40/50/10 分配时，
near=0.008→向下取整为 0 张被整档跳过，实际只剩 mid/far 两档（50%/50% 于 100%/150% 距离），
近档（60% 距离）完全缺失。0 张档位由「最后一档剩余量」机制全部堆到 far。
要求：总张数不足 3 时，按「由近到远每档 1 张」优先保证近档，而不是丢掉近档。
"""
import pytest

from core.conditional_order_manager import ConditionalOrderManager


class _StubClient:
    """最小 OKX 客户端桩：仅覆盖分档数量计算所需接口。"""

    def __init__(self, ct_val="0.01", lot_sz="0.01"):
        self._info = {"ctVal": ct_val, "lotSz": lot_sz, "minSz": lot_sz}

    def get_instrument_info(self, symbol):
        return dict(self._info)

    def coin_to_contracts(self, symbol, quantity):
        return float(quantity) / float(self._info["ctVal"])

    def round_quantity_to_lot(self, symbol, qty, round_up=False):
        lot = float(self._info["lotSz"])
        n = float(qty) / lot
        n = int(n + (0.999999 if round_up else 0.000001))
        return round(n * lot, 10)


def _mgr(ct_val="0.01", lot_sz="0.01"):
    m = object.__new__(ConditionalOrderManager)
    m._okx_client = _StubClient(ct_val, lot_sz)
    return m


def _lots(coins, ct_val=0.01, lot_sz=0.01):
    # 1 张 = ctVal 币；1 张 = lot_sz 张。张数 = 币数 / ctVal（lotSz=1 张时）
    return [round(float(c) / ct_val / lot_sz, 6) for c in coins]


def test_two_lots_prioritize_near():
    """2 张（BTC 0.02 张 / 0.0002 币）：近档 1 张 + 中档 1 张，远档 0（当前回归为 0/1/1）。"""
    coins = _mgr().allocate_staged_quantities("BTC-USDT-SWAP", 0.0002, [0.40, 0.50, 0.10])
    assert _lots(coins) == [1, 1, 0], f"expect near-priority [1,1,0], got {_lots(coins)}"


def test_one_lot_single_nearest_tp():
    """1 张：只挂最近一档，避免整档落空或堆到最远档。"""
    coins = _mgr().allocate_staged_quantities("BTC-USDT-SWAP", 0.0001, [0.40, 0.50, 0.10])
    assert _lots(coins) == [1, 0, 0], f"expect [1,0,0], got {_lots(coins)}"


def test_three_lots_standard_unchanged():
    """3 张：标准 40/50/10 各得 1 张，合计 3。"""
    coins = _mgr().allocate_staged_quantities("BTC-USDT-SWAP", 0.0003, [0.40, 0.50, 0.10])
    assert _lots(coins) == [1, 1, 1], f"expect [1,1,1], got {_lots(coins)}"


def test_five_lots_standard_unchanged():
    """5 张：40%→2、50%→2、剩余→1，保持原有分配。"""
    coins = _mgr().allocate_staged_quantities("BTC-USDT-SWAP", 0.0005, [0.40, 0.50, 0.10])
    assert _lots(coins) == [2, 2, 1], f"expect [2,2,1], got {_lots(coins)}"


def test_sum_never_exceeds_total_lots():
    """任意档位组合下，各档合计必须等于总张数（不超挂、不少挂）。"""
    for lots, coins_total in ((1, 0.0001), (2, 0.0002), (3, 0.0003), (4, 0.0004), (7, 0.0007)):
        coins = _mgr().allocate_staged_quantities("BTC-USDT-SWAP", coins_total, [0.40, 0.50, 0.10])
        assert sum(_lots(coins)) == lots, (lots, _lots(coins))
