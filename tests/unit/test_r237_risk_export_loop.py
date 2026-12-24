"""r237: keep risk_gate_status fresh on a dedicated loop independent of heavy recovery work.

r235/r236 live evidence: 11:56:42 → 12:00:11 risk_gate_status was not rewritten for
209s because its export lives at the top of `_auto_recovery_loop`, whose later
network/reconcile/manual-protection steps can stall for minutes during proxy
jitter.  r236 correctly degrades health when the snapshot is stale, but a healthy
engine should keep the exported gate fresh so readiness doesn't flap merely
because the heavier recovery loop is busy.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from orchestration.scheduler import _monitoring as monitoring_mod
from orchestration.scheduler._monitoring import MonitoringMixin


class _Host(MonitoringMixin):
    def __init__(self, fail_first=False):
        self.exports = 0
        self._fail_first = fail_first

    def _get_loop_interval(self, name, default):
        assert name in ("risk_gate_export_initial", "risk_gate_export")
        return 0.005

    def _export_risk_gate_status(self):
        self.exports += 1
        if self._fail_first and self.exports == 1:
            raise RuntimeError("transient export error")


def _run_until_exports(host, minimum, timeout=2.0):
    async def run():
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(host._risk_gate_export_loop())
        deadline = loop.time() + timeout
        try:
            while host.exports < minimum and loop.time() < deadline:
                await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    asyncio.run(run())


def test_dedicated_loop_exports_repeatedly_without_auto_recovery_running():
    host = _Host()
    _run_until_exports(host, 4)
    assert host.exports >= 4, "risk_gate export loop must keep ticking independently"


def test_transient_export_error_does_not_kill_the_loop():
    host = _Host(fail_first=True)
    _run_until_exports(host, 3)
    assert host.exports >= 3


def test_monitoring_components_register_the_dedicated_export_loop():
    src = Path(monitoring_mod.__file__).read_text(encoding="utf-8")
    assert 'self._register_task("risk_gate_export", self._risk_gate_export_loop())' in src, \
        "dedicated r237 export loop must be registered in _start_monitoring_components"
    assert 'self._get_loop_interval("risk_gate_export", 30)' in src, \
        "steady export cadence should default to 30s"


def test_existing_auto_recovery_export_retained_for_compatibility():
    src = Path(monitoring_mod.__file__).read_text(encoding="utf-8")
    assert "self._export_risk_gate_status()" in src[src.index("async def _auto_recovery_loop"):]
