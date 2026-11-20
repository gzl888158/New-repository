"""第46轮：#209 —— pytest 进程不得把实盘权威日志目录注册成真文件 sink。

实盘证据（2026-11-20 第45轮自查自曝）：本仓库上一轮的 A4 用例删掉 `OKQUANT_TEST_SESSION`
却调用**未打桩**的 `StructuredLogger._register_file_sink()`，于是 loguru 真的在 pytest 进程里
打开了 `data/logs/system_2026-11-20.log`。一场回归往里写了 **2537 行**带引擎签名的伪造行
（18 条 CRITICAL、36 条 ERROR，含 `Closing blacklisted position ETH … size=503.0`），
而权威日志行的格式里没有 PID/角色字段（#210），运维无法分辨哪一行是真引擎写的。

#196 修了"测试日志该写哪个目录"，#208 修了"谁能改写那个目录"，两者都没修
**"测试进程有没有能力打开实盘那个文件"**——能力留在注释里，没留在门禁里，于是同一个
函数被下一个忘了打桩的用例调用时照样落盘。本轮把它变成门禁：conftest 在会话启动时接管
`loguru.logger.add`，任何解析到 `data/logs`（仓库绝对路径或 CWD 相对路径）的字符串 sink
一律 fail-closed 抛错，让肇事用例自己变红、自己署名，而不是污染一份所有人都在引用的文件。

改前必红（HEAD 59c7364，在 detached worktree 里跑）：C1 / C2 / C3 / C5
改前即绿（反向对照，证明门禁只是收紧、没有顺手关掉正常的文件 sink）：C4 / C6
"""
import contextlib
import os
import re

import pytest
from loguru import logger

import kernel.unified_layer as ul

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REPO_DATA_LOGS = os.path.normpath(os.path.join(REPO_ROOT, "data", "logs"))
SINK_PATTERN = "system_{time:YYYY-MM-DD}.log"


def _live_dirs_for_cwd():
    """与 conftest 同一判据：仓库 data/logs 与 CWD 相对的 data/logs 都是权威目录。"""
    return {REPO_DATA_LOGS.lower(),
            os.path.normpath(os.path.abspath(os.path.join("data", "logs"))).lower()}


def _written_logs(root):
    logs_dir = os.path.join(root, "data", "logs")
    if not os.path.isdir(logs_dir):
        return []
    return sorted(os.path.basename(p) for p in os.listdir(logs_dir))


# ═══════════════════════════════════════════════════════════════
# A. #209 正向判据：测试进程打不开实盘权威日志
# ═══════════════════════════════════════════════════════════════

def _attempt_real_registration(monkeypatch, tmp_path):
    """在 tmp 下复刻 CWD 相对的权威目录，然后**不桩化 add** 地调用真实注册函数。

    故意走真实路径：本用例要证明的是"落盘能力被拿掉了"，桩化 add 就等于把被测对象换成了
    测试自己（#191 的教训）。chdir 到 tmp_path 是为了判据与真引擎的并发写入解耦——
    实盘栈正在往 `data/logs` 写，用文件字节数当判据会随机红。
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OKQUANT_TEST_SESSION", raising=False)
    monkeypatch.delenv("OKQUANT_LOG_DIR", raising=False)
    monkeypatch.setattr(ul.StructuredLogger, "_registered_sinks", set())
    with contextlib.suppress(RuntimeError):
        ul.StructuredLogger._register_file_sink()


def test_c1_default_sink_registration_writes_no_file_under_cwd_data_logs(tmp_path, monkeypatch):
    """改前红：只按历史默认目录解析时，pytest 进程真的建出了 data/logs/system_*.log。"""
    _attempt_real_registration(monkeypatch, tmp_path)
    assert _written_logs(tmp_path) == [], (
        "#209：测试进程在权威日志目录下建出文件 %s ⇒ 伪造行会永久混进实盘取证面"
        % _written_logs(tmp_path)
    )
    # 拒绝必须发生在"记账"之前：路径一旦进 `_registered_sinks`，后续合法注册会被幂等判据静默吞掉。
    assert not [p for p in ul.StructuredLogger._registered_sinks
                if os.path.basename(p) == SINK_PATTERN]


def test_c2_leaked_env_registration_is_refused_and_names_209(tmp_path, monkeypatch):
    """改前红：上一轮 A4 的确切场景（删标记＋泄漏目录）必须硬失败，且指名 #209。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OKQUANT_TEST_SESSION", raising=False)
    monkeypatch.setenv("OKQUANT_LOG_DIR", str(tmp_path / "temp_logs"))
    monkeypatch.setattr(ul.StructuredLogger, "_registered_sinks", set())
    with pytest.raises(RuntimeError) as ei:
        ul.StructuredLogger._register_file_sink()
    assert "#209" in str(ei.value), f"拒绝理由必须可检索: {ei.value}"
    assert _written_logs(tmp_path) == []
    assert not ul.StructuredLogger._registered_sinks


def test_c3_repo_absolute_live_path_refused_from_any_cwd(tmp_path, monkeypatch):
    """改前红：判据不靠 CWD——直接给仓库绝对路径也一样打不开。"""
    monkeypatch.chdir(tmp_path)
    sink = os.path.join(REPO_DATA_LOGS, "c3_probe_{time:YYYY-MM-DD}.log")
    with pytest.raises(RuntimeError) as ei:
        logger.add(sink, level="INFO")
    assert "#209" in str(ei.value)
    # #227：sink 名里的 `{time}` 会随日历滚动，钉死 "c3_probe_2026-11-20.log"
    # 过了午夜就退化成恒真判据（文件本来不可能叫这个名字）。改按前缀取全集。
    leaked = os.listdir(REPO_DATA_LOGS) if os.path.isdir(REPO_DATA_LOGS) else []
    assert not [f for f in leaked if f.startswith("c3_probe_")], (
        f"#209 的绝对路径判据失效，权威日志目录里留下了探针文件：{leaked}")


# ═══════════════════════════════════════════════════════════════
# B. 反向对照：门禁只收紧能力，不改正常行为
# ═══════════════════════════════════════════════════════════════

def test_c4_tmp_file_sink_still_registers_and_receives_lines(tmp_path):
    """改前即绿：非权威目录的文件 sink 照常工作（#196/#208 的隔离能力没被砍）。

    #227（实测红在 2026-11-21 00:08:34）：`{time:YYYY-MM-DD}` 每天换名字，
    上一版把文件名写成 `"app_2026-11-20.log"` 字面量 ⇒ 跨过午夜必红，
    而且红的原因是"今天几号"，与被测的落盘能力无关。改成按日期模式匹配。
    """
    sink = tmp_path / "app_{time:YYYY-MM-DD}.log"
    handler_id = logger.add(str(sink), level="INFO")
    try:
        logger.warning("#209-control-probe")
    finally:
        logger.remove(handler_id)
    written = sorted(os.path.basename(p) for p in os.listdir(str(tmp_path)))
    assert len(written) == 1, f"隔离目录里出现了预期外的文件：{written}"
    assert re.fullmatch(r"app_\d{4}-\d{2}-\d{2}\.log", written[0]), written
    with open(os.path.join(str(tmp_path), written[0]), encoding="utf-8") as fh:
        assert "#209-control-probe" in fh.read()


def test_c5_refusal_leaves_the_handler_table_untouched():
    """改前红（与 C3 同因）；改后证的是拒绝的实现方式：抛错，而不是留下半截 handler。"""
    probe = []
    probe_id = logger.add(lambda message: probe.append(message.record["message"]),
                          level="DEBUG")
    core = logger._core
    handlers_before = set(core.handlers)
    with pytest.raises(RuntimeError):
        logger.add(os.path.join(REPO_DATA_LOGS, SINK_PATTERN), level="INFO")
    try:
        assert set(core.handlers) == handlers_before, "拒绝注册改变了 handler 表 ⇒ 影响别的用例"
        logger.warning("#209-still-listening")
        assert "#209-still-listening" in probe
    finally:
        logger.remove(probe_id)


def test_c6_session_still_uses_an_isolated_log_dir():
    """改前即绿：conftest 声明的隔离目录本身不落在权威目录下（门禁不该是空判据）。"""
    isolated = os.environ.get("OKQUANT_LOG_DIR")
    assert isolated, "conftest 未设置 OKQUANT_LOG_DIR"
    resolved = os.path.normpath(os.path.abspath(isolated)).lower()
    assert resolved not in _live_dirs_for_cwd(), f"隔离目录指向权威日志目录: {isolated}"
