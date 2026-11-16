"""空仓回撤峰值重置（flat_peak_reset）单元测试
================================================
背景：2026-10-11 实盘发现——峰值权益跨重启持久化后，回撤 8.06%（> 触发线 8%）
且空仓时，_check_account_risk 每周期（~17s）调用 _trigger_drawdown_reduce，
"no positions to reduce" ERROR 无限刷屏（5.5h 1082 条），且回撤 < 峰值衰减
阈值（50%）时永不自愈。修复：连续确认空仓后重置峰值（承认新资金基准）。

用 object.__new__(PositionManager) 绕过重型 __init__，只挂载方法所需属性。
"""
from types import SimpleNamespace

import pytest

from core.position_manager import PositionManager


PEAK = 124.0
EQUITY = 114.0  # drawdown = 8.06% >= 触发线 8%


def _account_info(eq=EQUITY):
    return {
        "totalEq": str(eq),
        "details": [{"ccy": "USDT", "eq": str(eq), "availEq": str(eq),
                     "frozenBal": "0", "ordFrozen": "0", "availBal": str(eq),
                     "upl": "0"}],
    }


def _pm(positions=None, enabled=True, confirm_cycles=3, peak=PEAK):
    pm = object.__new__(PositionManager)

    class _FakeClient:
        def get_account_info(self):
            return _account_info()

    pm._okx_client = _FakeClient()
    pm._exchange_api_timeout = 5
    pm._positions = dict(positions) if positions else {}
    pm._peak_equity = peak
    pm._drawdown_high_since = 0.0
    pm._drawdown_trigger = 0.08
    pm._peak_decay_drawdown_threshold = 0.50
    pm._peak_decay_after_hours = 24.0
    pm._flat_peak_reset_enabled = enabled
    pm._flat_peak_reset_confirm_cycles = confirm_cycles
    pm._drawdown_flat_streak = 0
    pm._emergency_reduce = False
    pm._alert_manager = None
    pm._account_risk_alert_at = 3
    pm._account_risk_fail_streak = 0
    pm._account_risk_fail_alerted = False
    pm._risk_events = []
    pm._max_risk_events = 100
    pm._risk_event_callbacks = []

    pm.reduce_calls = []

    async def _recorder(drawdown):
        pm.reduce_calls.append(drawdown)

    pm._trigger_drawdown_reduce = _recorder
    return pm


async def _run_cycles(pm, n):
    for _ in range(n):
        await pm._check_account_risk()


@pytest.mark.asyncio
async def test_flat_streak_confirms_then_resets_peak():
    """空仓 1/2 周期仅确认（峰值不动、不调减仓），第 3 周期重置峰值。"""
    pm = _pm()
    await _run_cycles(pm, 2)
    assert pm._peak_equity == PEAK          # 确认期内峰值不动
    assert pm._drawdown_flat_streak == 2
    assert pm.reduce_calls == []            # 空仓不调减仓（旧路径必 FAILED）

    await _run_cycles(pm, 1)                # 第 3 周期 → 重置
    assert pm._peak_equity == EQUITY
    assert pm._drawdown_flat_streak == 0
    assert pm._account_risk.drawdown_pct == 0.0
    assert pm.reduce_calls == []


@pytest.mark.asyncio
async def test_no_more_triggers_after_reset():
    """峰值重置后回撤归零，后续周期不再进入触发分支。"""
    pm = _pm()
    await _run_cycles(pm, 5)                # 3 周期重置 + 2 周期观察
    assert pm._peak_equity == EQUITY
    assert pm.reduce_calls == []
    assert len(pm._risk_events) == 3        # 仅确认+重置的 3 个周期各发一次事件


@pytest.mark.asyncio
async def test_positions_present_uses_legacy_reduce_path():
    """有持仓时走原减仓路径，且空仓 streak 归零。"""
    pm = _pm(positions={"k": SimpleNamespace(unrealized_pnl=-1.0)})
    pm._drawdown_flat_streak = 2            # 模拟此前空仓确认中
    await _run_cycles(pm, 1)
    assert len(pm.reduce_calls) == 1
    assert pm.reduce_calls[0] == pytest.approx((PEAK - EQUITY) / PEAK)
    assert pm._drawdown_flat_streak == 0
    assert pm._peak_equity == PEAK          # 持仓路径不重置峰值


@pytest.mark.asyncio
async def test_streak_resets_when_positions_reappear_mid_confirmation():
    """确认期内持仓重新出现（同步恢复）→ streak 归零、走原路径。"""
    pm = _pm()
    await _run_cycles(pm, 2)
    assert pm._drawdown_flat_streak == 2
    pm._positions = {"k": SimpleNamespace(unrealized_pnl=-1.0)}
    await _run_cycles(pm, 1)
    assert pm._drawdown_flat_streak == 0
    assert len(pm.reduce_calls) == 1
    assert pm._peak_equity == PEAK


@pytest.mark.asyncio
async def test_disabled_keeps_legacy_behavior():
    """开关关闭：空仓也每周期调减仓（旧行为），峰值永不重置。"""
    pm = _pm(enabled=False)
    await _run_cycles(pm, 4)
    assert len(pm.reduce_calls) == 4
    assert pm._peak_equity == PEAK


@pytest.mark.asyncio
async def test_zero_equity_self_heals_via_existing_extreme_decay():
    """total_eq=0（坏读数）→ drawdown=100% 走既有极值衰减规则（>=70% 立即衰减），
    峰值清零后不再进入触发分支；真实权益恢复时峰值自然重建，无需新分支介入。"""
    pm = _pm()

    class _ZeroClient:
        def get_account_info(self):
            return {"totalEq": "0", "details": []}

    pm._okx_client = _ZeroClient()
    await _run_cycles(pm, 5)
    assert pm._peak_equity == 0.0           # 既有极值衰减清零（首轮）
    assert pm.reduce_calls == []            # 衰减后 drawdown=0，不触发减仓


@pytest.mark.asyncio
async def test_custom_confirm_cycles():
    """confirm_cycles 可配：设 1 时首个空仓周期即重置。"""
    pm = _pm(confirm_cycles=1)
    await _run_cycles(pm, 1)
    assert pm._peak_equity == EQUITY
    assert pm._drawdown_flat_streak == 0
