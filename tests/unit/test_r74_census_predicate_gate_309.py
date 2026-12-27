# -*- coding: utf-8 -*-
"""第74轮 B0 常驻门禁：把第 73 轮写点普查的判据从「一次性探针」升级为「常驻门禁」。

为什么要常驻（#309）：r73 的普查探针一次跑出 166 条命中，但探针跑完就退场——它自己的 9 个
谓词/口径 bug 全部是我读输出时偶然发现的，没有任何机器在守。「静默空返回」和「正确谓词的 0 命中」
在磁盘上长得一模一样（#303/#245 同族），所以普查结论的有效期只到下一次重构为止。本门禁把三类
会腐烂的结论钉成机器可判的红：

1. **分母**：普查扫的面必须与冻结的复杂度基线同源（`scripts/complexity_baseline.json`），
   否则「493 文件/249,844 行」只是注释里的一句话（#262 的漏算整个 dashboard 包就是这么来的）。
2. **分子**：`config.yaml` 写主、`hot_reload_config` 调用点 5 个、`_dynamic_allocations`
   活对象写点 20 个，逐一按 (文件,  enclosing 函数) 登记成闭集。新增写点 ⇒ 红，必须显式登记；
   修掉一个写点 ⇒ 也红，必须显式摘牌。棘轮是刻意的（#293/#132 同族：闭集不登记就等于开放集）。
   —— `config.yaml` 一项在第 75 轮 B1 里按本文件自己的预告完成摘牌：正解从「恰好 5」改为
   「恰好 0」（裸落盘/相对定位一复发即红），后继闭合集改由 `test_r75_config_writer_b1.py` 判。
3. **可证伪性**：实盘计数字面量（`LIVE_FINGERPRINTS`）每一条都必须被一条合成日志真打中，
   且每条字面量都必须在生产源码里仍然活着。否则「今日 0 命中」不可读作「事件没发生」，
   只能读作「没见过」（#297 第三种形态，r73 的 6 条 `cfgw_*` 全部历史 0 正例）。

判据唯一实现仍在探针里（`scripts/ops/_r73_writer_census_probe.py`），本文件 import 它，
不复制判据（#283 同族）。`classify()` 实测 15.7 s（493 文件的 AST 全扫），BelowNormal 优先级
下会更久 ⇒ 结果模块级缓存只算一次，并给用到它的用例单独放宽超时（`pyproject.toml` 的
`timeout = 60` 是给普通用例兜底的，不是给全仓 AST 普查的）。
"""

import importlib.util
import io
import os
import sys
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PROBE_REL = os.path.join("scripts", "ops", "_r73_writer_census_probe.py")
BASELINE_REL = os.path.join("scripts", "complexity_baseline.json")

#: 第 73 轮普查实证的 config.yaml 写主（`config_yaml_writer` 合取谓词＝同函数体内既有
#: `config.yaml` 字面量又有落盘动作）。行号会变，所以登记 (文件, enclosing 函数)。
#:
#: **B1（第 75 轮）已把这 5 处改成权威路径 + 原子门 ⇒ 该谓词的正解从「恰好 5」变成「恰好 0」，
#: 所以这里按探针自己的预告正式摘牌**（见 `test_308_config_yaml_writers_deregistered_after_b1`）。
#: 名单不删而留着当反向棘轮：任何一处重新出现「config.yaml 字面量 + 裸落盘」就是 B1 前的
#: 危害被重新引入。**新的闭合集（原子门写主 5 个）只在
#: `tests/unit/test_r75_config_writer_b1.py` 里判一次**（谓词＝探针的
#: `atomic_config_writers`），本文件不再复制一份，免得两个登记册各自漂移（#309 常驻规则）。
CONFIG_YAML_WRITERS_R73 = {
    ("analysis/strategy_optimizer.py", "persist_config"),
    ("analysis/strategy_optimizer.py", "rollback_config"),
    ("core/strategy_manager.py", "persist_config_yaml"),
    ("dashboard/ops_data_routes.py", "toggle_strategy"),
    ("dashboard/system_routes.py", "update_config"),
}
#: 第 73 轮 #259：`hot_reload_config(...)` 的全部调用点（第二写门）。
HOT_RELOAD_CALL_SITES = {
    ("analysis/strategy_optimizer.py", "_apply_strategy_changes_impl"),
    ("core/parameter_write_gateway.py", "write"),
    ("core/parameter_write_gateway.py", "rollback"),
    ("core/strategy_manager.py", "rollback_config"),
    ("orchestration/scheduler/_decision_loops.py", "_apply_learned_params"),
}
#: 第 73 轮 #257：`_dynamic_allocations` 的写点面（首版只数到 10，漏把另外 10 条
#: 命名排除项算进分母；普查结论是 20 条**全部落在活对象上**，且从未入调参账本）。
#: r284 新增持久化恢复写点 `_load_dynamic_allocations_state`（仍为活对象旁路写点）。
DYNAMIC_ALLOC_LIVE_WRITES = 21
#: 每条字面量的出处（#289 第 7 项：日志字面量不能凭记忆编，必须能反查到源码）。
#: 值 = 该字面量必须至少存在于其中一份生产文件；多份＝归属有歧义，必须另登记。
FINGERPRINT_SOURCES = {
    "hot_reload_success": ("core/strategy_loader.py", "core/strategy_manager.py"),
    "hot_reload_cooldown_reject": ("core/strategy_manager.py",),
    "hot_reload_not_registered": ("core/strategy_manager.py",),
    "hot_reload_failed": ("core/strategy_manager.py",),
    "learned_params_via_guard": ("orchestration/scheduler/_decision_loops.py",),
    "closed_loop_confirm": ("risk/_adaptive_tuning_closed_loop.py",),
    "closed_loop_rollback": ("risk/_adaptive_tuning_closed_loop.py",),
    "auto_tune_skip": ("risk/adaptive_controller.py", "risk/_adaptive_tuning_closed_loop.py"),
    "cfgw_optimizer_persist_config": ("analysis/strategy_optimizer.py",),
    "cfgw_optimizer_rollback": ("analysis/strategy_optimizer.py",),
    "cfgw_manager_persist_yaml": ("core/strategy_manager.py",),
    "cfgw_dashboard_toggle": ("dashboard/ops_data_routes.py",),
    "cfgw_dashboard_update_route": ("dashboard/system_routes.py", "core/portfolio_optimizer.py"),
    "cfgw_dashboard_update_reject": ("dashboard/system_routes.py",),
}

_CACHE = {}


def _probe():
    if getattr(_probe, "mod", None) is not None:
        return _probe.mod
    spec = importlib.util.spec_from_file_location("_r73_writer_census_probe", os.path.join(REPO, PROBE_REL))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    _probe.mod = mod
    return mod


def _census():
    """全仓 AST 普查，模块级缓存（实测 15.7 s，多个用例共用只算一次）。"""
    if "hits" not in _CACHE:
        _CACHE["hits"], _CACHE["den"] = _probe().classify()
    return _CACHE["hits"], _CACHE["den"]


def _texts():
    """生产文件正文，与普查同一份文件清单（分母同源，不另起一次 glob）。"""
    if "texts" not in _CACHE:
        probe = _probe()
        out = {}
        for path in probe.collect_production_files():
            rel = os.path.relpath(path, REPO).replace(os.sep, "/")
            with io.open(path, "rb") as fh:
                out[rel] = fh.read().decode("utf-8-sig", errors="replace")
        _CACHE["texts"] = out
    return _CACHE["texts"]


def _baseline():
    import json
    with io.open(os.path.join(REPO, BASELINE_REL), encoding="utf-8-sig") as fh:
        return json.load(fh)


def _registry(hits, category):
    return {(h["file"], h["enclosing"]) for h in hits if h["category"] == category}


def _synthetic_line(pattern):
    """一条与实盘同形的日志行；时间戳取自挂钟（#311：门禁不许写死日历时间）。"""
    return "%s | INFO | mod.py:42 - %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), pattern)


# ── 1. 谓词自证 ─────────────────────────────────────────────────────
def test_309_census_predicate_self_proof_still_holds():
    sp = _probe().self_proof()
    assert sp["valid"] is True, (
        f"普查谓词自证失败 ⇒ 本门禁的分子/分母一律作废："
        f"漏判类别={sp['missed']} 反例假阳性={sp['negative_false_positives']} "
        f"归因注记缺失={sp['missing_notes']} 接收者分档缺失={sp['missing_receivers']} "
        f"config.yaml 合取三向={sp['cfg_predicate_ok']} "
        f"(正例函数={sp['cfg_positive_functions']} 反例={sp['cfg_negative_functions']} "
        f"CWD相对={sp['cfg_rel_flagged']} 绝对={sp['cfg_abs_flagged']})")
    # valid 是合取，光 True 说明不了「自证本身有分母」：正例必须真打过、反例必须真扫过。
    assert sp["positive_hits"] > 0 and sp["live_positive_hits"] > 0, sp
    assert sp["den"][0]["lines"] > 0 and sp["den"][1]["lines"] > 0, sp
    assert sp["cfg_predicate_ok"] is True


# ── 2. 分母与冻结基线同源 ───────────────────────────────────────────
@pytest.mark.timeout(300)
def test_309_census_denominator_equals_the_frozen_baseline():
    _hits, den = _census()
    base = _baseline()
    assert den["files"] == base["file_count"], (
        f"普查面({den['files']}) ≠ 复杂度基线({base['file_count']}) ⇒ 两者口径已经分叉，"
        "普查计数不可与冻结门禁同读（#262：漏算整个 dashboard 包就是把分母说小）")
    assert den["lines"] == base["total_loc"], (
        f"普查行数({den['lines']}) ≠ 基线({base['total_loc']})（#306 同族：行数口径必须逐字节对齐，"
        "count('\\n')+1 与 splitlines() 差的就是缺尾换行的文件数）")
    assert den["parse_errors"] == [], f"有生产文件解析失败 ⇒ 该文件的写点全部隐身：{den['parse_errors']}"
    assert den["read_errors"] == [], f"有生产文件读失败 ⇒ 分母虚高：{den['read_errors']}"


@pytest.mark.timeout(300)
def test_306_bom_files_are_still_parsed_not_skipped():
    """#306：带 BOM 的文件曾因 `encoding="utf-8"` 直接 SyntaxError 而在分母里隐身。"""
    probe = _probe()
    _hits, den = _census()
    texts = _texts()
    for rel in den["bom_files"]:
        assert rel in texts, f"{rel} 带 BOM 却没进普查文件清单 ⇒ 普查面又漏了"
        hits, nodes, err = probe._scan_source(texts[rel], rel)
        assert not err, f"{rel} 现在解析失败（BOM 复发）：{err}"
        assert nodes > 0, f"{rel} 解析成功但 AST 节点为 0 ⇒ 静默空返回，与正确谓词同形（#309）"


# ── 3. 分子：写主闭集 ───────────────────────────────────────────────
@pytest.mark.timeout(300)
def test_308_config_yaml_writers_deregistered_after_b1():
    """B1 摘牌：`config_yaml_writer`（字面量 + 裸落盘）必须恒为**空集**。

    r74 登记它时正解是「恰好 5」，B1 之后正解是「恰好 0」——这是探针判词里预告过的那一步，
    不是把门禁关掉：非空即红，含义从「第 6 个写主出现了」变成
    「某个写主从原子门退回了裸 `open(...,'w')`／`copy2`」（＝r73 实证的半份配置危害复发）。
    原子门侧的正向闭合集在 `test_r75_config_writer_b1.py` 判，两处不重复实现判据。
    """
    hits, den = _census()
    found = _registry(hits, "config_yaml_writer")
    assert found == set(), (
        f"B1 之后仍有 {len(found)} 个函数体同时具备 config.yaml 字面量与裸落盘调用 ⇒ 原子门被绕过"
        f"（分母 files={den['files']} parse_errors={den['parse_errors']}）：{sorted(found)}")
    regressed = found & CONFIG_YAML_WRITERS_R73
    assert not regressed, f"r73 登记的写主里有 {len(regressed)} 处退回裸落盘：{sorted(regressed)}"


@pytest.mark.timeout(300)
def test_308_config_yaml_writers_no_longer_cwd_relative():
    """反向棘轮：CWD 相对定位 config.yaml 的写主数必须为 0（r73 实证曾是 5）。

    探针的 `含CWD相对量` 注记仍逐条产出，所以「0」是可测读数而不是空集合的假绿；
    分母由上一条的 `files` 自证（parse_errors 非空会让写点隐身，那条已单独判红）。
    """
    hits, _den = _census()
    rows = [h for h in hits if h["category"] == "config_yaml_writer"]
    rel = sorted(h["file"] for h in rows if "含CWD相对量" in h["note"])
    assert rel == [], (
        f"仍有 {len(rel)} 处按 CWD 相对量写 config.yaml：{rel} ⇒ B1 的路径权威化被回退"
        "（工作目录不同就写到别的文件，实盘 5 处实证见 docs/config_write_owner_plan.md §3）")


@pytest.mark.timeout(300)
def test_259_hot_reload_call_site_registry_is_closed():
    hits, _den = _census()
    found = _registry(hits, "hot_reload_config_call")
    assert found == HOT_RELOAD_CALL_SITES, (
        f"hot_reload_config 调用点与登记不一致（#259 的第二写门面已变）："
        f"新增={sorted(found - HOT_RELOAD_CALL_SITES)} 消失={sorted(HOT_RELOAD_CALL_SITES - found)}")


@pytest.mark.timeout(300)
def test_257_dynamic_allocations_write_face_is_fully_live_object_and_unbooked():
    """#257：分配面 20 个写点全在活对象上，且没有一个走权威设值入账本。

    「活对象」用探针自己的谓词（`note` 不以 `excluded:` 起头＝不是本地字典/形参/未识别
    接收者），不在这里另立一套分档名——首版我按 `recv_class == live_config` 断言，实测这
    20 条全落在 `live_instance_attr`（`self._dynamic_allocations[...] = …`）上，两档都是
    活对象，但只有探针的谓词说了才算（#309：判据的两份实现必然漂移）。
    """
    hits, _den = _census()
    rows = [h for h in hits if h["category"] == "dynamic_allocations_write"]
    assert len(rows) == DYNAMIC_ALLOC_LIVE_WRITES, (
        f"_dynamic_allocations 写点 {len(rows)} ≠ 登记的 {DYNAMIC_ALLOC_LIVE_WRITES}")
    excluded = sorted(h["note"] for h in rows if str(h["note"]).startswith("excluded:"))
    assert not excluded, f"分配面出现非活对象写点，分母口径要重述：{excluded}"
    assert {h["note"] for h in rows} == {"bypass"}, (
        f"归因不再全是旁路：{sorted({h['note'] for h in rows})} ⇒ "
        "已有写点走权威设值，#257 可以结案，请把这条改成正向要求")


# ── 4. 可证伪性：字面量必须打得中、也必须还在源码里 ────────────────
@pytest.mark.parametrize("key", sorted(FINGERPRINT_SOURCES))
def test_309_fingerprint_is_falsifiable_by_a_synthetic_line(key):
    """每条实盘计数字面量都必须被合成行命中，否则「今日 0」不可解释（#297 第三形态）。"""
    probe = _probe()
    pattern = probe.LIVE_FINGERPRINTS[key]
    assert pattern, f"{key} 的字面量是空串 ⇒ 任何行都算命中，计数无意义"
    assert probe.match_fingerprints(_synthetic_line(pattern)) == {key}, (
        f"{key} 的合成正例没能唯一命中 ⇒ 判据失效或字面量互相吞（见 test_309_fingerprints_never_collide）")


def test_309_fingerprints_never_collide_with_each_other():
    probe = _probe()
    items = sorted(probe.LIVE_FINGERPRINTS.items())
    assert len({p for _k, p in items}) == len(items), "有两条指纹共用同一字面量 ⇒ 计数无法归属"
    for i, (a, pa) in enumerate(items):
        for b, pb in items[i + 1:]:
            assert pa not in pb and pb not in pa, f"{a} 与 {b} 的字面量互为子串 ⇒ 一条日志记两次"
    assert probe.match_fingerprints("2026-11-24 | INFO | 无关行\n") == set(), (
        "无关行也被命中 ⇒ 指纹谓词恒真，全部计数作废")


@pytest.mark.timeout(300)
@pytest.mark.parametrize("key", sorted(FINGERPRINT_SOURCES))
def test_309_fingerprint_literal_still_lives_in_production(key):
    """字面量必须还能在生产源码里找到——删了日志行而登记表还留着，等于数一件不存在的事。

    只在普查的同一份文件清单里找（不 glob 全仓）：探针自己就写着这些字面量，
    自匹配会把「生产已删」读成「仍然活着」（#313 同形）。
    """
    probe = _probe()
    pattern = probe.LIVE_FINGERPRINTS[key]
    texts = _texts()
    allowed = [rel for rel in FINGERPRINT_SOURCES[key] if rel in texts]
    assert allowed, f"{key} 的登记出处 {FINGERPRINT_SOURCES[key]} 已不在生产文件清单里"
    assert any(pattern in texts[rel] for rel in allowed), (
        f"{key} 的字面量 {pattern!r} 在 {allowed} 里都找不到了 ⇒ 该计数从此不可证伪，"
        "要么改字面量要么摘牌")


@pytest.mark.timeout(300)
def test_309_multi_source_literals_are_declared_ambiguous():
    """字面量出现在 ≥2 份生产文件 ⇒ 命中数不能归给单一写主，必须显式声明歧义（#244 同族）。"""
    probe = _probe()
    texts = _texts()
    multi = {
        key for key, sources in sorted(FINGERPRINT_SOURCES.items())
        if sum(1 for rel in sources if probe.LIVE_FINGERPRINTS[key] in texts.get(rel, "")) > 1
    }
    undeclared = sorted(multi - set(probe.AMBIGUOUS_LITERALS))
    assert not undeclared, (
        f"以下字面量在多份生产源码里同形，但未登记歧义 ⇒ 计数会被跨路径重复归属：{undeclared}。"
        "请在探针 `AMBIGUOUS_LITERALS` 里逐条写明另一处出处，并把该行只作可达性佐证")
    stale = sorted(set(probe.AMBIGUOUS_LITERALS) - multi)
    assert not stale, f"歧义声明已过期（现在只剩一份出处）：{stale} ⇒ 请撤销声明"
