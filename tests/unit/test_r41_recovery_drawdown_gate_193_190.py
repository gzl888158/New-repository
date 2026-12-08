"""第 41 轮回归：#193 回撤阈值门禁 + #190 减仓链归属/豁免/可归因。

两条同属"以保护之名吃掉用户手动仓"的缺陷类（#71/#96/#98/#115/#124/#166/#190），
特殊点在于这次的入口是 `services/trading_recovery.py`——它直接 `okx_client.place_order`
下市价单，绕开执行器，所以 #124 的提交出口复核对它结构性失明。

实盘证据（2026-11-20）：`Handling drawdown exceeded` 24 次，值 0.54%–1.27%，
`Executed recovery action: reduce_positions` 同样 24 次，而 `trading.max_drawdown`
= 0.12。触发点 `_monitoring.py:569` 调 `manual_recovery()`，该入口是裸真值判断；
`_handle_drawdown_exceeded` 也不读 `problem["value"]`。

全部使用假 `okx_client`：不触网、不写 `data/`。
"""
import asyncio
import functools
import re

import pytest

from core.okx_client import OKXClient
from kernel.manual_override_scope import (
    ACCOUNT_RISK_STRATEGIES,
    is_protected_symbol,
    is_unowned_risk_order,
    set_protected_symbols,
)
from kernel.order_ownership import build_own_clordid, is_own_order, prefix_from_config
from services.trading_recovery import TradingRecoveryService

THRESHOLD = 0.12  # trading.max_drawdown
CONFIG = {"trading": {"max_drawdown": THRESHOLD}}


class _Pos:
    """`_parse_position` 的返回形状：quantity 是合约张数。"""

    def __init__(self, symbol, side, quantity, leverage=3):
        self.symbol = symbol
        self.side = side
        self.quantity = quantity
        self.leverage = leverage


class FakeClient:
    """假客户端：只提供持仓、合约规格与下单记录。

    #202: `place_reduce_market` 直接借用生产实现——减仓量纲（张→币、超额拒发）正是这一轮
    要证的口径，用桩替它等于把被测对象桩掉。延迟到属性查找时才绑定：改前的生产没有这个方法，
    类体绑定会让整份文件在收集期崩掉，数值反证就被 import 错误吞掉了。
    """

    def __getattr__(self, name):
        if name != "place_reduce_market":
            raise AttributeError(name)
        door = getattr(OKXClient, "place_reduce_market", None)
        assert door is not None, "#202 正门缺失：生产仍把张数直喂 place_order"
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


class _AllInBook:
    """r132/#527：本文件考的是白名单/量纲/clOrdId，把被测持仓全部视为引擎台账内。

    正面归属门本身的红绿证据在 `test_r132_recovery_engine_ownership.py`；
    这里注入假台账只是让旧断言继续测它原本测的东西，不依赖 data/ 实盘文件。
    """

    def __init__(self, symbols):
        self._symbols = set(symbols)

    def symbols(self, now=None):
        return self._symbols


def _svc(positions):
    client = FakeClient(positions)
    svc = TradingRecoveryService(dict(CONFIG), okx_client=client)
    svc._engine_book = _AllInBook(p.symbol for p in positions)
    return svc, client


def _call_for(client, symbol):
    for call in client.placed:
        if call.get("symbol") == symbol:
            return call
    return None


class Spy:
    """捕获 `_trigger_recovery` 收到的 problems（该方法是 async，桩也必须是 awaitable）。"""

    def __init__(self):
        self.problems = []

    async def __call__(self, problems):
        self.problems = list(problems)


def _const(value):
    async def _f():
        return value
    return _f


def _actions(svc):
    return [a["action"] for a in svc._recovery_actions]


# ════════════════════════════════════════════════════════════════
# #193 — handler 侧复核阈值
# ════════════════════════════════════════════════════════════════

def test_handler_below_threshold_must_not_schedule_reduce():
    """0.88% 回撤（<12%）不得排 reduce_positions —— 实盘今日 24 次的直接复现。"""
    svc, _ = _svc([])
    svc._recovery_actions = []
    asyncio.run(svc._handle_drawdown_exceeded({"type": "drawdown_exceeded", "value": 0.0088}))

    assert "reduce_positions" not in _actions(svc), _actions(svc)
    # 保护意图保留：回撤状态仍要重置，只是不下市价单
    assert "reset_drawdown" in _actions(svc), _actions(svc)


@pytest.mark.parametrize("value", [0.0054, 0.007, 0.0088, 0.0127])
def test_every_value_seen_today_is_gated(value):
    svc, _ = _svc([])
    svc._recovery_actions = []
    asyncio.run(svc._handle_drawdown_exceeded({"value": value}))
    assert "reduce_positions" not in _actions(svc), value


def test_handler_at_threshold_still_reduces():
    """达到阈值必须仍然减仓——收紧的是噪声触发，不是保护本身。"""
    svc, _ = _svc([])
    svc._recovery_actions = []
    asyncio.run(svc._handle_drawdown_exceeded({"value": THRESHOLD}))
    assert "reduce_positions" in _actions(svc)


def test_handler_above_threshold_still_reduces():
    svc, _ = _svc([])
    svc._recovery_actions = []
    asyncio.run(svc._handle_drawdown_exceeded({"value": 0.31}))
    assert "reduce_positions" in _actions(svc)


def test_handler_non_numeric_value_does_not_reduce():
    svc, _ = _svc([])
    svc._recovery_actions = []
    asyncio.run(svc._handle_drawdown_exceeded({"value": None}))
    assert "reduce_positions" not in _actions(svc)


# ════════════════════════════════════════════════════════════════
# #193 — 入口侧也要门禁（与 `_detect_problems` 口径一致）
# ════════════════════════════════════════════════════════════════

def test_manual_recovery_does_not_emit_spurious_drawdown_problem():
    svc, _ = _svc([])
    spy = Spy()
    svc._trigger_recovery = spy
    svc._get_current_drawdown = _const(0.0088)
    svc._get_last_trade_time = _const(None)
    svc._get_current_equity = _const(None)

    asyncio.run(svc.manual_recovery())
    assert "drawdown_exceeded" not in [p["type"] for p in spy.problems], spy.problems


def test_manual_recovery_emits_drawdown_when_truly_exceeded():
    svc, _ = _svc([])
    spy = Spy()
    svc._trigger_recovery = spy
    svc._get_current_drawdown = _const(0.20)
    svc._get_last_trade_time = _const(None)
    svc._get_current_equity = _const(None)

    asyncio.run(svc.manual_recovery())
    assert "drawdown_exceeded" in [p["type"] for p in spy.problems], spy.problems


def test_detect_problems_gate_still_holds():
    """原本正确的那个入口不能被本次改动反向破坏（它现在也必须挡住 0.88%）。"""
    svc, _ = _svc([])
    spy = Spy()
    svc._trigger_recovery = spy
    svc._get_current_drawdown = _const(0.0088)
    svc._get_last_trade_time = _const(None)
    svc._get_current_equity = _const(None)

    asyncio.run(svc._detect_problems())
    assert "drawdown_exceeded" not in [p["type"] for p in spy.problems], spy.problems


# ════════════════════════════════════════════════════════════════
# #190 — 归属/豁免门禁
# ════════════════════════════════════════════════════════════════

def test_trading_recovery_is_registered_as_account_risk_strategy():
    """不登记进 ACCOUNT_RISK_STRATEGIES，`is_unowned_risk_order` 对它恒 False。"""
    assert "trading_recovery" in ACCOUNT_RISK_STRATEGIES


def test_reduce_skips_exempted_symbol():
    """今日被平的 XRP-USDT-SWAP short 就在豁免表内——必须跳过。"""
    svc, client = _svc([_Pos("XRP-USDT-SWAP", "short", 56.7)])
    set_protected_symbols({"XRP-USDT-SWAP"})
    try:
        asyncio.run(svc._action_reduce_positions({"ratio": 0.5}))
    finally:
        set_protected_symbols(set())
    assert client.placed == [], client.placed


def test_reduce_allows_non_exempted_symbol():
    svc, client = _svc([_Pos("ETH-USDT-SWAP", "long", 0.4)])
    set_protected_symbols({"XRP-USDT-SWAP"})
    try:
        asyncio.run(svc._action_reduce_positions({"ratio": 0.5}))
    finally:
        set_protected_symbols(set())
    assert _call_for(client, "ETH-USDT-SWAP") is not None


def test_mixed_book_skips_only_exempted():
    """不能因为一笔被豁免就整批放弃处置。"""
    svc, client = _svc([
        _Pos("XRP-USDT-SWAP", "short", 56.7),
        _Pos("ETH-USDT-SWAP", "long", 0.4),
    ])
    set_protected_symbols({"XRP-USDT-SWAP"})
    try:
        asyncio.run(svc._action_reduce_positions({"ratio": 0.5}))
    finally:
        set_protected_symbols(set())
    assert _call_for(client, "XRP-USDT-SWAP") is None
    assert _call_for(client, "ETH-USDT-SWAP") is not None


def test_close_all_also_respects_exemption():
    """同文件的全平出口是同一类风险，一并加门禁。"""
    svc, client = _svc([_Pos("XRP-USDT-SWAP", "short", 56.7)])
    set_protected_symbols({"XRP-USDT-SWAP"})
    try:
        asyncio.run(svc._action_close_all_positions({}))
    finally:
        set_protected_symbols(set())
    assert client.placed == [], client.placed


# ════════════════════════════════════════════════════════════════
# #190 — 可归因：市价减仓单必须带自有 clOrdId 前缀
# ════════════════════════════════════════════════════════════════

def test_reduce_order_carries_own_clordid():
    """空前缀按 #87/#124 口径不算本系统的单，巡检与归属判定都认领不到。"""
    svc, client = _svc([_Pos("ETH-USDT-SWAP", "long", 0.4)])
    asyncio.run(svc._action_reduce_positions({"ratio": 0.5}))
    call = _call_for(client, "ETH-USDT-SWAP")
    assert call, client.placed
    cl_ord_id = str(call.get("clOrdId") or "")
    assert cl_ord_id.lower().startswith("okxqt"), cl_ord_id
    assert re.fullmatch(r"[A-Za-z0-9]{1,32}", cl_ord_id), cl_ord_id


def test_close_order_carries_own_clordid():
    svc, client = _svc([_Pos("ETH-USDT-SWAP", "long", 0.4)])
    asyncio.run(svc._action_close_all_positions({}))
    call = _call_for(client, "ETH-USDT-SWAP")
    assert call, client.placed
    cl_ord_id = str(call.get("clOrdId") or "")
    assert cl_ord_id.lower().startswith("okxqt"), cl_ord_id
    assert re.fullmatch(r"[A-Za-z0-9]{1,32}", cl_ord_id), cl_ord_id


def test_reduce_order_shape_is_reduce_only_market_sell_for_long():
    svc, client = _svc([_Pos("ETH-USDT-SWAP", "long", 0.4)])
    asyncio.run(svc._action_reduce_positions({"ratio": 0.5}))
    call = _call_for(client, "ETH-USDT-SWAP")
    assert call["reduce_only"] is True
    assert call["order_type"] == "market"
    assert call["side"] == "sell"
    # #202: 0.4 张 × 50% = 0.2 张，ctVal=0.1 ⇒ 下单量必须是 0.02 币。
    # 修复前这里直接递 0.2（张数当币数），place_order 再除一次 ctVal 就变成 2 张 = 5 倍仓。
    assert call["quantity"] == pytest.approx(0.02), call


def test_ownership_predicate_reachable():
    """判据本身可用（防止改名后静默失配）。"""
    set_protected_symbols({"ADA-USDT-SWAP"})
    try:
        assert is_unowned_risk_order("trading_recovery", "ADA-USDT-SWAP") is True
        assert is_unowned_risk_order("trading_recovery", "ETH-USDT-SWAP") is False
        assert is_protected_symbol("ADA-USDT-SWAP") is True
    finally:
        set_protected_symbols(set())


# ════════════════════════════════════════════════════════════════
# #190 — 共享口径：旁路单的 clOrdId 必须能被归属判据认领
# ════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("symbol", [
    "ETH-USDT-SWAP", "BTC-USDC-SWAP", "SOL-USDT", "AZTEC-USDT-SWAP", "PEPE-USDT-SWAP",
])
def test_shared_builder_is_recognised_as_ours(symbol):
    """闭环断言：`is_own_order(build_own_clordid(...))` 必须为真。

    #124 的提交出口复核、巡检、悬单清理都靠这条判据认领自家单——旁路出口生成的 id
    若认领不到，就等于仍然没有归属判定（只是换了个地方裸下无主单）。
    """
    clordid = build_own_clordid(CONFIG, symbol, tag="reduce", strategy="trading_recovery")
    assert is_own_order(clordid, prefix_from_config(CONFIG)), clordid
    assert re.fullmatch(r"[A-Za-z0-9]{1,32}", clordid), clordid
    # 交易所硬约束：不带任何分隔符；计价货币被剥掉后仍留出可读的标的头
    assert "-" not in clordid and "_" not in clordid


def test_shared_builder_honours_configured_prefix():
    cfg = {"execution": {"idempotency_prefix": "MyPrefix"}}
    clordid = build_own_clordid(cfg, "ETH-USDT-SWAP", tag="close", strategy="trading_recovery")
    assert clordid.startswith("myprefix"), clordid
    assert is_own_order(clordid, prefix_from_config(cfg))
