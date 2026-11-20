"""第42轮 #191：止损成交后的残仓清尾接执行器正门，并默认关。

改前必红的三条：
1. `_sweep_residual_position` 调的是生产里不存在的 `_place_order_checked`，AttributeError 被
   `except` 吞成 warning，清尾从未真发射（本文件第 3、5、6、7 条都会红）；
2. 开关 `execution.residual_sweep_enabled` 未进 ExecutionConfig，YAML 写了也会被 model_dump 丢弃；
3. 旁路出口丢了 okxqt 归属前缀，就回到 #71/#96/#190 那一族——巡检认领不到自己的单。
"""
import asyncio
import inspect
import re

import pytest

import execution.order_executor._close_qty_guard as guard
from configs.settings import load_config
from execution.order_executor import OrderExecutor


class _Recorder:
    def __init__(self):
        self.calls = []

    async def __call__(self, *args):
        self.calls.append(args)
        return {"sCode": "0", "ordId": "sweep-1"}


def _make_executor(positions, sweep_enabled=True, idempotency=True, rate=0.01):
    """只带被验证路径需要的成员；正门用 recorder 顶掉，测试绝不碰交易所。"""
    ex = object.__new__(OrderExecutor)
    ex.config = {
        "execution": {
            "residual_sweep_enabled": sweep_enabled,
            "idempotency_prefix": "okxqt",
        }
    }
    ex._idempotency_enabled = idempotency
    ex._pos_lookup_called = False

    def _get_positions_checked():
        ex._pos_lookup_called = True
        return positions

    ex._get_positions_checked = _get_positions_checked
    ex._contracts_to_coins_checked = lambda symbol, contracts: float(contracts) * rate
    ex._submit_order = _Recorder()
    return ex

_RESIDUAL = [{"instId": "ARB-USDT-SWAP", "pos": "-56.7", "posSide": "short", "lever": "3"}]


def _run_sweep(monkeypatch, positions=None, **kw):
    monkeypatch.setattr(guard, "SWEEP_SETTLE_SEC", 0.0)
    ex = _make_executor(positions if positions is not None else _RESIDUAL, **kw)
    asyncio.run(ex._sweep_residual_position("ARB-USDT-SWAP", "short"))
    return ex


class _FakeTask:
    def done(self):
        return True


# ═══════════════════════════════════════════════════════════════
def test_sweep_no_longer_calls_fabricated_member():
    src = inspect.getsource(guard)
    assert "self._place_order_checked" not in src, "仍在调用生产不存在的成员（#191）"
    assert hasattr(OrderExecutor, "_submit_order")


def test_live_config_ships_residual_sweep_disabled():
    # 开关必须真的能读到：未声明进 ExecutionConfig 时，YAML 的值会被静默丢弃、永远上不了膛。
    assert load_config()["execution"]["residual_sweep_enabled"] is False


def test_gate_off_creates_no_task_and_no_rest_call(monkeypatch):
    calls = []
    monkeypatch.setattr(
        guard.asyncio, "create_task", lambda coro: calls.append(coro) or _FakeTask()
    )
    ex = _make_executor(_RESIDUAL, sweep_enabled=False)
    ex._schedule_residual_sweep({
        "symbol": "ARB-USDT-SWAP", "pos_side": "short",
    })
    assert calls == []
    assert ex._pos_lookup_called is False


def test_gate_on_schedules_single_task(monkeypatch):
    calls = []
    monkeypatch.setattr(
        guard.asyncio, "create_task", lambda coro: calls.append(coro) or _FakeTask()
    )
    ex = _make_executor(_RESIDUAL, sweep_enabled=True)
    payload = {
        "reduce_only": True, "signal_type": "stop_loss",
        "symbol": "ARB-USDT-SWAP", "pos_side": "short",
    }
    ex._schedule_residual_sweep(payload)
    ex._schedule_residual_sweep(payload)  # 同一 symbol 未到期不应重复建任务
    assert len(calls) == 1
    for coro in calls:
        coro.close()


def test_sweep_order_carries_own_prefix(monkeypatch):
    ex = _run_sweep(monkeypatch)
    assert len(ex._submit_order.calls) == 1
    clordid = ex._submit_order.calls[0][8]
    assert clordid.startswith("okxqt"), f"清尾单丢了归属前缀: {clordid!r}"
    assert len(clordid) <= 32 and re.fullmatch(r"[A-Za-z0-9]+", clordid)


def test_sweep_prefix_follows_config(monkeypatch):
    ex = _run_sweep(monkeypatch)
    ex.config["execution"]["idempotency_prefix"] = "zzq"
    guard_clordid = ex._submit_order.calls[0][8]
    asyncio.run(ex._sweep_residual_position("ARB-USDT-SWAP", "short"))
    new_clordid = ex._submit_order.calls[-1][8]
    assert guard_clordid.startswith("okxqt")
    assert new_clordid.startswith("zzq"), "前缀口径没跟着 execution.idempotency_prefix"


def test_sweep_refuses_when_idempotency_disabled(monkeypatch):
    # fail-closed：幂等键关闭 = 归属前缀丢失，宁可留着残仓也不下认领不到的单。
    ex = _run_sweep(monkeypatch, idempotency=False)
    assert ex._submit_order.calls == []


def test_sweep_submit_positional_contract(monkeypatch):
    ex = _run_sweep(monkeypatch)
    symbol, side, order_type, qty, price, leverage, pos_side, is_close, _clordid = \
        ex._submit_order.calls[0]
    assert (symbol, side, order_type) == ("ARB-USDT-SWAP", "buy", "market")
    assert qty == pytest.approx(0.567)
    assert price == 0 and leverage == 3
    assert pos_side == "short" and is_close is True


def test_sweep_flat_position_places_nothing(monkeypatch):
    ex = _run_sweep(monkeypatch, positions=[
        {"instId": "ARB-USDT-SWAP", "pos": "0", "posSide": "short"}
    ])
    assert ex._submit_order.calls == []
