"""#491 改前红证：config 种子沿「估算兜底」升格为已验证权益，并喂进 EquityMonitor。

事件（2026-11-29 12:10:53，r486-load 窗，boot 00a3f3c）：
  三份 boot 权益预取全超时 ⇒ 资本种子 52.00；AccountManager 的账户读为空、持仓也为空
  ⇒ `_estimate_account_from_positions` 最终回落 `self._total_capital`(=52.00)；
  该估算值随后 (a) 在 `_update_account_status` 里把 `_equity_verified` 置 True——
  #486 闸门的第一道前提被种子自己抹掉；(b) `feed()` 进 EquityMonitor，造出
  `WITHDRAWAL DETECTED: equity 180.93 → 52.00 (71.3%)` 并重锚峰值/回撤基线；
  12:12:22 真实读数回来又造出 `DEPOSIT 52.00 → 180.93 (247.9%)`。
  当时未酿成处置只因全局暂停挡在所有处置 handler 之前（`not self._is_paused`）——
  #486 的承诺「未验证 ⇒ 不动手」在该窗口实际上是假的（verified 已被种子置 True）。

修法边界（纯收紧）：只有原始账户载荷里 `totalEq>0` 的读数才允许
  ①把 `_total_capital` 升格并置 `_equity_verified=True`；②喂 EquityMonitor。
  种子（含从上次有效账户继承的估算）不再触碰这两处；阈值/节拍/资金参数一律不动。
  `CapitalManager` 池接线（`update_capital` 生产调用点 0）属 #491-b：涉及 sizing 分母，
  须运营者签字，本轮不接。
"""
from __future__ import annotations

import asyncio

import pytest

from kernel.models import AccountInfo


class _Cache:
    def set_account_info(self, account):
        pass


class _Client:
    """账户载荷按用例配置；`parse` 从 dict 的 totalEq 构造 AccountInfo。"""

    def __init__(self, payload, used_margin=0.0):
        self._payload = payload
        self._used_margin = used_margin

    async def get_account_info_async(self):
        return self._payload

    async def get_positions_async(self):
        return []

    def _parse_account_info(self, info):
        if not info:
            return None
        eq = float(info.get("totalEq") or 0)
        return AccountInfo(total_equity=eq, available_balance=eq - self._used_margin,
                           used_margin=self._used_margin, unrealized_pnl=0.0,
                           margin_rate=0.0, timestamp=__import__("datetime").datetime.now())


class _Monitor:
    def __init__(self):
        self.feeds = []

    def feed(self, **kwargs):
        self.feeds.append(kwargs)
        return None


def _mgr(payload, used_margin=0.0, monitor=None):
    from core.account_manager import AccountManager

    cfg = {"trading": {"total_capital": 52.0, "trading_capital_ratio": 0.8,
                       "max_total_leverage": 3}}
    return AccountManager(cfg, okx_client=_Client(payload, used_margin),
                          redis_cache=_Cache(), equity_monitor=monitor)


def test_491_seed_estimate_does_not_mark_verified():
    """账户读为空 + 空持仓 ⇒ 估算回落种子 52.00，但绝不许标「已验证」。"""
    mgr = _mgr(None)
    asyncio.run(mgr._update_account_status())
    assert mgr.is_equity_verified() is False, \
        "#491：种子 52.00 沿估算兜底把 _equity_verified 置 True，#486 guard 被绕过"
    assert mgr.get_total_equity() == pytest.approx(52.0)


def test_491_seed_estimate_is_not_fed_to_equity_monitor():
    """种子不许喂 EquityMonitor：12:10:53 的假提现 71.26% 即从此来。"""
    mon = _Monitor()
    mgr = _mgr(None, monitor=mon)
    asyncio.run(mgr._update_account_status())
    assert mon.feeds == [], f"#491：种子进了 EquityMonitor（{mon.feeds}）——假提现/假基线重锚"


def test_491_zero_equity_payload_does_not_verify():
    """载荷真但 totalEq=0（解析后仍回落种子）同样不许升格——只认 totalEq>0 的真读数。"""
    mon = _Monitor()
    mgr = _mgr({"totalEq": "0"}, monitor=mon)
    asyncio.run(mgr._update_account_status())
    assert mgr.is_equity_verified() is False
    assert mon.feeds == []


def test_491_real_read_marks_verified_and_feeds():
    """边界钉子：真实读数（totalEq>0）必须照旧置 verified 并喂 EquityMonitor。"""
    mon = _Monitor()
    mgr = _mgr({"totalEq": "180.93"}, used_margin=3.5, monitor=mon)
    asyncio.run(mgr._update_account_status())
    assert mgr.is_equity_verified() is True, "真实读数被误挡＝把 #486 修成永久失明"
    assert mgr.get_total_equity() == pytest.approx(180.93)
    assert len(mon.feeds) == 1 and mon.feeds[0]["equity"] == pytest.approx(180.93)


def test_491_partial_real_equity_still_verified():
    """边界钉子：零保证金的部分真读数（走估算 partial 分支）仍是真读数。"""
    mon = _Monitor()
    mgr = _mgr({"totalEq": "180.93"}, used_margin=0.0, monitor=mon)
    asyncio.run(mgr._update_account_status())
    assert mgr.is_equity_verified() is True
    assert len(mon.feeds) == 1 and mon.feeds[0]["equity"] == pytest.approx(180.93)
