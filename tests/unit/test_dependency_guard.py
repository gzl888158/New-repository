"""依赖方向守卫（P0-4）单元测试：冻结反向依赖，防止 core/risk/execution 继续相互缠绕。"""
import importlib.util
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "dependency_guard.py"
_spec = importlib.util.spec_from_file_location("dependency_guard", _SCRIPT)
dg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dg)


def _make_tree(root: Path, files: dict) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def test_scan_reverse_edges(tmp_path):
    _make_tree(tmp_path, {
        "core/a.py": "from risk.optimizer import ProfitOptimizer\n",
        "risk/b.py": "from core.models import Position\nfrom core.enums import Side\n",
        "execution/c.py": "from risk.profit_optimizer import ProfitOptimizer\n",
    })
    edges = dg.scan_edges(tmp_path)
    reverse = dg.reverse_view(edges)
    assert reverse == {
        "risk -> core::core.enums": 1,
        "risk -> core::core.models": 1,
        "execution -> risk::risk.profit_optimizer": 1,
    }


def test_new_reverse_edge_fails():
    problems = dg.evaluate({"risk -> core::core.models": 1}, {"reverse_edges": {}})
    assert problems and "新增反向依赖" in problems[0]


def test_growing_reverse_edge_fails():
    problems = dg.evaluate(
        {"execution -> core::core.models": 3},
        {"reverse_edges": {"execution -> core::core.models": 2}},
    )
    assert problems and "增加" in problems[0]


def test_reduction_passes():
    problems = dg.evaluate(
        {"risk -> core::core.models": 1},
        {"reverse_edges": {"risk -> core::core.models": 4}},
    )
    assert problems == []


def test_update_then_check_roundtrip(tmp_path, monkeypatch):
    _make_tree(tmp_path, {
        "core/a.py": "from risk.q import Q\n",
        "risk/b.py": "from core.models import Position\n",
    })
    target = tmp_path / "baseline.json"
    monkeypatch.setattr(dg, "baseline_path", lambda root: target)
    snapshot = dg.update(tmp_path)
    assert target.exists()
    assert snapshot["reverse_edges"] == {"risk -> core::core.models": 1}
    problems, current, _ = dg.check(tmp_path)
    assert problems == [] and current


def test_live_repo_matches_committed_baseline():
    problems, current, baseline = dg.check(_REPO)
    assert problems == [], (
        "依赖方向守卫未通过：\n" + "\n".join(problems)
        + "\n\n反向依赖应收敛（迁移到 kernel/ 或 core.interfaces），"
          "如确认新增请执行 python scripts/dependency_guard.py --update 并说明理由"
    )
    # 允许逐 key 收敛（减少是解耦进展），但不得出现基线外的新反向依赖
    allowed = baseline["reverse_edges"]
    assert set(current) <= set(allowed)
    assert all(current[key] <= allowed[key] for key in current)
