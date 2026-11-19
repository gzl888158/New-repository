"""#140 改前必红：贡献度分析 analyze() 的同步 REST 不得压在事件循环线程上。

实盘 2026-11-18 栈证据：停摆（loop_lag_monitor dump_stacks）里 contribution_analyzer
这条入口链阻塞在 okx_client 同步 get_positions 上。`_contribution_analysis_loop`
是 async 循环，却直接同步调用 `self.contribution_analyzer.analyze(window="7d")`，
把内部 sync REST 带进事件循环。

判别力要点：断言「执行 analyze 的线程 ident ≠ 事件循环线程 ident」，不用耗时阈值。
"""
from __future__ import annotations

import asyncio
import threading

from orchestration.scheduler._analysis import AnalysisMixin


class _StopLoop(Exception):
    pass


class _Snapshot:
    def __init__(self):
        self.overall_health_score = 80.0
        self.synergy_score = 0.5
        self.lifecycle_summary = {}
        self.strategies = {}


class _Analyzer:
    def __init__(self):
        self.analyze_thread = None

    def analyze(self, window="7d", include_trend=True, include_lifecycle=True,
                include_health=True, since_override=None):
        self.analyze_thread = threading.get_ident()
        return _Snapshot()

    def set_dynamic_allocations(self, allocs):
        pass

    def get_capital_reallocation_suggestions(self, snapshot=None):
        return None

    def persist_snapshot(self, snapshot):
        pass


class _Host(AnalysisMixin):
    def __init__(self):
        self.config = {"contribution": {"alerts": {}}}
        self.contribution_analyzer = _Analyzer()
        self.adaptive_controller = None


def _run():
    async def main():
        loop_thread = threading.get_ident()
        host = _Host()

        orig_sleep = asyncio.sleep

        async def limited_sleep(seconds):
            raise _StopLoop()

        asyncio.sleep = limited_sleep
        try:
            await host._contribution_analysis_loop()
        except _StopLoop:
            pass
        finally:
            asyncio.sleep = orig_sleep

        return loop_thread, host.contribution_analyzer

    return asyncio.run(main())


def test_contribution_analyze_runs_off_the_event_loop():
    loop_thread, analyzer = _run()
    assert analyzer.analyze_thread is not None, "analyze() 根本没被调用，测试失去判别力"
    assert analyzer.analyze_thread != loop_thread, (
        f"contribution_analyzer.analyze() 跑在事件循环线程上（ident={analyzer.analyze_thread}），"
        f"实盘今日栈证据停摆阻塞在此"
    )
