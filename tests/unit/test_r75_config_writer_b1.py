"""第 75 轮 B1：config.yaml 写主的路径权威化 ＋ 原子门 ＋ 版本目录约束（#308 第一部分、#282 的 B1 阶段）。

判据逐字来自 `docs/config_write_owner_plan.md` §5.2「装载类」：
  路径权威化 —— 反证＝AST 门禁扫到裸 `"config.yaml"` 字面量（含形参默认值）即红；
                正证＝写主解析到的目标**等于 `load_config()` 读的那一把尺**；
  原子性     —— 正证＝崩溃注入用例后 config.yaml 与改前**逐字节相同**；
                反证＝出现 0 字节或截断文件。

本轮普查另抓到一条 §3 危害第 4 项之外的可达性缺陷：
`dashboard/param_opt_routes.py:327` 把 HTTP 请求体里的 `version` 原样交给
`StrategyOptimizer.rollback_config`，而它做 `os.path.join("./config_versions", version)`——
`os.path.join` 遇到绝对路径的第二参数直接返回该参数，`..` 同理越目录，
于是「回滚一个配置版本」可以**把任意可读文件覆盖到 config.yaml**，
下一次重启装载的就是那份文件（引擎整栈起不来）。所以本文件第三条轴是版本目录约束。

三条轴都先红后修：改前原件 `docs/ops/_r75_b1_pre_fix_red.txt`。

安全边界：所有用例只在 tmp_path 里活动，且模块级 autouse 守卫逐条比对仓库
`config.yaml` 的 sha256 与 mtime_ns——真实配置若被任何一条用例写过，该条立刻红
（#301 的同款反向风险守卫：不靠「跑完看一眼文件」，那在结构上就是假干净）。
"""

import ast
import hashlib
import importlib
import importlib.util
import io
import json
import os
import sys
import types

import pytest
import yaml

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CFG_ABS = os.path.join(REPO, "config.yaml")

#: `scripts/ops/_r73_writer_census_probe.py` 的分母与谓词；门禁只复用、不重写（#309 常驻规则）。
PROBE_REL = os.path.join("scripts", "ops", "_r73_writer_census_probe.py")

#: 允许 config 路径量不来自权威定位的两处，理由当场可验，不是白名单式的沉默豁免。
ALLOWED_CFG_LITERALS = {
    # 权威定义本身：`config_yaml_path()` 就是那把尺，尺上必然刻着文件名。
    "configs/settings.py": "authority definition",
    # 兜底读点：它的存在前提正是「`configs.settings` 本身导入不了」，
    # 让它反过来调用 configs.settings 就是把兜底改成第二个主路径。理由由
    # `test_b1_registered_exceptions_are_still_true` 每轮重验，不成立即红。
    "dashboard/context.py": "fallback for the authority itself being unimportable",
}

#: B1 之后 config.yaml 的原子上门站点。双向棘轮：新增第 6 个要登记理由，
#: 把某个改成别的机制也要先正式注销，否则「闭合集」又是开集。
ATOMIC_CFG_WRITERS = {
    ("analysis/strategy_optimizer.py", "persist_config"),
    ("analysis/strategy_optimizer.py", "rollback_config"),
    ("core/strategy_manager.py", "persist_config_yaml"),
    ("dashboard/ops_data_routes.py", "toggle_strategy"),
    ("dashboard/system_routes.py", "update_config"),
}


def _probe():
    if getattr(_probe, "mod", None) is not None:
        return _probe.mod
    spec = importlib.util.spec_from_file_location(
        "_r73_writer_census_probe", os.path.join(REPO, PROBE_REL))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    _probe.mod = mod
    return mod


def _production_sources():
    """与普查同一份文件清单（分母同源，不另起一次 glob）。"""
    if getattr(_production_sources, "cache", None) is not None:
        return _production_sources.cache
    out, failed = {}, []
    for path in _probe().collect_production_files():
        rel = os.path.relpath(path, REPO).replace(os.sep, "/")
        try:
            with io.open(path, "rb") as fh:
                text = fh.read().decode("utf-8-sig", errors="replace")
        except OSError as exc:
            failed.append((rel, str(exc)))
            continue
        try:
            ast.parse(text)
        except SyntaxError as exc:
            failed.append((rel, str(exc)))
            continue
        out[rel] = text
    _production_sources.cache = (out, failed)
    return _production_sources.cache


def _digest(path):
    with io.open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


@pytest.fixture(autouse=True)
def _live_config_untouched():
    """反向风险守卫：仓库真 config.yaml 在本轮任何一条用例里都不许被写。"""
    before = (_digest(CFG_ABS), os.stat(CFG_ABS).st_mtime_ns)
    yield
    after = (_digest(CFG_ABS), os.stat(CFG_ABS).st_mtime_ns)
    assert after == before, (
        f"用例改到了实盘 config.yaml（{before[0][:12]}→{after[0][:12]}）⇒ "
        "写主必须只在注入的 tmp 路径上被测试")


@pytest.fixture
def cfg_env(tmp_path, monkeypatch):
    """权威面在 tmp/auth、CWD 陷阱在 tmp/elsewhere，两份内容可区分。

    改前：写主按 CWD 相对量找文件 ⇒ 摸到 decoy（红）。
    改后：写主按 `config_yaml_path()` ⇒ 摸到 auth，decoy 一动不动（绿）。
    """
    auth = tmp_path / "auth"
    elsewhere = tmp_path / "elsewhere"
    auth.mkdir()
    elsewhere.mkdir()
    cfg = auth / "config.yaml"
    cfg.write_text("marker: authoritative\ntrading:\n  grid_allocation: 1.0\n", encoding="utf-8")
    decoy = elsewhere / "config.yaml"
    decoy.write_text("marker: decoy\ntrading:\n  grid_allocation: 1.0\n", encoding="utf-8")
    versions = auth / "config_versions"
    versions.mkdir()
    monkeypatch.setattr("configs.settings.config_yaml_path", lambda: str(cfg),
                        raising=False)
    monkeypatch.chdir(str(elsewhere))
    return {"cfg": str(cfg), "decoy": str(decoy), "versions": str(versions),
            "auth": str(auth), "elsewhere": str(elsewhere)}


# ══════════════════════════════════════════════════════════════════
# 轴一：路径权威化
# ══════════════════════════════════════════════════════════════════
def test_b1_authority_helper_is_the_same_ruler_as_the_loader():
    """`config_yaml_path()` 必须与 `load_config()` 用同一个表达式。

    只断言「返回绝对路径」不够：真正的危害是**写的地方和读的地方不是同一把尺**，
    所以两条都要——函数值相等 ＋ AST 证明 `load_config` 确实走 `_resolve_config_path("config.yaml")`。
    """
    from configs import settings

    assert settings.config_yaml_path() == settings._resolve_config_path("config.yaml")
    assert os.path.isabs(settings.config_yaml_path())
    assert settings.config_versions_dir() == os.path.join(
        os.path.dirname(settings.config_yaml_path()), "config_versions")

    texts, failed = _production_sources()
    assert failed == [], f"解析失败会让本条 AST 断言静默少扫文件：{failed}"
    tree = ast.parse(texts["configs/settings.py"])
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    for fname in ("load_config", "config_yaml_path"):
        calls = [n for n in ast.walk(funcs[fname])
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                 and n.func.id == "_resolve_config_path" and n.args
                 and isinstance(n.args[0], ast.Constant)
                 and n.args[0].value == "config.yaml"]
        assert len(calls) >= 1, (
            f"{fname} 不再经过 _resolve_config_path('config.yaml') ⇒ 那把尺被换掉了")


def test_b1_no_cwd_relative_config_literal_outside_authority():
    """config 路径量只许来自权威定位；字典键/JSON 键不算路径量但必须照样报数。

    谓词住在普查探针里（`config_path_sites`），门禁只调用不重写（#309 常驻规则）。
    首版门禁自己写的是「精确字符串命中」，于是把 `core/strategy_manager.py:1599` 的
    `persist_state` 字典键和 `dashboard/param_opt_routes.py:306` 的 JSON 响应键也算成
    「CWD 相对定位」——**去修一个不存在的路径**，比漏修更难发现（#309 第 8 项的镜像）。
    分母自证：扫了多少文件、路径量几处、权威几处、散文几处都要进判词，
    「0 命中」与「扫了 0 个文件」在结论上同形（#297）。
    """
    texts, failed = _production_sources()
    assert failed == [], f"解析失败会让本条 AST 断言静默少扫文件：{failed}"
    probe = _probe()
    offenders, den = probe.config_path_census_in(texts, allowed=ALLOWED_CFG_LITERALS)
    assert den["files_scanned"] == len(texts), (
        f"谓词自己承认的分母 {den['files_scanned']} ≠ 清单 {len(texts)} ⇒ 有文件被静默跳过")
    assert den["path_sites"] > 0, (
        "路径量总数为 0＝谓词已空转（configs/settings.py 里的权威定义必然算一处）")
    assert den["prose_sites"] > 0, (
        "散文桶为 0＝位置分类没在跑，字典键会被重新算成路径量（回到首版的错）")
    assert not offenders, (
        f"config 路径量未走权威定位的仍有 {len(offenders)} 处"
        f"（files={den['files_scanned']} 路径量={den['path_sites']} "
        f"权威={den['authority_sites']} 散文={den['prose_sites']} "
        f"登记豁免={den['allowed_files']}）：{offenders}")


def test_b1_registered_exceptions_are_still_true():
    """登记的理由必须每轮重验——理由过期＝豁免变成白名单（#121 的教训反过来用）。

    `dashboard/context.py` 之所以允许保留 `__file__` 锚点：它是 configs.settings
    **导入不了时**的兜底读点。若那个 try/except 被删掉，豁免的前提就没了，本条红。
    """
    texts, _ = _production_sources()
    src = texts["dashboard/context.py"]
    assert "from configs.settings import load_config" in src, (
        "context.py 已不再依赖 configs.settings 的成功导入 ⇒ 「兜底」这个豁免理由失效")
    assert 'os.path.dirname(os.path.abspath(__file__))' in src and '"config.yaml"' in src, (
        "context.py 的兜底定位已改：请把它并入权威定位并同步注销本处豁免登记")


def test_b1_writer_bodies_have_no_bare_config_write():
    """五个写主的函数体不得再同时具备「config 字面量 + 裸落盘调用」。

    判词用普查谓词（legacy `config_yaml_writer`），不自己再写一遍 AST：
    两份实现的判词迟早漂移（#309/#283 常驻规则）。
    """
    hits, den = _probe().classify()
    legacy = {(h["file"], h["enclosing"]) for h in hits
              if h["category"] == "config_yaml_writer"}
    assert legacy == set(), (
        f"仍有 {len(legacy)} 个函数体同时具备 config.yaml 字面量与裸落盘调用"
        f"（分母 files={den['files']} parse_errors={den['parse_errors']}）：{sorted(legacy)}")


def test_b1_atomic_config_writer_registry_is_exactly_five():
    """B1 的写主闭合集：走原子门打 config 的站点恰好 5 个（谓词来自探针，集合来自登记）。

    双向棘轮：新增第 6 个要登记理由；改成别的机制也要先正式注销。
    """
    probe = _probe()
    assert hasattr(probe, "atomic_config_writers"), (
        "普查探针未提供 atomic_config_writers 谓词 ⇒ 原子门面不可测，本条判词作废（#309）")
    found = probe.atomic_config_writers()
    assert found == ATOMIC_CFG_WRITERS, (
        f"原子门写主与登记不一致：新增={sorted(found - ATOMIC_CFG_WRITERS)} "
        f"消失={sorted(ATOMIC_CFG_WRITERS - found)}")


def test_b1_atomic_gate_predicate_is_falsifiable():
    """新谓词必须自证分母：正例真打过、反例真扫过、静默空返回不得冒充绿（#297/#309）。

    两条谓词各配正反例：`atomic_without_authority` / `authority_without_atomic` 证明
    合取的两边**都**必要（只验一边，坏掉的另一半照样绿），`prose_counted_as_path`
    为空证明字典键没被当成路径量。
    """
    probe = _probe()
    sp = probe.atomic_self_proof()
    assert sp["fixture_files"] == 3, sp
    assert sp["positive_hits"] == sp["positive_expected"] > 0, sp
    assert sp["negative_false_positives"] == 0, sp
    assert sp["path_sites_in_fixtures"] > 0, sp
    assert sp["prose_sites_in_fixtures"] > 0, sp
    assert sp["prose_counted_as_path"] == [], sp


def test_b1_census_default_entry_is_not_hollow():
    """探针的**无参**入口必须自己带分母——首版 `config_path_census()` 传了空清单。

    空清单进去 ⇒ `files_scanned=0 / offenders=[]` 出来，与「B1 已全部收口」在 CLI 输出上
    完全同形（#303 的空谓词家族，且这次是本轮新写的代码犯的）。门禁当时没被骗，是因为它
    显式传 `sources`；但人读的是 CLI 输出。所以这一条判的是**入口形状**而不是仓库现状：
    以后谁把默认参数改回空清单，本条立刻红。
    """
    probe = _probe()
    offenders, den = probe.config_path_census()
    texts, failed = _production_sources()
    assert failed == [], f"清单里有文件解析/读取失败，CLI 读数会少扫：{failed}"
    assert den["files_scanned"] == len(texts) > 0, (
        f"无参入口扫了 {den['files_scanned']} 个文件（清单 {len(texts)}）⇒ 默认分母又空转了")
    assert den["path_sites"] > 0 and den["prose_sites"] > 0, (
        f"路径量={den['path_sites']} 散文={den['prose_sites']}：两个桶同时为 0 "
        "说明谓词根本没在跑（configs/settings.py 的权威定义必然计入路径量）")
    assert den["authority_sites"] > 0, "权威定位读数=0 ⇒ 谓词认不出 config_yaml_path()"
    assert den["offenders"] == len(offenders), "分母里的 offenders ≠ 实际条数（计数与清单漂移）"
    # 反证前提：空清单确实产生「0 文件 + 0 违规」，与本条要拦的形状同形（不先证这点，
    # 断言 files_scanned>0 只是碰巧绿）。
    hollow_off, hollow_den = probe.config_path_census_in({})
    assert hollow_den["files_scanned"] == 0 and hollow_off == [], (
        "空清单竟产生了非零分母 ⇒ 本条判的不是入口形状，判词作废")


# ══════════════════════════════════════════════════════════════════
# 轴二：原子性（崩溃注入后逐字节相同）
# ══════════════════════════════════════════════════════════════════
def _crash_dump(*a, **kw):
    raise RuntimeError("injected crash mid-serialisation")


def _call_optimizer(cfg_path):
    from unittest.mock import MagicMock
    import asyncio
    from analysis.strategy_optimizer import StrategyOptimizer
    opt = StrategyOptimizer(MagicMock(), {
        "strategies": {"grid": {"enabled": True}},
        "trading": {"grid_allocation": 1.0},
        "currencies": {},
    })
    return asyncio.run(opt.persist_config(config_path=cfg_path))


def _call_manager():
    from core.strategy_manager import StrategyManager
    return StrategyManager({"strategies": {"grid": {"enabled": True}}}).persist_config_yaml()


def _route_client(module_name, monkeypatch):
    """用假 dashboard_api 模块注册路由：`_api()` 走 `import dashboard_api`，注入 sys.modules 即可。"""
    from flask import Flask

    fake = types.ModuleType("dashboard_api")
    fake.config = {"strategies": {"grid": {}}}
    monkeypatch.setitem(sys.modules, "dashboard_api", fake)
    module = importlib.import_module(module_name)
    app = Flask("b1_test")
    module.register_routes(app)
    return app.test_client()


def _write(site, env, monkeypatch):
    """四个落盘站点的统一点火器；返回状态码/布尔不重要，重要的是磁盘上发生了什么。"""
    if site == "W1_optimizer":
        return _call_optimizer(env["cfg"])
    if site == "W3_manager":
        return _call_manager()
    client = _route_client("dashboard.ops_data_routes", monkeypatch)
    if site == "W4_toggle_route":
        return client.post("/api/strategy/toggle",
                           json={"strategy": "grid", "enabled": False}).status_code
    client = _route_client("dashboard.system_routes", monkeypatch)
    return client.post("/api/config/update",
                       json={"updates": {"strategies.grid.enabled": False}}).status_code


@pytest.mark.parametrize("site", ["W1_optimizer", "W3_manager",
                                  "W4_toggle_route", "W5_update_route"])
def test_b1_crash_in_persist_leaves_config_byte_identical(cfg_env, monkeypatch, site):
    """落盘中途崩 ⇒ 写主摸到的那份 config.yaml 必须与改前逐字节相同（§5.2 原子性正证）。

    改前的形状：`open(path,'w')` 先把目标截断，序列化才抛 ⇒ 0 字节文件 ⇒
    下一次重启 `yaml.safe_load` 拿到空配置，整栈起不来。
    """
    cfg, decoy = cfg_env["cfg"], cfg_env["decoy"]
    before, before_decoy = _digest(cfg), _digest(decoy)
    monkeypatch.setattr(yaml, "dump", _crash_dump)

    _write(site, cfg_env, monkeypatch)

    moved = [name for name, path, was in
             (("authoritative", cfg, before), ("cwd-decoy", decoy, before_decoy))
             if _digest(path) != was]
    assert not moved, (
        f"{site} 崩溃注入后 {moved} 被改写（size={os.path.getsize(cfg)}/"
        f"{os.path.getsize(decoy)}）⇒ 落盘未经原子门，或写主根本摸的是 CWD 相对量")
    assert os.path.getsize(decoy) > 0 and os.path.getsize(cfg) > 0, "出现 0 字节 config"


def test_b1_normal_persist_writes_authoritative_and_leaves_decoy_alone(cfg_env):
    """正向可达性：没崩时写主确实写到权威路径、内容可回读，且 CWD 陷阱一字未动。

    只证「崩了不坏」不够——那可能只是因为根本没写成（#297 的正证纪律）。
    """
    cfg, decoy = cfg_env["cfg"], cfg_env["decoy"]
    before_decoy = _digest(decoy)
    assert _call_manager() is True
    assert _digest(decoy) == before_decoy, "写主摸到了 CWD 陷阱而不是权威路径"
    data = yaml.safe_load(io.open(cfg, encoding="utf-8"))
    assert data.get("strategies", {}).get("grid", {}).get("enabled") is True
    assert not os.path.exists(os.path.join(cfg_env["elsewhere"], "config_versions"))


# ══════════════════════════════════════════════════════════════════
# 轴三：版本目录约束（回滚出口不得越目录）
# ══════════════════════════════════════════════════════════════════
def test_b1_rollback_refuses_version_outside_versions_dir(cfg_env):
    """`version_filename` 来自 HTTP 请求体，越目录即等于「任意文件覆盖 config.yaml」。

    正证：合法版本能回滚；反证：`../evil.yaml` 与绝对路径都被拒且 config 逐字节不变。
    """
    from unittest.mock import MagicMock
    from analysis.strategy_optimizer import StrategyOptimizer

    cfg = cfg_env["cfg"]
    good = os.path.join(cfg_env["versions"], "config_20260101_000000.yaml")
    with io.open(good, "w", encoding="utf-8") as fh:
        fh.write("marker: good\n")
    evil = os.path.join(cfg_env["auth"], "evil.yaml")
    with io.open(evil, "w", encoding="utf-8") as fh:
        fh.write("marker: EVIL\n")

    opt = StrategyOptimizer(MagicMock(), {"strategies": {}, "trading": {}, "currencies": {}})
    before = _digest(cfg)
    for attempt in ("../evil.yaml", evil, "..\\evil.yaml"):
        ok = opt.rollback_config(version_filename=attempt, config_path=cfg)
        assert ok is False, f"回滚接受了越目录输入 {attempt!r}"
        assert _digest(cfg) == before, (
            f"{attempt!r} 被复制到 config.yaml ⇒ 配置面可被任意文件覆盖")

    assert opt.rollback_config(version_filename="config_20260101_000000.yaml",
                               config_path=cfg) is True
    assert "good" in io.open(cfg, encoding="utf-8").read()


# ══════════════════════════════════════════════════════════════════
# 轴四：mtime 只读出口（B0 刻意延后的第三条款并入本批）
# ══════════════════════════════════════════════════════════════════
def test_b1_config_file_status_reader_is_read_only_and_fail_soft(tmp_path):
    """`config.yaml` / `config_versions` 的 mtime 只读出口。

    四态与 #284 同形：`ok` / `missing` / `empty_versions` / `stat_error`；
    读不到时给 None，绝不折叠成「没写过」的结论（#263/#265 那种病）。
    """
    from core.config_file_audit import config_file_status

    cfg = tmp_path / "config.yaml"
    cfg.write_text("marker: x\n", encoding="utf-8")
    versions = tmp_path / "config_versions"
    versions.mkdir()
    newest = versions / "config_b.yaml"
    newest.write_text("marker: b\n", encoding="utf-8")

    ns_before = os.stat(str(cfg)).st_mtime_ns
    vns_before = os.stat(str(versions)).st_mtime_ns

    got = config_file_status(config_path=str(cfg), versions_dir=str(versions))
    assert got["state"] == "ok", got
    assert got["config_yaml"]["path"] == os.path.abspath(str(cfg))
    assert got["config_yaml"]["exists"] is True
    assert got["config_yaml"]["size_bytes"] == os.path.getsize(str(cfg))
    assert got["config_yaml"]["mtime_ns"] == ns_before
    assert got["versions"]["count"] == 1
    assert got["versions"]["newest_mtime_ns"] == os.stat(str(newest)).st_mtime_ns
    # 陈旧度是相对挂钟的读数，不得写死日历时间（#311）。
    assert got["versions"]["age_s"] >= 0

    assert config_file_status(
        config_path=str(tmp_path / "nope.yaml"),
        versions_dir=str(versions))["state"] == "missing"
    empty = tmp_path / "empty_versions"
    empty.mkdir()
    assert config_file_status(
        config_path=str(cfg), versions_dir=str(empty))["state"] == "empty_versions"
    broken = config_file_status(config_path=str(cfg), versions_dir=str(cfg))
    assert broken["state"] == "stat_error"

    assert os.stat(str(cfg)).st_mtime_ns == ns_before, "只读出口改了 config.yaml 的 mtime"
    assert os.stat(str(versions)).st_mtime_ns == vns_before, "只读出口改了备份目录的 mtime"


def test_b1_config_file_status_route_answers_200_even_when_unreadable(monkeypatch, tmp_path):
    """出口契约（#272 同形）：读不到也回 200 并把「读不到」放进 state，不抛 500。"""
    client = _route_client("dashboard.system_routes", monkeypatch)
    resp = client.get("/api/config/file_status")
    assert resp.status_code == 200, resp.status_code
    body = json.loads(resp.data.decode("utf-8"))
    assert body["state"] in ("ok", "missing", "empty_versions", "stat_error"), body
    assert body["config_yaml"]["path"], body

    absent = str(tmp_path / "absent" / "config.yaml")
    monkeypatch.setattr("configs.settings.config_yaml_path", lambda: absent,
                        raising=False)
    monkeypatch.setattr("configs.settings.config_versions_dir",
                        lambda _cfg=None: str(tmp_path / "absent" / "config_versions"),
                        raising=False)
    resp2 = client.get("/api/config/file_status")
    assert resp2.status_code == 200
    assert json.loads(resp2.data.decode("utf-8"))["state"] == "missing"
