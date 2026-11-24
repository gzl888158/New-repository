# -*- coding: utf-8 -*-
"""
第 71 轮 #288：引擎进程身份必须真活着——入口认领过就不能被实例化抹掉
================================================================================
取证：`docs/ops/_r71_conflicts_writer_attribution.txt` + 实盘 app log

  boot 11-24 08:10:55（pid 65972，指纹 `Git 提交: 2d68263`）之后，
  `data/logs/system_2026-11-24.log` 里 pid=0 的行 **17,471 条**，component 全为 `unknown`；
  同一时刻之前是 pid=64316 标 `dashboard` 的 67,053 行。也就是说引擎整整一窗**无主**。

  机制不是「main.py 没配身份」——`main.py:setup_logging()` 早就按 #210 写了
  `logger.configure(extra={"proc_role": "engine", "pid": os.getpid()})`。真正的原因是
  `StructuredLogger.__init__` 无条件把 extra 重置成 `unknown/0`，而引擎里任何子系统第一次
  实例化它，就把入口刚配好的身份抹掉了。#256 只挡住了「import dashboard_api 顺手白送
  dashboard 身份」这一半，没挡住「初始化把已认领的身份退回默认值」这一半。

后果（本轮才看清）：冲突账本 27,420 行零 `pid` 键、日志行 pid=0 ⇒ #282 双写主与 #283 双
sink 只能靠 schema/时间反推写入者（本轮就是靠 `arbitrations_total` 才拆开测试会话与实盘）。
写主归因是 #257/#259/#282 的共同前置，#288 挡在最前面。

改前 4 条红（见 `docs/ops/_r71_288_pre_fix.txt`），第 5/6 条是「不得过修」的正例对照。
"""
import os
import sys

import pytest
from loguru import logger

from kernel.unified_layer import StructuredLogger


@pytest.fixture
def clean_identity(monkeypatch):
    """身份是类级全局：用例之间必须彻底隔离，否则一条绿是上一条留下的惯性。"""
    monkeypatch.setattr(StructuredLogger, "_identity_claimed", False, raising=False)
    yield
    monkeypatch.setattr(StructuredLogger, "_identity_claimed", False, raising=False)


def _capture_identity(action):
    """跑一段动作，返回它写日志时实际带的 (proc_role, pid)——读 sink 收到的记录，不读内部字段。"""
    seen = []

    def _sink(message):
        rec = message.record
        seen.append((rec["extra"].get("proc_role"), rec["extra"].get("pid")))

    sink_id = logger.add(_sink, level="DEBUG", format="{message}")
    try:
        action()
        logger.info("probe")
    finally:
        logger.remove(sink_id)
    assert seen, "一条日志都没收到 ⇒ 本用例判据空洞，读数无效"
    return seen[-1]


class TestClaimedIdentitySurvivesInitialization:
    """#288 正题：入口认领过的身份，必须活过第一个 StructuredLogger 实例化"""

    def test_claim_then_init_keeps_engine_identity(self, clean_identity, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["E:\\新建文件夹\\okx_quant_trading\\main.py"])
        assert StructuredLogger.claim_process_identity("engine", "main.py") is True

        def _action():
            StructuredLogger("trading_system")

        role, pid = _capture_identity(_action)
        assert role == "engine", (
            f"#288 实例化把入口身份抹回了 {role!r} ⇒ 引擎每一行日志无主（实盘 17,471 行 pid=0）"
        )
        assert pid == os.getpid()

    def test_repeated_inits_never_reclaim_or_erase(self, clean_identity, monkeypatch):
        """多次实例化（scheduler/dashboard/巡检各自 init）都得保持同一身份，不得各自改写"""
        monkeypatch.setattr(sys, "argv", ["main.py"])
        StructuredLogger.claim_process_identity("engine", "main.py")

        def _action():
            for _ in range(3):
                StructuredLogger("trading_system")

        assert _capture_identity(_action)[0] == "engine"

    def test_main_py_actually_claims_at_entry(self, clean_identity):
        """判据落在源码上：不导入 main.py（那会真起引擎），但入口必须真调用认领口——
        只加内核守卫、入口不调，实盘仍然一行归属都拿不到。"""
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        src = open(os.path.join(root, "main.py"), encoding="utf-8").read()
        assert 'claim_process_identity("engine", "main.py")' in src, (
            "#288 main.py 未通过入口判据认领 engine 身份"
        )

    def test_successful_claim_sets_the_flag(self, clean_identity, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["main.py"])
        StructuredLogger.claim_process_identity("engine", "main.py")
        assert StructuredLogger._identity_claimed is True


class TestUnclaimedProcessStillFailsVisible:
    """正例对照：不得把「未认领」也一并粉饰成有身份（#210 的原意就是让失败可见）"""

    def test_unclaimed_init_still_defaults_to_unknown_zero(self, clean_identity):
        def _action():
            StructuredLogger("trading_system")

        role, pid = _capture_identity(_action)
        assert role == "unknown" and pid == 0

    def test_rejected_claim_never_locks_the_defaults(self, clean_identity, monkeypatch):
        """#256 的入口判据必须仍然生效：非 main.py 入口白送身份＝被拒，且不得顺手冻结默认值"""
        monkeypatch.setattr(sys, "argv", ["dashboard_api.py"])
        assert StructuredLogger.claim_process_identity("engine", "main.py") is False
        assert StructuredLogger._identity_claimed is False

        def _action():
            StructuredLogger("trading_system")

        assert _capture_identity(_action)[0] == "unknown"
