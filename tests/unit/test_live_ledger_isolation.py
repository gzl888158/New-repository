"""测试面与实盘账本的隔离契约（#147 的外延，#148）。

只读取证（2026-11-19 14:2x，`scripts/ops/_probe_r29_*`）：

    data/notification_log.jsonl   11082 行，13 种 title 各出现恰好 792 次，非测试 title 0 条
    data/risk_events.jsonl        18411 行里 2792 条（15.1%）是测试伪造

根因是一行 fallback 在 5 个生产模块里重复出现：

    config.get("system", {}).get("data_dir", "data")

而 `config.yaml` 根本没有 `system.data_dir`（`data_dir` 只在 `risk_budget` 段）⇒ 任何不带该键的
实例都把状态写进 CWD 相对的 `./data`，实盘和单测共用同一个目录。实测一场定向跑的增长：

    tests/unit/test_notification_metrics.py        notification_log.jsonl +12 行
    tests/unit/test_p2_defensive_regressions.py    notification_log.jsonl +2 行
    tests/unit/test_execution_position.py          metrics_pipeline.jsonl  +1 行

`state-guard` 只快照 `data/*.json`，append-only 的 `.jsonl` 不在守护面内（#147 因此隐身数月），
所以这里用「源码静态扫描 + 前提钉桩」两头守：静态扫描禁止测试再写死 `"data_dir": "data"`，
前提钉桩记录「缺该键就写实盘目录」这个事实，避免将来有人误以为不加也行。
"""

import ast
import glob
import os
import re

import pytest

from core.notification_dispatcher import NotificationDispatcher
from core.risk_monitor import RealTimeRiskMonitor

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LIVE_DATA = os.path.join(REPO, "data")

# 刻意不给 system.data_dir 的用例入参（写成常量是为了不被上面的静态扫描误判，也便于集中说明）
_NO_DATA_DIR_CFG = {}

# 测试里一旦出现这些写法，就会直接写实盘账本
_BAD = re.compile(
    r'"data_dir"\s*:\s*"data"'          # 显式写死实盘目录
    r'|MetricSnapshot\(\s*"data"\s*\)'
    r'|(?:NotificationDispatcher|RealTimeRiskMonitor|MetricsPipeline|PositionManager|TradingSession)\(\s*\{\s*\}\s*\)'
)


def _docstring_lines(src):
    """docstring 里出现被禁字面量是「说明问题」，不是「制造污染」，扫描必须跳过这些行。"""
    lines = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc and node.body and isinstance(node.body[0], ast.Expr):
                start = node.body[0].lineno
                lines.update(range(start, start + doc.count("\n") + 1))
    return lines


def test_no_test_source_points_at_the_live_data_dir():
    """门禁：tests/ 下任何用例都不得把落盘目录指向仓库 ./data。"""
    offenders = []
    for path in glob.glob(os.path.join(REPO, "tests", "**", "*.py"), recursive=True):
        try:
            # utf-8-sig：tests/ 下 5 个文件带 BOM（含 test_trading_core / test_notification_metrics），
            # 按 utf-8 读会把 U+FEFF 留在源码串首，ast.parse 直接 SyntaxError。
            src = open(path, encoding="utf-8-sig").read()
            skip = _docstring_lines(src)
        except OSError:
            continue
        except SyntaxError as exc:
            # 解析不了就不许悄悄跳过——那等于给门禁开后门
            offenders.append("%s: 无法解析（%s），静态扫描未能覆盖该文件" % (
                os.path.relpath(path, REPO), exc))
            continue
        for lineno, line in enumerate(src.splitlines(), 1):
            if lineno in skip or line.lstrip().startswith("#"):
                continue
            if _BAD.search(line):
                offenders.append("%s:%d %s" % (os.path.relpath(path, REPO), lineno, line.strip()[:90]))
    assert not offenders, "以下测试会把状态写进实盘 data/：\n" + "\n".join(offenders)


def test_missing_data_dir_falls_back_to_cwd_relative_live_dir(tmp_path, monkeypatch):
    """钉住前提：缺 system.data_dir 时落盘目录就是 CWD 相对的 ./data（＝实盘账本）。

    实盘进程 CWD 在仓库根，所以 ./data 就是那个真账本。本用例把 CWD 换到 tmp_path，
    既不碰仓库，又证明了「不给 data_dir 就等于写实盘」这条推断成立。
    """
    monkeypatch.chdir(str(tmp_path))
    dispatcher = NotificationDispatcher(_NO_DATA_DIR_CFG)
    monitor = RealTimeRiskMonitor(_NO_DATA_DIR_CFG)
    assert os.path.abspath(dispatcher._delivery_log_file) == os.path.abspath(
        os.path.join(str(tmp_path), "data", "notification_log.jsonl"))
    assert os.path.abspath(monitor._risk_log_file) == os.path.abspath(
        os.path.join(str(tmp_path), "data", "risk_events.jsonl"))
    # 且这两个默认值一旦落在仓库 CWD 就等于实盘账本（本用例的断言前提）
    assert os.path.isabs(os.path.normpath(os.path.join(REPO, "data", "notification_log.jsonl")))


def test_explicit_sandbox_keeps_every_ledger_out_of_live_dir(tmp_path):
    """正面：显式给 system.data_dir 后，两个账本都不该再指向仓库 data/。"""
    cfg = {"system": {"data_dir": str(tmp_path / "sandbox")}}
    dispatcher = NotificationDispatcher(cfg)
    monitor = RealTimeRiskMonitor(cfg)
    for path in (dispatcher._delivery_log_file, dispatcher._persist_dir,
                 monitor._risk_log_file, monitor._persist_dir):
        assert os.path.abspath(path).startswith(os.path.abspath(str(tmp_path)))
        assert LIVE_DATA not in os.path.abspath(path)


def test_conftest_declares_the_notification_ledger_tripwire():
    """门禁的门禁：conftest 里那条 notification_log 增长检测必须还在。

    它是唯一能在「新用例又忘了给 data_dir」的第一时间报错的机制（.jsonl 无法像 .json 那样
    回写复原，所以 state-guard 管不到）。删掉它＝回到 15.1% 污染隐身数月才发现的老路。
    """
    src = open(os.path.join(REPO, "tests", "conftest.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert "_no_test_write_to_live_notification_ledger" in names
    assert "notification_log.jsonl" in src


def test_strategy_audit_logger_default_path_is_redirected_in_tests():
    """策略生命周期审计日志在测试进程内不得指向实盘 data/strategy_manager/audit.jsonl。

    实盘审计链有引擎持续追加；测试默认构造 StrategyAuditLogger 若写实盘，会插入
    fixture 行导致重复 event_id 与哈希链分叉（看板误报「被篡改」）。
    """
    import tempfile

    from kernel.strategy_audit import StrategyAuditLogger

    audit = StrategyAuditLogger()
    path = os.path.abspath(audit._log_path)
    assert path.startswith(os.path.abspath(tempfile.gettempdir()))
    assert not path.startswith(os.path.abspath(LIVE_DATA))
    audit.log("pause", "trend", reason="isolation probe")
    assert audit.verify()["valid"] is True


def test_strategy_audit_verify_covers_first_entry(tmp_path):
    """verify() 必须覆盖链首条：首条内容被改也要判无效（原先从索引 1 起跳）。"""
    from kernel.strategy_audit import StrategyAuditLogger

    audit = StrategyAuditLogger(log_path=str(tmp_path / "audit.jsonl"))
    audit.log("pause", "grid", reason="first")
    audit.log("resume", "grid", reason="second")
    assert audit.verify()["valid"] is True

    audit._entries[0]["reason"] = "tampered"
    result = audit.verify()
    assert result["valid"] is False
    assert result["broken_at"] == 0
    assert result["invalid_entries"] == [audit._entries[0]["event_id"]]


def test_conftest_declares_strategy_audit_redirect():
    """门禁的门禁：conftest 的策略审计日志重定向必须还在。"""
    src = open(os.path.join(REPO, "tests", "conftest.py"), encoding="utf-8").read()
    assert "_strategy_audit_log_redirect" in src
    assert "OKQ_STRATEGY_AUDIT_LOG" in src
