"""#129 结构 A（时效）安全语义：过期登记**仍保留保护**，绝不按年龄自动放开。

设计底线（c93a409 / 台账）：超 30 天的豁免登记只做只读 WARNING 告警
（`manual_override_visibility.audit_stale_entries`），**不自动删、不自动失效**——
删除＝放开该 symbol 的保护方向，比「多保护一个已平的仓」更危险。

本测试钉住 `get_manual_override_symbols()` 的 fail-safe 契约：登记年龄
（`registered_at` 距今多久）**不影响**其是否进入豁免集合；身份/时效的判定
只进告警通道，不动保护集合。
"""
from datetime import datetime, timedelta, timezone

from execution.order_executor import OrderExecutor


def _executor(positions):
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._manual_override_positions = positions
    ex.config = {}
    return ex


def _entry(symbol, days_ago):
    ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    return {"symbol": symbol, "side": "long", "qty": 1.0, "registered_at": ts}


def test_stale_override_entry_still_protected():
    """过期 61 天的登记仍进豁免集合——年龄不放开保护（只进告警，不进集合）。"""
    ex = _executor({
        "XRP-USDT-SWAP:long": _entry("XRP-USDT-SWAP", 61),   # 过期 → 仍保留
        "ETH-USDT-SWAP:short": _entry("ETH-USDT-SWAP", 5),   # 新鲜 → 保留
    })
    symbols = ex.get_manual_override_symbols()
    assert "XRP-USDT-SWAP" in symbols
    assert "ETH-USDT-SWAP" in symbols


def test_entry_without_registered_at_kept():
    ex = _executor({"SOL-USDT-SWAP:long": {"symbol": "SOL-USDT-SWAP"}})
    assert "SOL-USDT-SWAP" in ex.get_manual_override_symbols()
