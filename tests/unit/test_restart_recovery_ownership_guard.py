"""P0 #96（第二处归属漏洞）：重启止损恢复不得把外部/手动持仓认成本系统策略仓。

2026-11-16 实盘：引擎重启后 `_recover_stop_losses_after_restart` 遍历交易所持仓，
对手动开的 AZTEC-USDT-SWAP 多单查不到 open 记录 → 回退默认 `strategy_name="grid"`，
于是用户的手动仓被登记进止损管理器、后续会被本系统的 reduceOnly 止损单平掉。
白名单（`manual_override_positions.json`）此时已经明确登记了它，恢复逻辑却没查。
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, Mock

from kernel.models import Position
from execution.order_executor._reconciliation import ReconciliationMixin

MANUAL_KEY = "AZTEC-USDT-SWAP:long"
OWNED_KEY = "ETH-USDT-SWAP:short"


def _position(symbol, side, qty):
    return Position(symbol=symbol, side=side, quantity=qty, avg_cost=0.01, mark_price=0.01,
                    unrealized_pnl=-1.0, margin=5.0, leverage=10, maintenance_margin_rate=0.005)


class _Host(ReconciliationMixin):
    def __init__(self, whitelist_keys, open_records=None):
        self._manual_override_positions = {k: {"symbol": k.split(":")[0], "side": k.split(":")[1]}
                                           for k in whitelist_keys}
        self._position_strategy_map = {}
        self._position_entry_time = {}
        self._stop_managers = {"grid": Mock(), "default": Mock()}
        self.sqlite_storage = Mock()
        self.sqlite_storage.get_all_open_records.return_value = open_records or []
        self.okx_client = Mock()
        self.okx_client.contracts_to_coins = Mock(side_effect=lambda s, q: q / 100.0)
        self.config = {}
        self.redis_cache = MagicMock()

    def _save_manual_override_positions(self):
        pass


def _pos_map():
    return {
        MANUAL_KEY: _position("AZTEC-USDT-SWAP", "long", 503.0),
        OWNED_KEY: _position("ETH-USDT-SWAP", "short", 0.19),
    }


def test_restart_recovery_never_adopts_manual_override_position():
    host = _Host([MANUAL_KEY])
    asyncio.run(host._recover_stop_losses_after_restart(_pos_map()))

    assert "AZTEC-USDT-SWAP" not in host._position_strategy_map
    for name, sm in host._stop_managers.items():
        symbols = [c.args[0] for c in sm.init_position_stop.call_args_list]
        assert "AZTEC-USDT-SWAP" not in symbols, f"{name} 止损管理器被注册了手动仓"


def test_restart_recovery_still_adopts_engine_positions():
    """白名单为空时恢复行为不变：查不到 open 记录仍按 grid 归属补注册。"""
    host = _Host([])
    asyncio.run(host._recover_stop_losses_after_restart(_pos_map()))

    assert host._position_strategy_map.get("ETH-USDT-SWAP") == "grid"
    assert host._position_strategy_map.get("AZTEC-USDT-SWAP") == "grid"
