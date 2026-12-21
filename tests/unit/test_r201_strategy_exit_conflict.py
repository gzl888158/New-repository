"""r201：策略动态退出信号不得被 signal_conflict 误拒。

实盘 2026-12-21 13:31:47，r199 下自然持有的 SUI 20x 空单已到 15 分钟停滞退出：
HighLeverageScalp 发布 `high_leverage_scalp_dynamic_stagnation_exit`、direction=long
（short→long，平空）、quantity=209、reduce_only=True；signal_processor 的
_check_signal_conflict 旧判据只认 close/take_profit/stop_loss，把带 exit 的平仓
误当反向开多，`Signal conflict ... conflicts with existing short position` 后拒单。
"""
import asyncio
from types import SimpleNamespace

import pytest

from services.signal_processor import SignalProcessor
from strategies.high_leverage_scalp_strategy import HighLeverageScalpStrategy


def _processor(existing_direction="short"):
    sp = SignalProcessor.__new__(SignalProcessor)
    sp._trade_journal = SimpleNamespace(_open_positions={
        "SUI-USDT-SWAP": SimpleNamespace(direction=existing_direction),
    })
    return sp


@pytest.mark.parametrize("strategy,signal_type,entry_direction", [
    ("high_leverage_scalp", "high_leverage_scalp_dynamic_stagnation_exit", "short"),
    ("high_leverage_scalp", "high_leverage_scalp_dynamic_time_exit", "short"),
    ("trend", "trend_dynamic_stagnation_exit", "long"),
    ("ema_trend", "ema_trend_dynamic_time_exit", "short"),
    ("high_leverage_scalp", "high_leverage_scalp_custom_exit", "short"),
])
def test_reduceonly_exit_with_exit_keyword_is_not_opposite_open(strategy, signal_type,
                                                                 entry_direction):
    close_direction = "long" if entry_direction == "short" else "short"
    payload = {
        "symbol": "SUI-USDT-SWAP", "strategy_name": strategy,
        "signal_type": signal_type, "direction": close_direction,
        "reduce_only": True, "close_position": True, "quantity": 209.0,
    }
    assert asyncio.run(_processor(entry_direction)._check_signal_conflict(payload)) is True


def test_exit_keyword_alone_is_close_even_without_reduceonly_flag():
    payload = {"symbol": "SUI-USDT-SWAP", "strategy_name": "high_leverage_scalp",
               "signal_type": "high_leverage_scalp_dynamic_stagnation_exit",
               "direction": "long"}
    assert asyncio.run(_processor("short")._check_signal_conflict(payload)) is True


def test_reduce_only_flag_alone_is_close_for_custom_reason():
    payload = {"symbol": "SUI-USDT-SWAP", "strategy_name": "high_leverage_scalp",
               "signal_type": "high_leverage_scalp_dynamic_other", "direction": "long",
               "reduce_only": True}
    assert asyncio.run(_processor("short")._check_signal_conflict(payload)) is True


def test_real_opposite_open_is_still_rejected_and_grid_exemption_kept():
    sp = _processor("short")
    opposite_open = {"symbol": "SUI-USDT-SWAP", "strategy_name": "high_leverage_scalp",
                     "signal_type": "high_leverage_scalp_entry", "direction": "long",
                     "quantity": 209.0}
    assert asyncio.run(sp._check_signal_conflict(opposite_open)) is False
    same_direction = dict(opposite_open, direction="short")
    assert asyncio.run(sp._check_signal_conflict(same_direction)) is True
    grid_open = dict(opposite_open, strategy_name="grid", signal_type="grid_entry")
    assert asyncio.run(sp._check_signal_conflict(grid_open)) is True


def test_stop_loss_take_profit_other_close_types_remain_accepted():
    sp = _processor("short")
    for signal_type in ("dynamic_stop_loss", "dynamic_take_profit", "strategy_close",
                        "strategy_reduce_position", "forced_liquidation"):
        payload = {"symbol": "SUI-USDT-SWAP", "strategy_name": "trend",
                   "signal_type": signal_type, "direction": "long"}
        assert asyncio.run(sp._check_signal_conflict(payload)) is True, signal_type


def test_real_trend_base_exit_payload_accepted_by_real_conflict_gate():
    class _Redis:
        def __init__(self):
            self.sent = []

        def publish_signal(self, payload):
            self.sent.append(payload)
            return True

    # 精确复现 13:31:47 HLS 的发布路径（不需启动真实策略/Redis/交易所）
    base = HighLeverageScalpStrategy.__new__(HighLeverageScalpStrategy)
    base._strategy_name = "high_leverage_scalp"
    base._mode = "live"
    base._position_state = {"SUI-USDT-SWAP": {
        "direction": "short", "entry_price": 0.5826, "current_quantity": 209.0,
        "status": "open", "trace_id": "evt-mxwto2iy-00066",
    }}
    base._last_signal_time = {}
    base._last_exit_time = {}
    base.redis_cache = _Redis()
    base._get_leverage = lambda symbol: 20
    base._publish_exit_signal("SUI-USDT-SWAP", "short", 0.5822, 209.0,
                              reason="dynamic_stagnation_exit")
    assert len(base.redis_cache.sent) == 1
    payload = base.redis_cache.sent[0]["data"]
    assert payload["signal_type"] == "high_leverage_scalp_dynamic_stagnation_exit"
    assert payload["direction"] == "long"       # short→long：平空动作
    assert payload["reduce_only"] is True and payload["close_position"] is True
    assert payload["trace_id"] == "evt-mxwto2iy-00066"
    # 旧代码在这行返回 False 并记录 Signal conflict，真仓仍在但策略已误删本地状态。
    assert asyncio.run(_processor("short")._check_signal_conflict(payload)) is True
