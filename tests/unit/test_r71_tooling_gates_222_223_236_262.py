# -*- coding: utf-8 -*-
r"""第 71 轮·工具与门禁批（#222 收集面 / #223 编码契约 / #236 背书完整性 / #262 冻结口径）。

四条都在同一族：**门禁没跑过 ≠ 门禁通过**，读不到判词 ≠ 判词是绿的。
每条都配「合成反证」，证明谓词真的会红，而不是恒真。

= #262 =
`complexity_freeze.PRODUCTION_DIRS` 原漏 `dashboard`（38 文件 / 16,083 LOC）与
`visualize`（4 文件）⇒ dashboard_api.py 拆成 34 个模块后「总量看起来没涨」的一半原因
是代码搬出了视野。修向不是「把 dashboard 写进名单」这一行，而是加规则 D：
顶层含 .py 的目录必须显式归类，登记表不得指向不存在的目录，重锚前自检。

= #236 =
第 52 轮 23:39:13 启动回归、23:39:23 又保存 `risk/global_risk.py` ⇒ 背书 `2 failed`
的两个红同因（磁盘基线 + inspect.getsource 读到另一份源码）。
判据＝启动后再保存任何 .py/基线 ⇒ 该份背书作废。现在由 `py_mutation_guard.py` 机器判定。

= #222/#223 =
测试写在 `testpaths` 之外＝写了但从未执行（第 49 轮实证）；
`-X utf-8` 这类拼错被解释器**静默忽略**⇒ 中文判词按 cp936 解码抛错 ⇒ `subprocess`
把该流置 None ⇒ 坏门禁伪装成有结论的门禁。两条都改「穷举 + 通用门禁」而不是单点修补。

= #291（本轮自己制造，第 71 轮）=
本文件要调用的 `run_regression_lowprio.ps1` 加了中文判词后**再也无法解析**：
`.ps1` 无 BOM ⇒ Windows PowerShell 5.1 按 ANSI(cp936) 解码 UTF-8 字节，中文按双字节吞字符，
奇偶错位时把行尾的 `"` 一起吞掉 ⇒ `字符串缺少终止符` ParserError、pytest 从未启动。
改前版本侥幸过（它的中文字节恰好没有跨到引号），所以这是**潜伏脆弱面**而不是本轮新坑。
判据＝含非 ASCII 的 .ps1 必须带 UTF-8 BOM，并逐文件真跑 AST 解析。
"""
from __future__ import annotations

import ast
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_FREEZE = ROOT / "scripts" / "complexity_freeze.py"
_ARCH = ROOT / "scripts" / "architecture_metrics.py"
_GUARD = ROOT / "scripts" / "ops" / "py_mutation_guard.py"
_PS1 = ROOT / "scripts" / "ops" / "run_regression_lowprio.ps1"
_PYPROJECT = ROOT / "pyproject.toml"

_spec = importlib.util.spec_from_file_location("complexity_freeze_r71", _FREEZE)
cf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cf)
_gspec = importlib.util.spec_from_file_location("py_mutation_guard_r71", _GUARD)
pg = importlib.util.module_from_spec(_gspec)
_gspec.loader.exec_module(pg)
_aspec = importlib.util.spec_from_file_location("architecture_metrics_r71", _ARCH)
am = importlib.util.module_from_spec(_aspec)
_aspec.loader.exec_module(am)


# ───────────────────────── #262 冻结口径自检 ─────────────────────────

def test_262_dashboard_and_visualize_are_inside_the_freeze_scope():
    for pkg in ("dashboard", "visualize"):
        assert pkg in cf.PRODUCTION_DIRS, f"{pkg} 必须进生产冻结口径（#262）"
    files = {p.relative_to(ROOT).as_posix() for p in cf.collect_production_files(ROOT)}
    dash = [f for f in files if f.startswith("dashboard/")]
    assert len(dash) >= 38, f"dashboard 实际纳入 {len(dash)} 个文件"
    assert any(f.startswith("visualize/") for f in files), "visualize 未纳入口径"


def test_262_committed_baseline_covers_dashboard_loc():
    """基线必须真的带着 dashboard 的行数——只改名单不重锚＝漏洞仍在。"""
    import json
    baseline = json.loads((ROOT / "scripts" / "complexity_baseline.json").read_text(encoding="utf-8"))
    dash = {k: v for k, v in baseline.get("files", {}).items() if k.startswith("dashboard/")}
    assert len(dash) >= 38, f"基线里 dashboard 文件数={len(dash)}（应 ≥38）"
    assert sum(dash.values()) >= 16000, f"基线里 dashboard LOC={sum(dash.values())}"


def test_262_scope_audit_finds_unclassified_and_phantom(tmp_path):
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "mystery").mkdir()  # 含 .py 却没归类的顶层目录
    (tmp_path / "mystery" / "b.py").write_text("y = 2\n", encoding="utf-8")
    scope = cf.scope_audit(tmp_path)
    assert any("mystery" in line for line in scope["unclassified"]), scope["unclassified"]
    assert any("core" not in line and "不存在" in line for line in scope["phantom"]), scope["phantom"]
    with pytest.raises(RuntimeError, match="拒绝重锚"):
        cf.update(tmp_path)  # 有洞时禁止用 --update 把洞洗成「基线如此」


def test_262_real_repo_scope_is_clean():
    scope = cf.scope_audit(ROOT)
    assert scope["unclassified"] == [], scope["unclassified"]
    assert scope["phantom"] == [], scope["phantom"]


# ─────────────────── #222 测试是否真被权威回归收集 ───────────────────

def _pyproject_testpaths() -> list[str]:
    import tomllib
    with open(_PYPROJECT, "rb") as fh:
        return tomllib.load(fh)["tool"]["pytest"]["ini_options"]["testpaths"]


def _uncollectable_tests(root: Path, testpaths: list[str]) -> list[str]:
    """test_*.py 不在任何 testpaths 之下 ⇒ 写了也永不执行。"""
    skip = {".venv", ".git", "__pycache__", "node_modules", ".pytest_cache"}
    out = []
    for f in sorted(root.rglob("test_*.py")):
        if skip & set(f.parts):
            continue
        rel = f.relative_to(root).as_posix()
        if rel.startswith("testpaths-marker"):  # 合成夹具自指排除
            continue
        top = rel.split("/", 1)[0]
        if top not in testpaths:
            out.append(rel)
    return out


def test_222_predicate_is_falsifiable_on_a_synthetic_repo(tmp_path):
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (tmp_path / "scripts" / "ops").mkdir(parents=True)
    (tmp_path / "scripts" / "ops" / "test_never_run.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    offenders = _uncollectable_tests(tmp_path, ["tests"])
    assert offenders == ["scripts/ops/test_never_run.py"], offenders


def test_222_repository_has_no_uncollectable_test_files():
    offenders = _uncollectable_tests(ROOT, _pyproject_testpaths())
    assert offenders == [], (
        f"{len(offenders)} 个 test_*.py 不在 testpaths 之下，权威回归永不执行："
        + ", ".join(offenders[:10]))


def test_222_authoritative_regression_command_collects_tests_dir():
    """ps1 里的收集口径与 pyproject 必须一致，否则「全量」是假的。"""
    text = _PS1.read_text(encoding="utf-8")
    assert "'pytest', 'tests/'" in text or "pytest tests/" in text, "ps1 不再收集 tests/"
    assert "--ignore=tests/integration/test_capital_integration.py" in text


# ───────────────── #223 子进程判词的编码契约 ─────────────────

_SCAN_GROUPS = (
    tuple(cf.PRODUCTION_DIRS),
    tuple(cf.NON_PRODUCTION_DIRS),
)


def _text_mode_sites_without_contract(root: Path) -> list[str]:
    """返回 `text=True/universal_newlines=True` 却没写 `encoding=` 的 subprocess 站点。"""
    dirs = [d for group in _SCAN_GROUPS for d in group]
    offenders = []
    for d in dirs:
        base = root / d
        if not base.is_dir():
            continue
        for f in sorted(base.rglob("*.py")):
            if "__pycache__" in f.parts:
                continue
            try:
                tree = ast.parse(f.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else None
                if name not in ("run", "check_output", "Popen", "call", "check_call"):
                    continue
                if getattr(getattr(fn, "value", None), "id", None) != "subprocess":
                    continue
                kw = {k.arg: k.value for k in node.keywords}
                text = any(isinstance(kw.get(flag), ast.Constant) and bool(kw[flag].value)
                           for flag in ("text", "universal_newlines"))
                if text and "encoding" not in kw:
                    offenders.append(f"{f.relative_to(root).as_posix()}:{node.lineno}")
    return offenders


def test_223_predicate_is_falsifiable_on_synthetic_source(tmp_path):
    pkg = tmp_path / "core"
    pkg.mkdir()
    (pkg / "bad.py").write_text(
        "import subprocess\n"
        "subprocess.run(['git', 'log'], capture_output=True, text=True)\n"
        "subprocess.run(['git', 'log'], capture_output=True, text=True, encoding='utf-8')\n",
        encoding="utf-8")
    offenders = _text_mode_sites_without_contract(tmp_path)
    assert offenders == ["core/bad.py:2"], offenders


def test_223_every_text_mode_subprocess_declares_its_encoding():
    offenders = _text_mode_sites_without_contract(ROOT)
    assert offenders == [], (
        "这些站点用 text=True 却不声明 encoding，判词按控制台 cp936 解码 ⇒ "
        "中文会抛 UnicodeDecodeError 并把流变成 None（坏门禁伪装成有结论）："
        + ", ".join(offenders))


def test_223_guard_refuses_to_conclude_without_utf8_mode():
    """反证：`-X utf-8` 拼错/漏传时守卫不作结论，而不是打一行乱码当判词。

    需隔离宿主环境：若宿主设置了 PYTHONUTF8=1，解释器即使忽略拼错的
    `-X utf-8` 仍处于 UTF-8 模式，反证会被环境掩盖而恒绿/恒红。
    """
    marker = Path(os.environ.get("TEMP", "/tmp")) / "r71_223_marker.json"
    clean_env = {k: v for k, v in os.environ.items()
                 if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    clean_env["PYTHONUTF8"] = "0"
    bad = subprocess.run(
        [sys.executable, "-X", "utf-8", str(_GUARD), "stamp", "--marker", str(marker)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(ROOT), env=clean_env)
    assert bad.returncode == 5, (bad.returncode, bad.stdout, bad.stderr)
    good = subprocess.run(
        [sys.executable, "-X", "utf8", str(_GUARD), "stamp", "--marker", str(marker)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(ROOT), env=clean_env)
    assert good.returncode == 0, (good.returncode, good.stdout, good.stderr)
    assert "STAMP" in good.stdout
    marker.unlink(missing_ok=True)


# ───────────────── #236 背书完整性守卫 ─────────────────

@pytest.fixture
def synth_tree(tmp_path, monkeypatch):
    tree = tmp_path / "repo"
    (tree / "core").mkdir(parents=True)
    (tree / "scripts").mkdir()
    (tree / "core" / "a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setenv("QODER_MUTATION_ROOT", str(tree))
    return tree


def test_236_clean_tree_checks_ok(synth_tree, tmp_path):
    marker = tmp_path / "m.json"
    assert pg.stamp(marker) == 0
    assert pg.check(marker, quiet_ok=True) == 0
    payload = marker.read_text(encoding="utf-8")
    assert "start_epoch" in payload and "file_count" in payload


def test_236_mutation_after_start_voids_the_endorsement(synth_tree, tmp_path):
    import time
    marker = tmp_path / "m.json"
    assert pg.stamp(marker) == 0
    time.sleep(1.05)  # mtime 粒度：必须真的晚于起点
    (synth_tree / "core" / "a.py").write_text("x = 2\n", encoding="utf-8")
    assert pg.check(marker, quiet_ok=True) == 1


def test_236_missing_marker_is_fail_loud(tmp_path):
    assert pg.check(tmp_path / "never_written.json", quiet_ok=True) == 2


def test_236_runner_is_wired_to_both_ends():
    """守卫不在链上＝判据仍是劝导：ps1 必须 stamp 前置于 pytest、check 后于汇总行。"""
    text = _PS1.read_text(encoding="utf-8")
    i_stamp = text.index("stamp --marker")
    i_pytest = text.index("Start-Process")
    i_summary = text.index('SUMMARY:')
    i_check = text.index("check --marker")
    assert i_stamp < i_pytest < i_summary < i_check, (i_stamp, i_pytest, i_summary, i_check)
    assert "ENDORSEMENT-VOID" in text and "exit 4" in text


# ───────────────── #291 回归入口自身的可解析性（编码） ─────────────────
_BOM = b"\xef\xbb\xbf"


def _ps1_encoding_defects(root: Path) -> list[str]:
    """含非 ASCII 却无 UTF-8 BOM 的 .ps1 ⇒ PowerShell 5.1 按 ANSI 解码，解析结果取决于字节奇偶。"""
    defects: list[str] = []
    for ps1 in sorted(root.rglob("*.ps1")):
        if ".venv" in ps1.parts or "__pycache__" in ps1.parts:
            continue
        raw = ps1.read_bytes()
        if raw.startswith(_BOM) or all(b < 0x80 for b in raw):
            continue
        defects.append(ps1.relative_to(root).as_posix())
    return defects


def test_291_predicate_is_falsifiable_on_synthetic_scripts(tmp_path):
    """谓词必须真的会红：无 BOM + 中文＝缺陷；补 BOM 或纯 ASCII＝放行。"""
    (tmp_path / "bad.ps1").write_bytes('# 中文判词\nWrite-Output "背书作废"\n'.encode("utf-8"))
    (tmp_path / "good_bom.ps1").write_bytes(_BOM + '# 中文判词\n'.encode("utf-8"))
    (tmp_path / "good_ascii.ps1").write_bytes(b'Write-Output "plain ascii"\n')
    assert _ps1_encoding_defects(tmp_path) == ["bad.ps1"]


def test_291_repository_has_no_unparseable_ps1_encoding():
    assert _ps1_encoding_defects(ROOT) == [], (
        "#291 这些 .ps1 含非 ASCII 却没有 UTF-8 BOM ⇒ Windows PowerShell 5.1 按 cp936 解码，"
        "中文可能吞掉行尾引号导致 ParserError（第 71 轮实证：回归因此从未启动）"
    )


@pytest.mark.skipif(shutil.which("powershell") is None, reason="powershell 不可用")
def test_291_ops_runner_really_parses():
    """编码判据是间接的——真判据是让 PowerShell 自己解析一遍（0 错误）。"""
    targets = [p for p in (ROOT / "scripts").rglob("*.ps1") if any(b > 0x7F for b in p.read_bytes())]
    assert targets, "至少应有一个含中文的 .ps1 被检查到"
    snippet = (
        "$t=$null;$e=$null;"
        "[void][System.Management.Automation.Language.Parser]::ParseFile('{path}',[ref]$t,[ref]$e);"
        "Write-Output $e.Count"
    )
    for ps1 in targets:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", snippet.format(path=str(ps1).replace("'", "''"))],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        assert out.stdout.strip().endswith("0"), (
            f"#291 {ps1.name} 解析失败：rc={out.returncode} stdout={out.stdout[:200]!r} "
            f"stderr={out.stderr[:200]!r}"
        )


# ─────────── #292 口径扩面 ≠ 新增耦合（本轮自己制造） ───────────
"""`architecture_metrics` 刻意复用 `complexity_freeze.PRODUCTION_DIRS`（单一口径），
所以 #262 把 dashboard/visualize 纳进来时，架构门禁的节点集会**被动扩面**。旧基线里没有
这些包 ⇒ 首次可见的既有环会被措辞成「新增包级双向依赖环」＝门禁输出反向结论（#290 同族）。
"""


def _arch_snap(edges: dict) -> dict:
    return am.metrics({k: set(v) for k, v in edges.items()})


def test_292_genuine_new_cycle_is_still_called_new():
    """反向用例：两侧都在基线里 ⇒ 必须是「新增」，不能被 [S] 话术洗绿。"""
    current = _arch_snap({"core": ["risk"], "risk": ["core"]})
    baseline = _arch_snap({"core": [], "risk": []})
    violations, _ = am.evaluate(current, baseline)
    assert any("新增包级双向依赖环 core <-> risk" in v for v in violations), violations
    assert not any("[S]" in v for v in violations), violations


def test_292_newly_scanned_package_cycle_is_attributed_to_scope_widening():
    """正向用例：一侧从未进过基线 ⇒ 判词必须自证「既有耦合、因扩面才首次可见」。"""
    current = _arch_snap({"core": ["dashboard"], "dashboard": ["core"]})
    baseline = _arch_snap({"core": []})
    violations, _ = am.evaluate(current, baseline)
    assert any(v.startswith("[S] 口径扩面：dashboard") for v in violations), violations
    assert any("首次可见＝既有耦合" in v for v in violations), violations
    assert not any("新增包级双向依赖环" in v for v in violations), (
        "#292：把首次纳入扫描的既有环说成新增 ⇒ 门禁输出反向结论：" + str(violations))
    assert any(v.startswith("[B] 包 dashboard 首次纳入扫描") for v in violations), violations


def test_292_reanchor_receipt_reports_the_scope_change():
    added, removed = am.scope_delta(_arch_snap({"core": [], "dashboard": []}),
                                    _arch_snap({"core": []}))
    assert added == ["dashboard"] and removed == [], (added, removed)
    added, removed = am.scope_delta(_arch_snap({"core": []}), _arch_snap({"core": [], "risk": []}))
    assert added == [] and removed == ["risk"], (added, removed)
    # 首次建基线没有旧快照可比 ⇒ 不能伪造差集
    assert am.scope_delta(_arch_snap({"core": []}), {}) == ([], [])


def test_292_committed_arch_baseline_covers_the_widened_package_set():
    """只改措辞不重锚＝红仍然在；基线必须真的带上扩面后的包。"""
    import json
    baseline = json.loads((ROOT / "scripts" / "architecture_baseline.json").read_text(encoding="utf-8"))
    for pkg in ("dashboard", "visualize"):
        assert pkg in baseline.get("fan_out", {}), f"基线缺 {pkg}：#292 仍未重锚"
    violations, infos, _, _ = am.check(ROOT)
    assert violations == [], (
        f"#292 重锚后架构门禁仍红（既有环须单独一轮改单向，或确认接受现状）："
        f"{violations} {infos}")


# ─────────── #294 重锚拒绝条件过宽（本轮自己制造） ───────────
"""#292 的修复要跑 `complexity_freeze` 的单测，结果 `test_update_then_check_roundtrip`
在 `cf.update(tmp_path)` 上抛「拒绝重锚」：迷你树里 25 个登记目录不存在＝phantom，
而 phantom 根本藏不了代码（目录不在就没有 .py）。只有 unclassified（存在但未登记）
才可能藏 LOC，所以拒绝条件收窄到它，phantom 降为提示。"""


def _mini_tree(tmp_path) -> Path:
    tree = tmp_path / "repo"
    (tree / "core").mkdir(parents=True)      # 登记过且真实存在
    (tree / "core" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tree / "main.py").write_text("live = 1\n", encoding="utf-8")
    return tree


def test_294_phantom_only_tree_can_reanchor_and_stays_green(tmp_path, monkeypatch):
    tree = _mini_tree(tmp_path)
    monkeypatch.setattr(cf, "baseline_path", lambda root: tmp_path / "baseline.json")
    scope = cf.scope_audit(tree)
    assert scope["unclassified"] == [], scope["unclassified"]
    assert scope["phantom"], "迷你树必然缺登记目录（这就是 #294 的现场）"
    cf.update(tree)                          # #294 前在此抛 RuntimeError ⇒ 部分树无法建基线
    violations, infos, _, _ = cf.check(tree)
    assert violations == [], violations
    assert any("口径提示" in i and "不存在" in i for i in infos), infos


def test_294_unclassified_still_refuses_reanchor_and_reds_check(tmp_path, monkeypatch):
    import json
    tree = _mini_tree(tmp_path)
    (tree / "mystery").mkdir()
    (tree / "mystery" / "b.py").write_text("y = 2\n", encoding="utf-8")
    path = tmp_path / "baseline.json"
    monkeypatch.setattr(cf, "baseline_path", lambda root: path)
    with pytest.raises(RuntimeError, match="拒绝重锚"):
        cf.update(tree)
    # 绕过守卫强行写基线 ⇒ check() 必须把它判成违规而不是提示
    path.write_text(json.dumps(cf.scan(tree), ensure_ascii=False), encoding="utf-8")
    violations, infos, _, _ = cf.check(tree)
    assert any(v.startswith("[D] 口径漏洞") and "mystery" in v for v in violations), violations
    assert not any("mystery" in i for i in infos), infos
