"""架构耦合指标门禁（P2-3）单元测试
=====================================
用临时目录构造迷你"包树"验证三条规则（环 / fan-out / fan-in 仅报告），
外加真实仓库元门禁。
"""
import importlib.util
import json
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "architecture_metrics.py"
_spec = importlib.util.spec_from_file_location("architecture_metrics", _SCRIPT)
am = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(am)


def _make_tree(root: Path, files: dict) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


@pytest.fixture
def tree(tmp_path):
    """基线树：core -> utils 单向；risk/runtime 各依赖 utils 与 core。"""
    _make_tree(tmp_path, {
        "core/__init__.py": "",
        "core/a.py": "from utils.helpers import safe_float\n",
        "utils/__init__.py": "",
        "utils/helpers.py": "def safe_float(v, d=0.0):\n    return d\n",
        "risk/__init__.py": "",
        "risk/b.py": "from core.a import x\nfrom utils.helpers import safe_float\n",
        # 非生产目录 / 包内自引用不应计入
        "scripts/tool.py": "from core.a import x\n",
        "tests/unit/test_x.py": "from core.a import x\n",
        "core/c.py": "from core.a import x\n",
    })
    return tmp_path


def _baseline(tree):
    return am.scan(tree)


def _violations(tree, baseline=None):
    baseline = baseline or _baseline(tree)
    snap = am.scan(tree)
    v, infos = am.evaluate(snap, baseline)
    return v, infos, snap


# ── 采集口径 ──────────────────────────────────────────────────

def test_collect_edges_package_level(tree):
    edges = am.collect_edges(tree)
    assert edges["core"] == {"utils"}
    assert edges["risk"] == {"core", "utils"}
    assert edges["utils"] == set()


def test_collect_packages_excludes_non_production_and_root_entries(tree):
    assert am.collect_packages(tree) == ["core", "risk", "utils"]


def test_intra_package_import_ignored(tree):
    """core/c.py -> core.a 属包内引用，不应出现在 core 的 fan-out。"""
    assert "core" not in am.collect_edges(tree)["core"]


def test_metrics_reports_cycle(tree):
    _make_tree(tree, {"utils/helpers.py": "from core.a import x\n"})
    snap = am.metrics(am.collect_edges(tree))
    assert "core <-> utils" in snap["cycles"]


def test_metrics_fan_in(tree):
    snap = am.metrics(am.collect_edges(tree))
    assert snap["fan_in"]["utils"] == ["core", "risk"]
    assert snap["fan_in"]["core"] == ["risk"]


# ── 规则 A：新增环 ────────────────────────────────────────────

def test_rule_a_new_cycle_violated(tree):
    baseline = _baseline(tree)
    _make_tree(tree, {"utils/helpers.py": "from core.a import x\n"})
    v, _, _ = _violations(tree, baseline)
    assert any("[A]" in x and "core <-> utils" in x for x in v)


def test_rule_a_existing_cycle_frozen_not_reported(tree):
    _make_tree(tree, {"utils/helpers.py": "from core.a import x\n"})
    baseline = _baseline(tree)
    v, _, _ = _violations(tree, baseline)
    assert v == []


def test_rule_a_cycle_removal_reduces_cleanly(tree):
    _make_tree(tree, {"utils/helpers.py": "from core.a import x\n"})
    baseline = _baseline(tree)
    # 消除环：utils 不再反向依赖 core
    _make_tree(tree, {"utils/helpers.py": "def safe_float(v, d=0.0):\n    return d\n"})
    v, _, snap = _violations(tree, baseline)
    assert v == []
    assert snap["cycles"] == []


# ── 规则 B：fan-out 新增依赖 ──────────────────────────────────

def test_rule_b_new_fan_out_violated(tree):
    baseline = _baseline(tree)
    _make_tree(tree, {"utils/helpers.py": "import json\nfrom risk.b import y\n"})
    v, _, _ = _violations(tree, baseline)
    assert any("[B]" in x and "utils 新增依赖 risk" in x for x in v)


def test_rule_b_fan_out_reduction_allowed(tree):
    baseline = _baseline(tree)
    _make_tree(tree, {"risk/b.py": "from utils.helpers import safe_float\n"})
    v, _, snap = _violations(tree, baseline)
    assert v == []
    assert snap["fan_out"]["risk"] == ["utils"]


def test_rule_b_new_package_with_dependencies_violated(tree):
    """首次纳入扫描的包＝无历史可比：必须仍然红，但不得谎称「新增依赖」（#292）。

    旧措辞把 `analysis 新增依赖 core` 当成结论，而基线里根本没有 analysis 这一行，
    差集是从空集算起的——与「既有耦合因扩面才首次可见」输出形状相同、归属相反。
    """
    baseline = _baseline(tree)
    _make_tree(tree, {
        "analysis/__init__.py": "",
        "analysis/c.py": "from core.a import x\n",
    })
    v, _, _ = _violations(tree, baseline)
    assert any("[B]" in x and "analysis 首次纳入扫描" in x and "core" in x for x in v), v
    assert any(x.startswith("[S] 口径扩面：analysis") for x in v), v
    assert not any("analysis 新增依赖" in x for x in v), (
        "#292：无历史的包被说成新增依赖＝门禁输出反向结论：" + str(v))


def test_rule_s_tag_line_carries_only_its_own_tag(tree):
    """一行一个标签：[S] 说明里嵌 [A]/[B] 会让按标签取判词的谓词误命中（#289 同族）。"""
    baseline = _baseline(tree)
    _make_tree(tree, {
        "analysis/__init__.py": "",
        "analysis/c.py": "from utils.helpers import safe_float\n",
    })
    v, _, _ = _violations(tree, baseline)
    scope_lines = [x for x in v if x.startswith("[S]")]
    assert scope_lines, v
    assert not any(tag in line for line in scope_lines for tag in ("[A]", "[B]")), scope_lines


# ── fan-in 仅报告 ────────────────────────────────────────────

def test_fan_in_growth_is_info_not_violation(tree):
    baseline = _baseline(tree)
    _make_tree(tree, {"analysis/__init__.py": "", "analysis/c.py": "from utils.helpers import safe_float\n"})
    v, _, _ = _violations(tree, baseline)
    assert not any("fan-in" in x or "[A]" in x for x in v)


def test_high_fan_in_hub_reported(tree):
    baseline = _baseline(tree)
    # 让 utils 被 8 个包依赖（新增 6 个只依赖 utils 的生产包）
    files = {"utils/helpers.py": "def safe_float(v, d=0.0):\n    return d\n"}
    for name in ("analysis", "app", "backtest", "configs", "data", "decision"):
        files[f"{name}/__init__.py"] = ""
        files[f"{name}/m.py"] = "from utils.helpers import safe_float\n"
    _make_tree(tree, files)
    _, infos, _ = _violations(tree, baseline)
    assert any("utils(8)" in i for i in infos)


# ── 基线 IO ───────────────────────────────────────────────────

def test_check_missing_baseline_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(am, "baseline_path", lambda root: tmp_path / "nope.json")
    with pytest.raises(FileNotFoundError):
        am.check(tmp_path)


def test_update_then_check_roundtrip(tmp_path, monkeypatch):
    _make_tree(tmp_path, {"core/__init__.py": "", "core/a.py": "x = 1\n"})
    target = tmp_path / "architecture_baseline.json"
    monkeypatch.setattr(am, "baseline_path", lambda root: target)
    am.update(tmp_path)
    assert target.exists()
    assert json.loads(target.read_text(encoding="utf-8"))["fan_out"] == {"core": []}
    v, _, _, _ = am.check(tmp_path)
    assert v == []


# ── 真实仓库元门禁 ────────────────────────────────────────────

def test_live_repo_matches_committed_baseline():
    """包级耦合不得恶化；新增环或 fan-out 须显式 --update 留痕。"""
    violations, _, snapshot, baseline = am.check(_REPO)
    assert violations == [], (
        "架构指标门禁未通过：\n" + "\n".join(violations)
        + "\n\n如确认接受，执行 python scripts/architecture_metrics.py --update 并说明理由"
    )
    assert set(baseline.get("fan_out", {})) <= set(snapshot["fan_out"])
