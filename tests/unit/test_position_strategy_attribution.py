"""#86：引擎自建仓 strategy_name 回填——REST 同步拿不到归属，改从本地 trade_records 查。

PositionManager._sync_positions 从交易所持仓快照建 PositionSnapshot 时没有 strategy_name
（OKX 不返回该字段），导致引擎自建仓的 strategy_name 恒为空 → R16 共持上限守卫
(would_create_cross_strategy_duplicate) 在 :1510-1511 对空 strategy_name 直接 continue，
守卫结构性失效。

修法：新增 `_resolve_position_strategy(symbol, side)`，按 symbol+side 回查本地
trade_records(status='open') 取最近一条真实策略归属（跳过 sync/unknown/空占位），
手动/外部仓无真实策略行 → 返回 ""（保持空、不进共持上限）。
"""
import pytest

from core.position_manager import PositionManager


class _Storage:
    def __init__(self, records):
        self._records = records
        self.fail = False

    def get_all_open_records(self, symbol=None):
        if self.fail:
            raise RuntimeError("boom")
        return [r for r in self._records if symbol is None or r.get("symbol") == symbol]


def _pm(storage):
    return PositionManager({"position_manager": {}}, sqlite_storage=storage)


def test_resolve_position_strategy_matches_side_and_skips_placeholders():
    storage = _Storage([
        {"symbol": "ETH-USDT-SWAP", "side": "short", "strategy_name": "grid"},
        {"symbol": "ETH-USDT-SWAP", "side": "long", "strategy_name": "trend"},
        {"symbol": "ETH-USDT-SWAP", "side": "short", "strategy_name": "sync"},
        {"symbol": "ETH-USDT-SWAP", "side": "short", "strategy_name": "unknown"},
    ])
    pm = _pm(storage)
    assert pm._resolve_position_strategy("ETH-USDT-SWAP", "long") == "trend"
    assert pm._resolve_position_strategy("ETH-USDT-SWAP", "short") == "grid"


def test_resolve_position_strategy_empty_without_storage():
    assert _pm(None)._resolve_position_strategy("X", "long") == ""


def test_resolve_position_strategy_empty_on_lookup_error():
    storage = _Storage([])
    storage.fail = True
    assert _pm(storage)._resolve_position_strategy("X", "long") == ""


def test_resolve_position_strategy_empty_when_only_placeholders():
    storage = _Storage([
        {"symbol": "SOL-USDT-SWAP", "side": "long", "strategy_name": "sync"},
    ])
    assert _pm(storage)._resolve_position_strategy("SOL-USDT-SWAP", "long") == ""
