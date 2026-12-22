"""r186：独立高杠杆短线通道（high_leverage_scalp，20x 封顶 / 5–30 分钟短持仓）回归。

覆盖：
1. kernel/independent_lane.py 配置闸门真源（仅 enabled+independent_lane 才为 True；既有策略零变化）；
2. 策略纯函数（evaluate_scalp_setup / update_scalp_protection / scalp_exit_reason /
   compute_scalp_quantity / _atr / _rsi / _ema）；
3. HighLeverageScalpStrategy（shadow 虚拟仓位零 Redis 发布、live 发布字段/lot 对齐/风险帽；
   自动发现名 high_leverage_scalp）；
4. 共享门控窄钩子（聚焦分配、总杠杆、统一仓位/动态倍率、并发上限、合约风控豁免、
   降杠杆跳过通道封顶内持仓、RegimeGate 趋势 regime 定向放行）——并钉住既有策略行为不变；
5. config.yaml 落点（策略段 / leverage_tiers 20 / regime_gate.extra_trend_strategies）。
"""
import asyncio
import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel.independent_lane import (
    absolute_leverage_max,
    capacity_gate,
    enabled_lane_strategies,
    is_independent_lane_strategy,
    lane_config,
    lane_leverage_cap,
    lane_max_positions,
    lane_open_position_count,
    lane_position_ceilings,
    lane_position_margin,
    lane_symbol_ceiling,
    lane_total_position_value,
)
from kernel.manual_override_scope import set_protected_symbols
from strategies.high_leverage_scalp_strategy import (
    HighLeverageScalpStrategy,
    _atr,
    _atr_from_rows,
    _closed_rows,
    _ema,
    _rsi,
    compute_scalp_quantity,
    evaluate_scalp_setup,
    scalp_exit_reason,
    update_scalp_protection,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _clean_protected():
    set_protected_symbols(set())
    yield
    set_protected_symbols(set())


def _lane_cfg(**over):
    hls = {
        "enabled": True, "mode": "shadow", "independent_lane": True, "timeframe": "1m",
        "symbols": ["SUI-USDT-SWAP", "ARB-USDT-SWAP"], "leverage": 20,
        "max_concurrent_positions": 1, "margin_pct": 0.015, "risk_pct": 0.001,
        "max_notional_usdt": 160.0, "min_notional_usdt": 5.0, "expected_hold_hours": 0.5,
        "post_exit_cooldown": 60, "loop_interval_seconds": 5, "min_signal_quality": 0.60,
        "min_bars": 40, "lookback": 20, "volume_period": 20, "volume_ratio_floor": 1.3,
        "ema_fast": 9, "ema_slow": 21, "rsi_period": 14, "rsi_long_min": 50.0,
        "rsi_long_max": 80.0, "rsi_short_min": 20.0, "rsi_short_max": 50.0,
        "atr_period": 14, "min_atr_pct": 0.0006, "max_atr_pct": 0.01, "target_atr_pct": 0.0015,
        "atr_sl_mult": 1.2, "atr_tp_mult": 2.0, "min_sl_pct": 0.0018, "max_sl_pct": 0.0045,
        "min_tp_pct": 0.0040, "max_tp_pct": 0.0090, "min_reward_risk": 1.5,
        "breakeven_trigger_r": 1.0, "trail_atr_mult": 1.0, "max_hold_minutes": 30,
        "stagnation_minutes": 10, "stagnation_r": 0.3,
    }
    hls.update(over)
    return {"strategies": {"high_leverage_scalp": hls, "grid": {"enabled": True},
                           "trend": {"enabled": True}}, "trading": {"total_capital": 21.0}}


def _kline(i, o, h, l, c, v=100.0, confirm="1"):
    return [str(1765900000000 + i * 60000), str(o), str(h), str(l), str(c), str(v),
            str(v), str(v), confirm]


def _trend_klines(direction="long", n=60, spike=True):
    """确定性已收盘 1m K 线：上行/下行漂移 + 每 3 根一次回撤（RSI 落在区间内）+ 末根放量突破。"""
    rows = []
    price = 100.0
    closes = []
    for i in range(n):
        up = (i % 3 != 2) if direction == "long" else (i % 3 == 2)
        step = 0.12 if up else -0.11
        price = price + step
        closes.append(price)
    if direction == "long":
        break_level = max(closes[-21:-1]) * 1.0004
        closes[-1] = break_level + 0.25
    else:
        break_level = min(closes[-21:-1]) * 0.9996
        closes[-1] = break_level - 0.25
    prev = closes[0] - (0.12 if direction == "long" else -0.11)
    for i, c in enumerate(closes):
        o = prev
        half = 0.06
        h = max(o, c) + half
        l = min(o, c) - half
        v = 180.0 if (spike and i == len(closes) - 1) else 100.0
        rows.append(_kline(i, round(o, 5), round(h, 5), round(l, 5), round(c, 5), v))
        prev = c
    return rows


# ════════════════════════════════════════════════════════════════════════
# 1. 配置闸门真源 kernel/independent_lane.py
# ════════════════════════════════════════════════════════════════════════

class TestLaneGate:
    def test_only_enabled_and_flagged_is_lane(self):
        cfg = _lane_cfg()
        assert is_independent_lane_strategy(cfg, "high_leverage_scalp") is True
        assert is_independent_lane_strategy(cfg, "grid") is False
        assert is_independent_lane_strategy(cfg, "trend") is False
        assert is_independent_lane_strategy(cfg, "") is False
        assert is_independent_lane_strategy(None, "high_leverage_scalp") is False
        cfg["strategies"]["high_leverage_scalp"]["independent_lane"] = False
        assert is_independent_lane_strategy(cfg, "high_leverage_scalp") is False
        cfg["strategies"]["high_leverage_scalp"]["independent_lane"] = True
        cfg["strategies"]["high_leverage_scalp"]["enabled"] = False
        assert is_independent_lane_strategy(cfg, "high_leverage_scalp") is False

    def test_unflagged_strategy_named_high_leverage_scalp_stays_closed(self):
        cfg = {"strategies": {"high_leverage_scalp": {"enabled": True, "leverage": 20}}}
        assert is_independent_lane_strategy(cfg, "high_leverage_scalp") is False
        assert enabled_lane_strategies(cfg) == ()

    def test_leverage_cap_clamped_by_absolute_max(self):
        cfg = _lane_cfg(leverage=20)
        assert absolute_leverage_max(cfg) == 10
        assert lane_leverage_cap(cfg, "high_leverage_scalp") == 10
        cfg["leverage_tiers"] = {"absolute_max": 20}
        assert lane_leverage_cap(cfg, "high_leverage_scalp") == 20
        cfg["strategies"]["high_leverage_scalp"]["leverage"] = 25
        assert lane_leverage_cap(cfg, "high_leverage_scalp") == 20
        cfg["strategies"]["high_leverage_scalp"]["leverage"] = "bad"
        assert lane_leverage_cap(cfg, "high_leverage_scalp") == 20
        assert lane_config(cfg, "not_configured") == {}
        assert lane_max_positions(cfg, "high_leverage_scalp") == 1
        assert lane_max_positions({"strategies": {"x": {"max_concurrent_positions": "bad"}}}, "x") == 1

    def test_position_helpers_on_dict_and_snapshot(self):
        snap = SimpleNamespace(strategy_name="high_leverage_scalp", symbol="SUI-USDT-SWAP", margin=7.3)
        opened = {
            "SUI-USDT-SWAP": snap,
            "XRP-USDT-SWAP": {"strategy_name": "grid", "symbol": "XRP-USDT-SWAP", "margin": 40.0},
        }
        assert lane_open_position_count(opened, "high_leverage_scalp") == 1
        assert lane_open_position_count(opened, "grid") == 1
        assert lane_open_position_count(None, "high_leverage_scalp") == 0
        assert lane_position_margin(opened, "high_leverage_scalp") == pytest.approx(7.3)
        cfg = _lane_cfg()
        cfg["leverage_tiers"] = {"absolute_max": 20}
        assert lane_position_ceilings(cfg, opened) == {"SUI-USDT-SWAP": 20}
        assert lane_symbol_ceiling(cfg, opened, "SUI-USDT-SWAP") == 20
        assert lane_symbol_ceiling(cfg, opened, "XRP-USDT-SWAP") == 0
        cfg["strategies"]["high_leverage_scalp"]["enabled"] = False
        assert lane_position_ceilings(cfg, opened) == {}

    def test_capacity_gate_lane_vs_legacy(self):
        cfg = _lane_cfg()
        cfg["trading"]["max_concurrent_positions"] = 2
        opened = {
            "SUI-USDT-SWAP": {"strategy_name": "high_leverage_scalp", "symbol": "SUI-USDT-SWAP", "margin": 7.0},
            "XRP-USDT-SWAP": {"strategy_name": "grid", "symbol": "XRP-USDT-SWAP", "margin": 40.0},
        }
        journal = SimpleNamespace(_open_positions=opened)
        assert capacity_gate(cfg, "high_leverage_scalp", 2, journal) == (1, 1)
        assert capacity_gate(cfg, "trend", 2, journal) == (2, 2)
        assert capacity_gate(cfg, "high_leverage_scalp", 0, None) == (0, 1)
        assert capacity_gate({}, "trend", 3, None) == (3, 12)
        assert capacity_gate(cfg, "high_leverage_scalp", 0, opened) == (1, 1)

    def test_total_position_value_formula(self):
        cfg = _lane_cfg()
        cfg["leverage_tiers"] = {"absolute_max": 20}
        # 既有非通道保证金 80（3x 基线）+ 新单 146
        assert lane_total_position_value(cfg, "high_leverage_scalp", 80.0, 146.0) == pytest.approx(386.0)
        # 通道自有保证金按通道封顶计：60+20 → 60*3 + 20*20 + 146
        assert lane_total_position_value(cfg, "high_leverage_scalp", 80.0, 146.0, lane_margin=20.0) == pytest.approx(726.0)
        assert lane_total_position_value(cfg, "high_leverage_scalp", "bad", None) == pytest.approx(0.0)


# ════════════════════════════════════════════════════════════════════════
# 2. 纯函数：指标 / 入场 / 保护 / 退出 / 仓位
# ════════════════════════════════════════════════════════════════════════

class TestPureFunctions:
    def test_indicators(self):
        import numpy as np
        closes = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        assert _ema(closes, 3) == pytest.approx(4.0625)  # alpha=0.5: 1→1.5→2.25→3.125→4.0625
        assert _ema(closes, 10) != _ema(closes, 10)  # NaN
        assert _rsi(np.array([1.0, 2.0, 3.0]), 14) != _rsi(np.array([1.0, 2.0, 3.0]), 14)  # NaN
        assert _rsi(np.arange(1.0, 30.0), 14) == pytest.approx(100.0)
        assert _rsi(np.arange(30.0, 1.0, -1.0), 14) == pytest.approx(0.0)
        highs = np.array([2.0, 2.0, 2.0, 2.0, 2.0])
        lows = np.array([1.0, 1.0, 1.0, 1.0, 1.0])
        assert _atr(highs, lows, np.array([1.5, 1.5, 1.5, 1.5, 1.5]), 3) == pytest.approx(1.0)
        rows = _trend_klines(n=30)
        assert _atr_from_rows(rows, 14) > 0
        assert _atr_from_rows(rows[:5], 14) == 0.0
        assert _atr_from_rows([["bad"] * 9], 14) == 0.0

    def test_closed_rows_filters_and_sorts(self):
        rows = [_kline(2, 1, 2, 0.5, 1.5), _kline(1, 1, 2, 0.5, 1.5), _kline(3, 1, 2, 0.5, 1.5, confirm="0")]
        closed = _closed_rows(rows)
        assert [r[0] for r in closed] == sorted([r[0] for r in closed])
        assert len(closed) == 2
        assert len(_closed_rows(rows, require_confirm=False)) == 3
        assert _closed_rows([["x", "1", "nan", "1", "1", "1", "1", "1", "1"]]) == []

    def test_evaluate_long_breakout(self):
        setup = evaluate_scalp_setup(_trend_klines("long"))
        assert setup["accepted"] is True, setup
        assert setup["direction"] == "long"
        p = setup["price"]
        assert setup["stop_loss"] < p < setup["take_profit"]
        assert 0.0018 - 1e-9 <= (p - setup["stop_loss"]) / p <= 0.0045 + 1e-9
        assert 0.0040 - 1e-9 <= (setup["take_profit"] - p) / p <= 0.0090 + 1e-9
        assert 0.60 <= setup["confidence"] <= 0.92

    def test_evaluate_short_breakdown(self):
        setup = evaluate_scalp_setup(_trend_klines("short"))
        assert setup["accepted"] is True, setup
        assert setup["direction"] == "short"
        p = setup["price"]
        assert setup["take_profit"] < p < setup["stop_loss"]
        assert 0.0018 - 1e-9 <= (setup["stop_loss"] - p) / p <= 0.0045 + 1e-9
        assert 0.0040 - 1e-9 <= (p - setup["take_profit"]) / p <= 0.0090 + 1e-9

    def test_evaluate_rejects(self):
        rows = _trend_klines("long")
        assert evaluate_scalp_setup(rows[:20])["reason"] == "insufficient_closed_klines"
        no_break = [list(r) for r in rows]
        no_break[-1][4] = no_break[-2][4]
        res = evaluate_scalp_setup(no_break)
        assert res["accepted"] is False
        low_vol = [list(r) for r in rows]
        low_vol[-1][5] = 50.0
        assert evaluate_scalp_setup(low_vol)["reason"] == "volume_below_floor"
        # RSI 过高（连续直线拉升）→ rsi_out_of_band 或 no_setup 之一，必须拒绝
        straight = []
        price = 100.0
        for i in range(60):
            o, price = price, price + 0.12
            straight.append(_kline(i, o, price + 0.06, o - 0.06, price, 220.0 if i == 59 else 100.0))
        assert evaluate_scalp_setup(straight)["accepted"] is False
        # 末根未确认（confirm=0）不计入已收盘：39 根已收盘 → 数据不足；require_confirm=False 则接受
        unconfirmed = [list(r) for r in rows[:39]] + [[*rows[-1][:8], "0"]]
        assert evaluate_scalp_setup(unconfirmed)["reason"] == "insufficient_closed_klines"
        assert evaluate_scalp_setup(unconfirmed, {"require_confirm": False, "rsi_long_max": 95.0})["accepted"] is True
        assert evaluate_scalp_setup([[1, 2]])["reason"] == "insufficient_closed_klines"
        assert evaluate_scalp_setup(rows, {"min_bars": 40, "min_atr_pct": 0.5})["reason"] == "atr_below_floor"
        assert evaluate_scalp_setup(rows, {"min_bars": 40, "max_atr_pct": 0.00001})["reason"] == "atr_above_ceiling"

    def test_confidence_scales_with_volume_and_breakout(self):
        weak = evaluate_scalp_setup(_trend_klines("long"))
        strong_rows = _trend_klines("long")
        strong_rows[-1][5] = 400.0
        strong_rows[-1][4] = str(float(strong_rows[-1][4]) * 1.001)
        strong = evaluate_scalp_setup(strong_rows)
        assert strong["accepted"] and strong["confidence"] > weak["confidence"]

    def test_protection_breakeven_then_trailing_long(self):
        pos = {"direction": "long", "entry_price": 100.0, "initial_risk": 0.3,
               "stop_loss": 99.7, "highest_price": 100.0, "lowest_price": 100.0, "stop_kind": "initial"}
        # 未到 1R：不改
        same = update_scalp_protection(pos, 100.1, atr=0.12)
        assert same["stop_loss"] == pytest.approx(99.7) and same["stop_kind"] == "initial"
        # 到 1R（100.3）：保本=入场+成本缓冲（100*0.0015=0.15），1×ATR 跟踪 = 100.3-0.12=100.18 < 100.15? 100.18>100.15
        be = update_scalp_protection(pos, 100.3, atr=0.30)
        assert be["stop_kind"] == "breakeven_stop" and be["stop_loss"] == pytest.approx(100.15)
        assert be["highest_price"] == pytest.approx(100.3)
        # 继续走高：跟踪只收紧
        trail = update_scalp_protection({**pos, **be}, 101.0, atr=0.30)
        assert trail["stop_kind"] == "trailing_stop" and trail["stop_loss"] == pytest.approx(100.7)
        # 回落：不得改宽
        back = update_scalp_protection({**pos, **trail}, 100.4, atr=0.30)
        assert back["stop_loss"] == pytest.approx(100.7)

    def test_protection_short_mirror(self):
        pos = {"direction": "short", "entry_price": 100.0, "initial_risk": 0.3,
               "stop_loss": 100.3, "highest_price": 100.0, "lowest_price": 100.0, "stop_kind": "initial"}
        be = update_scalp_protection(pos, 99.7, atr=0.30)
        assert be["stop_kind"] == "breakeven_stop" and be["stop_loss"] == pytest.approx(99.85)
        trail = update_scalp_protection({**pos, **be}, 99.0, atr=0.30)
        assert trail["stop_kind"] == "trailing_stop" and trail["stop_loss"] == pytest.approx(99.3)
        back = update_scalp_protection({**pos, **trail}, 99.5, atr=0.30)
        assert back["stop_loss"] == pytest.approx(99.3)
        bad = update_scalp_protection({"direction": "long", "entry_price": 0}, 100.0, 0.1)
        assert bad["stop_kind"] == "initial"

    def test_exit_reason_priority_and_time(self):
        now = datetime(2026, 12, 17, 12, 0, 0)
        base = {"direction": "long", "entry_price": 100.0, "initial_risk": 0.3, "take_profit": 100.5,
                "stop_loss": 99.7, "stop_kind": "initial", "entry_time": now - timedelta(minutes=2)}
        assert scalp_exit_reason(base, 99.6, now) == "stop_loss"
        assert scalp_exit_reason({**base, "stop_kind": "breakeven_stop"}, 99.6, now) == "breakeven_stop"
        assert scalp_exit_reason({**base, "stop_kind": "trailing_stop"}, 99.6, now) == "trailing_stop"
        assert scalp_exit_reason(base, 100.6, now) == "take_profit"
        assert scalp_exit_reason(base, 100.1, now) is None
        old = {**base, "entry_time": now - timedelta(minutes=31)}
        assert scalp_exit_reason(old, 100.1, now) == "dynamic_time_exit"
        stale = {**base, "entry_time": now - timedelta(minutes=12)}
        assert scalp_exit_reason(stale, 100.05, now) == "dynamic_stagnation_exit"
        assert scalp_exit_reason(stale, 100.25, now) is None  # 已推进 ≥0.3R 不停滞
        short = {"direction": "short", "entry_price": 100.0, "initial_risk": 0.3, "take_profit": 99.5,
                 "stop_loss": 100.3, "stop_kind": "initial", "entry_time": now}
        assert scalp_exit_reason(short, 99.4, now) == "take_profit"
        assert scalp_exit_reason(short, 100.4, now) == "stop_loss"
        assert scalp_exit_reason({"direction": "long", "entry_time": "bad"}, 100.0, now) is None
        assert scalp_exit_reason(base, 0.0, now) is None

    def test_compute_scalp_quantity_caps(self):
        # 保证金帽：486.83*1.5%*20 = 146.05；风险帽：486.83*0.1%/0.005*2.0 = 194.73 → 保证金帽胜出
        sized = compute_scalp_quantity(486.83, 2.0, 1.995, 20, margin_pct=0.015, risk_pct=0.001)
        assert sized["notional"] == pytest.approx(146.049)
        assert sized["margin"] == pytest.approx(7.30245)
        assert sized["quantity"] == pytest.approx(73.0245)
        # 止损更宽 → 风险帽胜出：486.83*0.1%/0.009*2.0 = 108.18
        wide = compute_scalp_quantity(486.83, 2.0, 1.991, 20, margin_pct=0.015, risk_pct=0.001)
        assert wide["notional"] == pytest.approx(486.83 * 0.001 / 0.009 * 2.0)
        # max_notional 帽
        capped = compute_scalp_quantity(10000.0, 2.0, 1.995, 20, margin_pct=0.015, risk_pct=0.001, max_notional=160.0)
        assert capped["notional"] == pytest.approx(160.0)
        # min_notional / 非法输入
        assert compute_scalp_quantity(100.0, 2.0, 1.995, 20)["notional"] == pytest.approx(30.0)
        assert compute_scalp_quantity(10.0, 2.0, 1.995, 20)["quantity"] == 0.0  # 3U < 5U
        assert compute_scalp_quantity(0, 2.0, 1.995, 20) == {"quantity": 0.0, "notional": 0.0, "margin": 0.0}
        assert compute_scalp_quantity(486.0, 2.0, 2.0, 20)["quantity"] == 0.0
        assert compute_scalp_quantity("bad", 2.0, 1.995, 20)["quantity"] == 0.0


# ════════════════════════════════════════════════════════════════════════
# 3. 策略类（shadow / live / 仓位 / 健康度 / 自动发现）
# ════════════════════════════════════════════════════════════════════════

class _FakeOKX:
    def __init__(self, rows=None, equity=486.83, avail=486.83):
        self.rows = rows or _trend_klines("long")
        self.equity = equity
        self.avail = avail
        self.positions = []
        self.published = []

    def get_account_info(self):
        return {"totalEq": str(self.equity), "details": [{"ccy": "USDT", "eq": str(self.equity),
                                                           "availEq": str(self.avail)}]}

    def coin_to_contracts(self, symbol, coin_qty):
        return coin_qty / 1.0  # SUI ctVal=1

    def round_quantity_to_lot(self, symbol, contracts, round_up=False):
        return int(contracts)

    def contracts_to_coins(self, symbol, contracts):
        return float(contracts)

    def round_price_to_tick(self, symbol, price):
        return round(price, 4)

    async def get_kline_async(self, symbol, bar, limit=100):
        return list(self.rows[-limit:])

    async def get_ticker_async(self, symbol):
        return {"last": str(self.rows[-1][4])}

    async def get_positions_async(self):
        return list(self.positions)


class _FakeRedis:
    def __init__(self):
        self.signals = []

    def publish_signal(self, payload):
        self.signals.append(payload)
        return True

    def cache_signal(self, symbol, payload):
        return True

    def get(self, key):
        return None

    def set(self, key, value, ex=None):
        return True

    def set_signal_callback(self, cb):
        return None


def _make_strategy(**over):
    cfg = _lane_cfg(**over)
    cfg["leverage_tiers"] = {"absolute_max": 20}
    cfg["currencies"] = {"tier1_symbols": ["BTC", "ETH"], "tier2_symbols": ["XRP", "ARB"],
                         "tier3_symbols": ["SUI"], "tier1_settings": {"leverage_max": 2},
                         "tier2_settings": {"leverage_max": 2}, "tier3_settings": {"leverage_max": 2}}
    okx = _FakeOKX()
    redis = _FakeRedis()
    strat = HighLeverageScalpStrategy(cfg, okx, redis)
    return strat, okx, redis, cfg


class TestStrategy:
    def test_identity_and_symbols(self):
        strat, _, _, _ = _make_strategy()
        assert strat._strategy_name == "high_leverage_scalp"
        assert strat._symbols == ["SUI-USDT-SWAP", "ARB-USDT-SWAP"]
        assert strat._bar == "1m"
        assert strat._get_leverage("SUI-USDT-SWAP") == 20
        assert strat.ENTRY_SIGNAL_TYPE == "high_leverage_scalp_entry"
        assert strat._max_concurrent_positions == 1
        assert strat._min_signal_quality == pytest.approx(0.60)

    def test_leverage_cap_cannot_exceed_absolute_max(self):
        cfg = _lane_cfg(leverage=20)
        cfg["leverage_tiers"] = {"absolute_max": 10}
        strat = HighLeverageScalpStrategy(cfg, _FakeOKX(), _FakeRedis())
        assert strat._get_leverage("SUI-USDT-SWAP") == 10

    def test_shadow_entry_and_exit_never_publish(self):
        strat, okx, redis, _ = _make_strategy()
        strat._publish_entry_signal("SUI-USDT-SWAP", "long", 100.0, 73.0, 99.72, 100.45, 0.7,
                                    meta={"atr": 0.25, "reason": "test"})
        assert redis.signals == []
        pos = strat._position_state["SUI-USDT-SWAP"]
        assert pos["status"] == "open" and pos["mode"] == "shadow"
        assert pos["initial_risk"] == pytest.approx(0.28)
        assert pos["stop_kind"] == "initial"
        assert strat._shadow_events[-1]["type"] == "entry"
        assert strat._shadow_events[-1]["leverage"] == 20
        strat._publish_exit_signal("SUI-USDT-SWAP", "long", 100.45, 73.0, reason="take_profit")
        assert redis.signals == []
        assert "SUI-USDT-SWAP" not in strat._position_state
        evt = strat._shadow_events[-1]
        assert evt["type"] == "exit" and evt["reason"] == "take_profit"
        assert evt["pnl_net"] == pytest.approx((100.45 - 100.0) * 73.0 - 100.45 * 73.0 * 0.0015)
        assert "SUI-USDT-SWAP" in strat._last_exit_time
        health = strat.get_health()
        assert health["mode"] == "shadow" and health["leverage_cap"] == 20
        state = strat.collect_persistent_state()
        assert state["_shadow_events"]

    def test_live_entry_publishes_with_20x_and_records_state(self):
        strat, okx, redis, _ = _make_strategy(mode="live")
        strat._publish_entry_signal("SUI-USDT-SWAP", "long", 100.0, 73.0, 99.72, 100.45, 0.7)
        assert len(redis.signals) == 1
        payload = redis.signals[0]
        assert payload["type"] == "signal"
        data = payload["data"]
        assert data["strategy_name"] == "high_leverage_scalp"
        assert data["leverage"] == 20
        assert data["direction"] == "long"
        assert data["signal_type"] == "high_leverage_scalp_entry"
        assert data["stop_loss"] == 99.72 and data["take_profit"] == 100.45
        pos = strat._position_state["SUI-USDT-SWAP"]
        assert pos["stop_kind"] == "initial" and pos["initial_risk"] == pytest.approx(0.28)
        assert "trace_id" in pos and pos["trace_id"]
        # 平仓信号走基类：reduce_only/close_position + 方向反转 + leverage 20
        strat._publish_exit_signal("SUI-USDT-SWAP", "long", 100.5, 73.0, reason="take_profit")
        assert len(redis.signals) == 2
        exit_data = redis.signals[1]["data"]
        assert exit_data["reduce_only"] is True and exit_data["close_position"] is True
        assert exit_data["direction"] == "short"
        assert exit_data["signal_type"] == "high_leverage_scalp_take_profit"
        assert "SUI-USDT-SWAP" not in strat._position_state

    def test_size_position_respects_lot_and_caps(self):
        strat, okx, _, _ = _make_strategy()
        sized = strat._size_position("SUI-USDT-SWAP", 2.0, 1.995)
        # 保证金帽 146.049 → 73.02 coins → lot=1 → 73 coins → notional 146.0
        assert sized["quantity"] == pytest.approx(73.0)
        assert sized["notional"] == pytest.approx(146.0)
        assert sized["margin"] == pytest.approx(7.3)
        # 权益不足（availEq 小）→ 按可用口径收紧；低于 min_notional → 0
        tiny, okx2, _, _ = _make_strategy()
        okx2.avail = 10.0   # 10*1.5%*20 = 3U < min_notional 5U → 0
        assert tiny._size_position("SUI-USDT-SWAP", 2.0, 1.995)["quantity"] == 0.0
        okx.equity = 0.0
        okx.avail = 0.0
        assert strat._size_position("SUI-USDT-SWAP", 2.0, 1.995)["quantity"] == 0.0

    def test_profit_covers_costs_floor(self):
        strat, _, _, _ = _make_strategy()
        # notional 146：往返成本 0.15% → 0.219U，2× = 0.438U；TP 0.40% = 0.584U ≥ 0.438 ✓
        assert strat._profit_covers_costs(100.0, 100.40, 1.46) is True
        assert strat._profit_covers_costs(100.0, 100.25, 1.46) is False

    def test_check_signals_shadow_opens_virtual_position(self):
        strat, okx, redis, _ = _make_strategy()
        asyncio.run(strat._check_signals())
        assert redis.signals == []
        assert strat._position_state.get("SUI-USDT-SWAP", {}).get("status") == "open"
        # max_concurrent_positions=1：已有一仓后不再开第二条
        asyncio.run(strat._check_signals())
        assert sum(1 for p in strat._position_state.values() if p.get("status") == "open") == 1

    def test_manage_positions_exits_on_take_profit_and_stop(self):
        strat, okx, redis, _ = _make_strategy()
        now = datetime.now()
        strat._position_state["SUI-USDT-SWAP"] = {
            "direction": "long", "entry_price": 100.0, "current_quantity": 73.0,
            "stop_loss": 99.72, "take_profit": 100.45, "status": "open", "entry_time": now,
            "initial_risk": 0.28, "highest_price": 100.0, "lowest_price": 100.0, "stop_kind": "initial",
        }
        okx.rows = _trend_klines("long")
        okx.rows[-1][4] = "100.50"   # 触发 take_profit
        asyncio.run(strat._manage_positions())
        assert "SUI-USDT-SWAP" not in strat._position_state
        assert strat._shadow_events[-1]["reason"] == "take_profit"
        strat._last_exit_time.clear()
        strat._position_state["SUI-USDT-SWAP"] = {
            "direction": "long", "entry_price": 100.0, "current_quantity": 73.0,
            "stop_loss": 99.72, "take_profit": 100.45, "status": "open", "entry_time": now,
            "initial_risk": 0.28, "highest_price": 100.0, "lowest_price": 100.0, "stop_kind": "initial",
        }
        okx.rows[-1][4] = "99.60"    # 触发 stop_loss
        okx.rows[-1][3] = "99.55"
        asyncio.run(strat._manage_positions())
        assert strat._shadow_events[-1]["reason"] == "stop_loss"

    def test_discovery_infers_expected_name(self):
        from core.strategy_loader import StrategyDiscovery
        found = {d.name: d for d in StrategyDiscovery.discover_from_package("strategies")}
        assert "high_leverage_scalp" in found
        assert found["high_leverage_scalp"].class_path == (
            "strategies.high_leverage_scalp_strategy.HighLeverageScalpStrategy")


# ════════════════════════════════════════════════════════════════════════
# 4. 共享门控窄钩子（通道放行 + 既有策略行为不变）
# ════════════════════════════════════════════════════════════════════════

class TestSharedGateHooks:
    def test_capital_allocator_independent_lane_allow(self, tmp_path):
        from core.capital_adaptive_allocator import CapitalAdaptiveAllocator
        cfg = _lane_cfg()
        cfg["focused_allocation"] = {
            "enabled": True, "nano_equity_threshold": 500.0, "focus_strategy": "grid",
            "focus_symbol": "XRP", "single_position": True, "candidate_pool_mode": False,
            "decision_log": str(tmp_path / "alloc.jsonl"),
        }
        am = SimpleNamespace(get_total_equity=lambda: 486.83)
        alloc = CapitalAdaptiveAllocator(cfg, account_manager=am)
        assert alloc.is_focused_mode() is True
        allowed, reason = alloc.evaluate_open("SUI-USDT-SWAP", "high_leverage_scalp", open_position_count=2)
        assert (allowed, reason) == (True, "independent_lane")
        # 既有策略仍被聚焦层原口径拦截（行为不变）
        allowed_g, reason_g = alloc.evaluate_open("SUI-USDT-SWAP", "grid", open_position_count=0)
        assert allowed_g is False and reason_g == "symbol_not_focused"
        allowed_t, reason_t = alloc.evaluate_open("XRP-USDT-SWAP", "trend", open_position_count=0)
        assert allowed_t is False and reason_t == "strategy_not_focused"

    def test_risk_gate_total_leverage_lane_formula(self):
        from core.risk_gate import PreTradeRiskChecker
        cfg = _lane_cfg()
        cfg["leverage_tiers"] = {"absolute_max": 20}
        cfg["trading"].update({"max_total_leverage": 2.0, "daily_max_loss": 0.02, "min_balance": 5.0})
        cfg["risk"] = {"max_single_order_usd": 8.0, "max_single_order_ratio": 0.4,
                       "max_symbol_position_ratio": 0.3}
        signal = {"symbol": "SUI-USDT-SWAP", "strategy_name": "high_leverage_scalp", "side": "long",
                  "direction": "long", "price": 3.0, "quantity": 48.7, "leverage": 20,
                  "signal_type": "high_leverage_scalp_entry"}
        checker = PreTradeRiskChecker(cfg)
        checker.update_account(equity=486.83, available_margin=400.0, daily_pnl=0.0, daily_start_equity=486.83)
        checker.update_symbol_position("XRP-USDT-SWAP", 80.0)
        lane_res = checker.check(signal)
        assert lane_res.passed is True, lane_res.reason
        # 同单换既有策略名（旧公式 existing_margin×20）→ 总杠杆 3.59x > 3.2x 拒绝
        legacy = dict(signal, strategy_name="trend")
        legacy_res = checker.check(legacy)
        assert legacy_res.passed is False and "全局总杠杆超限" in legacy_res.reason
        # 通道开关关闭后恢复旧口径
        cfg2 = _lane_cfg()
        cfg2["leverage_tiers"] = {"absolute_max": 20}
        cfg2["strategies"]["high_leverage_scalp"]["independent_lane"] = False
        cfg2["trading"].update({"max_total_leverage": 2.0, "daily_max_loss": 0.02, "min_balance": 5.0})
        cfg2["risk"] = cfg["risk"]
        checker2 = PreTradeRiskChecker(cfg2)
        checker2.update_account(equity=486.83, available_margin=400.0, daily_pnl=0.0, daily_start_equity=486.83)
        checker2.update_symbol_position("XRP-USDT-SWAP", 80.0)
        assert checker2.check(signal).passed is False

    def test_signal_processor_apply_dynamic_sizing_lane_passthrough(self):
        from services.signal_processor import SignalProcessor
        fake_self = SimpleNamespace(config=_lane_cfg())
        sig = {"strategy_name": "high_leverage_scalp", "quantity": 73.0, "confidence": 0.7, "symbol": "SUI-USDT-SWAP"}
        out = SignalProcessor._apply_dynamic_sizing(fake_self, sig)
        assert out["quantity"] == 73.0
        assert out is not sig

    def test_apply_signal_sizing_skips_unified_provider_for_lane(self):
        from services.signal_sizing_gate import apply_signal_sizing
        cfg = _lane_cfg()
        cfg["leverage_tiers"] = {"absolute_max": 20}

        class _Exec:
            def _get_min_notional(self, *a, **k):
                return 0.5

        provider = lambda s: 1.0  # 统一仓位器若被调用会把 qty 覆盖成 1.0
        rejected = []
        lane_sig = {"strategy_name": "high_leverage_scalp", "symbol": "SUI-USDT-SWAP",
                    "price": 3.0, "quantity": 48.7}
        ok = asyncio.run(apply_signal_sizing(
            lane_sig, is_close_sig=False, provider=provider, executor=_Exec(),
            reject=lambda *a, **k: rejected.append(a), config=cfg))
        assert ok is True and lane_sig["quantity"] == 48.7
        assert "position_sizing" not in lane_sig and rejected == []
        # 既有策略仍由统一仓位器覆盖（行为不变）
        legacy = {"strategy_name": "trend", "symbol": "SUI-USDT-SWAP", "price": 3.0, "quantity": 48.7}
        ok2 = asyncio.run(apply_signal_sizing(
            legacy, is_close_sig=False, provider=provider, executor=_Exec(),
            reject=lambda *a, **k: rejected.append(a), config=cfg))
        assert ok2 is True and legacy["quantity"] == 1.0 and legacy["position_sizing"] == "unified"
        # config 缺省（旧调用方/旧测试）→ provider 照常生效（通道判据 fail-closed 关闭）
        legacy2 = {"strategy_name": "high_leverage_scalp", "symbol": "SUI-USDT-SWAP",
                   "price": 3.0, "quantity": 48.7}
        asyncio.run(apply_signal_sizing(
            legacy2, is_close_sig=False, provider=provider, executor=_Exec(),
            reject=lambda *a, **k: rejected.append(a)))
        assert legacy2["quantity"] == 1.0

    def test_contract_risk_lane_exemption(self):
        from risk.contract_risk_analyzer import ContractRiskAnalyzer
        cfg = _lane_cfg()
        cfg["leverage_tiers"] = {"absolute_max": 20}
        analyzer = ContractRiskAnalyzer(cfg)
        positions = [
            {"instId": "SUI-USDT-SWAP", "lever": "20", "notionalUsd": "146"},
            {"instId": "XRP-USDT-SWAP", "lever": "5", "notionalUsd": "80"},
        ]
        analyzer.set_independent_lane_provider(lambda: {"SUI-USDT-SWAP": 20})
        alerts = asyncio.run(analyzer.scan_strategy_risks(positions=positions))
        assert alerts == []
        # 超过通道封顶（21x）→ 仍触发高杠杆告警
        over = [{"instId": "SUI-USDT-SWAP", "lever": "21", "notionalUsd": "146"},
                {"instId": "XRP-USDT-SWAP", "lever": "5", "notionalUsd": "80"}]
        alerts_over = asyncio.run(analyzer.scan_strategy_risks(positions=over))
        assert any(a.name in ("high_leverage_concentration", "extreme_leverage") for a in alerts_over)
        # 未注入 provider（旧装配/测试）→ 20x 照旧触发告警（零行为变化）
        plain = ContractRiskAnalyzer(cfg)
        alerts_plain = asyncio.run(plain.scan_strategy_risks(positions=positions))
        assert any(a.name == "high_leverage_concentration" for a in alerts_plain)

    def test_risk_adjust_leverage_skips_lane_position_within_ceiling(self):
        from orchestration.scheduler._signal_pipeline import SignalPipelineMixin
        cfg = _lane_cfg()
        cfg["leverage_tiers"] = {"absolute_max": 20}

        class _Client:
            def __init__(self, pos):
                self.pos = pos
                self.calls = []

            def get_positions(self):
                return self.pos

            def set_leverage(self, *args, **kwargs):
                self.calls.append((args, kwargs))
                return {"lever": "5"}

        alert = SimpleNamespace(symbol="SUI-USDT-SWAP", message="极高杠杆: SUI-USDT-SWAP 20x")
        opened = {"SUI-USDT-SWAP": SimpleNamespace(strategy_name="high_leverage_scalp",
                                                   symbol="SUI-USDT-SWAP", margin=7.3)}
        client = _Client([{"instId": "SUI-USDT-SWAP", "pos": "73", "mgnMode": "isolated",
                           "posSide": "net", "lever": "20"}])
        fake_self = SimpleNamespace(config=cfg, okx_client=client, trade_journal=SimpleNamespace(_open_positions=opened))
        asyncio.run(SignalPipelineMixin._on_risk_adjust_leverage(fake_self, alert))
        assert client.calls == []
        # 通道仓位超过封顶（25x）→ 照旧下发降到 5x
        client2 = _Client([{"instId": "SUI-USDT-SWAP", "pos": "73", "mgnMode": "isolated",
                            "posSide": "net", "lever": "25"}])
        fake_self2 = SimpleNamespace(config=cfg, okx_client=client2, trade_journal=SimpleNamespace(_open_positions=opened))
        asyncio.run(SignalPipelineMixin._on_risk_adjust_leverage(fake_self2, alert))
        assert len(client2.calls) == 1 and client2.calls[0][0][1] == 5
        # 非通道归属（grid）20x → 照旧下发降到 5x
        opened_grid = {"SUI-USDT-SWAP": SimpleNamespace(strategy_name="grid", symbol="SUI-USDT-SWAP", margin=7.3)}
        client3 = _Client([{"instId": "SUI-USDT-SWAP", "pos": "73", "mgnMode": "cross",
                            "posSide": "net", "lever": "20"}])
        fake_self3 = SimpleNamespace(config=cfg, okx_client=client3, trade_journal=SimpleNamespace(_open_positions=opened_grid))
        asyncio.run(SignalPipelineMixin._on_risk_adjust_leverage(fake_self3, alert))
        assert len(client3.calls) == 1 and client3.calls[0][1].get("mgn_mode") == "cross"

    def test_executor_concurrent_limit_lane_and_legacy(self):
        from execution.order_executor import OrderExecutor
        cfg = _lane_cfg()
        cfg["leverage_tiers"] = {"absolute_max": 20}
        rejected = []

        async def _reject(order_id, order_data, status=None):
            rejected.append((order_id, status))

        fake_self = SimpleNamespace(
            config=cfg,
            _position_strategy_map={"XRP-USDT-SWAP": "grid", "ARB-USDT-SWAP": "grid"},
            _count_active_positions=OrderExecutor._count_active_positions,
            _reject_order_async=_reject,
        )
        positions = [
            {"instId": "XRP-USDT-SWAP", "pos": "10"},
            {"instId": "ARB-USDT-SWAP", "pos": "5"},
        ]
        order = {"strategy_name": "high_leverage_scalp"}
        # 全局 2 仓已满，但通道 0 仓 < 1 → 放行（不驱逐、不拒绝）
        blocked = asyncio.run(OrderExecutor._enforce_concurrent_limit(
            fake_self, order, positions, "SUI-USDT-SWAP", "high_leverage_scalp", "high_leverage_scalp_entry", "o1"))
        assert blocked is False and rejected == []
        # 通道已有 1 仓 → 通道上限满 → 拒绝（不驱逐）
        fake_self._position_strategy_map["SUI-USDT-SWAP"] = "high_leverage_scalp"
        positions2 = positions + [{"instId": "SUI-USDT-SWAP", "pos": "73"}]
        blocked2 = asyncio.run(OrderExecutor._enforce_concurrent_limit(
            fake_self, order, positions2, "SUI-USDT-SWAP", "high_leverage_scalp", "high_leverage_scalp_entry", "o2"))
        assert blocked2 is True and len(rejected) == 1
        # 既有策略（trend）仍走全局并发上限路径：满载 → 不满足优先/驱逐 → 拒绝
        async def _no_evict(*a, **k):
            return False

        import threading
        fake_legacy = SimpleNamespace(
            config=cfg,
            _position_strategy_map=dict(fake_self._position_strategy_map),
            _count_active_positions=OrderExecutor._count_active_positions,
            _reject_order_async=_reject,
            _get_dynamic_max_positions=lambda cur=None: 2,
            _try_evict_low_quality_position=_no_evict,
            _try_force_evict=_no_evict,
            _stats_lock=threading.Lock(),
            _execution_stats={"eviction_attempts": 0, "eviction_failed": 0, "eviction_success": 0,
                              "priority_override_count": 0},
        )
        legacy_order = {"strategy_name": "trend", "confidence": 0.6}
        blocked3 = asyncio.run(OrderExecutor._enforce_concurrent_limit(
            fake_legacy, legacy_order, positions, "SOL-USDT-SWAP", "trend", "trend_entry", "o3"))
        assert blocked3 is True

    def test_regime_gate_trend_regime_extra_strategy(self):
        from services.regime_gate import RegimeGate
        gate = RegimeGate(None, config={"extra_trend_strategies": ["high_leverage_scalp"]})
        gate._resolve_regime_info = lambda symbol=None: {"regime": "trend_bullish", "strength": 0.8, "data_stale": False}
        res = gate.evaluate("SUI-USDT-SWAP", "high_leverage_scalp", signal_type="high_leverage_scalp_entry",
                            direction="long", confidence=0.7)
        assert res.allowed is True
        # 未配置名单时未知策略在趋势 regime 仍被拒（既有口径不变）
        plain = RegimeGate(None, config={})
        plain._resolve_regime_info = gate._resolve_regime_info
        assert plain.evaluate("SUI-USDT-SWAP", "high_leverage_scalp", signal_type="high_leverage_scalp_entry",
                              direction="long", confidence=0.7).allowed is False
        # 高风险 regime 仍拒绝（不放行）
        gate._resolve_regime_info = lambda symbol=None: {"regime": "extreme_volatility", "strength": 0.9, "data_stale": False}
        assert gate.evaluate("SUI-USDT-SWAP", "high_leverage_scalp", signal_type="high_leverage_scalp_entry",
                             direction="long", confidence=0.7).allowed is False
        # range_bound 走未知策略默认放行
        gate._resolve_regime_info = lambda symbol=None: {"regime": "range_bound", "strength": 0.3, "data_stale": False}
        assert gate.evaluate("SUI-USDT-SWAP", "high_leverage_scalp", signal_type="high_leverage_scalp_entry",
                             direction="long", confidence=0.7).allowed is True

    def test_signal_processor_lane_capacity_and_priority_source_gate(self):
        src = (ROOT / "services" / "signal_processor.py").read_text(encoding="utf-8")
        assert '"high_leverage_scalp": 2' in src
        assert "capacity_gate(self.config, strategy_name, current_positions, self._trade_journal)" in src
        assert 'if is_independent_lane_strategy(self.config, signal_data.get("strategy_name", "")):' in src
        assert "config=self.config" in src   # apply_signal_sizing 传入通道判据配置
        sizing = (ROOT / "services" / "signal_sizing_gate.py").read_text(encoding="utf-8")
        assert "not is_independent_lane_strategy(config, signal_dict.get(\"strategy_name\", \"\"))" not in sizing
        assert "lane_owned = is_independent_lane_strategy(config, signal_dict.get(\"strategy_name\", \"\"))" in sizing
        builder = (ROOT / "orchestration" / "scheduler" / "_config_builder.py").read_text(encoding="utf-8")
        assert "set_independent_lane_provider(" in builder and "lane_position_ceilings(self.config" in builder


# ════════════════════════════════════════════════════════════════════════
# 5. config.yaml 落点
# ════════════════════════════════════════════════════════════════════════

class TestConfigLanding:
    def test_live_config_sections(self):
        from configs.settings import load_config
        cfg = load_config()
        hls = cfg["strategies"]["high_leverage_scalp"]
        # r204：r203 十笔审计后暂停实盘；保留 live 参数供审计/回测，恢复须用户确认。
        assert hls["enabled"] is False
        assert hls["mode"] == "live"            # 2026-12-17 调参后经用户确认切 live；r204 仅暂停 enabled
        assert hls["independent_lane"] is True
        assert hls["leverage"] == 20
        assert hls["max_concurrent_positions"] == 1
        assert hls["min_signal_quality"] == pytest.approx(0.75)
        assert hls["min_sl_pct"] == pytest.approx(0.0035)
        assert hls["min_tp_pct"] == pytest.approx(0.0065)
        assert hls["min_reward_risk"] == pytest.approx(2.0)
        assert hls["post_exit_cooldown"] == 180
        assert 5 <= hls["max_hold_minutes"] <= 30
        assert hls["stagnation_minutes"] >= 5
        assert abs(hls["margin_pct"] * hls["leverage"] - 0.30) < 1e-9   # ≤ 单笔帽 0.40×权益
        assert cfg["leverage_tiers"]["absolute_max"] == 20
        assert cfg["leverage_tiers"]["main_max"] == 20
        assert cfg["leverage_tiers"]["light_max"] == 5
        assert "high_leverage_scalp" in cfg["regime_gate"]["extra_trend_strategies"]
        # 既有策略杠杆口径不变（tier leverage_max 仍 2；trading.max_total_leverage 仍 2.0）
        assert cfg["currencies"]["tier2_settings"]["leverage_max"] == 2
        assert cfg["trading"]["max_total_leverage"] == pytest.approx(2.0)
        # 主策略分配总和未被触碰
        alloc = sum(cfg["trading"][k] for k in (
            "scalping_allocation", "trend_allocation", "grid_allocation", "arbitrage_allocation",
            "spot_grid_allocation", "spot_martingale_allocation"))
        assert abs(alloc - 1.0) < 1e-6

    def test_lane_flag_source_is_config_driven(self):
        raw = (ROOT / "config.yaml").read_text(encoding="utf-8")
        block = raw.split("  high_leverage_scalp:", 1)[1].split("  momentum_rotation:", 1)[0]
        assert re.search(r"^\s+enabled: false\s*$", block, re.M)  # r204暂停实盘，参数/源码仍锁定
        assert re.search(r"^\s+mode: live\s*$", block, re.M)
        assert re.search(r"^\s+independent_lane: true\s*$", block, re.M)
        assert re.search(r"^\s+leverage: 20\s*$", block, re.M)
