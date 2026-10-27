"""
LogPersistenceManager 单元测试
覆盖日志持久化管理器的核心功能：多类型日志、异步批量写入、SQLite 存储、查询 API、清理
"""
import asyncio
import json
import os
import sqlite3
import tempfile
import time
from unittest.mock import Mock, patch

import pytest

from monitoring.log_persistence import (
    LogType,
    LogLevel,
    LogPersistenceManager,
)


class TestLogType:
    """LogType 枚举测试"""

    def test_enum_values(self):
        """枚举值"""
        assert LogType.MARKET.value == "market"
        assert LogType.SIGNAL.value == "signal"
        assert LogType.ORDER.value == "order"
        assert LogType.RISK.value == "risk"
        assert LogType.ERROR.value == "error"
        assert LogType.SYSTEM.value == "system"
        assert LogType.POSITION.value == "position"
        assert LogType.PNL.value == "pnl"


class TestLogLevel:
    """LogLevel 枚举测试"""

    def test_enum_values(self):
        """枚举值"""
        assert LogLevel.DEBUG.value == "debug"
        assert LogLevel.INFO.value == "info"
        assert LogLevel.WARNING.value == "warning"
        assert LogLevel.ERROR.value == "error"
        assert LogLevel.CRITICAL.value == "critical"


class TestLogPersistenceManagerInit:
    """LogPersistenceManager 初始化测试"""

    def test_default_init(self):
        """默认初始化"""
        with tempfile.TemporaryDirectory() as tmpdir:
            config = {
                "monitoring": {
                    "log_persistence": {
                        "enabled": True,
                        "db_path": os.path.join(tmpdir, "test.db"),
                        "log_dir": tmpdir,
                        "retention_days": 30,
                        "batch_size": 50,
                        "flush_interval_seconds": 5,
                    }
                }
            }
            manager = LogPersistenceManager(config)
            assert manager._enabled is True
            assert manager._retention_days == 30
            assert manager._batch_size == 50
            assert manager._flush_interval == 5
            assert len(manager._buffers) == 8

    def test_init_disabled(self):
        """初始化（禁用）"""
        with tempfile.TemporaryDirectory() as tmpdir:
            config = {
                "monitoring": {
                    "log_persistence": {
                        "enabled": False,
                        "db_path": os.path.join(tmpdir, "test.db"),
                        "log_dir": tmpdir,
                    }
                }
            }
            manager = LogPersistenceManager(config)
            assert manager._enabled is False


class TestLogPersistenceManagerLogging:
    """LogPersistenceManager 日志记录测试"""

    @pytest.fixture
    def manager(self):
        """创建管理器"""
        tmpdir = tempfile.mkdtemp()
        config = {
            "monitoring": {
                "log_persistence": {
                    "enabled": True,
                    "db_path": os.path.join(tmpdir, "test.db"),
                    "log_dir": tmpdir,
                    "retention_days": 30,
                    "batch_size": 50,
                    "flush_interval_seconds": 5,
                }
            }
        }
        return LogPersistenceManager(config)

    def test_log_market(self, manager):
        """记录行情日志"""
        manager.log_market("BTC-USDT", "tick", price=50000.0, volume=1.5)
        assert manager._stats["total_logged"] == 1
        assert manager._stats["by_type"]["market"] == 1
        assert len(manager._buffers["market"]) == 1

    def test_log_signal(self, manager):
        """记录信号日志"""
        manager.log_signal("BTC-USDT", "grid", "entry", "long", price=50000.0, quality=0.85)
        assert manager._stats["total_logged"] == 1
        assert manager._stats["by_type"]["signal"] == 1

    def test_log_order(self, manager):
        """记录下单日志"""
        manager.log_order("BTC-USDT", order_id="123", side="buy", price=50000.0, quantity=0.1)
        assert manager._stats["total_logged"] == 1
        assert manager._stats["by_type"]["order"] == 1

    def test_log_risk(self, manager):
        """记录风控日志"""
        manager.log_risk("DRAWDOWN", "HIGH", "STOP", "Drawdown exceeded", symbol="BTC-USDT")
        assert manager._stats["total_logged"] == 1
        assert manager._stats["by_type"]["risk"] == 1

    def test_log_error(self, manager):
        """记录报错日志"""
        manager.log_error("order_executor", "APIError", "Request failed", severity="error")
        assert manager._stats["total_logged"] == 1
        assert manager._stats["by_type"]["error"] == 1

    def test_log_system(self, manager):
        """记录系统日志"""
        manager.log_system("scheduler", "startup", "System started", level="info")
        assert manager._stats["total_logged"] == 1
        assert manager._stats["by_type"]["system"] == 1

    def test_log_position(self, manager):
        """记录持仓日志"""
        manager.log_position("BTC-USDT", "long", old_qty=0, new_qty=0.1, pnl=100.0)
        assert manager._stats["total_logged"] == 1
        assert manager._stats["by_type"]["position"] == 1

    def test_log_pnl(self, manager):
        """记录盈亏日志"""
        manager.log_pnl("BTC-USDT", "grid", realized_pnl=100.0, unrealized_pnl=50.0)
        assert manager._stats["total_logged"] == 1
        assert manager._stats["by_type"]["pnl"] == 1

    def test_log_disabled(self, manager):
        """日志（禁用）"""
        manager._enabled = False
        manager.log_market("BTC-USDT", "tick")
        assert manager._stats["total_logged"] == 0


class TestLogPersistenceManagerFlush:
    """LogPersistenceManager 刷新测试"""

    @pytest.fixture
    def manager(self):
        """创建管理器"""
        tmpdir = tempfile.mkdtemp()
        config = {
            "monitoring": {
                "log_persistence": {
                    "enabled": True,
                    "db_path": os.path.join(tmpdir, "test.db"),
                    "log_dir": tmpdir,
                    "retention_days": 30,
                    "batch_size": 50,
                    "flush_interval_seconds": 5,
                }
            }
        }
        return LogPersistenceManager(config)

    @pytest.mark.asyncio
    async def test_flush_all_empty(self, manager):
        """刷新所有（空）"""
        await manager._flush_all()
        assert manager._stats["buffer_size"] == 0

    @pytest.mark.asyncio
    async def test_flush_all_with_data(self, manager):
        """刷新所有（有数据）"""
        manager.log_market("BTC-USDT", "tick", price=50000.0)
        manager.log_signal("BTC-USDT", "grid", "entry")
        await manager._flush_all()
        assert manager._stats["buffer_size"] == 0
        assert manager._stats["total_persisted"] == 2

    @pytest.mark.asyncio
    async def test_start_stop(self, manager):
        """启动和停止"""
        await manager.start()
        assert manager._running is True
        await manager.stop()
        assert manager._running is False


class TestLogPersistenceManagerQuery:
    """LogPersistenceManager 查询测试"""

    @pytest.fixture
    def manager(self):
        """创建管理器"""
        tmpdir = tempfile.mkdtemp()
        config = {
            "monitoring": {
                "log_persistence": {
                    "enabled": True,
                    "db_path": os.path.join(tmpdir, "test.db"),
                    "log_dir": tmpdir,
                    "retention_days": 30,
                    "batch_size": 50,
                    "flush_interval_seconds": 5,
                }
            }
        }
        return LogPersistenceManager(config)

    @pytest.mark.asyncio
    async def test_query_logs_empty(self, manager):
        """查询日志（空）"""
        logs = manager.query_logs(LogType.MARKET)
        assert logs == []

    @pytest.mark.asyncio
    async def test_query_logs_with_data(self, manager):
        """查询日志（有数据）"""
        manager.log_market("BTC-USDT", "tick", price=50000.0)
        manager.log_market("ETH-USDT", "tick", price=3000.0)
        await manager._flush_all()
        logs = manager.query_logs(LogType.MARKET)
        assert len(logs) == 2

    @pytest.mark.asyncio
    async def test_query_logs_with_symbol_filter(self, manager):
        """查询日志（symbol 过滤）"""
        manager.log_market("BTC-USDT", "tick", price=50000.0)
        manager.log_market("ETH-USDT", "tick", price=3000.0)
        await manager._flush_all()
        logs = manager.query_logs(LogType.MARKET, symbol="BTC-USDT")
        assert len(logs) == 1
        assert logs[0]["symbol"] == "BTC-USDT"

    @pytest.mark.asyncio
    async def test_query_logs_with_time_filter(self, manager):
        """查询日志（时间过滤）"""
        manager.log_market("BTC-USDT", "tick", price=50000.0)
        await manager._flush_all()
        start_time = time.time() - 10
        end_time = time.time() + 10
        logs = manager.query_logs(LogType.MARKET, start_time=start_time, end_time=end_time)
        assert len(logs) == 1

    @pytest.mark.asyncio
    async def test_query_logs_with_limit(self, manager):
        """查询日志（限制数量）"""
        for i in range(10):
            manager.log_market("BTC-USDT", "tick", price=50000.0 + i)
        await manager._flush_all()
        logs = manager.query_logs(LogType.MARKET, limit=5)
        assert len(logs) == 5


class TestLogPersistenceManagerStats:
    """LogPersistenceManager 统计测试"""

    @pytest.fixture
    def manager(self):
        """创建管理器"""
        tmpdir = tempfile.mkdtemp()
        config = {
            "monitoring": {
                "log_persistence": {
                    "enabled": True,
                    "db_path": os.path.join(tmpdir, "test.db"),
                    "log_dir": tmpdir,
                    "retention_days": 30,
                    "batch_size": 50,
                    "flush_interval_seconds": 5,
                }
            }
        }
        return LogPersistenceManager(config)

    def test_get_stats(self, manager):
        """获取统计"""
        manager.log_market("BTC-USDT", "tick")
        stats = manager.get_stats()
        assert stats["enabled"] is True
        assert stats["retention_days"] == 30
        assert stats["total_logged"] == 1
        assert stats["by_type"]["market"] == 1


class TestLogPersistenceManagerCleanup:
    """LogPersistenceManager 清理测试"""

    @pytest.fixture
    def manager(self):
        """创建管理器"""
        tmpdir = tempfile.mkdtemp()
        config = {
            "monitoring": {
                "log_persistence": {
                    "enabled": True,
                    "db_path": os.path.join(tmpdir, "test.db"),
                    "log_dir": tmpdir,
                    "retention_days": 1,
                    "batch_size": 50,
                    "flush_interval_seconds": 5,
                }
            }
        }
        return LogPersistenceManager(config)

    @pytest.mark.asyncio
    async def test_cleanup_old_logs(self, manager):
        """清理过期日志"""
        # 插入旧日志
        conn = sqlite3.connect(manager._db_path)
        cursor = conn.cursor()
        old_time = time.time() - 2 * 86400  # 2 天前
        cursor.execute(
            "INSERT INTO market_logs (timestamp, symbol, event_type, created_at) VALUES (?, ?, ?, ?)",
            (old_time, "BTC-USDT", "tick", old_time)
        )
        conn.commit()
        conn.close()
        
        await manager.cleanup_old_logs()
        
        # 验证已清理
        logs = manager.query_logs(LogType.MARKET)
        assert len(logs) == 0


class TestLogPersistenceManagerFileBackup:
    """LogPersistenceManager 文件备份测试"""

    @pytest.fixture
    def manager(self):
        """创建管理器"""
        tmpdir = tempfile.mkdtemp()
        config = {
            "monitoring": {
                "log_persistence": {
                    "enabled": True,
                    "db_path": os.path.join(tmpdir, "test.db"),
                    "log_dir": tmpdir,
                    "retention_days": 30,
                    "batch_size": 50,
                    "flush_interval_seconds": 5,
                }
            }
        }
        return LogPersistenceManager(config)

    @pytest.mark.asyncio
    async def test_write_file_backup(self, manager):
        """写入文件备份"""
        manager.log_market("BTC-USDT", "tick", price=50000.0)
        await manager._flush_all()
        
        today = time.strftime("%Y%m%d")
        filepath = os.path.join(manager._log_dir, f"market_{today}.log")
        assert os.path.exists(filepath)
        
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read()
            assert "BTC-USDT" in content
            assert "50000" in content
