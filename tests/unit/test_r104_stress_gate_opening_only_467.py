# -*- coding: utf-8 -*-
"""r104 / #467：账户级压测只封锁「新增开仓」，不得否决启动/恢复（对既有持仓的管理）。

现场（r103 台账 #467）：2026-11-27 15:15 装载窗，poor/0.43/失败 4 的判词把六个策略拦在
PREPARED 344 秒，spot_grid/grid/ema_trend 的软件止盈止损随之停摆；61 秒后同一份账又判
excellent。本轮只拆语义，不动阈值/评级/缓存 TTL。

修复前本文件中「门禁放行 / 启动成功 / 漏斗拒绝 / 刷新解除 / 状态快照」各项均失败；
判词真实性不属本文件（另行取证）。
"""
import asyncio
import threading

import pytest

from core.strategy_manager import StrategyManager, StrategyLifecycle


class _NullAudit:
    def log(self, *args, **kwargs):
        return None


class _Engine:
    def __init__(self, rating="poor", score=0.43, failed=4, max_dd=2.954):
        self.rating = rating
        self.score = score
        self.failed = failed
        self.max_dd = max_dd

    def run_all_tests(self, initial_capital, positions):
        return {
            "summary": {
                "overall_score": self.score,
                "overall_rating": self.rating,
                "failed": self.failed,
                "max_drawdown_all_scenarios": self.max_dd,
            },
            "results": [],
            "recommendations": [],
        }


class _Instance:
    def __init__(self):
        self.started = 0

    def start(self):
        self.started += 1


class _Proc:
    """最小 SignalProcessor 替身：只提供漏斗闸门与死信回执。"""

    def __init__(self, gate=None):
        self._opening_block_gate = gate
        self.dead = []

    def _push_dead_letter(self, signal_dict, reject_reason, layer=None, reason_code=None):
        self.dead.append({
            "reason": reject_reason,
            "layer": layer,
            "reason_code": reason_code,
        })


def _require_mixin(mgr):
    missing = [
        attr for attr in (
            "_apply_stress_gate_semantics", "get_opening_block_reason",
            "get_opening_blocks_snapshot", "_refresh_opening_blocks_async",
        ) if not hasattr(mgr, attr)
    ]
    if missing:
        pytest.fail(f"StrategyManager 缺少 #467 新方法 {missing}（修复前红证位置）")


def _opening_block_mod():
    try:
        from services import signal_opening_block as mod
    except Exception as exc:
        pytest.fail(f"services.signal_opening_block 不存在（#467 未修）: {exc}")
    return mod


@pytest.fixture()
def mgr(monkeypatch):
    monkeypatch.setattr(
        "core.strategy_manager.get_strategy_audit_logger", lambda: _NullAudit()
    )
    m = StrategyManager({"strategies": {"spot_grid": {"enabled": True}}})
    m._stress_test_engine = _Engine()
    m._get_equity_for_stress_test = lambda: 100.0
    m._get_positions_for_stress_test = lambda: [
        {"symbol": "ETH-USDT-SWAP", "side": "long", "quantity": 1.0,
         "entry_price": 3000.0, "leverage": 5, "margin": 600.0},
    ]
    m._persist_stress_gate_result = lambda result, ts: None  # 不写 data/
    m._stress_gate_cache = {"ts": 0.0, "result": None}
    return m


# ---------------------------------------------------------------- 生命周期语义

def test_stress_block_no_longer_denies_prelaunch_gate(mgr):
    """poor 判词只写开仓封锁，门禁本身放行（修复前 allowed=False）。"""
    _require_mixin(mgr)
    result = mgr.check_prelaunch_gate("spot_grid")
    assert result["allowed"] is True
    assert result["checks"]["stress_test"]["blocked"] is True
    assert result["opening_blocked"] is True
    assert "poor" in (mgr.get_opening_block_reason("spot_grid") or "")


@pytest.mark.asyncio
async def test_blocked_stress_still_starts_strategy(mgr):
    """压测封锁下策略仍须启动——软件止盈止损只活在策略进程里（修复前返回 False）。"""
    _require_mixin(mgr)
    instance = _Instance()
    mgr._strategy_instances["spot_grid"] = instance
    assert await mgr.start_strategy("spot_grid") is True
    assert mgr.get_lifecycle_state("spot_grid") == StrategyLifecycle.RUNNING
    assert instance.started == 1
    assert mgr.get_opening_block_reason("spot_grid")


def test_permanent_exit_gate_still_hard_blocks(mgr):
    """门禁 1 不受影响：已永久退出策略禁止自动恢复。"""
    class _Agent:
        def is_strategy_exited(self, name):
            return True

    mgr._intelligent_agent = _Agent()
    result = mgr.check_prelaunch_gate("spot_grid")
    assert result["allowed"] is False
    assert "永久退出" in result["reason"]


def test_backtest_critical_gate_still_hard_blocks(mgr):
    """门禁 3 不受影响：滚动回测 CRITICAL 仍拒绝启动。"""
    class _Health:
        value = "critical"

    class _BacktestResult:
        health = _Health()
        freeze_reason = "rolling backtest failed"

    class _Backtester:
        def get_backtest_result(self, name):
            return _BacktestResult()

    mgr._mini_backtester = _Backtester()
    result = mgr.check_prelaunch_gate("spot_grid")
    assert result["allowed"] is False
    assert "critical" in result["reason"]


def test_passing_stress_leaves_no_block(mgr):
    mgr._stress_test_engine = _Engine(rating="excellent", score=1.0, failed=0, max_dd=0.182)
    _require_mixin(mgr)
    result = mgr.check_prelaunch_gate("spot_grid")
    assert result["allowed"] is True
    assert result["opening_blocked"] is False
    assert mgr.get_opening_block_reason("spot_grid") is None


# ---------------------------------------------------------------- 信号漏斗

def _open_signal():
    return {
        "symbol": "ETH-USDT-SWAP",
        "strategy_name": "spot_grid",
        "signal_type": "trend_entry",
        "direction": "buy",
        "quantity": 0.1,
    }


def test_funnel_rejects_new_open_when_blocked():
    mod = _opening_block_mod()
    proc = _Proc(gate=lambda name: "评级=poor, 评分=0.43" if name == "spot_grid" else None)
    assert mod.reject_opening_block(proc, _open_signal(), is_close_sig=False) is True
    assert proc.dead and proc.dead[0]["layer"] == "risk_gate"
    assert proc.dead[0]["reason_code"] == "stress_gate_open_block"
    assert proc.dead[0]["reason"].startswith("stress_open_block:")


def test_funnel_passes_exits_and_reduces():
    mod = _opening_block_mod()
    for signal_dict, is_close in [
        ({**_open_signal(), "signal_type": "trend_exit"}, True),
        ({**_open_signal(), "direction": "close"}, False),
        ({**_open_signal(), "reduce_only": True}, False),
        ({**_open_signal(), "close_position": True}, False),
    ]:
        proc = _Proc(gate=lambda name: "blocked")
        assert mod.reject_opening_block(proc, signal_dict, is_close_sig=is_close) is False
        assert proc.dead == []


def test_funnel_passes_spot_sell_but_blocks_contract_sell():
    mod = _opening_block_mod()
    gate = lambda name: "blocked"
    spot_sell = {**_open_signal(), "symbol": "ETH-USDT", "direction": "sell"}
    swap_sell = {**_open_signal(), "symbol": "ETH-USDT-SWAP", "direction": "sell"}
    proc = _Proc(gate=gate)
    assert mod.reject_opening_block(proc, spot_sell, is_close_sig=False) is False
    assert proc.dead == []
    assert mod.reject_opening_block(proc, swap_sell, is_close_sig=False) is True


def test_funnel_passes_when_strategy_not_blocked_or_no_gate_or_gate_raises():
    mod = _opening_block_mod()
    proc = _Proc(gate=lambda name: None)
    assert mod.reject_opening_block(proc, _open_signal(), is_close_sig=False) is False
    proc = _Proc(gate=None)
    assert mod.reject_opening_block(proc, _open_signal(), is_close_sig=False) is False

    def _boom(name):
        raise RuntimeError("gate down")

    proc = _Proc(gate=_boom)
    assert mod.reject_opening_block(proc, _open_signal(), is_close_sig=False) is False
    assert proc.dead == []


def test_install_gate_wires_callable():
    mod = _opening_block_mod()
    proc = _Proc()
    mod.install_opening_block_gate(proc, lambda name: "blocked")
    assert mod.reject_opening_block(proc, _open_signal(), is_close_sig=False) is True


# ---------------------------------------------------------------- 刷新与状态

@pytest.mark.asyncio
async def test_refresh_releases_when_stress_recovers(mgr):
    _require_mixin(mgr)
    mgr._apply_stress_gate_semantics("spot_grid", {"blocked": True, "reason": "评级=poor"})
    mgr._run_stress_gate = lambda: {
        "blocked": False, "skipped": False, "rating": "excellent", "score": 1.0,
    }
    await mgr._refresh_opening_blocks_async()
    assert mgr.get_opening_block_reason("spot_grid") is None
    assert mgr.get_opening_blocks_snapshot() == {}


@pytest.mark.asyncio
async def test_refresh_keeps_block_on_skip_or_still_blocked(mgr):
    _require_mixin(mgr)
    mgr._apply_stress_gate_semantics("spot_grid", {"blocked": True, "reason": "评级=poor"})
    mgr._run_stress_gate = lambda: {"blocked": False, "skipped": True}
    await mgr._refresh_opening_blocks_async()
    assert mgr.get_opening_block_reason("spot_grid") == "评级=poor"

    mgr._run_stress_gate = lambda: {"blocked": True, "skip": False,
                                    "reason": "评级=critical, 评分=0.20", "rating": "critical"}
    await mgr._refresh_opening_blocks_async()
    assert "critical" in mgr.get_opening_block_reason("spot_grid")


@pytest.mark.asyncio
async def test_refresh_runs_off_event_loop(mgr):
    """压测取数是同步 REST，复核必须离开事件循环（#400 家族口径）。"""
    _require_mixin(mgr)
    mgr._apply_stress_gate_semantics("spot_grid", {"blocked": True, "reason": "x"})
    seen = []

    def probe():
        seen.append(threading.get_ident())
        try:
            asyncio.get_running_loop()
            seen.append("ON_LOOP")
        except RuntimeError:
            seen.append("OFF_LOOP")
        return {"blocked": False, "skipped": False, "rating": "excellent"}

    mgr._run_stress_gate = probe
    await mgr._refresh_opening_blocks_async()
    assert seen[1] == "OFF_LOOP", "压测复核落在事件循环线程"
    assert seen[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_health_cycle_refreshes_blocks(mgr):
    """60 秒健康循环是本修复的解除路径：不重试 start，而是复核开仓封锁。"""
    _require_mixin(mgr)
    mgr._apply_stress_gate_semantics("spot_grid", {"blocked": True, "reason": "x"})
    mgr._run_stress_gate = lambda: {"blocked": False, "skipped": False, "rating": "excellent"}
    await mgr.check_all_health()
    assert mgr.get_opening_block_reason("spot_grid") is None


def test_status_reports_opening_blocks(mgr):
    _require_mixin(mgr)
    mgr._apply_stress_gate_semantics(
        "spot_grid",
        {"blocked": True, "reason": "评级=poor", "rating": "poor", "score": 0.43},
    )
    status = mgr.get_stress_gate_status()
    assert "opening_blocks" in status
    entry = status["opening_blocks"]["spot_grid"]
    assert entry["rating"] == "poor"
    assert all(not key.startswith("_") for key in entry)