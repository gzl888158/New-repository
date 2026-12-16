# -*- coding: utf-8 -*-
"""r182: 外部资金流（入金/出金）后资金基座同步回归测试。

问题（2026-12-16 08:54/08:55 入金 +451.80 USDT）：
- EquityMonitor.profit_reserve_baseline 仍为旧账户规模 278.56，未入金重锚，导致 481.97 被误判为
  +73% 盈利 → 利润留存满额降仓 30%（position_multiplier=0.7）；重启加载旧状态亦无自愈。
- AccountManager 已检出 DEPOSIT 事件但仅记日志，未同步内存 config.total_capital 与
  CapitalManager 资金基座，pool._total_capital 仍为 30.02，利用率检测以陈旧分母静默/失真。
- CapitalPoolController.update_total_capital 旧实现把 used_amount 按利用率比例放大（2.52→~40.5），
  不能直接用于运行期基座同步。
"""
from __future__ import annotations

import asyncio
import json
import pathlib
from datetime import datetime

import pytest
from loguru import logger

from core.account_manager import AccountManager
from core.capital_manager import CapitalManager, CapitalPoolController, CapitalPoolType
from core.equity_monitor import EquityEvent, EquityEventType, EquityMonitor
from kernel.models import AccountInfo


# ═══════════════════════════════════════════════════════════════════
# 1) EquityMonitor：入金/出金重新锚定 profit_reserve_baseline
# ═══════════════════════════════════════════════════════════════════

def _pr_monitor(total_capital: float = 200.0) -> EquityMonitor:
    return EquityMonitor({
        "trading": {"total_capital": total_capital},
        "equity_monitor": {
            "profit_reserve": {
                "enabled": True,
                "activation_pct": 0.02,
                "max_pct": 0.10,
                "max_position_multiplier_reduction": 0.3,
            },
        },
    })


def test_deposit_reanchors_profit_reserve_baseline_and_clears_false_cut():
    """首 tick 200 → 入金 300 到 500：利润基线应重锚 500，不能被误判 +150% 盈利降仓 30%。"""
    m = _pr_monitor(200.0)
    m.feed(equity=200.0, upl=0.0)  # 建立 last_known_equity
    assert m._profit_reserve_baseline == pytest.approx(200.0)

    ev = m.feed(equity=500.0, upl=0.0)
    assert ev is not None and ev.event_type == EquityEventType.DEPOSIT
    assert m._profit_reserve_baseline == pytest.approx(500.0)
    assert m.get_adaptive_params()["position_multiplier"] == pytest.approx(1.0)


def test_withdrawal_reanchors_profit_reserve_baseline():
    """出金 500 → 300：利润基线随资金规模重锚到 300。"""
    m = _pr_monitor(500.0)
    m.feed(equity=500.0, upl=0.0)

    ev = m.feed(equity=300.0, upl=0.0)
    assert ev is not None and ev.event_type == EquityEventType.WITHDRAWAL
    assert m._profit_reserve_baseline == pytest.approx(300.0)
    assert m.get_adaptive_params()["position_multiplier"] == pytest.approx(1.0)


def test_transfer_bill_event_reanchors_profit_reserve_baseline():
    """划转账单 external_flow 路径同样重锚利润基线。"""
    m = _pr_monitor(200.0)
    m.feed(equity=200.0, upl=0.0)

    ev = m.feed(equity=500.0, upl=0.0, external_flow=300.0)
    assert ev is not None and ev.event_type == EquityEventType.DEPOSIT
    assert m._profit_reserve_baseline == pytest.approx(500.0)
    assert m.get_adaptive_params()["position_multiplier"] == pytest.approx(1.0)


# ═══════════════════════════════════════════════════════════════════
# 2) EquityMonitor：旧状态（profit_reserve_baseline 陈旧）重启自愈
# ═══════════════════════════════════════════════════════════════════

def _state(**overrides):
    now = datetime.now().isoformat()
    state = {
        "peak_equity": 482.0708,
        "trough_equity": 481.975,
        "max_drawdown_pct": 0.0,
        "last_known_equity": 481.9885,
        "last_known_upl": 0.0,
        "sma_short": 481.98,
        "sma_long": 481.98,
        "ema": 481.98,
        "account_tier": "small",
        "crossed_milestones": [],
        "last_milestone": 200,
        "consecutive_up": 0,
        "consecutive_down": 0,
        "emergency_low_watermark": 0.0,
        "recent_external_flows": [{
            "type": "deposit",
            "timestamp": now,
            "amount": 451.8,
            "equity_after": 481.975,
        }],
        "baseline_equity": 481.975,
        "baseline_updated_at": now,
        "profit_reserve_baseline": 278.5638889878604,
        "current_mode": "normal",
        "adaptive_params": {
            "position_multiplier": 0.7,
            "signal_quality_offset": 0.0,
            "risk_budget_ratio": 1.0,
            "max_positions": 10,
            "mode": "normal",
            "mode_confidence": 0.0,
            "strategy_allocation_modifier": {},
        },
    }
    state.update(overrides)
    return state


def test_load_state_heals_stale_profit_reserve_baseline(tmp_path):
    """线上旧状态：baseline 278.56 + 最新流水 equity_after=481.975 → 加载即自愈，下一次 feed 不再降仓。"""
    sp = tmp_path / "equity_monitor_state.json"
    sp.write_text(json.dumps(_state()), encoding="utf-8")
    m = _pr_monitor(482.04)
    m._state_path = str(sp)
    m._load_state()

    assert m._profit_reserve_baseline == pytest.approx(481.975)
    m.feed(equity=481.99, upl=0.0)
    assert m.get_adaptive_params()["position_multiplier"] == pytest.approx(1.0)


def test_load_state_keeps_consistent_baseline_despite_trading_profit(tmp_path):
    """流水 equity_after=400 与 baseline=400 一致时不得被当前权益 480 覆盖，交易盈利仍应触发利润留存。"""
    sp = tmp_path / "equity_monitor_state.json"
    sp.write_text(json.dumps(_state(
        peak_equity=480.0,
        trough_equity=400.0,
        last_known_equity=480.0,
        baseline_equity=400.0,
        profit_reserve_baseline=400.0,
        recent_external_flows=[{
            "type": "deposit",
            "timestamp": datetime.now().isoformat(),
            "amount": 300.0,
            "equity_after": 400.0,
        }],
        adaptive_params={
            "position_multiplier": 1.0,
            "signal_quality_offset": 0.0,
            "risk_budget_ratio": 1.0,
            "max_positions": 10,
            "mode": "normal",
            "mode_confidence": 0.0,
            "strategy_allocation_modifier": {},
        },
    )), encoding="utf-8")
    m = _pr_monitor(400.0)
    m._state_path = str(sp)
    m._load_state()

    assert m._profit_reserve_baseline == pytest.approx(400.0)
    m.feed(equity=480.0, upl=0.0)  # +20% 交易盈利 → 满额留存降仓 30%
    assert m.get_adaptive_params()["position_multiplier"] == pytest.approx(0.7)


# ═══════════════════════════════════════════════════════════════════
# 3) CapitalPoolController.update_total_capital：保留真实 used/locked
# ═══════════════════════════════════════════════════════════════════

def test_update_total_capital_preserves_real_used_and_locked():
    pool = CapitalPoolController({"trading": {"total_capital": 30.0}})
    assert pool.allocate("BTC/USDT", 2.52) is True
    assert pool.lock_funds("ETH/USDT", 0.40) is True

    pool.update_total_capital(481.98)

    assert pool._total_capital == pytest.approx(481.98)
    assert sum(p.total_amount for p in pool._pools.values()) == pytest.approx(481.98)
    assert pool.get_total_used() == pytest.approx(2.52)  # 旧实现会按利用率放大到 ~40.5
    assert sum(p.locked_amount for p in pool._pools.values()) == pytest.approx(0.40)
    base = pool._pools[CapitalPoolType.BASE]
    assert base.total_amount == pytest.approx(481.98 * 0.60)
    util = (pool.get_total_used() + sum(p.locked_amount for p in pool._pools.values())) / pool._total_capital
    assert util == pytest.approx((2.52 + 0.40) / 481.98)


def test_utilization_detection_restored_after_capital_base_sync():
    """旧分母 30.02 下 7.0 占用≈23%（不报 LOW）；基座同步到 481.98 后同一占用≈1.45% 应触发 LOW 检测。"""
    cm = CapitalManager({"trading": {"total_capital": 30.02}})
    assert cm.capital_pool.allocate("BTC/USDT", 3.0) is True
    assert cm.capital_pool.allocate("ETH/USDT", 3.0) is True
    assert cm.capital_pool.lock_funds("SOL/USDT", 1.0) is True

    msgs = []
    hid = logger.add(lambda m: msgs.append(m.record["message"]), level="WARNING")
    try:
        cm._check_utilization_anomaly()
        assert not [m for m in msgs if "[CapitalUtilization] LOW utilization alert" in m]

        cm.update_capital(481.98)
        cm._check_utilization_anomaly()
    finally:
        logger.remove(hid)

    low = [m for m in msgs if "[CapitalUtilization] LOW utilization alert" in m]
    assert low, msgs
    assert "total=481.98" in low[-1]
    assert "used=6.00" in low[-1]
    assert "locked=1.00" in low[-1]
    assert cm.capital_pool._total_capital == pytest.approx(481.98)
    assert cm.capital_pool.get_total_used() == pytest.approx(6.0)
    assert sum(p.locked_amount for p in cm.capital_pool._pools.values()) == pytest.approx(1.0)


# ═══════════════════════════════════════════════════════════════════
# 4) AccountManager：DEPOSIT/WITHDRAWAL 事件同步 config + CapitalManager
# ═══════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _sandbox_data_dir(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


class _Cache:
    def set_account_info(self, account):
        pass


class _BillClient:
    def __init__(self, total_eq):
        self.total_eq = total_eq

    async def get_account_info_async(self):
        return {"totalEq": str(self.total_eq)}

    async def get_positions_async(self):
        return []

    def _make_request(self, method, path):
        return {"code": "0", "data": []}

    def _parse_account_info(self, info):
        eq = float(info.get("totalEq") or 0)
        return AccountInfo(total_equity=eq, available_balance=eq, used_margin=0.0,
                           unrealized_pnl=0.0, margin_rate=0.0, timestamp=datetime.now())


class _EventMonitor:
    def __init__(self, event):
        self.event = event
        self.feeds = []
        self.adjustments = []

    def set_equity_adjustment(self, adj):
        self.adjustments.append(adj)

    def feed(self, **kwargs):
        self.feeds.append(kwargs)
        return self.event


def _event(event_type, amount, before=30.17, after=481.98):
    return EquityEvent(
        event_type=event_type,
        timestamp=datetime.now(),
        equity_before=before,
        equity_after=after,
        change_pct=(after - before) / before if before else 0.0,
        details={"amount": amount},
    )


def _cfg(total_capital=30.17):
    return {"trading": {"total_capital": total_capital, "trading_capital_ratio": 0.8,
                        "max_total_leverage": 3}}


def test_account_manager_deposit_event_syncs_config_and_capital_manager():
    cfg = _cfg(30.17)
    cm = CapitalManager(cfg)
    assert cm.capital_pool.allocate("BTC/USDT", 2.52) is True  # 真实在仓保证金不得被放大
    mon = _EventMonitor(_event(EquityEventType.DEPOSIT, 451.81))
    mgr = AccountManager(cfg, okx_client=_BillClient(481.98), redis_cache=_Cache(), equity_monitor=mon)
    mgr.set_capital_manager(cm)

    asyncio.run(mgr._update_account_status())

    assert cfg["trading"]["total_capital"] == pytest.approx(481.98)
    assert cm.capital_pool._total_capital == pytest.approx(481.98)
    assert cm.capital_pool.get_total_used() == pytest.approx(2.52)
    assert sum(p.total_amount for p in cm.capital_pool._pools.values()) == pytest.approx(481.98)


def test_account_manager_withdrawal_event_syncs_capital_base():
    cfg = _cfg(481.98)
    cm = CapitalManager(cfg)
    assert cm.capital_pool.allocate("BTC/USDT", 2.52) is True
    mon = _EventMonitor(_event(EquityEventType.WITHDRAWAL, -181.98, before=481.98, after=300.0))
    mgr = AccountManager(cfg, okx_client=_BillClient(300.0), redis_cache=_Cache(), equity_monitor=mon)
    mgr.set_capital_manager(cm)

    asyncio.run(mgr._update_account_status())

    assert cfg["trading"]["total_capital"] == pytest.approx(300.0)
    assert cm.capital_pool._total_capital == pytest.approx(300.0)
    assert cm.capital_pool.get_total_used() == pytest.approx(2.52)


def test_account_manager_non_external_event_does_not_sync_base():
    """非 DEPOSIT/WITHDRAWAL 事件（如里程碑）不得改写资金基座。"""
    cfg = _cfg(30.17)
    cm = CapitalManager(cfg)
    mon = _EventMonitor(_event(EquityEventType.MILESTONE_CROSS, 0.0, before=481.98, after=482.0))
    mgr = AccountManager(cfg, okx_client=_BillClient(482.0), redis_cache=_Cache(), equity_monitor=mon)
    mgr.set_capital_manager(cm)

    asyncio.run(mgr._update_account_status())

    assert mgr._total_capital == pytest.approx(482.0)  # 实时账户读数照常更新
    assert cfg["trading"]["total_capital"] == pytest.approx(30.17)
    assert cm.capital_pool._total_capital == pytest.approx(30.17)


def test_scheduler_wires_account_manager_to_capital_manager():
    """装配契约：Scheduler 初始化资金管理器后必须注入 AccountManager（否则事件同步永远不触发）。"""
    src_path = pathlib.Path(__file__).resolve().parents[2] / "orchestration/scheduler/_config_builder.py"
    src = src_path.read_text(encoding="utf-8")
    assert "self.account_manager.set_capital_manager(self.capital_manager)" in src


def test_account_manager_deposit_without_capital_manager_still_syncs_config():
    """未注入 CapitalManager 时仍同步内存 config.total_capital（不抛异常）。"""
    cfg = _cfg(30.17)
    mon = _EventMonitor(_event(EquityEventType.DEPOSIT, 451.81))
    mgr = AccountManager(cfg, okx_client=_BillClient(481.98), redis_cache=_Cache(), equity_monitor=mon)

    asyncio.run(mgr._update_account_status())

    assert cfg["trading"]["total_capital"] == pytest.approx(481.98)
