# -*- coding: utf-8 -*-
"""r179 P1 手动白名单盲区补强 — 红绿测试（P1-a~e 按批追加）。

方案：`docs/ops/_r179_manual_whitelist_plan.md` §三 / §五 / §六。
每项红证先于实现（对应 `docs/ops/_r179_p1*_red.out`），随后修码并跑定向绿。
全部用例只读、不触网、只写 tmp_path（stub 文件），绝不写实盘 data/ 目录。
"""
import asyncio
import json
import time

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
