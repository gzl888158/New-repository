"""平仓数量守卫的现货分支测试：现货是余额，不是交易所持仓。

背景（2026-11-14 实盘）：`_cap_close_qty_to_exchange` 只对衍生品 `/api/v5/account/positions`
裁剪数量，现货 ETH-USDT 在该列表里恒为 0 → 平仓数量被裁成 0，`_prelude` 直接
"Close signal skipped" 并把订单标成 FILLED，止盈止损信号从此消失，仓位裸奔。
"""
from execution.order_executor._close_qty_guard import CloseQtyGuardMixin


class _Client:
    """现货余额替身：balances=None 模拟查询失败，error=True 模拟抛异常。"""

    def __init__(self, balances=None, error=False):
        self.balances = balances
        self.error = error
        self.queries = []

    def get_spot_balance(self, ccy):
        self.queries.append(ccy)
        if self.error:
            raise RuntimeError("rest timeout")
        if self.balances is None:
            return None
        available = float(self.balances.get(ccy, 0.0))
        return {"currency": ccy, "available": available, "frozen": 0.0, "total": available}


class _Host(CloseQtyGuardMixin):
    def __init__(self, client=None, positions=None, coin_per_contract=0.1):
        self.okx_client = client if client is not None else _Client({})
        self._positions = positions if positions is not None else []
        self._coin_per_contract = coin_per_contract

    def _get_positions_checked(self):
        return self._positions

    def _contracts_to_coins_checked(self, symbol, contracts):
        return contracts * self._coin_per_contract


async def test_spot_close_keeps_qty_when_balance_covers():
    host = _Host(_Client({"ETH": 0.008597}))
    assert await host._cap_close_qty_to_exchange("ETH-USDT", "", 0.008597) == 0.008597
    assert host.okx_client.queries == ["ETH"]  # 按 base 币查余额


async def test_spot_close_caps_to_available_balance():
    host = _Host(_Client({"ETH": 0.005}))
    assert await host._cap_close_qty_to_exchange("ETH-USDT", "", 0.008597) == 0.005


async def test_spot_close_returns_zero_only_when_flat():
    host = _Host(_Client({"ETH": 0.0}))
    assert await host._cap_close_qty_to_exchange("ETH-USDT", "long", 0.008597) == 0.0


async def test_spot_close_fail_open_when_balance_unavailable():
    """余额查询失败不能放弃止损：返回原数量，交给交易所判定。"""
    assert await _Host(_Client(balances=None))._cap_close_qty_to_exchange("ETH-USDT", "", 0.02) == 0.02
    assert await _Host(_Client(error=True))._cap_close_qty_to_exchange("ETH-USDT", "", 0.02) == 0.02


async def test_spot_positions_list_is_never_consulted():
    """回归锚点：现货不得再走衍生品持仓裁剪（那条路径对现货恒为 0）。"""
    host = _Host(_Client({"XRP": 500.0}), positions=[])  # 交易所持仓列表为空
    assert await host._cap_close_qty_to_exchange("XRP-USDT", "long", 500.0) == 500.0


async def test_swap_close_still_capped_by_exchange_position():
    positions = [{"instId": "ETH-USDT-SWAP", "pos": "20", "posSide": "long"}]  # 20 张 = 2 币
    host = _Host(_Client({"ETH": 99.0}), positions=positions)

    assert await host._cap_close_qty_to_exchange("ETH-USDT-SWAP", "long", 5.0) == 2.0
    assert host.okx_client.queries == []  # 合约侧不查现货余额


async def test_swap_close_skips_when_no_exchange_position():
    host = _Host(_Client({"ETH": 1.0}), positions=[])
    assert await host._cap_close_qty_to_exchange("ETH-USDT-SWAP", "long", 1.0) == 0.0


async def test_swap_position_query_failure_fails_open():
    host = _Host(_Client({"ETH": 1.0}))
    host._positions = None  # None = 查询失败（区别于 [] 确认空仓）
    assert await host._cap_close_qty_to_exchange("ETH-USDT-SWAP", "long", 1.5) == 1.5
