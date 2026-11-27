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
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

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


def _text() -> str:
    return io.open(str(LEDGER), encoding="utf-8").read()


def _lines() -> list[str]:
    return _text().split("\n")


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


# ── #299：取证面闭合（引用存在 ∧ 已入库 ∧ 可逐条核对）───────────────────
# 第 71 轮台账点名的证据有 5 个从未入库、3 个磁盘不存在；第 72 轮又查出那条 brace 简写
# 的展开里**有一个文件名根本不存在**（`_r71_288_289_pre_fix.txt`）。所以「引用」也是谓词，
# 而且判红条件不能只有"文件不存在"——简写即便展开全对，读者与门禁都无法逐条核对。

def _run_in(cwd, *args) -> subprocess.CompletedProcess:
    """在指定仓库根跑门禁：`docs/ops/…` 引用按 CWD 解析，所以要能换根。"""
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(GATE), *args],
        cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def _sandbox(tmp_path, files=(), citations=()):
    """造「仓库根＝tmp_path」的最小树：`docs/ops/` 放 files，候选行点名 citations。"""
    (tmp_path / "docs" / "ops").mkdir(parents=True, exist_ok=True)
    for name in files:
        (tmp_path / "docs" / "ops" / name).write_text("evidence\n", encoding="utf-8")
    body = "、".join(f"`{c}`" for c in citations)
    cand = tmp_path / "row.txt"
    cand.write_text(f"| 2026-11-24 11:0x | 第 九十九 轮 | 问题 | 取证：{body} |\n", encoding="utf-8")
    return cand


def test_299_citation_of_nonexistent_evidence_is_refused(tmp_path):
    cand = _sandbox(tmp_path, files=[], citations=["docs/ops/_ghost.txt"])
    res = _run_in(tmp_path, "--check-file", str(cand))
    assert res.returncode != 0, f"引用了不存在的证据竟然过了闸：{res.stdout}"
    assert "不存在" in (res.stderr + res.stdout)


def test_299_existing_qualified_citation_passes(tmp_path):
    cand = _sandbox(tmp_path, files=["_real.txt"], citations=["docs/ops/_real.txt"])
    res = _run_in(tmp_path, "--check-file", str(cand))
    assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"


def test_299_brace_shorthand_is_red_even_when_expansions_exist(tmp_path):
    """本条是 #299 的核心：简写**不是**"只计数不判红"。

    两份展开都在磁盘上，判据仍然红——因为台账要能被下一轮机器复核，而 brace 写法
    让复核者自己决定核对了几条（r71 那条的展开里就混着一个不存在的文件名）。
    """
    cand = _sandbox(tmp_path, files=["_r9_1_pre.txt", "_r9_2_pre.txt"],
                    citations=["docs/ops/_r9_{1,2}_pre.txt"])
    res = _run_in(tmp_path, "--check-file", str(cand))
    assert res.returncode != 0, "brace 简写引用竟然算闭合——取证面又变成人工扫的"
    assert "简写" in (res.stderr + res.stdout)


def test_299_star_glob_is_refused_too(tmp_path):
    cand = _sandbox(tmp_path, files=["_a.txt"], citations=["docs/ops/_*.txt"])
    res = _run_in(tmp_path, "--check-file", str(cand))
    assert res.returncode != 0
    assert "简写" in (res.stderr + res.stdout)


def test_299_jsonl_citation_is_not_read_as_json(tmp_path):
    """谓词右边界：`_x.jsonl` 若被 `json` 分支提前收下，门禁按一个不存在的 `_x.json` 判红。

    第 72 轮自查出的自造缺陷（EXT 里 `json` 排在 `jsonl` 前 + 没有右边界）。散文里跑
    `findall` 没有闭合反引号逼出回溯，所以边界必须显式写出来——这条钉的是**谓词形状**，
    下一轮引用 `docs/ops/…conflicts…jsonl` 时它才会红在真原因上。
    """
    cand = _sandbox(tmp_path, files=["_sample.jsonl"], citations=["docs/ops/_sample.jsonl"])
    names, _ = gate.referenced_evidence(cand.read_text(encoding="utf-8"))
    assert names == {"docs/ops/_sample.jsonl"}, f"引用被截断成 {names}"
    res = _run_in(tmp_path, "--check-file", str(cand))
    assert res.returncode == 0, f"`.jsonl` 引用被读成 `.json` ⇒ 自造的假过期：\n{res.stdout}\n{res.stderr}"


def test_299_bare_filename_unique_to_docs_ops_is_a_citation(tmp_path, monkeypatch):
    """`` `_r70_regression.txt` `` 不带目录，严格式看不见——实测台账有 14 条这种写法。"""
    _sandbox(tmp_path, files=["_r70_regression.txt"])
    monkeypatch.chdir(tmp_path)
    text = "取证：`_r70_regression.txt` 与 `docs/ops/_r70_regression.txt`"
    names, _ = gate.referenced_evidence(text)
    assert "docs/ops/_r70_regression.txt" in names, f"裸文件名没被计入：{names}"


def test_299_bare_name_colliding_with_repo_file_is_not_a_citation(tmp_path, monkeypatch):
    """`main.py` 在仓库根也有 ⇒ 不是证据引用，否则整本台账的散文会误判成红。"""
    (tmp_path / "docs" / "ops").mkdir(parents=True)
    (tmp_path / "docs" / "ops" / "main.py").write_text("x\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("x\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    names, _ = gate.referenced_evidence("见 `main.py` 的入口")
    assert names == set(), f"源码文件名被当成证据引用：{names}"


def test_299_index_and_head_are_two_different_answers(monkeypatch):
    """「已入库」有两个时刻：`git ls-files`＝index，`git ls-tree HEAD`＝历史。

    第 72 轮我自己踩的：`git add` 之后门禁就说"全部已入库"，我据此把台账写成"66 份证据已提交"，
    实测 HEAD 里 76 个、index 里 142 个——**暂存不是提交**。这条把两个答案钉成两个桶，
    并钉住"暂存未提交不判红"（判红会造出"必须先提交才能跑回归"的循环门禁，必被绕）。
    """
    monkeypatch.chdir(ROOT)
    real = "docs/ops/_r71_288_pre_fix.txt"
    assert os.path.exists(real), f"台账史料文件被删，测试前提失效：{real}"
    monkeypatch.setattr(gate, "tracked_paths", lambda paths: (set(paths), None))
    monkeypatch.setattr(gate, "committed_paths", lambda paths: (set(), None))
    ev = gate.audit_evidence(f"取证：`{real}`")
    assert ev["missing"] == [] and ev["untracked"] == [], ev
    assert ev["staged_only"] == [real], f"暂存未提交没有单独成桶：{ev}"
    assert ev["ok"] is True, "暂存未提交不得判红——循环门禁会被绕过（#222/#132 同族）"


def test_299_missing_and_untracked_are_two_different_answers(monkeypatch):
    """「磁盘没有」与「有但没入库」必须分开——折叠成同一个数就看不出是漏提还是漏写。"""
    monkeypatch.chdir(ROOT)   # 引用按 CWD 解析，真实文件名单取自仓库，必须钉住仓库根
    real = "docs/ops/_r71_288_pre_fix.txt"
    assert os.path.exists(real), f"台账史料文件被删，测试前提失效：{real}"
    monkeypatch.setattr(gate, "tracked_paths", lambda paths: ({real}, None))
    ev = gate.audit_evidence(f"取证：`{real}`、`docs/ops/_nope.txt`")
    assert ev["missing"] == ["docs/ops/_nope.txt"]
    assert ev["untracked"] == []
    assert ev["ok"] is False


def test_299_citation_present_but_never_committed_is_red(tmp_path, monkeypatch):
    """r71 的真实形态：文件在磁盘、从未 `git add`——`--evidence`（整本体检口径）必须判红。"""
    cand = _sandbox(tmp_path, files=["_only_local.txt"], citations=["docs/ops/_only_local.txt"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, "tracked_paths", lambda paths: (set(), None))
    ev = gate.audit_evidence(cand.read_text(encoding="utf-8"))
    assert ev["untracked"] == ["docs/ops/_only_local.txt"]
    assert ev["missing"] == [] and ev["ok"] is False


def test_299_git_unavailable_is_not_read_as_untracked(tmp_path):
    """git 问不成＝**无法核对**（rc 2），不得折成「全部未入库」（#245 假缺席同一课）。"""
    cand = _sandbox(tmp_path, files=["_real.txt"], citations=["docs/ops/_real.txt"])
    ledger = tmp_path / "docs" / "ops_action_ledger.md"
    ledger.write_text(cand.read_text(encoding="utf-8"), encoding="utf-8")
    res = _run_in(tmp_path, "--evidence", "--path", str(ledger))
    assert res.returncode == 2, f"git 不可用应退 2（无法核对），实退 {res.returncode}：{res.stdout}"
    assert "无法核对" in (res.stderr + res.stdout)
    # 判词里出现「未入库」三个字＝把问不成当成了答案（上面那句「不是『未入库』」是解释，不是判定）
    assert "引用了未入库的证据" not in (res.stderr + res.stdout)


def test_299_live_ledger_evidence_surface_is_closed():
    """棘轮：整本台账的点名证据必须存在∧入库∧可逐条核对；红＝有人写了查不到的引用。

    这条**故意不用**合成沙箱——它的作用是把「本轮台账引用」钉成磁盘事实（r71 那 5 个
    未入库文件正是靠真实台账才能查出来）。
    """
    res = _run("--evidence", "--path", str(LEDGER))
    assert res.returncode == 0, f"取证面不闭合：\n{res.stdout}\n{res.stderr}"
    assert "可逐条核对" in res.stdout


@pytest.mark.parametrize("where", ["scripts", "outside", "tmp"])
def test_299_cli_answer_does_not_depend_on_the_callers_cwd(tmp_path, where):
    """#442：CLI 不得回答「恰好从调用方目录看」的那份事实。

    假红现场：`tests/unit/test_process_scope.py` 在收集期被 `scripts/start.py` 遮蔽了根
    launcher，那个模块 import 期 `os.chdir(…/scripts)` 把整个 pytest 进程搬走，随后这条棘轮
    把 **99 条磁盘上真实存在**的点名引用报成 `missing`，同时裸文件名那一侧（`os.listdir("docs/ops")`）
    静默归零——引用数从 115 掉到 99 就是它的指纹。根因不是台账、也不是本轮任何 .py 改动，
    是「谓词按 CWD 解析 + 调用方目录被第三方搬走」这两件事叠在一起。
    三个方向都要钉：仓库内的另一个目录、仓库外的目录、以及 pytest 临时目录（那里连 git 都没有）。
    """
    cwd = {"scripts": ROOT / "scripts",
           "outside": Path(os.path.abspath(os.sep)),
           "tmp": tmp_path}[where]
    res = _run_in(cwd, "--evidence", "--path", str(LEDGER))
    assert res.returncode == 0, f"从 {cwd} 调用竟换了答案：\n{res.stdout}\n{res.stderr}"
    assert "可逐条核对" in res.stdout
    baseline = _run("--evidence", "--path", str(LEDGER))
    assert res.stdout == baseline.stdout, (
        f"同一份台账从 {cwd} 与从仓库根读出不同答案：\n"
        f"--- root ---\n{baseline.stdout}\n--- {cwd} ---\n{res.stdout}")


def test_299_default_path_points_at_the_repo_ledger_not_the_callers_cwd(tmp_path):
    """不带 `--path` 时，默认值指的是**本仓库**的台账，不该按调用方目录猜。"""
    res = _run_in(tmp_path, "--evidence")
    assert res.returncode == 0, f"默认台账路径被调用方目录带偏：\n{res.stdout}\n{res.stderr}"
    assert str(LEDGER) in res.stdout


@pytest.mark.parametrize("probe", [
    str(ROOT / "sub" / "dir" / "row.txt"),          # 仓库里不存在的深处
    os.path.join(os.path.abspath(os.sep), "x.txt"),  # 盘根旁边，往上没有 `docs/`
    str(Path.cwd() / "docs" / "ops_action_ledger.md"),
])
def test_299_citation_root_returns_instead_of_spinning(probe):
    """#442 的**自造缺陷**钉子：我第一版把 `cur = parent` 漏写，CLI 既不答也不退。

    挂死的比错误的判词更坏——`--evidence` 卡住时调用方拿到的是超时/空输出，
    「跑不起来的门禁」又伪装成「跑过的门禁」（#53/#182/#218 同族）。所以这里用线程 + join
    把「没返回」直接判成红，而不是靠 pytest-timeout 兜（整轮回归被拖 60 s 也是一种伪装）。
    """
    import threading

    done: list[str] = []
    th = threading.Thread(target=lambda: done.append(gate._citation_root(probe)), daemon=True)
    th.start()
    th.join(5)
    assert done, f"`_citation_root({probe})` 5 s 内没返回＝无上界循环"
    assert os.path.isdir(done[0]), f"解析出的根不是目录：{done[0]}"


# ── #299 作用域边界：`scripts/ops` 只进「新增行」那一侧，整本台账只报不判 ──

def test_299_new_row_scripts_probe_citation_must_exist(tmp_path):
    """新行点名 `scripts/ops/` 探针而磁盘没有 ⇒ 判红（下一轮照引用去找就是断链）。"""
    cand = _sandbox(tmp_path, files=[], citations=[])
    (tmp_path / "scripts" / "ops").mkdir(parents=True)
    cand.write_text("| 2026-11-24 12:0x | 第 九十九 轮 | 问题 | 探针 `scripts/ops/_ghost.py` |\n",
                    encoding="utf-8")
    res = _run_in(tmp_path, "--check-file", str(cand))
    assert res.returncode != 0, f"新行引用了不存在的探针竟然过了闸：{res.stdout}"
    assert "不存在" in (res.stderr + res.stdout)


def test_299_new_row_existing_scripts_probe_passes(tmp_path):
    cand = _sandbox(tmp_path, files=[], citations=[])
    (tmp_path / "scripts" / "ops").mkdir(parents=True)
    (tmp_path / "scripts" / "ops" / "_real_probe.py").write_text("x\n", encoding="utf-8")
    cand.write_text("| 2026-11-24 12:0x | 第 九十九 轮 | 问题 | 探针 `scripts/ops/_real_probe.py` |\n",
                    encoding="utf-8")
    res = _run_in(tmp_path, "--check-file", str(cand))
    assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"


def test_299_outside_scope_is_reported_while_staying_green():
    """边界的形状：门禁**绿**，同时把看不见的一侧**报出非零条数**——两个都要，缺一即假闭合。

    第 72 轮普查实测：台账把 `scripts/ops/stop.py` 写成「在本树不存在」是**真话**（反例散文），
    把已归档的 `_fix_125_cancel_manual_algos.py` 写成旧路径是**过期引用**。两者字面同形，
    存在性谓词无法区分 ⇒ 对整本台账判红＝把真话判红＝奖励不写（r50 更正过的同一反模式）。
    打印的数字必须与谓词自己算出来的一致，否则"报了"又是一句没法核对的话。
    """
    out = gate.outside_scope_inventory(_text())
    assert out["scripts_ops"] >= 1, "台账已不引用任何 scripts/ops 探针 ⇒ 本条前提失效"
    res = _run("--evidence", "--path", str(LEDGER))
    assert res.returncode == 0, f"边界不该判红却红了：\n{res.stdout}\n{res.stderr}"
    assert "只报不判" in res.stdout
    assert f"探针 {out['scripts_ops']} 条" in res.stdout, f"打印条数 ≠ 谓词条数：{res.stdout}"
    assert f"不存在 {len(out['missing'])} 条" in res.stdout


