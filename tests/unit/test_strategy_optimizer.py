"""StrategyOptimizer 交易分配归一化 + 参数变更门禁 — 单元测试。

背景：persist_config 写回 config.yaml 前会 _round_floats 对每个字段独立四舍五入到
6 位小数，浮点误差累积会导致 6 个 allocation 之和变成 0.999999 而非 1.0，进而触发
AppConfig 的「allocations sum must be 1.0」校验失败。_normalize_trading_allocations
把误差集中到值最大的字段，确保总和精确回到 1.0。

P2-12 新增：_apply_strategy_changes 经过 MiniBacktester 健康门禁 + StrategyManager
30 分钟 ParameterRollbackGuard 验证。
"""

import pytest
from unittest.mock import AsyncMock, MagicMock
from analysis.strategy_optimizer import (
    TRADING_ALLOCATION_FIELDS,
    StrategyOptimizer,
    _normalize_trading_allocations,
)
from core.mini_backtester import BacktestResult, StrategyHealth


def _sum(cfg):
    return sum(float(cfg.get(f) or 0.0) for f in TRADING_ALLOCATION_FIELDS)


def test_normalize_fixes_underflow():
    """总和 0.999999（四舍五入下溢）→ 归一化后精确 1.0。"""
    cfg = {
        "grid_allocation": 0.077909,
        "spot_grid_allocation": 0.0,
        "spot_martingale_allocation": 0.0,
        "trend_allocation": 0.652615,
        "scalping_allocation": 0.269475,
        "arbitrage_allocation": 0.0,
    }
    _normalize_trading_allocations(cfg)
    assert abs(_sum(cfg) - 1.0) < 1e-6


def test_normalize_fixes_overflow():
    """总和 1.000001（四舍五入上溢）→ 归一化后精确 1.0。"""
    cfg = {
        "grid_allocation": 0.077910,
        "spot_grid_allocation": 0.0,
        "spot_martingale_allocation": 0.0,
        "trend_allocation": 0.652616,
        "scalping_allocation": 0.269475,
        "arbitrage_allocation": 0.0,
    }
    _normalize_trading_allocations(cfg)
    assert abs(_sum(cfg) - 1.0) < 1e-6


def test_normalize_preserves_zero_disabled_fields():
    """归一化只调整值最大的字段，不改已置 0 的 disabled 字段。"""
    cfg = {
        "grid_allocation": 0.077909,
        "spot_grid_allocation": 0.0,
        "spot_martingale_allocation": 0.0,
        "trend_allocation": 0.652615,
        "scalping_allocation": 0.269475,
        "arbitrage_allocation": 0.0,
    }
    _normalize_trading_allocations(cfg)
    assert cfg["spot_grid_allocation"] == 0.0
    assert cfg["spot_martingale_allocation"] == 0.0
    assert cfg["arbitrage_allocation"] == 0.0
    # 误差被加到值最大的字段（trend）
    assert cfg["trend_allocation"] == 0.652616


def test_normalize_noop_when_already_one():
    """总和已精确 = 1.0 → 保持不变。"""
    cfg = {
        "grid_allocation": 0.1,
        "spot_grid_allocation": 0.0,
        "spot_martingale_allocation": 0.0,
        "trend_allocation": 0.6,
        "scalping_allocation": 0.3,
        "arbitrage_allocation": 0.0,
    }
    before = dict(cfg)
    _normalize_trading_allocations(cfg)
    assert cfg == before


def test_normalize_handles_empty_and_non_dict():
    """空 dict / 非 dict / 全 0 均不报错且不改动。"""
    _normalize_trading_allocations({})
    _normalize_trading_allocations(None)
    _normalize_trading_allocations("not a dict")
    all_zero = {f: 0.0 for f in TRADING_ALLOCATION_FIELDS}
    _normalize_trading_allocations(all_zero)
    assert all_zero == {f: 0.0 for f in TRADING_ALLOCATION_FIELDS}


def _make_optimizer():
    journal = MagicMock()
    config = {
        "strategies": {"grid": {"grid_spacing_min": 0.001, "grid_spacing_max": 0.01}},
        "trading": {"total_capital": 10000},
        "currencies": {
            "tier1_settings": {"grid_spacing_min": 0.001, "grid_spacing_max": 0.01},
            "tier2_settings": {},
            "tier3_settings": {},
        },
    }
    return StrategyOptimizer(journal, config)


def _make_backtest_result(health: StrategyHealth) -> BacktestResult:
    from datetime import datetime
    return BacktestResult(
        strategy_id="grid", symbol="BTC-USDT-SWAP",
        start_time=datetime(2026, 1, 1), end_time=datetime(2026, 1, 2),
        bars_count=100, total_trades=10, win_rate=0.5,
        sharpe_ratio=1.0, health=health,
    )


@pytest.mark.asyncio
async def test_health_gate_blocks_critical():
    """CRITICAL 健康度策略拒绝参数变更。"""
    opt = _make_optimizer()
    mock_bt = MagicMock()
    mock_bt.get_backtest_result.return_value = _make_backtest_result(StrategyHealth.CRITICAL)
    opt.set_mini_backtester(mock_bt)
    mock_mgr = MagicMock()
    mock_mgr.hot_reload_config = AsyncMock(return_value=True)
    opt.set_strategy_manager(mock_mgr)

    await opt._apply_strategy_changes("grid", {"grid_spacing_min": 0.002})
    mock_mgr.hot_reload_config.assert_not_called()


@pytest.mark.asyncio
async def test_health_gate_blocks_frozen():
    """FROZEN 健康度策略拒绝参数变更。"""
    opt = _make_optimizer()
    mock_bt = MagicMock()
    mock_bt.get_backtest_result.return_value = _make_backtest_result(StrategyHealth.FROZEN)
    opt.set_mini_backtester(mock_bt)
    mock_mgr = MagicMock()
    mock_mgr.hot_reload_config = AsyncMock(return_value=True)
    opt.set_strategy_manager(mock_mgr)

    await opt._apply_strategy_changes("grid", {"grid_spacing_min": 0.002})
    mock_mgr.hot_reload_config.assert_not_called()


@pytest.mark.asyncio
async def test_health_gate_allows_healthy():
    """HEALTHY 健康度策略允许参数变更并路由到 StrategyManager。"""
    opt = _make_optimizer()
    mock_bt = MagicMock()
    mock_bt.get_backtest_result.return_value = _make_backtest_result(StrategyHealth.HEALTHY)
    opt.set_mini_backtester(mock_bt)
    mock_mgr = MagicMock()
    mock_mgr.hot_reload_config = AsyncMock(return_value=True)
    opt.set_strategy_manager(mock_mgr)

    await opt._apply_strategy_changes("grid", {"grid_spacing_min": 0.002})
    mock_mgr.hot_reload_config.assert_awaited_once_with(
        "grid", {"grid_spacing_min": 0.002}, reason="optimizer_auto",
    )


@pytest.mark.asyncio
async def test_health_gate_allows_warning():
    """WARNING 健康度策略允许参数变更。"""
    opt = _make_optimizer()
    mock_bt = MagicMock()
    mock_bt.get_backtest_result.return_value = _make_backtest_result(StrategyHealth.WARNING)
    opt.set_mini_backtester(mock_bt)
    mock_mgr = MagicMock()
    mock_mgr.hot_reload_config = AsyncMock(return_value=True)
    opt.set_strategy_manager(mock_mgr)

    await opt._apply_strategy_changes("grid", {"grid_spacing_min": 0.002})
    mock_mgr.hot_reload_config.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_backtester_skips_health_gate():
    """无 MiniBacktester 时跳过健康门禁，直接路由到 StrategyManager。"""
    opt = _make_optimizer()
    mock_mgr = MagicMock()
    mock_mgr.hot_reload_config = AsyncMock(return_value=True)
    opt.set_strategy_manager(mock_mgr)

    await opt._apply_strategy_changes("grid", {"grid_spacing_min": 0.002})
    mock_mgr.hot_reload_config.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_manager_falls_back_to_direct():
    """无 StrategyManager 时降级到直接 apply_param_update。"""
    opt = _make_optimizer()
    mock_instance = MagicMock()
    mock_instance.apply_param_update.return_value = ["grid_spacing_min"]
    opt.register_strategy_instance("grid", mock_instance)

    await opt._apply_strategy_changes("grid", {"grid_spacing_min": 0.002})
    mock_instance.apply_param_update.assert_called_once_with({"grid_spacing_min": 0.002})


@pytest.mark.asyncio
async def test_locked_params_skipped():
    """锁定参数不进入变更集合。"""
    opt = _make_optimizer()
    opt._locked_params = {"grid": {"grid_spacing_min"}}
    mock_mgr = MagicMock()
    mock_mgr.hot_reload_config = AsyncMock(return_value=True)
    opt.set_strategy_manager(mock_mgr)

    await opt._apply_strategy_changes("grid", {"grid_spacing_min": 0.002, "grid_spacing_max": 0.02})
    call_args = mock_mgr.hot_reload_config.call_args
    assert "grid_spacing_min" not in call_args[0][1]
    assert "grid_spacing_max" in call_args[0][1]


def test_has_negative_expectancy_by_avg_pnl():
    """avg_trade_pnl < 0 → 负期望。"""
    from core.mini_backtester import MiniBacktester
    from datetime import datetime
    bt = MiniBacktester.__new__(MiniBacktester)
    bt._lock = __import__("threading").Lock()
    bt._backtest_results = {}
    bt._trade_history = {}
    bt._backtest_results["grid"] = BacktestResult(
        strategy_id="grid", symbol="BTC-USDT-SWAP",
        start_time=datetime(2026, 1, 1), end_time=datetime(2026, 1, 2),
        bars_count=100, avg_trade_pnl=-5.0, profit_factor=0.8,
    )
    assert bt.has_negative_expectancy("grid") is True


def test_has_negative_expectancy_by_profit_factor():
    """profit_factor < 1.0 → 负期望。"""
    from core.mini_backtester import MiniBacktester
    from datetime import datetime
    bt = MiniBacktester.__new__(MiniBacktester)
    bt._lock = __import__("threading").Lock()
    bt._backtest_results = {}
    bt._trade_history = {}
    bt._backtest_results["trend"] = BacktestResult(
        strategy_id="trend", symbol="ETH-USDT-SWAP",
        start_time=datetime(2026, 1, 1), end_time=datetime(2026, 1, 2),
        bars_count=100, avg_trade_pnl=0.5, profit_factor=0.9,
    )
    assert bt.has_negative_expectancy("trend") is True


def test_has_negative_expectancy_positive():
    """正期望策略返回 False。"""
    from core.mini_backtester import MiniBacktester
    from datetime import datetime
    bt = MiniBacktester.__new__(MiniBacktester)
    bt._lock = __import__("threading").Lock()
    bt._backtest_results = {}
    bt._trade_history = {}
    bt._backtest_results["scalping"] = BacktestResult(
        strategy_id="scalping", symbol="SOL-USDT-SWAP",
        start_time=datetime(2026, 1, 1), end_time=datetime(2026, 1, 2),
        bars_count=100, avg_trade_pnl=10.0, profit_factor=1.5,
    )
    assert bt.has_negative_expectancy("scalping") is False


def test_has_negative_expectancy_no_result():
    """无回测数据时返回 False（不阻塞恢复）。"""
    from core.mini_backtester import MiniBacktester
    bt = MiniBacktester.__new__(MiniBacktester)
    bt._lock = __import__("threading").Lock()
    bt._backtest_results = {}
    bt._trade_history = {}
    assert bt.has_negative_expectancy("unknown") is False
