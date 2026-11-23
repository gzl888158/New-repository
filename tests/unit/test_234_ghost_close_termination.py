"""#234: 幽灵平仓终止态测试 — 执行器拒绝事件反馈 + 策略强制清理

验证修复：
1. TrendLifecycleMixin._monitor_loop 无条件按 sync_interval 同步（移除超限守卫）
2. TrendStrategyBase._sync_positions_with_exchange 读 close_reject_events.jsonl
3. 连续 3 次平仓拒绝后，策略强制清理 _position_state 中的幽灵仓
"""
import asyncio
import json
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from strategies.donchian_breakout_strategy import DonchianBreakoutStrategy


def make_config(**overrides):
    cfg = {
        "strategies": {
            "donchian_breakout": {
                "enabled": True,
                "timeframe": "15m",
                "donchian_period": 20,
                "atr_sl_multiplier": 2.0,
                "atr_tp_multiplier": 3.0,
                "atr_pct_threshold": 0.005,
                "min_signal_quality": 0.3,
                "leverage": 10,
                "max_concurrent_positions": 5,
                "capital_allocation": 0.3,
                "symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
                "loop_interval_seconds": 15,
                "max_stop_loss_pct": 0.05,
                "take_profit_pct": 0.1,
            },
        },
        "trading": {"min_hold_minutes": 5},
    }
    cfg["strategies"]["donchian_breakout"].update(overrides)
    return cfg


class TestConsumeCloseRejectEvents:
    """测试 _consume_close_reject_events 方法读取拒绝事件文件"""

    def test_returns_empty_when_file_missing(self):
        """文件不存在时返回空集合"""
        strategy = DonchianBreakoutStrategy(make_config(), MagicMock(), MagicMock())
        with patch("pathlib.Path.exists", return_value=False):
            result = strategy._consume_close_reject_events(threshold=3)
            assert result == set()

    def test_returns_symbols_with_threshold_rejections(self):
        """返回拒绝次数 >= threshold 的 symbol 集合"""
        strategy = DonchianBreakoutStrategy(make_config(), MagicMock(), MagicMock())
        strategy._strategy_name = "donchian_breakout"
        
        events = [
            {"symbol": "ETH-USDT-SWAP", "strategy": "donchian_breakout", "ts": "2026-11-23T10:00:00"},
            {"symbol": "ETH-USDT-SWAP", "strategy": "donchian_breakout", "ts": "2026-11-23T11:00:00"},
            {"symbol": "ETH-USDT-SWAP", "strategy": "donchian_breakout", "ts": "2026-11-23T12:00:00"},
            {"symbol": "BTC-USDT-SWAP", "strategy": "donchian_breakout", "ts": "2026-11-23T10:00:00"},
            {"symbol": "BTC-USDT-SWAP", "strategy": "donchian_breakout", "ts": "2026-11-23T11:00:00"},
        ]
        
        with tempfile.TemporaryDirectory() as tmpdir:
            event_file = Path(tmpdir) / "close_reject_events.jsonl"
            with open(event_file, "w", encoding="utf-8") as f:
                for event in events:
                    f.write(json.dumps(event) + "\n")
            
            # 临时修改 data 目录
            original_cwd = Path.cwd()
            try:
                import os
                os.chdir(tmpdir)
                Path("data").mkdir(exist_ok=True)
                import shutil
                shutil.copy(event_file, Path("data") / "close_reject_events.jsonl")
                
                result = strategy._consume_close_reject_events(threshold=3)
                assert result == {"ETH-USDT-SWAP"}
            finally:
                os.chdir(original_cwd)

    def test_truncates_file_after_read(self):
        """读取后截断文件，避免重复计数"""
        strategy = DonchianBreakoutStrategy(make_config(), MagicMock(), MagicMock())
        strategy._strategy_name = "donchian_breakout"
        
        events = [
            {"symbol": "ETH-USDT-SWAP", "strategy": "donchian_breakout", "ts": "2026-11-23T10:00:00"},
        ]
        
        with tempfile.TemporaryDirectory() as tmpdir:
            event_file = Path(tmpdir) / "close_reject_events.jsonl"
            with open(event_file, "w", encoding="utf-8") as f:
                for event in events:
                    f.write(json.dumps(event) + "\n")
            
            original_cwd = Path.cwd()
            try:
                import os
                os.chdir(tmpdir)
                Path("data").mkdir(exist_ok=True)
                import shutil
                shutil.copy(event_file, Path("data") / "close_reject_events.jsonl")
                
                result = strategy._consume_close_reject_events(threshold=1)
                
                # 验证文件被截断
                truncated_content = (Path("data") / "close_reject_events.jsonl").read_text(encoding="utf-8")
                assert truncated_content == ""
            finally:
                os.chdir(original_cwd)


class TestSyncWithForceRemove:
    """测试 _sync_positions_with_exchange 结合拒绝事件的强制清理"""

    @pytest.mark.asyncio
    async def test_sync_removes_force_rejected_positions(self):
        """同步时强制清理连续拒绝的幽灵仓"""
        strategy = DonchianBreakoutStrategy(make_config(), MagicMock(), MagicMock())
        strategy._strategy_name = "donchian_breakout"
        strategy._position_state = {
            "ETH-USDT-SWAP": {"status": "open", "entry_time": datetime.now()},
            "BTC-USDT-SWAP": {"status": "open", "entry_time": datetime.now()},
        }
        
        # 模拟交易所返回两个持仓
        exchange_positions = [
            {"instId": "ETH-USDT-SWAP", "pos": "1"},
            {"instId": "BTC-USDT-SWAP", "pos": "1"},
        ]
        strategy.okx_client = MagicMock()
        strategy.okx_client.get_positions_async = AsyncMock(return_value=exchange_positions)
        
        # 模拟 ETH 被连续拒绝 3 次
        with patch.object(strategy, "_consume_close_reject_events", return_value={"ETH-USDT-SWAP"}):
            await strategy._sync_positions_with_exchange()
        
        # ETH 被强制清理，BTC 保留
        assert "ETH-USDT-SWAP" not in strategy._position_state
        assert "BTC-USDT-SWAP" in strategy._position_state


class TestExecutorWritesRejectEvents:
    """测试执行器写入平仓拒绝事件"""

    def test_record_close_reject_event_writes_jsonl(self):
        """执行器拒绝平仓时写入 JSONL 事件"""
        from execution.order_executor._dependency_setup import DependencySetupMixin
        
        executor = MagicMock(spec=DependencySetupMixin)
        executor._record_close_reject_event = DependencySetupMixin._record_close_reject_event
        
        with tempfile.TemporaryDirectory() as tmpdir:
            original_cwd = Path.cwd()
            try:
                import os
                os.chdir(tmpdir)
                
                executor._record_close_reject_event(
                    executor, "ETH-USDT-SWAP", "donchian_breakout", "close_signal"
                )
                
                # 验证文件被写入
                event_file = Path("data") / "close_reject_events.jsonl"
                assert event_file.exists()
                lines = event_file.read_text(encoding="utf-8").strip().splitlines()
                assert len(lines) == 1
                event = json.loads(lines[0])
                assert event["symbol"] == "ETH-USDT-SWAP"
                assert event["strategy"] == "donchian_breakout"
                assert "ts" in event
            finally:
                os.chdir(original_cwd)
