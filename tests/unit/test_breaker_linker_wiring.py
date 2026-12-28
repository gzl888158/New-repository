"""P1-① 熔断写路径统一：CircuitBreakerLinker 全量接线测试。

覆盖：
- GlobalRiskControl._check_circuit_breakers 触发时真实 await linker（修复缺 await 假接线）
- EmergencyCircuitBreaker(L5) 触发/恢复写入 linker（同步上下文桥接 async）
- BlackSwanProtection 熔断触发/恢复写入 linker
- CircuitBreakerLinker 状态监听器分发（激活 DecisionValidator 熔断校验）
- RecoveryHandler 升级动作依赖的 trigger() 别名存在
"""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import MagicMock, AsyncMock

import pytest

from services.strategy_coordinator import CircuitBreakerLinker
from core.risk_gate import EmergencyCircuitBreaker
from risk.black_swan_protection import BlackSwanProtection, SwanEvent
from risk.global_risk import GlobalRiskControl


@pytest.fixture(autouse=True)
def _tmp_risk_journals(tmp_path, monkeypatch):
    """暂停/手动台账落 tmp，不写实盘 data/pause_journal.jsonl。"""
    import risk.global_risk as _gr_mod
    monkeypatch.setattr(_gr_mod, "PAUSE_JOURNAL_PATH", str(tmp_path / "pause_journal.jsonl"))
    monkeypatch.setattr(_gr_mod, "RISK_CONTROL_JOURNAL_PATH", str(tmp_path / "risk_control_journal.jsonl"))


def _grc_config():
    return {
        "trading": {
            "max_drawdown": 0.25,
            "daily_max_loss": 0.04,
            "hourly_max_loss": 0.02,
            "max_consecutive_losses": 3,
        },
        "risk": {
            "margin_call_threshold": 0.8,
            "margin_warning_threshold": 0.6,
            "position_loss_threshold": 0.05,
            "full_close_threshold": 0.1,
            "circuit_breakers": {
                "btc_movement_threshold": 0.03,
                "btc_movement_window": 300,
                "liquidation_volume_threshold": 1000,
                "liquidation_window": 60,
                "api_timeout": 10,
                "network_timeout": 30,
            },
            "black_swan": {},
        },
        "sqlite": {"db_path": ":memory:"},
    }


def _mk_grc():
    okx = MagicMock()
    okx.get_account_info.return_value = None
    return GlobalRiskControl(_grc_config(), redis_cache=MagicMock(), okx_client=okx)


def _mk_linker():
    return CircuitBreakerLinker({}, coordinator=None)


# ──────────────────────────────────────────────
# 1. GlobalRiskControl → linker（缺 await 假接线修复）
# ──────────────────────────────────────────────

def test_global_risk_breaker_notification_reaches_linker():
    """熔断触发后 linker 状态真实变化（缺 await 时协程不执行，状态不变）。"""
    grc = _mk_grc()
    linker = _mk_linker()
    grc.set_breaker_linker(linker)

    async def _run():
        grc._circuit_breakers = MagicMock()
        grc._circuit_breakers.check_all = AsyncMock(
            return_value={"triggered": True, "severity": "major", "name": "rapid_drawdown"}
        )
        grc._reduce_all_positions = AsyncMock()  # 隔离减仓副作用
        await grc._check_circuit_breakers()

    asyncio.run(_run())
    assert grc._is_paused is True
    # major → level=3 → global_blocked
    assert linker._breaker_level == 3
    assert linker._global_blocked is True


def test_global_risk_breaker_recovery_resets_linker():
    """熔断恢复后 linker 状态被清空（统一走 linker.reset）。"""
    grc = _mk_grc()
    linker = _mk_linker()
    grc.set_breaker_linker(linker)

    async def _run():
        # 先触发（minor 级别，60 秒恢复阈值，2 次确认）
        grc._circuit_breakers = MagicMock()
        grc._circuit_breakers.check_all = AsyncMock(
            return_value={"triggered": True, "severity": "minor", "name": "btc_move"}
        )
        await grc._check_circuit_breakers()
        assert linker._breaker_level == 1

        # 模拟暂停已超恢复阈值
        grc._pause_time = datetime.now() - timedelta(seconds=120)
        grc._circuit_breakers.check_all = AsyncMock(
            return_value={"triggered": False}
        )
        await grc._check_circuit_breakers()  # 第 1 次确认
        await grc._check_circuit_breakers()  # 第 2 次确认 → 恢复
        return

    asyncio.run(_run())
    assert grc._is_paused is False
    assert linker._breaker_level == 0
    assert linker._global_blocked is False


# ──────────────────────────────────────────────
# 2. EmergencyCircuitBreaker(L5) → linker
# ──────────────────────────────────────────────

def test_l5_trigger_writes_to_linker():
    """L5 触发（同步上下文）经桥接写入 linker：level=4 + 全局阻断。"""
    l5 = EmergencyCircuitBreaker({})
    linker = _mk_linker()
    l5.set_breaker_linker(linker)

    async def _run():
        l5._trigger_emergency("flash_crash", "test crash")
        await asyncio.sleep(0)  # 让 create_task 调度的协程执行

    asyncio.run(_run())
    assert l5.is_triggered() is True
    assert linker._breaker_level == 4
    assert linker._global_blocked is True


def test_l5_reset_clears_linker():
    """L5 手动解除后 linker 阻断状态同步清空。"""
    l5 = EmergencyCircuitBreaker({})
    linker = _mk_linker()
    l5.set_breaker_linker(linker)

    async def _run():
        l5._trigger_emergency("flash_crash", "test crash")
        await asyncio.sleep(0)
        assert linker._global_blocked is True
        l5.reset()
        await asyncio.sleep(0)

    asyncio.run(_run())
    assert l5.is_triggered() is False
    assert linker._breaker_level == 0
    assert linker._global_blocked is False


def test_l5_without_event_loop_degrades_gracefully():
    """无运行中事件循环时 L5 触发不抛异常（降级仅记日志，熔断本身照常）。"""
    l5 = EmergencyCircuitBreaker({})
    linker = _mk_linker()
    l5.set_breaker_linker(linker)
    # 同步上下文直接触发（无 running loop）
    l5._trigger_emergency("manual", "sync context")
    assert l5.is_triggered() is True  # 熔断本身生效
    assert linker._breaker_level == 0  # linker 未写入（降级），但不异常


def test_l5_trigger_alias_for_recovery_handler():
    """RecoveryHandler 升级动作调用的 trigger() 别名存在且等价 manual_trigger。"""
    l5 = EmergencyCircuitBreaker({})
    assert hasattr(l5, "trigger")
    l5.trigger("recovery escalation")
    assert l5.is_triggered() is True
    assert "recovery escalation" in l5._emergency_reason


# ──────────────────────────────────────────────
# 3. BlackSwanProtection → linker
# ──────────────────────────────────────────────

def _swan_event(severity="critical"):
    return SwanEvent(
        event_type="flash_crash",
        severity=severity,
        symbol="BTC-USDT-SWAP",
        trigger_price=50000.0,
        change_percent=-0.05,
        timestamp=datetime.now(),
        description="test flash crash",
    )


def test_black_swan_trigger_writes_to_linker():
    swan = BlackSwanProtection({"risk": {"black_swan": {}}}, okx_client=MagicMock())
    linker = _mk_linker()
    swan.set_breaker_linker(linker)

    asyncio.run(swan._trigger_circuit_breaker(_swan_event()))
    assert swan.is_circuit_broken() is True
    assert linker._breaker_level == 3
    assert linker._global_blocked is True


def test_black_swan_recovery_resets_linker():
    swan = BlackSwanProtection({"risk": {"black_swan": {}}}, okx_client=MagicMock())
    linker = _mk_linker()
    swan.set_breaker_linker(linker)

    async def _run():
        await swan._trigger_circuit_breaker(_swan_event())
        assert linker._global_blocked is True
        # 熔断期已过 → 恢复
        swan._circuit_breaker_end_time = datetime.now() - timedelta(seconds=1)
        await swan._check_circuit_breaker_recovery()

    asyncio.run(_run())
    assert swan.is_circuit_broken() is False
    assert linker._breaker_level == 0
    assert linker._global_blocked is False


# ──────────────────────────────────────────────
# 4. linker 状态监听器分发（激活 DecisionValidator 死代码）
# ──────────────────────────────────────────────

def test_linker_state_listener_dispatch():
    """熔断触发/恢复经 listener 分发到下游（如 DecisionValidator.set_circuit_breaker_state）。"""
    linker = _mk_linker()
    states = []
    linker.register_state_listener(lambda triggered, reason: states.append((triggered, reason)))

    async def _run():
        await linker.on_circuit_breaker(4, "L5 emergency: test")
        await linker.reset()

    asyncio.run(_run())
    assert states[0][0] is True   # level>=3 → triggered
    assert "L5 emergency" in states[0][1]
    assert states[1][0] is False  # reset → 解除


def test_linker_listener_exception_isolated():
    """单个 listener 抛异常不影响熔断写路径与其他 listener。"""
    linker = _mk_linker()
    calls = []

    def _bad(triggered, reason):
        raise RuntimeError("listener boom")

    linker.register_state_listener(_bad)
    linker.register_state_listener(lambda t, r: calls.append(t))

    async def _run():
        return await linker.on_circuit_breaker(3, "major breaker")

    result = asyncio.run(_run())
    assert result["status"] == "processed"
    assert calls == [True]
    assert linker._global_blocked is True


def test_linker_minor_level_does_not_block_listener():
    """level=1（minor）不触发全局阻断，listener 收到 triggered=False。"""
    linker = _mk_linker()
    states = []
    linker.register_state_listener(lambda t, r: states.append(t))

    asyncio.run(linker.on_circuit_breaker(1, "minor"))
    assert linker._global_blocked is False
    assert states == [False]


# ──────────────────────────────────────────────
# 5. 熔断读路径：SignalProcessor 消费 is_strategy_blocked
# ──────────────────────────────────────────────

from services.signal_processor import SignalProcessor


def _mk_signal_processor():
    """最小 SignalProcessor：隔离与熔断无关的前置/下游关卡，聚焦 breaker 检查点行为。"""
    sp = SignalProcessor(
        {"trading": {"max_concurrent_positions": 12}},
        MagicMock(), MagicMock(), MagicMock(), MagicMock(),
        MagicMock(), MagicMock(), MagicMock(), MagicMock(),
    )
    sp._check_high_value_symbol = lambda *a, **k: True
    sp._check_blacklist_symbol = lambda *a, **k: True
    sp._reject_bear_case_open_signal = lambda *a, **k: False
    sp._evaluate_signal_quality = lambda d: (True, {"overall_score": 0.9})
    sp._check_strategy_priority = lambda *a, **k: (True, "")  # r85 #382: 门改为返回 (放行, 归因)
    sp._apply_dynamic_sizing = lambda d: d  # 隔离下游仓位计算
    sp._account_manager = None  # 隔离保证金占用门禁（master 新增，与本测试无关）
    sp._order_executor.handle_signal = AsyncMock(return_value={"status": "ok"})
    return sp


def _signal(strategy="trend", direction="long", signal_type="open"):
    return {
        "symbol": "ETH-USDT-SWAP",
        "strategy_name": strategy,
        "direction": direction,
        "signal_type": signal_type,
        "confidence": 0.8,
        "price": 3000.0,
        "quantity": 0.01,
        "timestamp": datetime.now().isoformat(),
    }


def _breaker_dead_letters(sp):
    return [d for d in sp._dead_letters
            if str(d.get("reject_reason", "")).startswith("strategy_breaker")]


def test_blocked_strategy_open_rejected():
    """被熔断阻断的策略开仓信号在信号入口被拒（读路径生效）。"""
    sp = _mk_signal_processor()
    linker = _mk_linker()
    sp.set_breaker_linker(linker)
    asyncio.run(linker.apply_strategy_breaker("trend", "test block"))

    asyncio.run(sp._process_signal(_signal()))
    assert len(_breaker_dead_letters(sp)) == 1
    sp._order_executor.handle_signal.assert_not_called()


def test_blocked_strategy_close_passes_through():
    """被阻断策略的平仓信号穿透（平仓不受限，与币种冻结口径一致）。"""
    sp = _mk_signal_processor()
    linker = _mk_linker()
    sp.set_breaker_linker(linker)
    asyncio.run(linker.apply_strategy_breaker("trend", "test block"))

    asyncio.run(sp._process_signal(_signal(direction="close", signal_type="close")))
    assert _breaker_dead_letters(sp) == []
    assert sp._order_executor.handle_signal.called


def test_global_block_rejects_any_strategy_open():
    """全局熔断（level>=3）阻断任意策略开仓。"""
    sp = _mk_signal_processor()
    linker = _mk_linker()
    sp.set_breaker_linker(linker)
    asyncio.run(linker.on_circuit_breaker(3, "major breaker"))

    asyncio.run(sp._process_signal(_signal(strategy="grid")))
    assert len(_breaker_dead_letters(sp)) == 1
    assert "Global" in _breaker_dead_letters(sp)[0]["reject_reason"]
    sp._order_executor.handle_signal.assert_not_called()


def test_unblocked_strategy_passes():
    """linker 注入但策略未阻断 → 正常放行。"""
    sp = _mk_signal_processor()
    linker = _mk_linker()
    sp.set_breaker_linker(linker)

    asyncio.run(sp._process_signal(_signal()))
    assert _breaker_dead_letters(sp) == []
    assert sp._order_executor.handle_signal.called


def test_no_linker_injected_passes():
    """未注入 linker → 不启用熔断读路径（向后兼容）。"""
    sp = _mk_signal_processor()
    asyncio.run(sp._process_signal(_signal()))
    assert _breaker_dead_letters(sp) == []
    assert sp._order_executor.handle_signal.called


def test_linker_check_error_fail_open():
    """linker 检查异常时 fail-open 放行（读路径故障不阻断正常交易）。"""
    sp = _mk_signal_processor()
    bad_linker = MagicMock()
    bad_linker.is_strategy_blocked.side_effect = RuntimeError("linker boom")
    sp.set_breaker_linker(bad_linker)

    asyncio.run(sp._process_signal(_signal()))
    assert _breaker_dead_letters(sp) == []
    assert sp._order_executor.handle_signal.called
