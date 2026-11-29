# -*- coding: utf-8 -*-
"""r110 / #484：全线程栈抓取必须如实声明「非原子」证据契约。

改前 `dump_stacks()` 把 `sys._current_frames()` 与逐帧 `f_lineno` 读取拼成一段看起来
精确的文本，但目标线程可在抓取途中继续运行，外层帧的行号可能已经指向调用返回之后。
纯 Python 在不挂起交易线程、不修改全局线程切换间隔的前提下，无法把这两步变成原子操作；
因此本轮不伪造原子性，而是把证据边界写进机器可判的抓取回执，并钉住安全实现边界。
"""
import ast
import inspect
import re

from kernel import loop_lag_monitor as m


def _receipt(text):
    first = text.splitlines()[0]
    assert first.startswith("#484 "), f"缺少 #484 抓取回执：{first!r}"
    return dict(part.split("=", 1) for part in first[len("#484 "):].split())


def _frame_lines(text):
    return [line for line in text.splitlines() if re.match(r"^    .+:\d+ in .+$", line)]


def test_484_dump_stacks_declares_non_atomic_evidence_contract():
    text = m.dump_stacks()
    receipt = _receipt(text)
    assert receipt["capture"] == "non-atomic"
    assert receipt["authoritative"] == "function-chain"
    assert receipt["line-numbers"] == "advisory"
    assert receipt["capture-order"] == "inner-to-outer"
    assert int(receipt["frames"]) > 0
    assert int(receipt["capture-duration-us"]) >= 0
    assert text.count("#484 capture=non-atomic") == 1


def test_484_legacy_thread_and_frame_lines_remain_parseable():
    text = m.dump_stacks(limit_per_thread=3)
    assert any(line.startswith("--- thread ") for line in text.splitlines())
    assert _frame_lines(text), "抓取回执不能取代真正的帧证据"


def test_484_receipt_frame_count_matches_emitted_frames():
    text = m.dump_stacks()
    assert int(_receipt(text)["frames"]) == len(_frame_lines(text))


def test_484_receipt_duration_surrounds_the_capture(monkeypatch):
    ticks = iter((1_000_000, 1_234_000))
    monkeypatch.setattr(m.time, "monotonic_ns", lambda: next(ticks))
    text = m.dump_stacks()
    assert _receipt(text)["capture-duration-us"] == "234"


def test_484_limit_per_thread_is_still_honored():
    text = m.dump_stacks(limit_per_thread=1)
    sections = text.split("--- thread ")[1:]
    assert sections
    assert all(len(_frame_lines("--- thread " + section)) == 1 for section in sections)


def test_484_report_stall_keeps_the_receipt_in_the_log(monkeypatch):
    messages = []
    monkeypatch.setattr(m.logger, "warning", messages.append)
    m._state.threshold_seconds = 2.0
    m._state.dump_min_interval = 30.0
    m._state.last_dump = -1e9
    m._report_stall(5.0)
    assert len(messages) == 1
    assert "#484 capture=non-atomic" in messages[0]


def test_484_capture_uses_the_existing_non_suspending_mechanism():
    tree = ast.parse(inspect.getsource(m.dump_stacks))
    calls = {
        (node.func.value.id, node.func.attr)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
    }
    assert ("sys", "_current_frames") in calls
    assert ("traceback", "extract_stack") in calls


def test_484_capture_never_suspends_threads_or_changes_global_scheduling():
    tree = ast.parse(inspect.getsource(m))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "ctypes" not in imported
    assert "faulthandler" not in imported
    forbidden_attrs = {"setswitchinterval", "suspend", "resume", "dump_traceback"}
    used_attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not (used_attrs & forbidden_attrs), (
        f"#484 只允许观测；不得挂起线程或改变全局调度：{sorted(used_attrs & forbidden_attrs)}"
    )
