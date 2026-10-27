"""grid 强制 maker 入场（entry_post_only）单元测试。

实测 fill_quality 中 grid 约 1/3 开仓为市价单吃 taker 费率，成本占毛亏损 49%。
修复后 grid 非平仓开仓一律 post_only；穿价拒单的"不降级追单"行为在执行层
（_maker_only 标记）保证，本文件聚焦订单类型决策。
"""

import asyncio

from execution.order_executor import OrderExecutor


def _make_executor(grid_cfg=None):
    """绕过重型 __init__，仅装配 _determine_order_type 所需状态。"""
    ex = object.__new__(OrderExecutor)
    ex.config = {
        "strategies": {"grid": grid_cfg if grid_cfg is not None else {}},
        "paper_trading": {},
    }
    return ex


def _run(coro):
    return asyncio.run(coro)


def test_grid_open_defaults_to_post_only():
    """grid 开仓默认 post_only，并打上 _maker_only 标记（穿价不追单的执行层依据）。"""
    ex = _make_executor()
    order_data = {
        "strategy_name": "grid",
        "signal_type": "grid_signal",
        "symbol": "ARB-USDT-SWAP",
        "side": "sell",
        "price": 0.19,
        "quantity": 100,
        "reduce_only": False,
    }
    assert _run(ex._determine_order_type(order_data)) == "post_only"
    assert order_data["_maker_only"] is True


def test_grid_post_only_disabled_falls_through():
    """entry_post_only=False 时不强制 post_only（走原有限价/市价决策）。"""
    ex = _make_executor({"entry_post_only": False})

    async def _fake_spread(symbol):
        return 0.0005  # 价差正常，不触发 3x max_spread 市价切换

    async def _fake_depth(symbol, qty, side):
        return True

    ex._get_current_spread_pct = _fake_spread
    ex._check_orderbook_depth = _fake_depth
    order_data = {
        "strategy_name": "grid", "signal_type": "grid_signal",
        "symbol": "ARB-USDT-SWAP", "side": "buy", "price": 0.19,
        "quantity": 100, "reduce_only": False,
    }
    assert _run(ex._determine_order_type(order_data)) == "limit"
    assert "_maker_only" not in order_data


def test_grid_reduce_only_still_market():
    """grid 平仓/减仓单必须市价（紧急执行），不受 maker-only 影响。"""
    ex = _make_executor()
    order_data = {
        "strategy_name": "grid", "signal_type": "grid_close",
        "symbol": "ARB-USDT-SWAP", "side": "buy", "price": 0,
        "quantity": 100, "reduce_only": True,
    }
    assert _run(ex._determine_order_type(order_data)) == "market"


def test_grid_stop_loss_signal_still_market():
    """grid 止损信号必须市价，不被 post_only 拦截。"""
    ex = _make_executor()
    order_data = {
        "strategy_name": "grid", "signal_type": "grid_stop_loss",
        "symbol": "ARB-USDT-SWAP", "side": "buy", "price": 0.19,
        "quantity": 100, "reduce_only": False,
    }
    assert _run(ex._determine_order_type(order_data)) == "market"


def test_explicit_market_not_overridden_for_grid():
    """显式 order_type=market（风控通道）优先级最高，不被 grid maker-only 覆盖。"""
    ex = _make_executor()
    order_data = {
        "strategy_name": "grid", "signal_type": "grid_signal",
        "symbol": "ARB-USDT-SWAP", "side": "sell", "price": 0.19,
        "quantity": 100, "reduce_only": False, "order_type": "market",
    }
    assert _run(ex._determine_order_type(order_data)) == "market"
    assert "_maker_only" not in order_data
