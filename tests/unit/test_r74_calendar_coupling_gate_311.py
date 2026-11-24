# -*- coding: utf-8 -*-
"""第74轮 #311 常驻门禁：走路由的用例不得把时间锚点写死成日历时间。

为什么这条必须常驻，而不是写在注释里——第 73 轮 14:19 的首跑全量回归正是这样红的
（`docs/ops/_r73_regression_1st_red.txt`，r72 的 #272 用例 12:1x 绿、13:00 之后必红），
而同一族在第 50 轮已登记过一次（#227）。看板只读口调用聚合器时**从不传** `now=`
（`dashboard/regime_arbiter_routes.py:121`、`dashboard/adaptive_audit_routes.py:121`），
聚合器内部一律 `moment = now or datetime.now()`，所以窗与文件年龄都对齐到真实挂钟。

危害不是「跨午夜必红」而是**静默翻转结论**：`docs/ops/_r74_route_clock_proof.txt` 实测同一份
磁盘快照，直调 `now=` 读成 `age=5.0 stale=False`，经路由读成 `age=65062.6 stale=True`
（阈值 `UTILIZATION_STALE_AFTER_SECONDS=180`）——「5 秒前刚写」被看板说成「过期」。

判据唯一实现放在普查探针里（`scripts/ops/_r74_calendar_coupling_census_probe.py`），本文件
import 它——两处各写一份必然漂移（#283 同族）。反证：`docs/ops/_r74_gate_pre_fix_red.txt`
（改前本门禁在 test_258 的 3 个路由用例上红）。

「钉死」按机制划线，不按字面划线（本轮首版在此犯错，靠新增的合成反例才暴露）：
命中条件是锚点被钉到**固定瞬间**——写死 `datetime(2026,…)`、引用模块级日历常量、
`os.utime` 传字面 epoch，或用例自己内联锚点（第 73 轮那次真红就是这个形态，首版漏判）；
`os.utime(p, (anchor.timestamp(), …))` 里 anchor 来自挂钟则不算——那正是修法本身。
口径收窄已量化披露在 `[SCOPE]` 行（字面判据 3 命中 → 机理判据 0 命中，差集逐条列出）。
正向自证除了合成样本，还直接跑两份**历史原件 blob**（`test_311_predicate_still_catches_the_original_reds`）：
合成正反例只能证明「写了的形态能中」，真出过事的代码能中才算判据有效。
"""

import ast
import glob
import importlib.util
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PROBE_PATH = os.path.join("scripts", "ops", "_r74_calendar_coupling_census_probe.py")

# 生产侧「省略 now= ⇒ 挂钟对齐」的已知接线点；新增必须显式登记（见 test_311_wall_clock_route_registry）。
KNOWN_COUPLED_ROUTES = {
    ("dashboard/adaptive_audit_routes.py", "collect_adaptive_audit"),
    ("dashboard/regime_arbiter_routes.py", "collect_arbiter_audit"),
}
WALL_CLOCK_COLLECTORS = {name for _f, name in KNOWN_COUPLED_ROUTES}


def _probe():
    if getattr(_probe, "mod", None) is not None:
        return _probe.mod
    spec = importlib.util.spec_from_file_location("_r74_census_probe", os.path.join(REPO, PROBE_PATH))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    _probe.mod = mod
    return mod


def _read(rel):
    with open(os.path.join(REPO, rel), encoding="utf-8-sig", errors="replace") as fh:
        return fh.read()


# ── A. 谓词自证：正负例必须先证明判据本身不是空的 ─────────────────────

def test_311_predicate_proves_itself_with_positives_and_negatives():
    """判据必须带自己的分母自证（#303）：合成样本 3 个正例全中、2 个负例全不中。"""
    names, ok = _probe().self_proof()

    assert ok, f"谓词自证失败 ⇒ 全域 0 命中不可信：实际={names} 期望={_probe().SELF_PROOF_EXPECT}"


# ── B. 全域门禁：tests/unit 里不得再有「写死日历 × 驱动路由」──────────

def test_311_no_route_driven_unit_test_pins_a_calendar_clock():
    files, parse_fail, drivers, hits = _probe().scan()

    assert parse_fail == 0, f"解析失败＝普查面不完整，0 命中不可信：{parse_fail}"
    assert files >= 370, f"扫描文件数掉回历史口径以下，判据可能扫错了目录：{files}"
    assert drivers > 0, "没有任何路由驱动用例＝谓词扫了个空，本门禁已失效"
    offenders = [f"{os.path.relpath(p, REPO)}::{name}:{routes} ← {pinned}" for p, name, routes, pinned in hits]
    assert offenders == [], (
        f"路由用例把时间锚点写死成日历时间（共 {drivers} 个路由驱动用例里命中 {len(hits)} 个）："
        f"{offenders}；机理见 docs/ops/_r74_route_clock_proof.txt"
    )


def test_311_denominator_is_reported_not_assumed():
    """分母进结论：扫了多少文件、多少路由驱动用例，不能只报「0 命中」（#297/#303）。"""
    files, parse_fail, drivers, hits = _probe().scan()

    print(f"[r74 #311] files={files} parse_fail={parse_fail} route_driven_tests={drivers} offenders={len(hits)}")
    assert files > 0 and drivers > 0, f"目录或谓词失效：files={files} drivers={drivers}"


# ── B2. 正向自证：谓词必须真能抓到它要防的那两次红（0 命中≠判据有效）────

#: 历史上真实发生过的「写死日历 × 驱动路由」原件（改前 blob，刻意用固定提交而非 HEAD：
#: 修好之后 HEAD 会变绿，用 HEAD 做正向锚＝一次自我作废的门禁）
#: 第 73 轮 14:19 全量回归的首跑红＝`test_272_route_returns_the_audit`（`d1956a8` 之前）
#: 第 74 轮普查命中的 3 个 test_258 路由用例（写死 `NOW` 锚点，本轮修）
HISTORICAL_POSITIVES = [
    ("d1956a8^", "tests/unit/test_r72_arbiter_visibility_272.py", "test_272_route_returns_the_audit"),
    ("79f2871", "tests/unit/test_258_adaptive_audit.py", "test_route_is_registered_and_returns_the_audit"),
]


def _blob(rev, rel):
    import subprocess

    proc = subprocess.run(
        ["git", "show", f"{rev}:{rel}"], cwd=REPO, capture_output=True,
        encoding="utf-8", errors="replace",           # #223：子进程判词必须自定编码
    )
    assert proc.returncode == 0, f"取不到 blob {rev}:{rel}（历史被改写？判据失去正向锚）：{proc.stderr[:200]}"
    return proc.stdout


@pytest.mark.parametrize("rev,rel,name", HISTORICAL_POSITIVES)
def test_311_predicate_still_catches_the_original_reds(rev, rel, name):
    """判据必须能判红它自己登记的两份原件——否则「全域 0 命中」只是判据失效的别名。

    本轮首版就是这个错：它把 `os.utime` 当触发器、又不查用例自身的内联锚点，
    结果对第 73 轮那次真红（内联 `datetime(2026, 11, 24, 12, 0, 0)`）**静默放过**。
    合成正反例只能证明「写了的形态能中」，历史 blob 才证明「真实出事的那份码能中」。
    """
    _drivers, _pinned, offenders = _probe().analyse(_blob(rev, rel))
    flagged = {o[0] for o in offenders}

    assert name in flagged, f"{rev}:{rel} 的 {name} 未被判红＝谓词失效（实际命中={sorted(flagged)}）"


def test_311_head_fixtures_use_wall_clock_anchors():
    """改后对照：同一谓词对当前 HEAD 的这两份文件必须 0 命中（防「判据只认旧码」）。"""
    probe = _probe()
    still = {}
    for rel in ("tests/unit/test_r72_arbiter_visibility_272.py", "tests/unit/test_258_adaptive_audit.py"):
        _d, _p, offenders = probe.analyse(_read(rel))
        if offenders:
            still[rel] = [o[0] for o in offenders]

    assert still == {}, f"已修文件重新出现写死锚点：{still}"


@pytest.mark.parametrize("rel", ["tests/unit/test_258_adaptive_audit.py"])
def test_311_fixed_file_keeps_no_calendar_anchor_at_all(rel):
    """已修的 test_258 里一个写死 `datetime(年,月,日…)` 都不许留（含非路由用例，防回流）。

    作用域刻意只覆盖这一份：非路由用例传了 `now=`，写死时间是确定性的好处大于风险
    （r72 文件里 22 处这样的写法属于这一类——判据必须按机制划线，不能按字面划线）。
    """
    tree = ast.parse(_read(rel))
    left = [n.lineno for n in ast.walk(tree) if _fixed_cal(n)]

    assert left == [], f"{rel} 仍写死日历时间：{left}"


def _fixed_cal(node):
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    base = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
    if base not in ("datetime", "date") or not node.args:
        return False
    return all(isinstance(a, ast.Constant) and isinstance(a.value, int) for a in node.args[:3])


# ── C. 生产侧接线点登记：新增「省略 now=」的路由必须显式承认 ──────────

def _coupled_routes():
    """委托给探针的 `coupled_routes`（全域 ast.walk，含 try/except 兜底分支里的调用）。"""
    coupled, n_files = _probe().coupled_routes(REPO, WALL_CLOCK_COLLECTORS)
    assert n_files >= 30, f"dashboard 路由模块扫描面异常：{n_files}"
    return coupled


def test_311_wall_clock_route_registry_is_closed():
    """登记必须与代码一致：既不能凭空多写（红），也不能漏写新的挂钟接线点（红）。

    漏登记＝有人新加了一个「窗对齐挂钟」的只读口而测试面没人知道，下一轮就又是一次
    「只在 12:00–13:00 为绿」的回归红（#311 的原始形态）。
    """
    coupled = _coupled_routes()

    assert coupled == KNOWN_COUPLED_ROUTES, (
        f"省略 now= 的只读路由与登记表不一致：实际={sorted(coupled)} 登记={sorted(KNOWN_COUPLED_ROUTES)}"
    )
