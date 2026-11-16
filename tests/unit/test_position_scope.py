"""#81 持仓键的 posMode 归一 — 单元测试。

失败模式（实盘可复现）：`OKXClient._is_net_mode()` 查询 `/account/config` 失败时回退
`long_short_mode` **并把回退值缓存死**，此后净仓持仓的 `posSide` 一直是 "net"，而
`manual_override_positions.json` 的历史登记与 ops 手册要求的登记格式都是 `SYMBOL:long/short`
（见 daily_report_2026-11-16 对 SOL 的处置建议）。两侧键永不相交 →
  1. `orphan_position_auto_close=true` 下用户手动开的仓被市价平掉；
  2. DB open 记录键同样失配 → 真实持仓被写 `exit_reason=ghost_close` 污染账本。
"""
import asyncio
import json
import time
from unittest.mock import AsyncMock, Mock

import pytest

from core.okx_client import OKXClient
from execution.order_executor._ghost_cleanup import GhostCleanupMixin
from execution.order_executor._reconciliation import ReconciliationMixin
from kernel.position_scope import normalize_side, position_key

NET_SHORT_RAW = {"instId": "SOL-USDT-SWAP", "posSide": "net", "pos": "-5", "avgPx": "20",
                 "markPx": "21", "upl": "-5", "margin": "1", "lever": "10", "mmr": "0",
                 "notionalUsd": "105"}


def _whitelist_entry(symbol, side, qty):
    return {"symbol": symbol, "side": side, "qty": qty, "strategy": "manual_override",
            "registered_at": "2026-11-16T00:00:00", "note": "手动开单"}


def _net_mode_client(pos_mode="long_short_mode"):
    """裸客户端：`_pos_mode` 停在回退值上，`get_positions_checked` 因此不会归一 posSide。"""
    client = object.__new__(OKXClient)
    client._pos_mode = pos_mode
    client._pos_mode_ts = 0.0
    client._make_request = Mock(return_value={"code": "0", "data": [dict(NET_SHORT_RAW)]})
    client.close_position = Mock(return_value={"success": True})
    client.get_account_info_async = AsyncMock(return_value=None)
    return client


class _ReconcileHost(ReconciliationMixin):
    def __init__(self, positions, whitelist=None, auto_close=False):
        self.config = {"execution": {"reconciliation_interval": 3600,
                                     "orphan_position_auto_close": auto_close}}
        self._positions = positions
        self.okx_client = _net_mode_client()
        self.redis_cache = Mock()
        self.sqlite_storage = Mock()
        self.sqlite_storage.get_all_open_records.return_value = []
        self._alert_manager = Mock()
        self._alert_manager.send_alert = AsyncMock(return_value=True)
        self._manual_override_positions = dict(whitelist or {})
        self._position_strategy_map = {}
        self.saved_payloads = []

    def _get_positions_checked(self):
        return [dict(p) for p in self._positions]

    def _save_manual_override_positions(self):
        self.saved_payloads.append(dict(self._manual_override_positions))

    async def _cleanup_ghost_positions(self, positions, okx_pos_keys):
        self.ghost_keys = set(okx_pos_keys)

    async def _recover_stop_losses_after_restart(self, okx_pos_map):
        self.stop_loss_map = dict(okx_pos_map)

    def _get_managed_position_symbols(self):
        return set()


class _GhostHost(GhostCleanupMixin):
    def __init__(self, db_open):
        self.okx_client = Mock()
        self.okx_client.get_orders = Mock(return_value=[])
        self.okx_client._parse_position = _net_mode_client()._parse_position
        self.sqlite_storage = Mock()
        self.sqlite_storage.get_trade_records_by_status.return_value = db_open
        self._active_orders = {}
        self.closed_groups = None

    def _get_positions_checked(self):
        return [dict(NET_SHORT_RAW)]

    async def _close_ghosts_with_bill_backfill(self, ghost_groups):
        self.closed_groups = ghost_groups
        return len(ghost_groups)


def test_normalize_side_passes_directed_sides():
    assert normalize_side("long", -5) == "long"
    assert normalize_side("short", 5) == "short"
    assert normalize_side("buy", 0) == "long"
    assert normalize_side("SELL", 0) == "short"


def test_normalize_side_falls_back_to_quantity_sign_for_net():
    assert normalize_side("net", "-5", "X-USDT-SWAP") == "short"
    assert normalize_side("net", 3, "Y-USDT-SWAP") == "long"
    assert normalize_side("", -1, "Z-USDT-SWAP") == "short"


def test_undirected_side_warns_once_per_symbol():
    from loguru import logger
    messages = []
    sink_id = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        normalize_side("net", -5, "WARN1-USDT-SWAP")
        normalize_side("net", -5, "WARN1-USDT-SWAP")
    finally:
        logger.remove(sink_id)
    assert len([m for m in messages if "WARN1-USDT-SWAP" in m]) == 1


def test_position_key_matches_manual_registration_format():
    """登记格式（ops 手册：`SOL-USDT-SWAP:long`）与实查键必须是同一个字符串。"""
    assert position_key("SOL-USDT-SWAP", "net", "-5") == "SOL-USDT-SWAP:short"
    assert position_key("SOL-USDT-SWAP", "short", "5") == "SOL-USDT-SWAP:short"


def test_registered_manual_position_is_not_auto_closed():
    """净仓未归一时，按手册登记的手动空单仍须被白名单护住（HEAD 下会被市价平掉）。"""
    host = _ReconcileHost([NET_SHORT_RAW],
                          whitelist={"SOL-USDT-SWAP:short": _whitelist_entry("SOL-USDT-SWAP", "short", -5)},
                          auto_close=True)
    asyncio.run(host._reconcile_positions())

    assert host.ghost_keys == {"SOL-USDT-SWAP:short"}
    host.okx_client.close_position.assert_not_called()
    host.sqlite_storage.save_risk_event.assert_not_called()
    host._alert_manager.send_alert.assert_not_awaited()


def test_unregistered_orphan_registers_canonical_key():
    host = _ReconcileHost([NET_SHORT_RAW], auto_close=False)
    asyncio.run(host._reconcile_positions())

    assert list(host._manual_override_positions) == ["SOL-USDT-SWAP:short"]
    assert host._manual_override_positions["SOL-USDT-SWAP:short"]["side"] == "short"
    assert host.saved_payloads


def test_legacy_net_key_self_heals_on_load(tmp_path):
    """归一化失效窗口写入的 `:net` 条目载入时重键，否则白名单静默失效。"""
    host = _ReconcileHost([NET_SHORT_RAW])
    host._manual_override_file = str(tmp_path / "manual_override_positions.json")
    (tmp_path / "manual_override_positions.json").write_text(
        json.dumps({"SOL-USDT-SWAP:net": _whitelist_entry("SOL-USDT-SWAP", "net", -5)}),
        encoding="utf-8")
    host._load_manual_override_positions()

    assert list(host._manual_override_positions) == ["SOL-USDT-SWAP:short"]
    assert host.get_manual_override_symbols() == {"SOL-USDT-SWAP"}


def test_net_position_open_record_is_not_ghost_closed():
    """同一根因的第二个后果：DB 侧 `sell` 记录 vs 交易所 `net` 键失配 → 误判 ghost_close。"""
    host = _GhostHost([{"id": "r1", "symbol": "SOL-USDT-SWAP", "side": "sell", "quantity": 5}])
    position = host.okx_client._parse_position(dict(NET_SHORT_RAW))
    keys = {position_key(position.symbol, position.side, position.quantity)}
    asyncio.run(host._cleanup_ghost_positions([position], keys))

    assert host.closed_groups == {}


def test_ghost_keys_stay_long_short_after_normalization_works():
    """归一化正常时行为不变：posSide 已是 long/short，键不受影响。"""
    client = _net_mode_client(pos_mode="net_mode")
    client._pos_mode_ts = time.monotonic() + 1000  # 视作刚查到 net_mode，走缓存
    assert client._is_net_mode() is True
    normalized = OKXClient._normalize_net_positions([dict(NET_SHORT_RAW)])
    assert normalized[0]["posSide"] == "short"
    assert position_key(normalized[0]["instId"], normalized[0]["posSide"],
                        normalized[0]["pos"]) == "SOL-USDT-SWAP:short"


@pytest.mark.parametrize("side,qty,expected", [
    ("net", "-5", "SOL-USDT-SWAP:short"),
    ("net", "5", "SOL-USDT-SWAP:long"),
    ("long", "5", "SOL-USDT-SWAP:long"),
    ("short", "5", "SOL-USDT-SWAP:short"),
])
def test_position_key_is_posmode_independent(side, qty, expected):
    assert position_key("SOL-USDT-SWAP", side, qty) == expected
