# -*- coding: utf-8 -*-
"""r179 P1 手动白名单盲区补强 — 红绿测试（P1-a~e 按批追加）。

方案：`docs/ops/_r179_manual_whitelist_plan.md` §三 / §五 / §六。
每项红证先于实现（对应 `docs/ops/_r179_p1*_red.out`），随后修码并跑定向绿。
全部用例只读、不触网、只写 tmp_path（stub 文件），绝不写实盘 data/ 目录。
"""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from loguru import logger


@pytest.fixture(autouse=True)
def _clean_manual_override_scope():
    """隔离进程级豁免集合与限频表，避免用例互相污染。"""
    from kernel.manual_override_scope import _notice_ts, set_protected_symbols
    set_protected_symbols(set())
    _notice_ts.clear()
    yield
    set_protected_symbols(set())
    _notice_ts.clear()


def _capture_critical():
    """返回 (records, sink_id)；用后须 logger.remove(sink_id)。"""
    records = []
    sink_id = logger.add(lambda m: records.append(str(m)), level="CRITICAL")
    return records, sink_id


def _capture_warning():
    records = []
    sink_id = logger.add(lambda m: records.append(str(m)), level="WARNING")
    return records, sink_id


# ═══════════════════════════════════════════════════════════════
# P1-a liveness 首轮即查（先 observe 再 sleep）
# ═══════════════════════════════════════════════════════════════

def _liveness_row(inst_id, pos="1"):
    return {"instId": inst_id, "pos": pos, "posSide": "net", "instType": "SWAP"}


class _LivenessClient:
    def __init__(self, positions):
        self.positions = positions
        self.calls = 0

    def get_positions_checked(self):
        self.calls += 1
        return list(self.positions)


class _LivenessHost:
    def __init__(self, positions, symbols, interval_sec=60):
        self.okx_client = _LivenessClient(positions)
        self.config = {
            "risk_monitor": {
                "manual_override_liveness": {
                    "enabled": True,
                    "interval_sec": interval_sec,
                    "min_absent_hits": 2,
                }
            }
        }
        self._symbols = set(symbols)
        self.sync_calls = 0

    def _manual_override_symbols(self):
        return set(self._symbols)

    def _sync_manual_override_to_risk_gate(self):
        self.sync_calls += 1


class TestP1aLivenessObservesFirst:
    async def test_liveness_observes_on_start_before_first_sleep(self):
        """interval=0.2s，启动后 0.1s 断言 observe 已发生（旧实现对先 sleep ⇒ 0 次 → 红）。"""
        from orchestration.scheduler._override_liveness import liveness_loop

        host = _LivenessHost([_liveness_row("SOL-USDT-SWAP")], {"SOL-USDT-SWAP"})
        task = asyncio.create_task(liveness_loop(host, interval=0.2))
        try:
            await asyncio.sleep(0.1)
            calls_at_100ms = host.okx_client.calls
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        assert calls_at_100ms >= 1, (
            f"启动 0.1s 内未 observe（sleep-first 回归）：calls={calls_at_100ms}"
        )

    async def test_liveness_loop_calls_observe_before_sleep(self, monkeypatch):
        """确定性顺序断言：循环首次挂起必须是 observe 之后的 sleep。"""
        import orchestration.scheduler._override_liveness as liveness_mod

        host = _LivenessHost([_liveness_row("SOL-USDT-SWAP")], {"SOL-USDT-SWAP"})
        seen = []

        async def _fake_sleep(delay, *a, **k):
            seen.append((delay, host.okx_client.calls))
            raise asyncio.CancelledError

        monkeypatch.setattr(liveness_mod.asyncio, "sleep", _fake_sleep)
        with pytest.raises(asyncio.CancelledError):
            await liveness_mod.liveness_loop(host, interval=0.2)
        assert seen == [(0.2, 1)], f"首次 sleep 前必须已 observe 过一轮：{seen}"


# ═══════════════════════════════════════════════════════════════
# P1-b 所有权冲突巡检（只告警，不自动择边）
# ═══════════════════════════════════════════════════════════════

def _xrp_position_state():
    return {
        "positions": {
            "XRP-USDT-SWAP:short": {
                "symbol": "XRP-USDT-SWAP", "side": "short", "quantity": 0.11,
                "avg_cost": 0.7849, "mark_price": 0.7474,
                "strategy_name": "grid", "status": "active",
            }
        },
        "timestamp": "2026-12-15T09:00:00",
    }


def _manual_protection_host(tmp_path, state=None, whitelist=None, okx_client=None):
    from orchestration.scheduler._manual_protection import ManualProtectionMixin

    class _Host(ManualProtectionMixin):
        pass

    host = _Host()
    host.order_executor = SimpleNamespace(
        _manual_override_positions=dict(
            whitelist if whitelist is not None else {
                "XRP-USDT-SWAP:short": {
                    "symbol": "XRP-USDT-SWAP", "side": "short", "qty": -0.07,
                    "strategy": "manual_override",
                }
            }
        )
    )
    if state is not None:
        p = tmp_path / "position_state.json"
        p.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        host._position_state_path = str(p)
    else:
        host._position_state_path = str(tmp_path / "missing_position_state.json")
    host._manual_protection_status_file = str(tmp_path / "manual_protection_status.json")
    host.alert_manager = None
    if okx_client is not None:
        host.okx_client = okx_client
    return host


class TestP1bOwnershipConflicts:
    def test_ownership_conflicts_pure_function(self):
        from kernel.manual_override_conflicts import ownership_conflicts

        rows = {
            "XRP-USDT-SWAP:short": {
                "symbol": "XRP-USDT-SWAP", "side": "short", "quantity": 0.11,
                "strategy_name": "grid", "status": "active",
            },
            "SOL-USDT-SWAP:long": {
                "symbol": "SOL-USDT-SWAP", "side": "long", "quantity": 1.0,
                "strategy_name": "trend", "status": "open",
            },
            "SUI-USDT-SWAP:long": {
                "symbol": "SUI-USDT-SWAP", "side": "long", "quantity": 0.0,
                "strategy_name": "grid", "status": "closed",
            },
            "ETH-USDT-SWAP:short": {
                "symbol": "ETH-USDT-SWAP", "side": "short", "quantity": 1.0,
                "strategy_name": "", "status": "active",
            },
        }
        keys = ["XRP-USDT-SWAP:short", "SOL-USDT-SWAP:long",
                "SUI-USDT-SWAP:long", "ETH-USDT-SWAP:short"]
        assert ownership_conflicts(keys, rows) == [
            "SOL-USDT-SWAP:long", "XRP-USDT-SWAP:short"]
        assert ownership_conflicts([], rows) == []
        assert ownership_conflicts(keys, None) == []
        assert ownership_conflicts(keys, []) == []

    async def test_conflict_alert(self, tmp_path, monkeypatch):
        """stub 文件：XRP 冲突键首轮即报出；同键集 600s 内不重发，过窗/变键集再报。"""
        import orchestration.scheduler._manual_protection as mp_mod
        from kernel.manual_override_scope import set_protected_symbols

        clock = {"t": 1000.0}
        monkeypatch.setattr(mp_mod, "_monotonic", lambda: clock["t"])
        set_protected_symbols({"XRP-USDT-SWAP"})
        host = _manual_protection_host(tmp_path, state=_xrp_position_state())
        records, sink = _capture_critical()
        try:
            await host._manual_protection_tick()
            hits = [m for m in records if "MANUAL_OVERRIDE_OWNERSHIP_CONFLICT" in m]
            assert len(hits) == 1, f"首轮应报出冲突键一次：{records}"
            assert "XRP-USDT-SWAP:short" in hits[0]
            status = json.loads(open(
                host._manual_protection_status_file, encoding="utf-8").read())
            assert status["ownership_conflicts"] == ["XRP-USDT-SWAP:short"]
            assert status["ownership_check_ok"] is True
            assert status["manual_protection"] == {
                "protected_symbols": ["XRP-USDT-SWAP"], "count": 1}
            assert status["writer"]["pid"]

            await host._manual_protection_tick()
            hits = [m for m in records if "MANUAL_OVERRIDE_OWNERSHIP_CONFLICT" in m]
            assert len(hits) == 1, "同键集 600s 内不得重发"

            clock["t"] += 601.0
            await host._manual_protection_tick()
            hits = [m for m in records if "MANUAL_OVERRIDE_OWNERSHIP_CONFLICT" in m]
            assert len(hits) == 2, "限频窗口过后应再次告警"
        finally:
            logger.remove(sink)

    async def test_missing_position_state_is_fail_safe(self, tmp_path):
        host = _manual_protection_host(tmp_path, state=None)
        records, sink = _capture_critical()
        try:
            await host._manual_protection_tick()
        finally:
            logger.remove(sink)
        assert not [m for m in records if "MANUAL_OVERRIDE_OWNERSHIP_CONFLICT" in m]
