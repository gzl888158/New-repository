# -*- coding: utf-8 -*-
"""参数写入止血回归测试（项 3）：
- 值未变不写：目标值==当前值时 hot_reload 短路，不产快照/不开验证/不通知实例
- (strategy,param) 冷却：冷却窗内同参数二次写入被拒；回滚动作不受限
- 回滚 key 带 version：验证上下文按 name@vN 共存（guard 侧测试见
  test_parameter_rollback_guard.py，这里验证 manager 端到端键格式）
"""
import pytest

from unittest.mock import AsyncMock

from core.strategy_manager import StrategyManager, _param_value_equal


def _make_manager(leverage: float = 1.0, cooldown: float = 300.0) -> StrategyManager:
    mgr = StrategyManager({
        "strategies": {"grid": {"leverage": leverage, "enabled": True}},
        "strategy_manager": {"parameter_validation": {"param_cooldown_seconds": cooldown}},
    })
    instance = AsyncMock()  # update_config 为异步方法
    mgr._strategy_instances["grid"] = instance
    return mgr, instance


# ============================================================
# _param_value_equal
# ============================================================

def test_param_value_equal_numeric_tolerance():
    assert _param_value_equal(1.0, 1) is True
    assert _param_value_equal("1.0", 1.0) is True
    assert _param_value_equal(1.0, 1.0 + 1e-12) is True
    assert _param_value_equal(1.0, 2.0) is False


def test_param_value_equal_non_numeric_fallback():
    assert _param_value_equal("abc", "abc") is True
    assert _param_value_equal("abc", "abd") is False
    assert _param_value_equal(None, 1.0) is False


# ============================================================
# 闸门 1：值未变不写
# ============================================================

@pytest.mark.asyncio
async def test_unchanged_value_short_circuits():
    mgr, instance = _make_manager(leverage=1.0)
    ok = await mgr.hot_reload_config("grid", {"leverage": 1.0}, reason="agi_param_adaptation")
    assert ok is True
    instance.update_config.assert_not_called()
    assert mgr.get_config_versions("grid") == []      # 不产快照
    assert mgr._param_guard.pending_count() == 0      # 不开验证（不重置验证窗）
    assert mgr._param_write_ts == {}                  # 不消耗冷却


@pytest.mark.asyncio
async def test_changed_value_writes_and_starts_validation():
    mgr, instance = _make_manager(leverage=1.0)
    ok = await mgr.hot_reload_config("grid", {"leverage": 2.0}, reason="agi_param_adaptation")
    assert ok is True
    instance.update_config.assert_awaited_once_with({"leverage": 2.0})
    assert mgr.config["strategies"]["grid"]["leverage"] == 2.0
    assert len(mgr.get_config_versions("grid")) == 1
    # 回滚 key 带 version：快照 v1（变更前）→ pending 键 grid@v1
    assert "grid@v1" in mgr._param_guard.get_pending()


# ============================================================
# 闸门 2：(strategy,param) 冷却
# ============================================================

@pytest.mark.asyncio
async def test_cooldown_rejects_second_write_within_window():
    mgr, instance = _make_manager(leverage=1.0)
    assert await mgr.hot_reload_config("grid", {"leverage": 2.0}) is True
    ok = await mgr.hot_reload_config("grid", {"leverage": 3.0}, reason="agi_param_adaptation")
    assert ok is False
    assert mgr.config["strategies"]["grid"]["leverage"] == 2.0  # 未覆盖
    assert instance.update_config.await_count == 1


@pytest.mark.asyncio
async def test_cooldown_per_param_isolated():
    mgr, instance = _make_manager(leverage=1.0)
    assert await mgr.hot_reload_config("grid", {"leverage": 2.0}) is True
    # 同策略不同参数不受 leverage 冷却影响
    assert await mgr.hot_reload_config("grid", {"grid_spacing_min": 0.003}) is True


@pytest.mark.asyncio
async def test_cooldown_zero_allows_rapid_writes():
    mgr, _ = _make_manager(leverage=1.0, cooldown=0.0)
    assert await mgr.hot_reload_config("grid", {"leverage": 2.0}) is True
    assert await mgr.hot_reload_config("grid", {"leverage": 3.0}) is True


@pytest.mark.asyncio
async def test_rollback_bypasses_cooldown():
    mgr, _ = _make_manager(leverage=1.0)
    assert await mgr.hot_reload_config("grid", {"leverage": 2.0}) is True
    # 冷却窗内执行回滚（trigger_validation=False）：必须放行
    ok = await mgr.rollback_config("grid", target_version=1)
    assert ok is True
    assert mgr.config["strategies"]["grid"]["leverage"] == 1.0
    # 回滚自身不再开启新验证
    assert mgr._param_guard.pending_count() == 1  # 仅首次写入开启的那一个
