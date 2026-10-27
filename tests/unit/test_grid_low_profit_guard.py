"""LowProfitPairs 逐币期望值熔断的单元测试（对标 Freqtrade LowProfitPairs）。

背景：实测 grid 全量 1155 笔平均期望 -0.0124 USDT/笔、胜率 35%、盈亏比 0.95，
属结构性负期望。熔断机制在逐币滚动窗口样本足够且平均期望低于阈值时暂停该币种开新仓，
锁定期满后用最新窗口重评，转正自动解锁。
"""

import math
import time

from strategies.grid_strategy import GridStrategy


def _make_target(min_trades=5, window_hours=168.0, threshold=-0.003,
                 relock_sec=3600.0, enabled=True):
    """绕过重型 __init__，仅装配 LowProfitPairs 判定所需状态。"""
    g = object.__new__(GridStrategy)
    g._symbol_exit_pnl = {}
    g._low_profit_locked_until = {}
    g._low_profit_history_loaded = True  # 跳过 journal 冷启动加载
    g._low_profit_enabled = enabled
    g._low_profit_min_trades = min_trades
    g._low_profit_window_hours = window_hours
    g._low_profit_exp_threshold = threshold
    g._low_profit_relock_sec = relock_sec
    g._trade_journal = None
    return g


def _feed(g, symbol, pnls, age_sec=0.0):
    """向窗口灌入给定 pnl 序列（统一时间戳）。"""
    ts = time.time() - age_sec
    g._symbol_exit_pnl[symbol] = [(ts, float(p)) for p in pnls]


def test_insufficient_samples_not_locked():
    """样本数不足 min_trades → 不锁定（fail-open，避免小样本误杀）。"""
    g = _make_target(min_trades=20)
    _feed(g, "ARB-USDT-SWAP", [-0.05] * 19)
    assert g._is_symbol_low_profit_locked("ARB-USDT-SWAP", "sell") is False


def test_negative_expectancy_locks_symbol():
    """样本足够且平均期望低于阈值 → 锁定并写入截止时间。"""
    g = _make_target(min_trades=5, relock_sec=3600)
    # 均值 -0.02，远低于阈值 -0.003
    _feed(g, "ARB-USDT-SWAP", [-0.02] * 6)
    assert g._is_symbol_low_profit_locked("ARB-USDT-SWAP", "sell") is True
    assert g._low_profit_locked_until["ARB-USDT-SWAP"] > time.time()


def test_positive_expectancy_not_locked():
    """样本足够但期望为正 → 不锁定。"""
    g = _make_target(min_trades=5)
    _feed(g, "XRP-USDT-SWAP", [0.01, 0.02, -0.005, 0.01, 0.02])
    assert g._is_symbol_low_profit_locked("XRP-USDT-SWAP", "buy") is False
    assert "XRP-USDT-SWAP" not in g._low_profit_locked_until


def test_lock_persists_within_relock_window():
    """锁定期内即使灌入盈利样本也保持锁定（到期才重评，防止抖动）。"""
    g = _make_target(min_trades=5, relock_sec=3600)
    _feed(g, "DOGE-USDT-SWAP", [-0.02] * 6)
    assert g._is_symbol_low_profit_locked("DOGE-USDT-SWAP", "sell") is True
    # 锁定期内：窗口数据已转盈，但未到期，仍锁定
    _feed(g, "DOGE-USDT-SWAP", [0.05] * 10)
    assert g._is_symbol_low_profit_locked("DOGE-USDT-SWAP", "buy") is True


def test_relock_period_expired_re_evaluates_and_unlocks():
    """锁定期满后重评：窗口已转正 → 自动解锁。"""
    g = _make_target(min_trades=5, relock_sec=3600)
    _feed(g, "SUI-USDT-SWAP", [-0.02] * 6)
    assert g._is_symbol_low_profit_locked("SUI-USDT-SWAP", "sell") is True
    # 人为把锁定截止时间推到过去
    g._low_profit_locked_until["SUI-USDT-SWAP"] = time.time() - 1
    _feed(g, "SUI-USDT-SWAP", [0.02] * 8)
    assert g._is_symbol_low_profit_locked("SUI-USDT-SWAP", "buy") is False
    assert "SUI-USDT-SWAP" not in g._low_profit_locked_until


def test_relock_period_expired_still_negative_relocks():
    """锁定期满后重评：仍为负期望 → 续锁。"""
    g = _make_target(min_trades=5, relock_sec=3600)
    _feed(g, "SOL-USDT-SWAP", [-0.02] * 6)
    assert g._is_symbol_low_profit_locked("SOL-USDT-SWAP", "sell") is True
    first_until = g._low_profit_locked_until["SOL-USDT-SWAP"]
    g._low_profit_locked_until["SOL-USDT-SWAP"] = time.time() - 1
    assert g._is_symbol_low_profit_locked("SOL-USDT-SWAP", "sell") is True
    assert g._low_profit_locked_until["SOL-USDT-SWAP"] > first_until - 3600


def test_window_prunes_expired_samples():
    """窗口外旧 pnl 被修剪：历史负样本超出 window_hours 后不再计入。"""
    g = _make_target(min_trades=5, window_hours=24.0)
    # 20 笔 48 小时前的亏损（超出 24h 窗口）+ 3 笔当前微盈
    g._symbol_exit_pnl["ETH-USDT-SWAP"] = (
        [(time.time() - 48 * 3600, -0.05) for _ in range(20)]
        + [(time.time(), 0.001) for _ in range(3)]
    )
    # 修剪后只剩 3 笔，样本不足 → 不锁
    assert g._is_symbol_low_profit_locked("ETH-USDT-SWAP", "buy") is False
    assert len(g._symbol_exit_pnl["ETH-USDT-SWAP"]) == 3


def test_disabled_never_locks():
    """low_profit_enabled=False 时熔断完全旁路。"""
    g = _make_target(min_trades=5, enabled=False)
    _feed(g, "ARB-USDT-SWAP", [-0.1] * 50)
    assert g._is_symbol_low_profit_locked("ARB-USDT-SWAP", "sell") is False


def test_non_finite_pnl_excluded_from_expectancy():
    """NaN/Inf/非法时间戳样本在修剪时被剔除，不污染期望。"""
    g = _make_target(min_trades=5)
    now = time.time()
    g._symbol_exit_pnl["ARB-USDT-SWAP"] = [
        (now, -0.01), (now, -0.01), (now, -0.01), (now, -0.01),
        (now, float("nan")), (now, float("inf")),
        (float("nan"), -0.01), (0.0, -0.01),
    ]
    # 有效样本仅 4 笔 → 样本不足，不锁（而不是被 NaN 污染出负均值）
    assert g._is_symbol_low_profit_locked("ARB-USDT-SWAP", "sell") is False


def test_on_close_pnl_records_full_window():
    """on_close_pnl 全口径（含止盈）记录逐币 pnl 序列。"""
    g = _make_target()
    g._low_profit_history_loaded = True
    g._daily_pnl = 0.0
    g._daily_pnl_date = __import__("datetime").date.today()
    g._stoploss_streak = {}
    g._stoploss_guard_until = {}
    g._stoploss_guard_window = 3600.0
    g._stoploss_guard_max_stops = 2
    g._stoploss_guard_lock_sec = 1800.0
    g._last_exit_time = {}

    g.on_close_pnl("grid", "ARB-USDT-SWAP", 0.02)   # 止盈
    g.on_close_pnl("grid", "ARB-USDT-SWAP", -0.01)  # 止损
    window = g._symbol_exit_pnl["ARB-USDT-SWAP"]
    assert len(window) == 2
    assert math.isclose(window[0][1], 0.02)
    assert math.isclose(window[1][1], -0.01)


def test_on_close_pnl_ignores_non_grid_strategy():
    """非 grid 策略的回调不污染 grid 逐币窗口。"""
    g = _make_target()
    g._daily_pnl = 0.0
    g._daily_pnl_date = __import__("datetime").date.today()
    g.on_close_pnl("trend", "ARB-USDT-SWAP", -0.5)
    assert "ARB-USDT-SWAP" not in g._symbol_exit_pnl
