# -*- coding: utf-8 -*-
r"""#217 台账摘要行列结构门禁的测试（第 49 轮）。

覆盖：
  1. 畸形候选行（裸竖线 ⇒ 列数溢出）被 `--check-file` 拒绝＝能力移除，不是劝导。
  2. 转义写法（`\\|`）通过——修向不是"禁用竖线"，而是"必须转义"。
  3. 谓词分歧用**合成台账**钉死（裸计数 vs 未转义计数），不依赖实盘文件的陈旧快照。
  4. 门禁对**新增**行是拦截，对**历史**行是报告；第 50 轮把 3 条历史畸形行做成了
     纯转义修复（只加反斜杠、正文逐字节不变），所以本文件不再断言"台账必须是脏的"。

= 第 50 轮的自我更正 =
第 49 轮把这 3 行钉成 `MALFORMED` 常量、并断言 `--path` 的 returncode **必须为 1**。
那是把"陈旧快照"当判据：一旦有人修好，门禁反而红，等于奖励不修。
本轮改谓词形状——分歧集必须是**当前**含 `\|` 的行，实盘台账必须是 0 畸形、rc=0。

= 为什么这个文件必须在 `tests/` 下（本轮的自我更正）=
第一版写在 `scripts/ops/`，而 `pyproject.toml:74` 的 `testpaths = ["tests"]`
和 `scripts/ops/run_regression_lowprio.ps1:31` 的 `pytest tests/` 都不收集它
⇒ 第 49 轮那次全量回归 6480 = 6466 + 14（只有 #218/#220 那 14 条进来了），
这 4 条**从未在门禁里跑过**。"写了测试"和"测试被执行"是两件事，
放在回归不覆盖的目录＝又造出一个不可证伪的门禁（#132/#145 同族）。

= census 的**身份**谓词，不是**行号**谓词 =
摘要行插在表顶 ⇒ 行号全体位移，钉 `== [13, 14, 45]` 的测试在我写第 49 轮那一行时
就会自己变红（把"历史畸形"和"我新增了合法行"混成同一个信号）。
按「第 N 轮」取身份，行号只做信息位；`rows` 用 `>=` 而不是 `==`。
"""
from __future__ import annotations

import io
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "scripts" / "ledger_row_gate.py"
LEDGER = ROOT / "docs" / "ops_action_ledger.md"
sys.path.insert(0, str(GATE.parent))

import ledger_row_gate as gate  # noqa: E402

GOOD = "| 2026-11-20 21:0x–21:3x | 第四十九轮 | 问题 | 处置：UNI\\|grid、AVAX\\|grid 拉黑 |"
BAD = "| 2026-11-20 21:0x–21:3x | 第四十九轮 | 问题 | 处置：UNI|grid、AVAX|grid 拉黑 |"

# 第 49 轮 20:5x 的实盘快照（值＝(裸竖线数, 未转义竖线数)）——只作史料，不再当判据：
#   畸形 MALFORMED = {"第四十五轮": (10, 10), "第四十四轮": (7, 7), "第十二轮": (6, 6)}
#   冤枉 NAIVE_ONLY = {"第四十二轮": (7, 5), "第二十八轮": (6, 5)}  ← 竖线写作 `\|`，GFM 不分列
# 判据改成形状：`naive` 分歧集 == 当前含 `\|` 的行集（见 test_predicate_divergence…）。


def _run(*args) -> subprocess.CompletedProcess:
    """跑门禁 CLI。本轮踩过的坑写在这儿，免得下次又"以为门禁跑过了"：
      · `-X utf8` 误写成 `-X utf-8` ⇒ 解释器**静默忽略**该选项，子进程退回控制台 cp936，
        中文判词变 GBK；调用方按 UTF-8 解码抛 UnicodeDecodeError，
        `subprocess` 把那条流置成 None ⇒ 「跑不起来的门禁」伪装成「跑过的门禁」
        （与 #53/#182/#218 同族：没做成必须看得见）。
      · encoding 之外再给 errors="replace"：解码永远不再吞掉判定。
        判词本身是 UTF-8 由门禁自己的 `_force_utf8_streams()` 保证，不靠调用方传 `-X`，
        所以下面每条测试里断中文关键字＝**编码契约**也一并被验。
    """
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(GATE), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def _lines() -> list[str]:
    return io.open(str(LEDGER), encoding="utf-8").read().split("\n")


def _round_key(line: str) -> str:
    """摘要行的稳定身份＝概览里的「第 N 轮」；取不到就退回日期段。"""
    m = re.search(r"第[一二三四五六七八九十百零〇]+轮", line)
    return m.group(0) if m else line.split("|")[1].strip()


ESC = chr(92) + chr(124)  # 台账里的转义竖线写法 `\|`（裸计数会把它也算进列数）


def _rows_by_key() -> dict[str, str]:
    """摘要行的身份 → 原文；行号随插行位移，所以只按身份取。"""
    return {_round_key(line): line for line in _lines() if gate.ROW_START.match(line)}


def _census() -> tuple[int, dict[str, tuple[int, int]], dict[str, tuple[int, int]]]:
    lines = _lines()
    rows = {i: lines[i - 1] for i in range(1, len(lines) + 1)
            if gate.ROW_START.match(lines[i - 1])}
    aware, naive = {}, {}
    for lineno, line in rows.items():
        escapes = len(gate.UNESCAPED_PIPE.findall(line))
        if gate.audit_row(line):
            aware[_round_key(line)] = (line.count("|"), escapes)
        if line.count("|") != 5:
            naive[_round_key(line)] = (line.count("|"), escapes)
    return len(rows), aware, naive


def test_a_bare_pipe_row_is_refused_before_it_reaches_the_ledger(tmp_path):
    """能力移除，不是劝导：畸形行**进不了**台账。"""
    cand = tmp_path / "row.txt"
    cand.write_text(BAD + "\n", encoding="utf-8")
    res = _run("--check-file", str(cand))
    assert res.returncode != 0, f"裸竖线行竟然过了闸：{res.stdout}"
    assert "未转义竖线" in (res.stderr + res.stdout)


def test_an_escaped_pipe_row_passes(tmp_path):
    cand = tmp_path / "row.txt"
    cand.write_text(GOOD + "\n", encoding="utf-8")
    res = _run("--check-file", str(cand))
    assert res.returncode == 0, res.stderr


def test_audit_row_agrees_with_the_cli():
    assert gate.audit_row(BAD) is not None
    assert gate.audit_row(GOOD) is None


def test_the_gate_is_collected_by_the_authoritative_regression():
    """把"这个文件在不在回归里"本身变成可证伪的一条。"""
    cfg = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    ps1 = (ROOT / "scripts" / "ops" / "run_regression_lowprio.ps1").read_text(encoding="utf-8")
    assert "tests" in re.search(r"testpaths\s*=\s*\[[^\]]*\]", cfg).group(0)
    assert "pytest', 'tests/" in ps1
    assert Path(__file__).resolve().parents[1].name == "tests", "移到 tests/ 之外＝门禁失效"


def test_live_census_is_reproducible_with_both_predicates():
    """谓词口径钉成**形状**，不钉当年的数字（第 50 轮改的，理由见模块头）。

    - 第 48 轮日报 §62 用裸计数 `count('|') != 5`，本门禁用未转义计数；
      第 49 轮实测 5 行 vs 3 行，第 50 轮转义修复后是「冤枉若干行 / 畸形 0 行」。
    - 「第四十二轮/第二十八轮」当年被裸计数冤枉，因为它们的竖线写作 `\\|`，
      GFM 里是字面竖线、不分列 ⇒ 换谓词不改口径＝假修复，这条把差异**解释**出来：
      `naive` 分歧集必须**恰好等于**当前含 `\\|` 的行集。
    """
    rows, aware, naive = _census()
    assert rows >= 61, f"摘要行数少于 census 基线：{rows}"
    assert aware == {}, f"#217 门禁谓词下出现新的掉列行（会被 GFM 静默吞掉）：{aware}"
    by_key = _rows_by_key()
    escaped = {k for k, line in by_key.items() if ESC in line}
    assert set(naive) == escaped, (
        f"裸计数的分歧集 ≠ 转义行集 ⇒ 谓词差异没被解释\n"
        f"  仅裸计数报出（多报）= {sorted(set(naive) - escaped)}\n"
        f"  转义行却没报（说明转义没写成 `\\|`）= {sorted(escaped - set(naive))}")
    # 被裸计数冤枉的行，按本门禁谓词必须全部合法
    for key in escaped:
        assert gate.audit_row(by_key[key]) is None, key


def test_live_ledger_now_passes_the_gate():
    """第 50 轮把 3 条历史畸形行修成合法转义（正文逐字节不变，只加反斜杠）。

    上一版这里断言 `returncode == 1`，等于把"台账必须是脏的"钉成契约：谁修好谁变红。
    现在反过来钉 rc==0——门禁红＝有人新写进了掉列行，这才是它该有的信号。
    """
    res = _run("--path", str(LEDGER))
    assert res.returncode == 0, f"台账摘要区出现畸形行：\n{res.stdout}\n{res.stderr}"
