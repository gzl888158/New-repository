# -*- coding: utf-8 -*-
"""台账#485（第 111 轮）：无授权窗口时也必须清理陈旧待授权信号。

旧缺陷：``due()`` 只在授权窗口有效时被调用，因此窗口从未下发时，陈旧条目会永久
占据 ``max_entries``，后续新信号反而被标成 ``voided_overflow``。本文件先钉住
「有界、可重启、阈值边界不变、磁盘工作离开事件循环」的契约，再允许生产码实现。
"""
import ast
import asyncio
import os
import time
from datetime import datetime

from core.deferred_signal_queue import DeferredSignalQueue
from orchestration.scheduler._authorization_chain import AuthorizationChainMixin

BASE = 1_700_000_000.0


class _Audit:
    def __init__(self):
        self.rows = []

    def __call__(self, action="", payload=None, result="", request_id="", source=""):
        self.rows.append({"action": action, "payload": payload or {}, "result": result,
                          "request_id": request_id, "source": source})


def _queue(tmp_path, **kw):
    return DeferredSignalQueue(path=os.path.join(str(tmp_path), "q.jsonl"),
                               audit=_Audit(), max_age_s=60.0, **kw)


def _sig(sid):
    return {"signal_id": sid, "symbol": "SUI-USDT-SWAP", "strategy_name": "scalping",
            "direction": "short", "price": 0.6677, "confidence": 0.61}


def _push(q, sid, now):
    eid = q.push(_sig(sid), verdict="no_window", now=now)
    assert eid, sid
    return eid


class _Window:
    def __init__(self, active=False):
        self.active = active
        self.consumed = []

    def verify(self):
        return {"active": self.active, "verdict": "" if self.active else "no_window",
                "window_id": "wid-485", "request_id": "rid-485"}

    def consume(self, **kw):
        self.consumed.append(kw)

    def status(self):
        return self.verify()


class _Host(AuthorizationChainMixin):
    def __init__(self, q, *, active=False, drain_limit=10, now=BASE + 100.0):
        self._authz_queue = q
        self._authz_window = _Window(active)
        self._authz_drain_limit = drain_limit
        self._now = now
        self._authz_idle_alert_at = now
        self._authz_last_active = False
        self.dispatched = []
        self.alerts = []
        self.audit = _Audit()

    def _authz_now(self):
        return datetime.fromtimestamp(self._now)

    def _chain_alert_sink(self):
        return lambda **kw: self.alerts.append(kw)

    async def _dispatch_deferred_signal(self, entry):
        self.dispatched.append(entry["entry_id"])
        return True


def test_expire_stale_is_bounded_oldest_first_and_idempotent(tmp_path):
    q = _queue(tmp_path)
    old1 = _push(q, "old-1", BASE)
    old2 = _push(q, "old-2", BASE + 1.0)
    old3 = _push(q, "old-3", BASE + 2.0)
    fresh = _push(q, "fresh", BASE + 50.0)

    assert q.expire_stale(limit=2, now=BASE + 100.0) == 2
    assert q._index[old1]["state"] == "expired"
    assert q._index[old2]["state"] == "expired"
    assert q._index[old3]["state"] == "queued"
    assert q._index[fresh]["state"] == "queued"

    assert q.expire_stale(limit=2, now=BASE + 100.0) == 1
    assert q._index[old3]["state"] == "expired"
    assert q.expire_stale(limit=2, now=BASE + 100.0) == 0


def test_expire_stale_uses_strict_age_boundary(tmp_path):
    q = _queue(tmp_path)
    eid = _push(q, "boundary", BASE)

    assert q.expire_stale(limit=10, now=BASE + 60.0) == 0
    assert q._index[eid]["state"] == "queued"
    assert q.expire_stale(limit=10, now=BASE + 60.1) == 1
    assert q._index[eid]["state"] == "expired"


def test_push_expires_stale_before_cap_so_fresh_is_not_overflow(tmp_path):
    q = _queue(tmp_path, max_entries=2)
    old1 = _push(q, "old-1", BASE)
    old2 = _push(q, "old-2", BASE + 1.0)
    fresh = _push(q, "fresh", BASE + 1000.0)

    assert q._index[old1]["state"] == "expired"
    assert q._index[old2]["state"] == "expired"
    assert q._index[fresh]["state"] == "queued"
    assert q.pending_count() == 1
    assert q._counters["voided_overflow"] == 0


def test_push_expiry_batch_is_bounded(tmp_path):
    q = _queue(tmp_path, max_entries=20)
    for i in range(12):
        _push(q, f"old-{i}", BASE + i)
    fresh = _push(q, "fresh", BASE + 1000.0)

    assert q._counters["expired"] == 10
    assert q._index[fresh]["state"] == "queued"
    assert q.pending_count() == 3
    assert q._counters["voided_overflow"] == 0


def test_push_loads_existing_queue_before_expiring_across_restart(tmp_path):
    first = _queue(tmp_path)
    old = _push(first, "old", BASE)

    restarted = _queue(tmp_path)
    fresh = _push(restarted, "fresh", BASE + 1000.0)
    assert restarted._index[old]["state"] == "expired"
    assert restarted._index[fresh]["state"] == "queued"
    assert restarted.pending_count() == 1


def test_expired_state_survives_restart(tmp_path):
    q = _queue(tmp_path)
    old = _push(q, "old", BASE)
    fresh = _push(q, "fresh", BASE + 50.0)
    assert q.expire_stale(limit=10, now=BASE + 100.0) == 1

    restarted = _queue(tmp_path)
    assert restarted.load() == 1
    assert restarted._index[old]["state"] == "expired"
    assert restarted._index[fresh]["state"] == "queued"


def test_expiry_write_failure_is_not_counted_as_success(tmp_path):
    q = _queue(tmp_path)
    old = _push(q, "old", BASE)
    original_append = q._append_line
    q._append_line = lambda row: False
    try:
        assert q.expire_stale(limit=10, now=BASE + 100.0) == 0
    finally:
        q._append_line = original_append
    assert q._index[old]["state"] == "queued"
    assert q._counters["expired"] == 0
    restarted = _queue(tmp_path)
    assert restarted.load() == 1
    assert restarted._index[old]["state"] == "queued"


def test_due_still_expires_all_stale_entries(tmp_path):
    q = _queue(tmp_path)
    old1 = _push(q, "old-1", BASE)
    old2 = _push(q, "old-2", BASE + 1.0)
    fresh = _push(q, "fresh", BASE + 50.0)

    due = q.due(limit=10, now=BASE + 100.0)
    assert [e["entry_id"] for e in due] == [fresh]
    assert q._index[old1]["state"] == "expired"
    assert q._index[old2]["state"] == "expired"


def test_inactive_window_tick_expires_stale_without_dispatching(tmp_path):
    q = _queue(tmp_path)
    now = time.time()
    old1 = _push(q, "old-1", now - 100.0)
    old2 = _push(q, "old-2", now - 99.0)
    fresh = _push(q, "fresh", now - 50.0)
    host = _Host(q, active=False, now=now)

    out = asyncio.run(host._authorization_chain_tick())
    assert out["active"] is False
    assert out["expired"] == 2
    assert out["pending"] == 1
    assert host.dispatched == []
    assert q._index[old1]["state"] == "expired"
    assert q._index[old2]["state"] == "expired"
    assert q._index[fresh]["state"] == "queued"


def test_inactive_tick_expiry_respects_chain_drain_limit(tmp_path):
    q = _queue(tmp_path)
    now = time.time()
    ids = [_push(q, f"old-{i}", now - 100.0 - i) for i in range(5)]
    host = _Host(q, active=False, drain_limit=2, now=now)

    out = asyncio.run(host._authorization_chain_tick())
    assert out["expired"] == 2
    assert out["pending"] == 3
    assert sum(q._index[eid]["state"] == "expired" for eid in ids) == 2


def test_active_window_tick_preserves_dispatch_and_never_replays_stale(tmp_path):
    q = _queue(tmp_path)
    now = time.time()
    old = _push(q, "old", now - 100.0)
    fresh = _push(q, "fresh", now - 50.0)
    host = _Host(q, active=True, now=now)

    out = asyncio.run(host._authorization_chain_tick())
    assert out["active"] is True
    assert out["expired"] == 1
    assert out["dispatched"] == 1
    assert host.dispatched == [fresh]
    assert q._index[old]["state"] == "expired"
    assert q._index[fresh]["state"] == "dispatched"
    assert host._authz_window.consumed[0]["dispatched"] == 1


def test_expiry_failure_does_not_block_window_lapse_rearm(tmp_path):
    q = _queue(tmp_path)
    now = time.time()
    old = _push(q, "old", now - 100.0)
    q._index[old]["queued_at_epoch"] = "bad"
    host = _Host(q, active=False, now=now)
    host._authz_last_active = True
    calls = []
    host._lapse_rearm = lambda win, st: calls.append(st.get("verdict")) or True

    out = asyncio.run(host._authorization_chain_tick())
    assert calls == ["no_window"]
    assert out["rearmed"] is True
    assert out["active"] is False
    assert out["expired"] == 0
    assert host._authz_last_active is False
    assert host.dispatched == []


def test_active_window_expiry_failure_does_not_dispatch(tmp_path):
    q = _queue(tmp_path)
    now = time.time()
    fresh = _push(q, "fresh", now - 50.0)
    q._index[fresh]["queued_at_epoch"] = "bad"
    host = _Host(q, active=True, now=now)

    out = asyncio.run(host._authorization_chain_tick())
    assert out["active"] is True
    assert out["expired"] == 0
    assert out["dispatched"] == 0
    assert host.dispatched == []
    assert host._authz_window.consumed == []
    assert q._index[fresh]["state"] == "queued"


def test_tick_offloads_expiry_to_thread_before_active_branch():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "orchestration", "scheduler", "_authorization_chain.py")
    with open(path, "r", encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=path)
    tick = next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "_authorization_chain_tick")
    active_guard = next(n for n in ast.walk(tick)
                        if isinstance(n, ast.If) and isinstance(n.test, ast.UnaryOp)
                        and isinstance(n.test.op, ast.Not) and isinstance(n.test.operand, ast.Name)
                        and n.test.operand.id == "active")

    offloads = []
    for node in ast.walk(tick):
        if not isinstance(node, ast.Await) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if not (isinstance(call.func, ast.Attribute) and call.func.attr == "to_thread"
                and isinstance(call.func.value, ast.Name) and call.func.value.id == "asyncio"):
            continue
        if call.args and isinstance(call.args[0], ast.Attribute) \
                and isinstance(call.args[0].value, ast.Name) and call.args[0].value.id == "q" \
                and call.args[0].attr == "expire_stale":
            offloads.append(node)
    assert offloads, "授权链 tick 必须通过 asyncio.to_thread 调用 q.expire_stale"
    assert min(n.lineno for n in offloads) < active_guard.lineno
