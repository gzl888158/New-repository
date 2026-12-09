# -*- coding: utf-8 -*-
"""r151 L2：滑点取价禁同步 REST（红证）。

预期：父提交 a4e97ce 上 A/B/C/E 组红（prefetched_ticker 参数与豁免不存在），D 组绿（基线守卫）。
实现后全绿。用例构造遵循 test_grid_maker_only_entry.py 的 object.__new__ 风格。
"""
import ast
import asyncio
import inspect
from types import SimpleNamespace

import pytest

from execution.order_executor import OrderExecutor


def _run(coro):
    return asyncio.run(coro)


def _make_ex(config=None):
    ex = object.__new__(OrderExecutor)
    ex.config = config if config is not None else {
        "strategies": {"grid": {}}, "paper_trading": {}, "execution": {},
    }
    ex._slippage_tolerance = 0.01
    return ex


def _ticker(last=100.0, bid=99.9, ask=100.1, high=110.0, low=90.0):
    return {"last": str(last), "bidPx": str(bid), "askPx": str(ask),
            "high24h": str(high), "low24h": str(low)}


# ── A. spread 本地优先（prefetched_ticker 消费） ──────────────────────────────

def test_spread_uses_prefetched_ticker_no_rest():
    """scalping + prefetched spread(≈2bp) ≤ max(10bp) ⇒ limit；_get_current_spread_pct 不得被调。"""
    ex = _make_ex()
    calls = {"n": 0}

    async def _boom(symbol):
        calls["n"] += 1
        raise AssertionError("REST spread must not be called when ticker prefetched")

    ex._get_current_spread_pct = _boom

    async def _fake_depth(symbol, qty, side, ref_price=None):
        return True

    ex._check_orderbook_depth = _fake_depth
    od = {"strategy_name": "scalping", "signal_type": "scalping_entry",
          "symbol": "SUI-USDT-SWAP", "side": "buy", "price": 100.0,
          "quantity": 1.0, "reduce_only": False}
    assert _run(ex._determine_order_type(
        od, prefetched_ticker=_ticker(bid=99.99, ask=100.01))) == "limit"
    assert calls["n"] == 0


def test_spread_falls_back_when_ticker_missing():
    """无 prefetched ⇒ 落回 _get_current_spread_pct（REST 兜底，计数 1）。"""
    ex = _make_ex()
    calls = {"n": 0}

    async def _spread(symbol):
        calls["n"] += 1
        return 0.0005

    async def _fake_depth(symbol, qty, side, ref_price=None):
        return True

    ex._get_current_spread_pct = _spread
    ex._check_orderbook_depth = _fake_depth
    od = {"strategy_name": "scalping", "signal_type": "scalping_entry",
          "symbol": "SUI-USDT-SWAP", "side": "buy", "price": 100.0,
          "quantity": 1.0, "reduce_only": False}
    assert _run(ex._determine_order_type(od)) == "limit"
    assert calls["n"] == 1


# ── B. 盘口深度按名义额豁免（determine 层：小额不触发 depth/REST） ────────────

def _od_trend(qty=0.1):
    return {"strategy_name": "trend", "signal_type": "trend_entry",
            "symbol": "SUI-USDT-SWAP", "side": "buy", "price": 100.0,
            "quantity": qty, "reduce_only": False}


def test_depth_exempt_small_notional_zero_rest():
    """qty 0.1 × ref 100 = 10 < 100 ⇒ 不调 depth（零 REST）。"""
    ex = _make_ex()
    calls = {"n": 0}

    async def _boom(symbol, qty, side):
        calls["n"] += 1
        raise AssertionError("depth must not be checked within exempt notional")

    ex._check_orderbook_depth = _boom
    assert _run(ex._determine_order_type(
        _od_trend(0.1), prefetched_ticker=_ticker(bid=99.99, ask=100.01))) == "limit"
    assert calls["n"] == 0


def test_depth_large_notional_calls_depth_once():
    """名义额 ≥ 阈值 ⇒ 仍调 depth（一次），深盘可用限价。"""
    ex = _make_ex()
    calls = {"n": 0}

    async def _deep(symbol, qty, side):
        calls["n"] += 1
        return True

    ex._check_orderbook_depth = _deep
    assert _run(ex._determine_order_type(
        _od_trend(10.0), prefetched_ticker=_ticker(bid=99.99, ask=100.01))) == "limit"
    assert calls["n"] == 1


def test_depth_missing_ticker_checks_compat_three_args():
    """无 ticker ⇒ 不豁免，depth 保持三参调用（既有 stub 零扰动）。"""
    ex = _make_ex()
    calls = {"n": 0}

    async def _spread(symbol):
        return 0.0005

    async def _deep(symbol, qty, side):
        calls["n"] += 1
        return True

    ex._get_current_spread_pct = _spread
    ex._check_orderbook_depth = _deep
    assert _run(ex._determine_order_type(_od_trend(0.1))) == "limit"
    assert calls["n"] == 1


def test_depth_exempt_threshold_from_config():
    """execution.orderbook_depth_exempt_notional_usd 覆盖默认 100。"""
    ex = _make_ex({"strategies": {}, "paper_trading": {},
                   "execution": {"orderbook_depth_exempt_notional_usd": 5.0}})
    calls = {"n": 0}

    async def _deep(symbol, qty, side):
        calls["n"] += 1
        return True

    ex._check_orderbook_depth = _deep
    # 名义额 10 ≥ 5 ⇒ 不豁免
    assert _run(ex._determine_order_type(
        _od_trend(0.1), prefetched_ticker=_ticker(bid=99.99, ask=100.01))) == "limit"
    assert calls["n"] == 1


def test_depth_insufficient_still_market():
    """depth 不足 ⇒ 市价（原 P2 行为不变）。"""
    ex = _make_ex()

    async def _shallow(symbol, qty, side):
        return False

    ex._check_orderbook_depth = _shallow
    assert _run(ex._determine_order_type(
        _od_trend(10.0), prefetched_ticker=_ticker(bid=99.99, ask=100.01))) == "market"


# ── C. _determine_market_data 编排：prefetch 先于 determine 并传参 ────────────

def test_market_data_prefetches_before_determine_and_passes_ticker():
    ex = _make_ex()
    events = []
    tk = _ticker()

    async def _get_ticker(symbol):
        events.append("prefetch")
        return tk

    async def _determine(od, prefetched_ticker=None):
        events.append(("determine", prefetched_ticker))
        return "limit"

    async def _price(symbol, ticker=None):
        return 100.0

    async def _fresh(symbol, ticker=None):
        return True

    ex.okx_client = SimpleNamespace(get_ticker_async=_get_ticker)
    ex._determine_order_type = _determine
    ex._get_current_price = _price
    ex._check_price_freshness = _fresh
    ex._stale_price_max_drift = 0.02
    ex._reject_attempt = lambda *a, **k: None

    async def _rej(*a, **k):
        raise AssertionError("must not reject")

    ex._reject_order_async = _rej
    od = {"strategy_name": "trend", "signal_type": "trend_entry",
          "symbol": "BTC-USDT-SWAP", "price": 100.0, "quantity": 0.01}
    rejected, order_type, prefetched, cur = _run(
        ex._determine_market_data(od, "BTC-USDT-SWAP", 100.0, "trend_entry", "trend", "T1", False))
    assert rejected is False and order_type == "limit"
    assert prefetched is tk and cur == 100.0
    assert events[0] == "prefetch"
    assert events[1][0] == "determine" and events[1][1] is tk


def test_market_data_prefetch_failure_passes_none():
    ex = _make_ex()
    got = {}

    async def _get_ticker(symbol):
        raise RuntimeError("network down")

    async def _determine(od, prefetched_ticker=None):
        got["ticker"] = prefetched_ticker
        return "limit"

    async def _price(symbol, ticker=None):
        return 100.0

    async def _fresh(symbol, ticker=None):
        return True

    ex.okx_client = SimpleNamespace(get_ticker_async=_get_ticker)
    ex._determine_order_type = _determine
    ex._get_current_price = _price
    ex._check_price_freshness = _fresh
    ex._stale_price_max_drift = 0.02
    ex._reject_attempt = lambda *a, **k: None

    async def _rej(*a, **k):
        raise AssertionError("must not reject")

    ex._reject_order_async = _rej
    od = {"strategy_name": "trend", "signal_type": "trend_entry",
          "symbol": "BTC-USDT-SWAP", "price": 100.0, "quantity": 0.01}
    rejected, *_ = _run(
        ex._determine_market_data(od, "BTC-USDT-SWAP", 100.0, "trend_entry", "trend", "T2", False))
    assert rejected is False and got["ticker"] is None


# ── D. _adjust_order_price 基线守卫（父提交亦绿）：prefetched 消费 / ticker 缺失按信号价 ──

def test_adjust_order_price_consumes_prefetched_no_rest():
    ex = _make_ex()
    seen = {}

    class _FakeOpt:
        _default_strategy = "balanced"

        def update_market_data(self, symbol, price, volatility=None, spread=None):
            seen.update(price=price, vol=volatility, spread=spread)

        def get_market_regime(self, symbol):
            return None

        def calculate_optimal_price(self, symbol, side, price, order_type, strategy=None, urgency=0.5):
            return price, {"applied": False}

    ex._slippage_optimizer = _FakeOpt()
    price, off = ex._adjust_order_price("SUI-USDT-SWAP", "long", "entry", "limit",
                                        100.0, 100.0, _ticker())
    assert price == 100.0 and off == 0.0
    assert abs(seen["price"] - 100.0) < 1e-9
    assert seen["spread"] is not None and seen["spread"] > 0


def test_adjust_order_price_no_ticker_uses_signal_price():
    ex = _make_ex()

    class _FakeOpt:
        _default_strategy = "balanced"

        def update_market_data(self, *a, **k):
            raise AssertionError("no market data update without ticker")

        def get_market_regime(self, symbol):
            return None

        def calculate_optimal_price(self, symbol, side, price, order_type, strategy=None, urgency=0.5):
            return price, {"applied": False}

    ex._slippage_optimizer = _FakeOpt()
    price, off = ex._adjust_order_price("SUI-USDT-SWAP", "long", "entry", "limit",
                                        100.0, 100.0, None)
    assert price == 100.0 and off == 0.0


# ── E. AST 门禁：热路径源码形状（prefetched 形参 + 无同步取价 REST） ─────────

def test_ast_determine_order_type_accepts_prefetched_ticker():
    from execution.order_executor._position_eviction import PositionEvictionMixin
    src = inspect.getsource(PositionEvictionMixin._determine_order_type)
    tree = ast.parse(src.lstrip())
    fn = tree.body[0]
    names = [a.arg for a in fn.args.args + fn.args.kwonlyargs]
    assert "prefetched_ticker" in names


def test_ast_determine_order_type_reads_exempt_notional_config():
    """determine 内必须消费 execution.orderbook_depth_exempt_notional_usd（豁免口径在位）。"""
    from execution.order_executor._position_eviction import PositionEvictionMixin
    src = inspect.getsource(PositionEvictionMixin._determine_order_type)
    assert "orderbook_depth_exempt_notional_usd" in src


def test_ast_adjust_order_price_has_no_sync_rest():
    """_adjust_order_price 内不得出现 get_ticker/get_order_book 等同步 REST 方法调用。"""
    from execution.order_executor._executor import OrderExecutor
    src = inspect.getsource(OrderExecutor._adjust_order_price)
    tree = ast.parse(src.lstrip())
    banned = {"get_ticker", "get_order_book", "get_tickers", "make_request"}
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in banned:
                bad.append(node.func.attr)
    assert not bad, f"sync REST calls found: {bad}"
