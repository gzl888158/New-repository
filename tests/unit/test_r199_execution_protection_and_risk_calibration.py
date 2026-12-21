"""r199：条件单主链 NameError＋异常兜底、引擎归属宽限、20x 强平阈值校准。"""
import asyncio
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.risk_gate import PositionRiskChecker, RiskAction
from execution.order_executor import OrderExecutor
from kernel.leverage_risk import leverage_liquidation_thresholds
from risk.global_risk import GlobalRiskControl


# ── 1. r197 条件单主链：strategy_name 必须来自 order_data，不再 NameError ──

class _FakeTpSlEngine:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def build_context(self, symbol):
        return {}

    def compute(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses[min(len(self.calls) - 1, len(self._responses) - 1)]


def _conditional_executor(responses):
    oe = OrderExecutor.__new__(OrderExecutor)
    oe._adaptive_tp_sl_engine = _FakeTpSlEngine(responses)
    oe._adaptive_tp_sl_enabled = True
    oe._place_stop_loss = AsyncMock(return_value=True)
    oe._place_staged_take_profit = AsyncMock(return_value=True)
    oe.okx_client = SimpleNamespace(
        get_ticker_async=AsyncMock(return_value={"last": "100"})
    )
    return oe


@pytest.mark.parametrize("strategy_name", ["trend", "ema_trend", "high_leverage_scalp"])
def test_conditional_chain_passes_strategy_context_without_nameerror(strategy_name):
    oe = _conditional_executor([{"stop_loss": 95.0, "take_profit": 110.0,
                                 "protection_mode": "test"}])
    order_data = {
        "symbol": "BTC-USDT-SWAP", "strategy_name": strategy_name,
        "direction": "long", "entry_price": 100.0, "price": 100.0,
        "stop_loss": 94.0, "take_profit": 112.0, "quantity": 1.0,
    }
    result = asyncio.run(
        oe._place_conditional_orders(order_data, "ex-1", {"last": "100"})
    )
    assert result == {"tp_placed": True, "sl_placed": True, "error": None}
    assert oe._adaptive_tp_sl_engine.calls[0]["strategy_name"] == strategy_name
    assert oe._place_stop_loss.await_count == 1
    assert oe._place_staged_take_profit.await_count == 1
    # 主路径已把引擎结果回写订单，后续挂单必须用同一组值
    assert order_data["stop_loss"] == 95.0
    assert order_data["take_profit"] == 110.0


def test_missing_strategy_name_defaults_to_empty_not_nameerror():
    oe = _conditional_executor([{"stop_loss": 95.0, "take_profit": 110.0}])
    order_data = {
        "symbol": "BTC-USDT-SWAP", "direction": "long", "entry_price": 100.0,
        "price": 100.0, "stop_loss": 94.0, "take_profit": 112.0, "quantity": 1.0,
    }
    result = asyncio.run(oe._place_conditional_orders(order_data, "ex-2"))
    assert result["sl_placed"] and result["tp_placed"]
    assert oe._adaptive_tp_sl_engine.calls[0]["strategy_name"] == ""


def test_conditional_primary_and_adjust_fallback_share_strategy_context():
    # 第一次引擎结果 TP=99 在市价下方（验证失败）→ _adjust_tp_sl 内部再算一次；
    # 两条入口都必须带上原始策略名，第二次结果合法后正常挂单。
    oe = _conditional_executor([
        {"stop_loss": 95.0, "take_profit": 99.0, "protection_mode": "invalid"},
        {"stop_loss": 96.0, "take_profit": 108.0, "protection_mode": "valid"},
    ])
    order_data = {
        "symbol": "BTC-USDT-SWAP", "strategy_name": "ema_trend",
        "direction": "long", "entry_price": 100.0, "price": 100.0,
        "stop_loss": 94.0, "take_profit": 112.0, "quantity": 1.0,
    }
    result = asyncio.run(
        oe._place_conditional_orders(order_data, "ex-3", {"last": "100"})
    )
    assert len(oe._adaptive_tp_sl_engine.calls) == 2
    assert [c["strategy_name"] for c in oe._adaptive_tp_sl_engine.calls] == [
        "ema_trend", "ema_trend"]
    assert result["sl_placed"] and result["tp_placed"]


def test_conditional_async_exception_enters_emergency_and_background_retry():
    async def scenario():
        oe = OrderExecutor.__new__(OrderExecutor)
        oe._place_conditional_orders = AsyncMock(side_effect=RuntimeError("boom"))
        oe._place_emergency_stop_loss = AsyncMock()
        oe._retry_conditional_orders_background = AsyncMock()
        oe._alert_manager = None
        oe._tp_sl_background_tasks = set()
        order_data = {"symbol": "ARB-USDT-SWAP", "stop_loss": 0.10,
                      "take_profit": 0.12}
        await oe._place_conditional_orders_async(order_data, "ex-4", "ARB-USDT-SWAP")
        oe._place_emergency_stop_loss.assert_awaited_once_with(order_data, "ARB-USDT-SWAP")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        oe._retry_conditional_orders_background.assert_awaited_once_with(
            order_data, "ex-4", "ARB-USDT-SWAP", True, True
        )
        assert not oe._tp_sl_background_tasks

    asyncio.run(scenario())


# ── 2. #497 引擎归属：活跃引擎单＋TradeJournal 未平仓＋宽限尾 ──────────

def _ownership_executor(grace=180.0):
    oe = OrderExecutor.__new__(OrderExecutor)
    oe._active_orders = {}
    oe._trade_journal = SimpleNamespace(_open_positions={})
    oe._engine_ownership_recent = {}
    oe._engine_ownership_grace_sec = grace
    return oe


def test_ownership_includes_accepted_open_order_before_fill():
    oe = _ownership_executor()
    oe._active_orders = {
        "o1": {"symbol": "XRP-USDT-SWAP", "reduce_only": False, "status": "pending"},
        "c1": {"symbol": "SOL-USDT-SWAP", "reduce_only": True, "status": "pending"},
    }
    assert oe.engine_ownership_symbols(now=100.0) == {"XRP-USDT-SWAP"}


def test_ownership_includes_trade_journal_fill_and_recent_grace():
    oe = _ownership_executor()
    oe._trade_journal._open_positions["ARB-USDT-SWAP"] = SimpleNamespace(
        strategy_name="high_leverage_scalp")
    assert oe.engine_ownership_symbols(now=1000.0) == {"ARB-USDT-SWAP"}
    # 平仓后 TradeJournal 立即删除，但外部成交轮询最多晚 20s；宽限尾仍算引擎。
    oe._trade_journal._open_positions.clear()
    assert oe.engine_ownership_symbols(now=1001.0) == {"ARB-USDT-SWAP"}
    assert oe.engine_ownership_symbols(now=1180.0) == {"ARB-USDT-SWAP"}
    assert oe.engine_ownership_symbols(now=1180.1) == set()


def test_ownership_skips_non_engine_strategy_snapshots():
    oe = _ownership_executor()
    for name in ("", "sync", "unknown", "manual_override"):
        oe._trade_journal._open_positions[f"{name or 'empty'}-USDT-SWAP"] = SimpleNamespace(
            strategy_name=name)
    assert oe.engine_ownership_symbols(now=50.0) == set()


def test_global_risk_merges_real_time_ownership_without_mutating_reader_cache():
    base = {"BTC-USDT-SWAP"}
    gr = GlobalRiskControl.__new__(GlobalRiskControl)
    gr._engine_book = SimpleNamespace(symbols=lambda: base)
    gr._order_executor = SimpleNamespace(
        engine_ownership_symbols=lambda: {"ARB-USDT-SWAP"})
    gr._external_pnl_exclusion_enabled = True
    gr._is_manual_override = lambda symbol: False
    merged = gr.engine_book_symbols()
    assert merged == {"BTC-USDT-SWAP", "ARB-USDT-SWAP"}
    assert base == {"BTC-USDT-SWAP"}
    assert gr._is_foreign_symbol("ARB-USDT-SWAP") is False
    assert gr._is_foreign_symbol("DOGE-USDT-SWAP") is True


def test_global_risk_reader_unreadable_stays_fail_safe_even_with_provider():
    gr = GlobalRiskControl.__new__(GlobalRiskControl)
    gr._engine_book = SimpleNamespace(symbols=lambda: None)
    gr._order_executor = SimpleNamespace(
        engine_ownership_symbols=lambda: {"ARB-USDT-SWAP"})
    gr._external_pnl_exclusion_enabled = True
    assert gr.engine_book_symbols() is None
    assert gr._is_foreign_symbol("ARB-USDT-SWAP") is False


def test_global_risk_provider_failure_keeps_file_book():
    def boom():
        raise RuntimeError("provider down")

    gr = GlobalRiskControl.__new__(GlobalRiskControl)
    gr._engine_book = SimpleNamespace(symbols=lambda: {"BTC-USDT-SWAP"})
    gr._order_executor = SimpleNamespace(engine_ownership_symbols=boom)
    assert gr.engine_book_symbols() == {"BTC-USDT-SWAP"}


def test_global_risk_tracker_uses_dynamic_engine_book_provider():
    cfg = {
        "trading": {"max_drawdown": 0.25, "daily_max_loss": 0.03,
                    "hourly_max_loss": 0.02, "weekly_max_loss": 0.06,
                    "max_consecutive_losses": 5},
        "risk": {"margin_call_threshold": 0.8, "margin_warning_threshold": 0.6,
                 "position_loss_threshold": 0.5, "full_close_threshold": 0.8,
                 "external_pnl_exclusion": {"enabled": True, "poll_interval": 20.0},
                 "circuit_breakers": {"btc_movement_threshold": 0.05,
                                      "btc_movement_window": 300,
                                      "liquidation_volume_threshold": 100,
                                      "liquidation_window": 300,
                                      "api_timeout": 30, "network_timeout": 30}},
    }
    gr = GlobalRiskControl(cfg, MagicMock(), MagicMock(), alert_manager=None)
    assert gr._external_trade_tracker._book_provider == gr.engine_book_symbols


# ── 3. 高杠杆强平阈值：20x 不再“一开仓就命中”，低杠杆逐值不变 ─────────

def test_leverage_thresholds_low_leverage_unchanged():
    for lev in (1, 2, 5, None, 0, "bad", float("nan")):
        assert leverage_liquidation_thresholds(lev, 0.03, 0.06, 0.10) == (
            0.03, 0.06, 0.10)
        assert leverage_liquidation_thresholds(lev, 0.05, 0.10) == (
            0.05, 0.10, None)


def test_leverage_thresholds_20x_scale_by_nominal_buffer():
    crit, warn, alert = leverage_liquidation_thresholds(20, 0.03, 0.06, 0.10)
    assert crit == pytest.approx(0.016)
    assert warn == pytest.approx(0.024)
    assert alert == pytest.approx(0.032)
    l3_crit, l3_warn, _ = leverage_liquidation_thresholds(20, 0.05, 0.10)
    assert (l3_crit, l3_warn) == pytest.approx((0.016, 0.024))
    assert 0 < crit < warn < alert < 0.0431
    # 10x 以上才开始缩窄（普通 5x 的 19% 名义缓冲远大于基线）
    assert leverage_liquidation_thresholds(5, 0.03, 0.06, 0.10) == (
        0.03, 0.06, 0.10)
    assert leverage_liquidation_thresholds(20, 0.05, 0.10, 0.20) == (
        pytest.approx(0.016), pytest.approx(0.024), pytest.approx(0.032))


def _l3_at(mark_price, leverage=20, liq=0.1042):
    checker = PositionRiskChecker({"risk": {
        "liquidation_critical_pct": 0.05, "liquidation_warning_pct": 0.10}})
    checker.update_position(
        symbol="ARB-USDT-SWAP", entry_price=0.10895, current_price=mark_price,
        size=17.6, leverage=leverage, side="long", liquidation_price=liq,
        funding_rate=0,
    )
    return checker.check()


def test_l3_20x_natural_liq_buffer_4_31pct_is_not_forced_close():
    # 实盘 12-21 12:01:29 的精确输入：旧代码返回 CLOSE_ALL → risk_l3 市价强平。
    results = _l3_at(0.1089)
    assert [r.action for r in results] == [RiskAction.PASS]
    # 距强平 1.98%：低于 2.4% 减仓线、仍高于 1.6% 全平线 → 仅 REDUCE。
    results = _l3_at(0.1063)
    assert [r.action for r in results] == [RiskAction.REDUCE]
    # 距强平 1.51%：跌破 1.6% 全平线 → 仍必须 CLOSE_ALL。
    results = _l3_at(0.1058)
    assert [r.action for r in results] == [RiskAction.CLOSE_ALL]


def test_l3_low_leverage_still_uses_original_critical_threshold():
    checker = PositionRiskChecker({"risk": {
        "liquidation_critical_pct": 0.05, "liquidation_warning_pct": 0.10}})
    checker.update_position(
        symbol="BTC-USDT-SWAP", entry_price=100.0, current_price=100.0,
        size=1.0, leverage=2, side="long", liquidation_price=95.5, funding_rate=0,
    )
    assert [r.action for r in checker.check()] == [RiskAction.CLOSE_ALL]


def _grc(liq_px, mark_px, leverage=20):
    cfg = {
        "trading": {"max_drawdown": 0.25, "daily_max_loss": 0.03,
                    "hourly_max_loss": 0.02, "weekly_max_loss": 0.06,
                    "max_consecutive_losses": 5},
        "risk": {"margin_call_threshold": 0.8, "margin_warning_threshold": 0.6,
                 "position_loss_threshold": 0.5, "full_close_threshold": 0.8,
                 "external_pnl_exclusion": {"enabled": False},
                 "circuit_breakers": {"btc_movement_threshold": 0.08,
                                      "btc_movement_window": 300,
                                      "liquidation_volume_threshold": 100,
                                      "liquidation_window": 300,
                                      "api_timeout": 30, "network_timeout": 30}},
        "sqlite": {"db_path": ":memory:"},
    }
    okx = MagicMock()
    okx.get_positions.return_value = [{"instId": "ARB-USDT-SWAP", "liqPx": str(liq_px)}]
    okx.get_account_info.return_value = {"totalEq": "419"}
    okx._parse_position.return_value = SimpleNamespace(
        symbol="ARB-USDT-SWAP", side="long", quantity=17.6, avg_cost=0.10895,
        mark_price=mark_px, unrealized_pnl=0.0, margin=0.5, leverage=leverage,
        notional_usd=19.0, liquidation_price=liq_px,
    )
    gr = GlobalRiskControl(cfg, MagicMock(), okx, alert_manager=None)
    gr._reduce_position = AsyncMock(return_value=True)
    gr._close_position = AsyncMock(return_value="submitted:test")
    return gr


def test_global_risk_20x_natural_buffer_no_longer_reduces_or_closes():
    gr = _grc(liq_px=0.1042, mark_px=0.1089)
    asyncio.run(gr._check_position_risk())
    assert gr._reduce_position.await_count == 0
    assert gr._close_position.await_count == 0


def test_global_risk_20x_at_risk_still_reduces_then_closes():
    gr = _grc(liq_px=0.1042, mark_px=0.1063)   # 1.98% < 2.4% 减仓线
    asyncio.run(gr._check_position_risk())
    assert gr._reduce_position.await_count == 1
    assert gr._close_position.await_count == 0
    gr2 = _grc(liq_px=0.1042, mark_px=0.1058)  # 1.51% < 1.6% 全平线
    asyncio.run(gr2._check_position_risk())
    assert gr2._close_position.await_count == 1
    assert math.isclose((0.1089 - 0.1042) / 0.1089, 0.04315, abs_tol=1e-4)
