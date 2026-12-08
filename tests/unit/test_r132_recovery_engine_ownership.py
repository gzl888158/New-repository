"""第 132 轮回归：#527 恢复链正面归属门——暂停态也永不触碰外部仓。

事故链（2026-12-08，实盘）：
- 11:58:16 操作者在交易所手动开 BTW-USDT-SWAP short −24（框架外，无 clOrdId 归属）；
- 11:58:28 L3 风险减仓动作 50%，mitigation disabled；
- 11:58:29.407 孤儿持仓检测（strategy=unknown，即没有任何策略认领）；
- 11:58:30.193 `trading_recovery._action_reduce_positions` 按交易所全量持仓减仓，
  只查 `is_unowned_risk_order`（manual_override 白名单），而白名单登记发生在
  11:58:31.866 —— 比下单晚 0.4s；
- 11:58:31.463 BUY 12 张（ordId 4167457483147423745，trace evt-mxe65zc7-00172）。

同类前科：#96（AZTEC 11-16 误吃 24 张）、#190/#202（同文件加过白名单与量纲门），
白名单是「负向豁免」，竞态窗口永远存在；本次修的是「正向归属」——只有引擎持仓
台账（data/position_state.json，且 strategy_name 有真实策略署名）认领的 symbol
才允许 recovery 自动处置。台账不可读 ⇒ fail-closed（宁可少处置，不碰外部仓）。
暂停态不是防线：recovery 循环不受 global pause 阻断，归属门必须在处置动作内部。

全部使用假 client / 假台账：不触网、不写 data/。
"""
import asyncio
import functools

import pytest

from core.okx_client import OKXClient
from services.trading_recovery import TradingRecoveryService

CONFIG = {"trading": {"max_drawdown": 0.12}}

ENGINE = "ETH-USDT-SWAP"     # 引擎台账内（真实策略署名）
EXTERNAL = "BTW-USDT-SWAP"   # #527 当日的外部仓，引擎台账里不存在


class _Pos:
    """`_parse_position` 的返回形状：quantity 是合约张数。"""

    def __init__(self, symbol, side, quantity, leverage=3):
        self.symbol = symbol
        self.side = side
        self.quantity = quantity
        self.leverage = leverage


class FakeClient:
    """只提供持仓、合约规格与下单记录；减仓正门借用生产实现（#202 口径）。"""

    def __getattr__(self, name):
        if name != "place_reduce_market":
            raise AttributeError(name)
        door = getattr(OKXClient, "place_reduce_market", None)
        assert door is not None, "#202 正门缺失"
        return functools.partial(door, self)

    def __init__(self, positions):
        self._positions = positions
        self.placed = []

    def get_positions(self):
        return [{"instId": p.symbol} for p in self._positions]

    def _parse_position(self, raw):
        for p in self._positions:
            if p.symbol == raw["instId"]:
                return p
        return None

    def get_instrument_info(self, symbol):
        return {"ctVal": "0.1", "lotSz": "0.1", "minSz": "0.1"}

    def place_order(self, **kwargs):
        self.placed.append(kwargs)
        return {"sCode": "0", "ordId": "1"}


class FakeBook:
    """正面归属台账：返回引擎仓 symbol 集合；None 模拟台账不可读。"""

    def __init__(self, symbols):
        self._symbols = symbols
        self.calls = 0

    def symbols(self, now=None):
        self.calls += 1
        return self._symbols


def _svc(positions, book):
    client = FakeClient(positions)
    svc = TradingRecoveryService(dict(CONFIG), okx_client=client)
    # 注入修复后的归属门：修复前代码不读该属性（本文件断言即红）；
    # 修复后它就是处置前的唯一放行判据（断言转绿）。
    svc._engine_book = book
    return svc, client


def _placed_symbols(client):
    return [c.get("symbol") for c in client.placed]


# ════════════════════════════════════════════════════════════════
# 红证核心：外部仓（不在引擎台账）绝不允许被 recovery 下单
# ════════════════════════════════════════════════════════════════

def test_external_symbol_must_not_be_reduced():
    """#527 直接复现：BTW short −24 必须一张不动。"""
    svc, client = _svc([_Pos(EXTERNAL, "short", 24)], FakeBook({ENGINE}))
    asyncio.run(svc._action_reduce_positions({"ratio": 0.5}))
    assert client.placed == [], client.placed


def test_external_symbol_must_not_be_closed():
    """同文件的全平出口是同一类越权，一并门禁（黑天鹅场景也不例外）。"""
    svc, client = _svc([_Pos(EXTERNAL, "short", 24)], FakeBook({ENGINE}))
    asyncio.run(svc._action_close_all_positions({}))
    assert client.placed == [], client.placed


def test_empty_engine_book_does_not_fall_back_to_exchange_book():
    """空集 ≠ 不可读：引擎没仓就该一台不动，不得退化成"照交易所全量处置"。"""
    svc, client = _svc([_Pos(EXTERNAL, "short", 24)], FakeBook(set()))
    asyncio.run(svc._action_reduce_positions({"ratio": 0.5}))
    asyncio.run(svc._action_close_all_positions({}))
    assert client.placed == [], client.placed


# ════════════════════════════════════════════════════════════════
# 台账不可读 ⇒ fail-closed（与 #497 消费方的 fail-safe 方向相反，刻意为之）
# ════════════════════════════════════════════════════════════════

def test_unreadable_book_fails_closed_reduce():
    svc, client = _svc([_Pos(ENGINE, "long", 0.4)], FakeBook(None))
    asyncio.run(svc._action_reduce_positions({"ratio": 0.5}))
    assert client.placed == [], client.placed


def test_unreadable_book_fails_closed_close():
    svc, client = _svc([_Pos(ENGINE, "long", 0.4)], FakeBook(None))
    asyncio.run(svc._action_close_all_positions({}))
    assert client.placed == [], client.placed


# ════════════════════════════════════════════════════════════════
# 防过度收紧：引擎自己的仓必须仍然能减/能平
# ════════════════════════════════════════════════════════════════

def test_engine_symbol_still_reduced():
    svc, client = _svc([_Pos(ENGINE, "long", 0.4)], FakeBook({ENGINE}))
    asyncio.run(svc._action_reduce_positions({"ratio": 0.5}))
    assert _placed_symbols(client) == [ENGINE], client.placed
    assert client.placed[0]["reduce_only"] is True
    assert client.placed[0]["side"] == "sell"


def test_engine_symbol_still_closed():
    svc, client = _svc([_Pos(ENGINE, "long", 0.4)], FakeBook({ENGINE}))
    asyncio.run(svc._action_close_all_positions({}))
    assert _placed_symbols(client) == [ENGINE], client.placed
    assert client.placed[0]["reduce_only"] is True


def test_mixed_book_acts_only_on_engine_symbol():
    """引擎仓与外部仓同簿：只处置引擎的，外部的跳过——且不能整批放弃。"""
    svc, client = _svc(
        [_Pos(EXTERNAL, "short", 24), _Pos(ENGINE, "long", 0.4)],
        FakeBook({ENGINE}),
    )
    asyncio.run(svc._action_reduce_positions({"ratio": 0.5}))
    assert _placed_symbols(client) == [ENGINE], client.placed
    svc2, client2 = _svc(
        [_Pos(EXTERNAL, "short", 24), _Pos(ENGINE, "long", 0.4)],
        FakeBook({ENGINE}),
    )
    asyncio.run(svc2._action_close_all_positions({}))
    assert _placed_symbols(client2) == [ENGINE], client2.placed


def test_book_is_consulted_exactly_once_per_action():
    """每轮处置读一次台账（带 ttl 的 reader），不要每仓重读盘。"""
    book = FakeBook({ENGINE})
    svc, _ = _svc([_Pos(ENGINE, "long", 0.4), _Pos(EXTERNAL, "short", 24)], book)
    asyncio.run(svc._action_reduce_positions({"ratio": 0.5}))
    assert book.calls == 1, book.calls
