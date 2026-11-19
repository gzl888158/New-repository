"""#129 结构 A（时效）：过期豁免登记不再生效——超 30 天未确认的 symbol 恢复自动处置。

现状：`get_manual_override_symbols` 无条件返回全部登记 symbol，过期 2 个月的登记永久
让该 symbol 的自动风险处置失明。修法：超 `manual_override_expiry_days`（默认 30）的
登记不再进豁免集合（配合 #71 不自动平 + 只读过期告警）。

改前必红：过期登记仍被返回（现行为）；修复后排除。
"""
from datetime import datetime, timedelta, timezone

import pytest

from execution.order_executor import OrderExecutor


def _executor(positions):
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._manual_override_positions = positions
    ex.config = {}
    return ex


def _entry(symbol, days_ago):
    ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    return {"symbol": symbol, "side": "long", "qty": 1.0, "registered_at": ts}


def test_stale_override_entry_excluded_from_protection():
    ex = _executor({
        "XRP-USDT-SWAP:long": _entry("XRP-USDT-SWAP", 61),   # 过期 → 排除
        "ETH-USDT-SWAP:short": _entry("ETH-USDT-SWAP", 5),   # 新鲜 → 保留
    })
    symbols = ex.get_manual_override_symbols()
    assert "XRP-USDT-SWAP" not in symbols
    assert "ETH-USDT-SWAP" in symbols


def test_entry_without_registered_at_kept():
    ex = _executor({"SOL-USDT-SWAP:long": {"symbol": "SOL-USDT-SWAP"}})
    assert "SOL-USDT-SWAP" in ex.get_manual_override_symbols()
