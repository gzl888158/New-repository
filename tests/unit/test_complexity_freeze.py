"""复杂度冻结门禁（#5）单元测试
================================
用临时目录构造迷你"生产树"验证三条冻结规则，外加真实仓库元门禁。
"""
import importlib.util
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "complexity_freeze.py"
_spec = importlib.util.spec_from_file_location("complexity_freeze", _SCRIPT)
cf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cf)


# ── 临时生产树夹具 ────────────────────────────────────────────

def _make_tree(root: Path, files: dict) -> None:
    """files: {相对路径: 内容(str 或 bytes)}；core/ 为 PRODUCTION_DIRS 内目录。"""
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")


def _func_n_lines(name: str, n: int, indent_body=True) -> str:
    """生成恰好 n 行跨度的函数（def 行 + n-1 个 pass/注释行）。"""
    body_line = "    pass" if indent_body else "pass"
    lines = [f"def {name}():"] + [body_line] * (n - 1)
    return "\n".join(lines) + "\n"


@pytest.fixture
def tree(tmp_path):
    """基线树：core/a.py 含一个 160 行存量长函数；core/b.py 小文件。"""
    _make_tree(tmp_path, {
        "core/a.py": _func_n_lines("legacy_giant", 160),
        "core/b.py": "x = 1\ny = 2\n",
        # 根目录：生产入口保留，下划线临时脚本与验证脚本必须排除
        "main.py": "print('live')\n",
        "_diag_tmp.py": "print('should be excluded')\n",
        "verify_three_layer_fix.py": "print('excluded too')\n",
        # 非生产目录不应计入
        "scripts/tool.py": "print('tool')\n",
        "tests/unit/test_x.py": "def test_x(): pass\n",
        "core/__pycache__/a.cpython-312.pyc": b"",
    })
    return tmp_path


def _baseline(tree):
    return cf.scan(tree, soft_limit=150)


def _violations(tree, baseline=None):
    baseline = baseline or _baseline(tree)
    snap = cf.scan(tree, int(baseline.get("func_soft_limit", 150)))
    v, infos = cf.evaluate(snap, baseline)
    return v, infos, snap


# ── 枚举口径 ──────────────────────────────────────────────────

def test_scan_excludes_non_production_paths(tree):
    snap = cf.scan(tree)
    assert set(snap["files"]) == {"core/a.py", "core/b.py", "main.py"}
    # __pycache__ 内 .pyc 本就不匹配 *.py；核心断言 scripts/tests/根临时脚本被排除
    assert "scripts/tool.py" not in snap["files"]
    assert "tests/unit/test_x.py" not in snap["files"]
    assert "_diag_tmp.py" not in snap["files"]
    assert "verify_three_layer_fix.py" not in snap["files"]


def test_scan_records_only_long_functions(tree):
    snap = cf.scan(tree, soft_limit=150)
    assert "core/a.py::legacy_giant" in snap["functions"]
    assert snap["functions"]["core/a.py::legacy_giant"] == 160
    # b.py / main.py 无函数或仅小函数，不应出现
    assert all(not k.startswith("core/b.py") for k in snap["functions"])


# ── 规则 A：总 LOC 净冻结 ─────────────────────────────────────

def test_rule_a_growth_violated(tree):
    baseline = _baseline(tree)
    (tree / "core" / "b.py").write_text("x = 1\ny = 2\nz = 3\nw = 4\n", encoding="utf-8")
    v, _, _ = _violations(tree, baseline)
    assert any("[A]" in x and "LOC 净增长 +2" in x for x in v)


def test_pass_when_unchanged(tree):
    v, infos, _ = _violations(tree)
    assert v == [] and infos == []


def test_pass_when_lines_deleted(tree):
    baseline = _baseline(tree)
    (tree / "core" / "b.py").write_text("x = 1\n", encoding="utf-8")
    v, _, snap = _violations(tree, baseline)
    assert v == []
    assert snap["total_loc"] == baseline["total_loc"] - 1


# ── 规则 B：存量文件冻结 ──────────────────────────────────────

def test_rule_b_file_growth_violated_even_if_total_shrinks(tree):
    """a.py +5 行、b.py -10 行：总量下降，但存量 a.py 膨胀仍须拦截。"""
    baseline = _baseline(tree)
    (tree / "core" / "a.py").write_text(
        _func_n_lines("legacy_giant", 160) + "# extra\n# extra\n", encoding="utf-8")
    (tree / "core" / "b.py").write_text("\n" * 0 + "x = 1\n", encoding="utf-8")
    v, _, _ = _violations(tree, baseline)
    assert any("[B]" in x and "core/a.py" in x for x in v)


def test_rule_b_new_file_allowed_when_total_within_baseline(tree):
    """新文件出现但靠存量删减使总量未超：允许，仅 info 提示。"""
    baseline = _baseline(tree)
    # a.py 是 160 行；删掉 6 行，新增 4 行文件 → 净 -2
    (tree / "core" / "a.py").write_text(_func_n_lines("legacy_giant", 154),
                                        encoding="utf-8")
    (tree / "core" / "new_module.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\n",
                                                  encoding="utf-8")
    v, infos, snap = _violations(tree, baseline)
    assert v == []
    assert any("core/new_module.py" in i for i in infos)
    assert snap["total_loc"] <= baseline["total_loc"]


# ── 规则 C：超长函数 ──────────────────────────────────────────

def test_rule_c_existing_long_function_growth_violated(tree):
    baseline = _baseline(tree)
    (tree / "core" / "a.py").write_text(_func_n_lines("legacy_giant", 161),
                                        encoding="utf-8")
    # 同步在 b.py 删减 1 行抵消总量，隔离规则 C
    (tree / "core" / "b.py").write_text("x = 1\n", encoding="utf-8")
    v, _, _ = _violations(tree, baseline)
    assert any("[C]" in x and "legacy_giant" in x and "160 -> 161" in x for x in v)


def test_rule_c_new_function_at_soft_limit_violated(tree):
    baseline = _baseline(tree)
    # b.py 原本 2 行；放一个恰好 150 行的新函数（+148 行），
    # 同时 a.py 删减足够多让总量不超，隔离规则 C
    (tree / "core" / "a.py").write_text(_func_n_lines("legacy_giant", 12),
                                        encoding="utf-8")
    (tree / "core" / "b.py").write_text(_func_n_lines("brand_new_giant", 150),
                                        encoding="utf-8")
    v, _, _ = _violations(tree, baseline)
    assert any("[C]" in x and "brand_new_giant" in x for x in v)


def test_rule_c_new_function_under_soft_limit_ok(tree):
    baseline = _baseline(tree)
    (tree / "core" / "a.py").write_text(
        _func_n_lines("legacy_giant", 12) + _func_n_lines("small_helper", 149) + "\n",
        encoding="utf-8")
    # a.py 从 160 行变为 12+149+1=162 行 → 存量文件膨胀 2 行，靠 b.py 删减抵消
    (tree / "core" / "b.py").write_text("", encoding="utf-8")
    v, _, _ = _violations(tree, baseline)
    # 149 行新函数不触发 C；legacy_giant 缩短到 12 行后掉出基线 keys →
    # 但缩短不是增长，且 12 < 150 不在快照 functions 中，故无 C 违规
    c_violations = [x for x in v if "[C]" in x]
    assert c_violations == []


# ── 基线 IO ───────────────────────────────────────────────────

def test_check_missing_baseline_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(cf, "baseline_path",
                        lambda root: tmp_path / "nope.json")
    with pytest.raises(FileNotFoundError):
        cf.check(tmp_path)


def test_update_then_check_roundtrip(tmp_path, monkeypatch):
    _make_tree(tmp_path, {"core/a.py": "a = 1\n", "main.py": "live\n"})
    target = tmp_path / "baseline.json"
    monkeypatch.setattr(cf, "baseline_path", lambda root: target)
    snap = cf.update(tmp_path)
    assert target.exists()
    assert snap["total_loc"] == 2
    v, infos, _, _ = cf.check(tmp_path)
    assert v == []


# ── 真实仓库元门禁（冻结本体）─────────────────────────────────

def test_live_repo_matches_committed_baseline():
    """生产代码复杂度必须与冻结基线一致；净增长须显式 --update 留痕。"""
    violations, infos, snapshot, baseline = cf.check(_REPO)
    assert violations == [], (
        "复杂度冻结门禁未通过：\n" + "\n".join(violations)
        + "\n\n如确认接受增长，执行 python scripts/complexity_freeze.py --update "
          "并在汇报中说明净增行数与理由")
    assert snapshot["func_soft_limit"] == baseline["func_soft_limit"]
