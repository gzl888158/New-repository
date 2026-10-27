"""自适应策略 + 自主激进开单深化测试。

覆盖：
- P0: 空 strategy_name 持仓不占用 co-hold 槽位
- P1: 网格重建频率限制（窗口内最多 N 次）
- P1: 自适应 TP/SL 波动冲击旁路（SL 突增 >1.5x 跳过 EMA 平滑）
"""

import time
from unittest.mock import Mock

import pytest


# ═══════════════════════════════════════════════════════
# P0: 空 strategy_name 不占用 co-hold
# ═══════════════════════════════════════════════════════

class TestCoHoldOrphanSkip:
    def test_blank_strategy_name_not_counted(self):
        """空 strategy_name 的孤儿持仓不计入 co-hold 计数。"""
        from core.position_manager import PositionManager, PositionSide

        pm = PositionManager.__new__(PositionManager)
        pm._max_co_hold_strategies = 3

        orphan = Mock()
        orphan.side = PositionSide.LONG
        orphan.strategy_name = ""

        grid_pos = Mock()
        grid_pos.side = PositionSide.LONG
        grid_pos.strategy_name = "grid"

        pm._positions = {"orphan-1": orphan, "grid-1": grid_pos}
        pm._positions_by_symbol = {"BTC-USDT-SWAP": ["orphan-1", "grid-1"]}

        allowed, reason = pm.would_create_cross_strategy_duplicate(
            "BTC-USDT-SWAP", "long", "trend"
        )
        assert allowed is True
        assert reason == ""

    def test_real_strategies_still_counted(self):
        """有 strategy_name 的持仓正常计入 co-hold。"""
        from core.position_manager import PositionManager, PositionSide

        pm = PositionManager.__new__(PositionManager)
        pm._max_co_hold_strategies = 2

        grid_pos = Mock()
        grid_pos.side = PositionSide.LONG
        grid_pos.strategy_name = "grid"

        trend_pos = Mock()
        trend_pos.side = PositionSide.LONG
        trend_pos.strategy_name = "trend"

        pm._positions = {"grid-1": grid_pos, "trend-1": trend_pos}
        pm._positions_by_symbol = {"BTC-USDT-SWAP": ["grid-1", "trend-1"]}

        allowed, reason = pm.would_create_cross_strategy_duplicate(
            "BTC-USDT-SWAP", "long", "scalping"
        )
        assert allowed is False
        assert "co-hold limit" in reason

    def test_orphan_plus_max_real_strategies_blocked(self):
        """孤儿 + 达到上限的真实策略 → 阻断（孤儿不计，但真实策略已满）。"""
        from core.position_manager import PositionManager, PositionSide

        pm = PositionManager.__new__(PositionManager)
        pm._max_co_hold_strategies = 2

        orphan = Mock()
        orphan.side = PositionSide.LONG
        orphan.strategy_name = ""

        grid_pos = Mock()
        grid_pos.side = PositionSide.LONG
        grid_pos.strategy_name = "grid"

        trend_pos = Mock()
        trend_pos.side = PositionSide.LONG
        trend_pos.strategy_name = "trend"

        pm._positions = {"orphan": orphan, "grid-1": grid_pos, "trend-1": trend_pos}
        pm._positions_by_symbol = {"BTC-USDT-SWAP": ["orphan", "grid-1", "trend-1"]}

        allowed, reason = pm.would_create_cross_strategy_duplicate(
            "BTC-USDT-SWAP", "long", "scalping"
        )
        assert allowed is False


# ═══════════════════════════════════════════════════════
# P1: 网格重建频率限制
# ═══════════════════════════════════════════════════════

class TestGridRebuildRateLimit:
    def test_rate_limit_allows_under_cap(self):
        """窗口内重建次数未达上限 → 允许。"""
        from strategies.grid_strategy import GridStrategy

        gs = GridStrategy.__new__(GridStrategy)
        gs._grid_rebuild_history = {}
        gs._grid_rebuild_max_per_window = 3
        gs._grid_rebuild_window_seconds = 600

        assert gs._check_rebuild_rate_limit("BTC-USDT-SWAP") is True

    def test_rate_limit_blocks_at_cap(self):
        """窗口内重建次数达到上限 → 阻断。"""
        from strategies.grid_strategy import GridStrategy

        gs = GridStrategy.__new__(GridStrategy)
        now = time.time()
        gs._grid_rebuild_history = {
            "BTC-USDT-SWAP": [now - 60, now - 120, now - 180]
        }
        gs._grid_rebuild_max_per_window = 3
        gs._grid_rebuild_window_seconds = 600

        assert gs._check_rebuild_rate_limit("BTC-USDT-SWAP") is False

    def test_rate_limit_old_entries_pruned(self):
        """超出窗口的旧记录被清理，不占用配额。"""
        from strategies.grid_strategy import GridStrategy

        gs = GridStrategy.__new__(GridStrategy)
        now = time.time()
        gs._grid_rebuild_history = {
            "BTC-USDT-SWAP": [now - 700, now - 800, now - 10]
        }
        gs._grid_rebuild_max_per_window = 3
        gs._grid_rebuild_window_seconds = 600

        assert gs._check_rebuild_rate_limit("BTC-USDT-SWAP") is True
        assert len(gs._grid_rebuild_history["BTC-USDT-SWAP"]) == 1

    def test_record_rebuild_appends_timestamp(self):
        """_record_rebuild 追加时间戳。"""
        from strategies.grid_strategy import GridStrategy

        gs = GridStrategy.__new__(GridStrategy)
        gs._grid_rebuild_history = {}

        gs._record_rebuild("ETH-USDT-SWAP")
        assert len(gs._grid_rebuild_history["ETH-USDT-SWAP"]) == 1

        gs._record_rebuild("ETH-USDT-SWAP")
        assert len(gs._grid_rebuild_history["ETH-USDT-SWAP"]) == 2


# ═══════════════════════════════════════════════════════
# P1: 自适应 TP/SL 波动冲击旁路
# ═══════════════════════════════════════════════════════

class TestAdaptiveTpSlShockBypass:
    def test_normal_smoothing_applied(self):
        """正常波动 → EMA 平滑生效。"""
        from core.adaptive_tp_sl_engine import AdaptiveTpSlEngine

        engine = AdaptiveTpSlEngine.__new__(AdaptiveTpSlEngine)
        engine._smoothed = {"BTC:long": {"sl_pct": 0.02, "tp_pct": 0.06}}
        engine._smoothing_alpha = 0.5
        engine._save_state = Mock()

        sl, tp, smoothed = engine._apply_smoothing("BTC", "long", 0.025, 0.07)
        assert smoothed is True
        assert sl == pytest.approx(0.5 * 0.025 + 0.5 * 0.02)
        assert tp == pytest.approx(0.5 * 0.07 + 0.5 * 0.06)

    def test_shock_bypasses_smoothing(self):
        """SL 突增 >1.5x → 跳过平滑，直接采用原始值。"""
        from core.adaptive_tp_sl_engine import AdaptiveTpSlEngine

        engine = AdaptiveTpSlEngine.__new__(AdaptiveTpSlEngine)
        engine._smoothed = {"BTC:long": {"sl_pct": 0.02, "tp_pct": 0.06}}
        engine._smoothing_alpha = 0.5
        engine._save_state = Mock()

        sl, tp, smoothed = engine._apply_smoothing("BTC", "long", 0.035, 0.10)
        assert smoothed is False
        assert sl == 0.035
        assert tp == 0.10

    def test_first_call_no_smoothing(self):
        """首次调用无历史 → 直接采用原始值。"""
        from core.adaptive_tp_sl_engine import AdaptiveTpSlEngine

        engine = AdaptiveTpSlEngine.__new__(AdaptiveTpSlEngine)
        engine._smoothed = {}
        engine._smoothing_alpha = 0.5
        engine._save_state = Mock()

        sl, tp, smoothed = engine._apply_smoothing("BTC", "long", 0.02, 0.06)
        assert smoothed is False
        assert sl == 0.02
        assert tp == 0.06
