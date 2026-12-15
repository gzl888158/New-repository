"""P0 #96：手动开单豁免（`kernel/manual_override_scope`）接线到全部自动持仓处置循环。

审计口径 = 从 REST 动单出口反查（不是按包名猜）。2026-11-16 实盘证据：
`data/orders.db` 里 8 张 AZTEC reduceOnly/市价单全部 `strategy=global_risk`
（clOrdId `okxqtglobAZTECS…redu`），用户手动开的 527 张被吃到 503 张；同一次审计又查出
6 条同样不查归属的定时器（孤儿止损 5s、账户杠杆减仓 30s、回撤减仓 15s、条件单心跳 45s、
自适应孤儿保护单 60s、相关性减仓 180s、黑天鹅全平）。豁免判据只做一处，逐条接入。
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from core.account_manager import AccountManager
from core.conditional_order_manager import ConditionalOrderManager
from core.position_manager import PositionManager, PositionSide
from execution.order_executor._signal_handling import SignalHandlingMixin
from kernel.manual_override_scope import is_protected_symbol, protected_symbols, set_protected_symbols
from risk.correlation_risk import CorrelationRiskControl

SYMBOL = "AZTEC-USDT-SWAP"
OTHER = "ETH-USDT-SWAP"


@pytest.fixture(autouse=True)
def _clean_registry():
    set_protected_symbols(set())
    yield
    set_protected_symbols(set())


# ── 判据本体 ──────────────────────────────────────────────

def test_registry_is_full_replace_and_empty_by_default():
    set_protected_symbols({SYMBOL})
    assert protected_symbols() == {SYMBOL}
    set_protected_symbols(set())
    assert protected_symbols() == set()
    assert is_protected_symbol(SYMBOL) is False


def test_unprotected_symbol_never_matches():
    set_protected_symbols({SYMBOL})
    assert is_protected_symbol(OTHER) is False


# ── 1. 孤儿持仓止损/止盈（5s 一轮，可整仓市价平）──────────────

class _OrphanHost(SignalHandlingMixin):
    def __init__(self):
        self.config = {"execution": {"orphan_stop_loss_enabled": True, "orphan_stop_loss_pct": 0.01}}
        self._exchange_api_timeout = 5.0
        self.okx_client = MagicMock()
        self.okx_client.close_position = Mock(return_value={"success": True})


def _pos(symbol, avg, mark, side="long", qty=503.0):
    return SimpleNamespace(symbol=symbol, side=side, quantity=qty, avg_cost=avg, mark_price=mark,
                           margin=25.0, leverage=20, unrealized_pnl=(mark - avg) * qty)


def test_orphan_sl_skips_protected_but_still_closes_others():
    host = _OrphanHost()
    set_protected_symbols({SYMBOL})
    # 手动仓已浮亏 1%，远超 orphan_stop_loss_pct —— 修复前这里会被市价全平
    asyncio.run(host._manage_orphan_risk(SYMBOL, _pos(SYMBOL, 0.0101, 0.0099)))
    host.okx_client.close_position.assert_not_called()

    asyncio.run(host._manage_orphan_risk(OTHER, _pos(OTHER, 0.0101, 0.0099)))
    host.okx_client.close_position.assert_called_once_with(OTHER, "long")


# ── 2. 账户总杠杆超限减仓（30s，且不带 reduce_only）────────────

def _account_manager(positions):
    am = object.__new__(AccountManager)
    am.config = {"execution": {"idempotency_prefix": "okxqt"}}
    am.okx_client = MagicMock()
    am.okx_client.get_positions_async = AsyncMock(return_value=positions)
    # #202: 减仓走 `place_reduce_market` 正门（按张数说话），不再直喂 place_order
    am.okx_client.place_reduce_market = Mock(return_value={"sCode": "0", "data": [{"ordId": "1"}]})
    am._max_total_leverage = 5.0
    am._current_total_leverage = 8.0
    am._exchange_api_timeout = 5.0
    am._update_account_status = AsyncMock(side_effect=lambda: setattr(am, "_current_total_leverage", 4.0))
    return am


def test_leverage_reduce_skips_protected_position():
    raw = [{"instId": SYMBOL}, {"instId": OTHER}]
    am = _account_manager(raw)
    am.okx_client._parse_position.side_effect = lambda d: _pos(d["instId"], 0.0101, 0.0099)
    set_protected_symbols({SYMBOL})

    asyncio.run(am._reduce_exposure())

    symbols = [c.args[0] for c in am.okx_client.place_reduce_market.call_args_list]
    assert SYMBOL not in symbols
    assert symbols == [OTHER]


# ── 3. 回撤逐档减仓（15s）──────────────────────────────────

def _position_manager(positions):
    pm = object.__new__(PositionManager)
    pm.config = {"execution": {"idempotency_prefix": "okxqt"}}
    pm._positions = positions
    pm._emergency_reduce = False
    pm._emergency_reason = ""
    pm._drawdown_reduce_pct = 0.3
    pm._drawdown_residual_floor_usd = 1.0
    pm._exchange_api_timeout = 5.0
    pm._okx_client = MagicMock()
    # #202: 逐档减仓改走张数正门，回执非成功即不算已减
    pm._okx_client.place_reduce_market = Mock(return_value={"sCode": "0", "data": [{"ordId": "1"}]})
    pm._notify_risk_event = Mock()
    pm._save_state = Mock()
    pm._account_risk = MagicMock()
    return pm


def test_drawdown_reduce_skips_protected_position():
    manual = _pos(SYMBOL, 0.0101, 0.0099)
    manual.strategy_name = "sync"
    manual.side = PositionSide.LONG
    mine = _pos(OTHER, 0.0101, 0.0099)
    mine.strategy_name = "trend"
    mine.side = PositionSide.LONG
    pm = _position_manager({f"{SYMBOL}:long": manual, f"{OTHER}:long": mine})
    set_protected_symbols({SYMBOL})

    asyncio.run(pm._trigger_drawdown_reduce(0.12))

    symbols = [c.args[0] for c in pm._okx_client.place_reduce_market.call_args_list]
    assert SYMBOL not in symbols
    assert OTHER in symbols


# ── 4. 条件单心跳：不认领、不补挂手动仓的单 ───────────────────

def _com(algo_orders):
    com = object.__new__(ConditionalOrderManager)
    com._okx_client = MagicMock()
    com._okx_client.get_algo_orders_async = AsyncMock(return_value=algo_orders)
    com._okx_client.contracts_to_coins = Mock(side_effect=lambda s, q: q)
    com._active_orders = {}
    com._save_active_orders = Mock()
    com._record_algo_fill_if_triggered = AsyncMock()
    return com


def test_algo_sync_does_not_adopt_foreign_manual_position_algo():
    com = _com([{"algoId": "a1", "instId": SYMBOL, "posSide": "long", "sz": "503",
                 "slTriggerPx": "0.009", "lever": "20", "state": "live"}])
    set_protected_symbols({SYMBOL})

    asyncio.run(com._sync_with_exchange())

    assert "a1" not in com._active_orders


# ── 5. 相关性减仓（180s）──────────────────────────────────

def test_correlation_reduce_skips_protected_position():
    crc = object.__new__(CorrelationRiskControl)
    crc.config = {"execution": {"idempotency_prefix": "okxqt"}}
    crc._threshold = 0.7
    crc._reduce_ratio = 0.3
    crc._min_margin = 0.0
    crc.order_executor = None
    crc.okx_client = MagicMock()
    # #202: 张数→币数换算与减仓正门都是生产客户端方法，测试须给出真实数值
    crc.okx_client.contracts_to_coins = Mock(side_effect=lambda s, q: q * 0.1)
    crc.okx_client.place_reduce_market = Mock(return_value={"sCode": "0", "data": [{"ordId": "1"}]})

    manual, mine = _pos(SYMBOL, 0.0101, 0.0099), _pos(OTHER, 2600.0, 2500.0)
    set_protected_symbols({SYMBOL})

    asyncio.run(crc._reduce_high_corr_positions(
        [manual, mine], {tuple(sorted([SYMBOL, OTHER])): 0.95}, total_equity=110.0))

    symbols = [c.args[0] for c in crc.okx_client.place_reduce_market.call_args_list]
    assert SYMBOL not in symbols
    assert symbols == [OTHER]


# ── 6. 自适应孤儿保护单 / 兜底平仓（60s）────────────────────

def test_adaptive_orphan_stop_not_placed_for_protected_position():
    from risk.adaptive_controller import AdaptiveController

    ac = object.__new__(AdaptiveController)
    ac.okx_client = MagicMock()
    ac.okx_client.get_ticker_async = AsyncMock(return_value={"last": "0.0099"})
    ac.okx_client.contracts_to_coins = Mock(return_value=503.0)
    ac.okx_client.place_order = Mock(return_value={"sCode": "0"})
    ac._alert = AsyncMock()
    set_protected_symbols({SYMBOL})

    asyncio.run(ac._submit_orphan_stop_order(_pos(SYMBOL, 0.0101, 0.0099), "long", 0.02, "ORPHANX"))

    ac.okx_client.place_order.assert_not_called()


# ── 7. 条件单心跳补挂（45s）：不给手动仓挂 SL，交易所侧触发=替用户平仓 ──

def test_heartbeat_does_not_restore_stop_loss_for_protected_position():
    com = _com([])
    com._heartbeat_enabled = True
    com._last_heartbeat_at = 0.0
    com._okx_client.get_positions_checked = Mock(return_value=[
        {"instId": SYMBOL, "posSide": "long", "pos": "503", "lever": "20",
         "markPx": "0.0099", "avgPx": "0.0101"},
        {"instId": OTHER, "posSide": "long", "pos": "5", "lever": "20",
         "markPx": "2500", "avgPx": "2600"},
    ])
    com._sync_with_exchange = AsyncMock(return_value=True)
    com._calculate_stop_price = Mock(return_value=0.009)
    com._check_immediate_trigger = Mock(return_value=False)
    com._calculate_tp_prices = Mock(return_value=[])
    com.place_stop_loss = AsyncMock(return_value="sl-1")
    set_protected_symbols({SYMBOL})

    asyncio.run(com.heartbeat_check())

    restored = [c.kwargs.get("symbol") for c in com.place_stop_loss.await_args_list]
    assert restored == [OTHER]


# ── 8. 黑天鹅紧急全平：批量单体里不得出现手动仓 ────────────────

def test_black_swan_close_all_excludes_protected_position():
    from risk.black_swan_protection import BlackSwanProtection

    bsp = object.__new__(BlackSwanProtection)
    bsp.okx_client = MagicMock()
    bsp.okx_client.get_positions = Mock(return_value=[
        {"instId": SYMBOL, "posSide": "long", "pos": "503"},
        {"instId": OTHER, "posSide": "long", "pos": "5"},
    ])
    bsp.okx_client.coin_to_contracts = Mock(side_effect=lambda s, q: q)
    bsp.okx_client.round_quantity_to_lot = Mock(side_effect=lambda s, q, round_up=True: q)
    bsp.okx_client.place_batch_orders = Mock(return_value=[{"sCode": "0"}])
    set_protected_symbols({SYMBOL})

    asyncio.run(bsp._direct_close_all())

    bodies = bsp.okx_client.place_batch_orders.call_args.args[0]
    assert [b["instId"] for b in bodies] == [OTHER]
    # #202-b: pos_data["pos"] 已是张数，再走 coin_to_contracts 就是把量放大 1/ctVal
    bsp.okx_client.coin_to_contracts.assert_not_called()


# ── 9. 黑名单强制平仓（持仓风控循环 5s）：拉黑币种不得吞掉手动仓 ──

def _risk_gate_host(agent_symbols, positions, executor):
    from orchestration.scheduler._risk_gate_sync import RiskGateSyncMixin

    host = object.__new__(RiskGateSyncMixin)
    host.intelligent_agent = MagicMock()
    host.intelligent_agent.get_blacklist.return_value = {s: {"reason": "P2连亏"} for s in agent_symbols}
    host.intelligent_agent.get_global_blacklisted_symbols.return_value = set(agent_symbols)
    host.intelligent_agent.get_blacklisted_strategy_pairs.return_value = set()
    host.okx_client = MagicMock()
    host.okx_client.get_positions = Mock(return_value=[{"instId": p.symbol} for p in positions])
    host.okx_client._parse_position.side_effect = lambda raw: next(
        p for p in positions if p.symbol == raw["instId"])
    host.okx_client.contracts_to_coins = Mock(side_effect=lambda s, q: q)
    host.order_executor = executor
    host._blacklist_close_ts = {}
    host._blacklist_close_cooldown = 60
    return host


def test_blacklist_close_skips_protected_but_still_closes_others():
    """智能体周期性拉黑的正是近期亏损币种，与用户手动持仓高度重叠。"""
    executor = MagicMock()
    executor.handle_signal = AsyncMock()
    host = _risk_gate_host([SYMBOL, OTHER], [_pos(SYMBOL, 0.0101, 0.0099), _pos(OTHER, 2600.0, 2500.0)], executor)
    set_protected_symbols({SYMBOL})

    asyncio.run(host._close_blacklisted_positions())

    symbols = [c.args[0]["symbol"] for c in executor.handle_signal.call_args_list]
    assert symbols == [OTHER]


def test_blacklist_close_does_nothing_when_only_manual_position():
    executor = MagicMock()
    executor.handle_signal = AsyncMock()
    host = _risk_gate_host([SYMBOL], [_pos(SYMBOL, 0.0101, 0.0099)], executor)
    set_protected_symbols({SYMBOL})

    asyncio.run(host._close_blacklisted_positions())

    executor.handle_signal.assert_not_awaited()
