# -*- coding: utf-8 -*-
"""第72轮 #272 可见性批：仲裁融合面必须可证伪（含 #297 写点正证）。

= 改前实盘事实（第70轮取证，写在这里是为了让本文件的判据可追溯）=
`services/regime_arbiter.py::get_conflict_stats`（自己 docstring 写着「供 dashboard 调用」）
与 `get_arbiter_history` 在生产里 **0 个消费方**（#272）；`conflicts.jsonl` 335 MB /
11-23 单日 65,526 行；窗内 41.8% 的冲突行 symbol=None（#269）；同状态重复没有被折叠住
（#271 承诺「每键每窗一条」，#287 实测单槽 `_last_conflict_key` 在多键轮询下几乎不命中）。
于是「冲突率是多少」「折叠有没有生效」这两个问题在看板上一个都读不到，只能手扫磁盘考古。

= 本文件的判据取向 =
1) **读不到 ≠ 没有冲突**：文件缺失/0 行/无分母，都要显式进 `verdict.gaps`（#245/#263 假缺席同一课）。
2) **判据要能红**：每个谓词都给正反例（同一键窗内重复 ⇒ 报；一键一条 ⇒ 不报），
   否则「恒真」的判据等于没有判据（#132/#145/#154/#243 家族）。
3) **审计口自己绝不写盘**：#282/#301 实证过多写主的代价，#285 实证过测试进程轮转实盘账本的后果。
4) **#297 正证**：第71轮只证明了「测试不会污染实盘 data/」（反证），从没证明「注入 tmp 目录后
   真实冲突写真的会跑」（%TEMP% sink 恒 0 行）。本文件让 arbiter 在 pytest 里真写一次，
   并断言它落的字段正是 #272 读的那批键——读写两侧同批锁死，防止将来只改一边。
"""
import ast
import io
import json
import os
import re
from datetime import datetime, timedelta

import pytest

from core.arbiter_audit import collect_arbiter_audit

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AUDITED_MODULES = ("core/arbiter_audit.py", "dashboard/regime_arbiter_routes.py")
WRITE_CALL_MARKERS = (
    "atomic_write_json", "os.replace", "shutil.move", "send_command",
    "place_order", "cancel_order", "_submit_order",
)


@pytest.fixture(autouse=True)
def _sandbox_cwd(tmp_path, monkeypatch):
    """#301 口径：任何相对路径的证据读写都不得落到仓库 data/。"""
    monkeypatch.chdir(tmp_path)


# ── 构造器 ─────────────────────────────────────────────────────────────

def _row(ts, *, symbol="BTC-USDT-SWAP", main="extreme_volatility", det="reversal",
         resolved=None, strategy="weighted", arbitrations=None, conflicts=None,
         logged=None, suppressed=None, fold_keys=None):
    row = {
        "ts": ts.isoformat(),
        "symbol": symbol,
        "main_regime": main,
        "detector_regime": det,
        "resolved": resolved if resolved is not None else main,
        "strategy": strategy,
        "conflict": True,
    }
    if arbitrations is not None:
        row["arbitrations_total"] = arbitrations
    if conflicts is not None:
        row["conflicts_total"] = conflicts
    if logged is not None:
        row["conflicts_logged"] = logged
    if suppressed is not None:
        row["suppressed_repeats"] = suppressed
    if fold_keys is not None:
        row["fold_keys"] = fold_keys
    return row


def _log(tmp_path, rows, name="conflicts.jsonl"):
    path = tmp_path / name
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    return str(path)


def _collect(tmp_path, rows, **kwargs):
    return collect_arbiter_audit(conflict_log_path=_log(tmp_path, rows), **kwargs)


def _has(gaps, needle):
    return any(needle in g for g in gaps)


def _code_only(rel):
    """取源码但只抹掉 docstring 与整行注释——判据必须命中代码，不得命中散文（#245/#266 假缺席）。

    注意**不能**连字符串常量一起抹：`getattr(arbiter, "get_conflict_stats", None)` 这种
    间接调用正是 #266 说过的形态，抹掉字符串就把已接线的消费方读成 0 个。
    """
    abs_path = os.path.join(REPO_ROOT, rel)
    src = io.open(abs_path, encoding="utf-8").read()
    tree = ast.parse(src)
    drop = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) \
                    and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                drop.update(range(body[0].lineno, (body[0].end_lineno or body[0].lineno) + 1))
    lines = src.splitlines()
    out = []
    for idx, line in enumerate(lines, start=1):
        if idx in drop or line.lstrip().startswith("#"):
            out.append("")
        else:
            out.append(line)
    return "\n".join(out)


# ── A. 磁盘为主证据 ────────────────────────────────────────────────────

def test_272_disk_tail_yields_conflict_rate(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    rows = [
        _row(now - timedelta(seconds=20), arbitrations=100, conflicts=40, logged=3,
             suppressed=1, fold_keys=2),
        _row(now - timedelta(seconds=10), symbol="SUI-USDT-SWAP", arbitrations=105,
             conflicts=42, logged=4, suppressed=0, fold_keys=2),
        _row(now - timedelta(seconds=5), arbitrations=108, conflicts=44, logged=5,
             suppressed=0, fold_keys=2),
    ]

    out = _collect(tmp_path, rows, now=now, window_seconds=3600)

    assert out["source"] == "disk_tail"
    assert out["window"]["rows"] == 3
    assert out["boot_since_disk"]["conflicts_total"] == 44
    assert out["boot_since_disk"]["arbitrations_total"] == 108
    assert out["boot_since_disk"]["conflict_rate_since_boot"] == pytest.approx(0.4074)
    assert out["denominators"]["coverage_pct"] == 100.0
    assert not _has(out["verdict"]["gaps"], "落盘方早于 #270"), "分母齐了就不该再报缺分母"
    assert out["evidence_paths"]["conflict_log"] == os.path.abspath(
        out["evidence_paths"]["conflict_log"]
    ), "#264：证据路径必须绝对"


def test_272_missing_log_is_evidence_empty_not_zero_conflicts(tmp_path):
    out = collect_arbiter_audit(conflict_log_path=str(tmp_path / "absent.jsonl"))

    assert out["source"] == "unavailable"
    assert out["log"]["status"] == "missing"
    assert out["window"]["rows"] == 0
    assert out["boot_since_disk"]["conflict_rate_since_boot"] is None, "读不到不得折成 0"
    assert out["verdict"]["evidence_empty"] is True
    assert _has(out["verdict"]["gaps"], "#269"), "缺失必须归因到权威路径是否装载"


def test_272_existing_but_empty_log_is_still_no_evidence(tmp_path):
    out = _collect(tmp_path, [_row(datetime(2026, 11, 24, 12, 0, 0))][:0])

    assert out["log"]["status"] == "ok"
    assert out["verdict"]["evidence_empty"] is True
    assert _has(out["verdict"]["gaps"], "无窗内证据")


def test_272_old_rows_without_denominators_say_writer_not_loaded(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    rows = [_row(now - timedelta(seconds=i), arbitrations=None, conflicts=None)
            for i in (30, 20, 10)]

    out = _collect(tmp_path, rows, now=now)

    assert out["denominators"]["coverage_pct"] == 0.0
    assert out["boot_since_disk"]["conflict_rate_since_boot"] is None
    assert _has(out["verdict"]["gaps"], "落盘方早于 #270")


def test_272_partial_denominator_coverage_is_a_gap(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    rows = [
        _row(now - timedelta(seconds=40)),                       # 旧 schema
        _row(now - timedelta(seconds=30), arbitrations=9, conflicts=4, logged=2),
    ]

    out = _collect(tmp_path, rows, now=now)

    assert out["denominators"]["coverage_pct"] == 50.0
    assert _has(out["verdict"]["gaps"], "分母覆盖率 50.0%")


def test_272_unparseable_lines_are_counted_not_dropped(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    path = tmp_path / "conflicts.jsonl"
    path.write_text(
        "not-json\n" + json.dumps(_row(now, arbitrations=3, conflicts=1, logged=1)) + "\n[\n",
        encoding="utf-8",
    )

    out = collect_arbiter_audit(conflict_log_path=str(path), now=now)

    assert out["log"]["rows_scanned"] == 1
    assert out["log"]["rows_unparseable"] == 2, "坏行不得静默消失（#263 同族）"


@pytest.mark.parametrize("none_share,expect_gap", [
    (4, True),   # 4/4 行 symbol=None ⇒ 100%
    (0, False),  # 全有 symbol ⇒ 不该报
], ids=["symbol_none_majority", "symbol_all_attributed"])
def test_272_symbol_none_share_is_falsifiable(tmp_path, none_share, expect_gap):
    now = datetime(2026, 11, 24, 12, 0, 0)
    rows = []
    for idx in range(4):
        rows.append(_row(
            now - timedelta(seconds=40 - idx * 10),
            symbol=None if idx < none_share else f"S{idx}-USDT-SWAP",
            arbitrations=10 + idx, conflicts=5 + idx, logged=idx + 1, fold_keys=3,
        ))

    out = _collect(tmp_path, rows, now=now)

    assert _has(out["verdict"]["gaps"], "symbol=None") is expect_gap
    assert out["window"]["symbol_none_rows"] == none_share


# ── B. 折叠可证伪性（#271/#287 的判据）──────────────────────────────────

def test_272_repeat_inside_suppress_window_is_flagged(tmp_path):
    """同一折叠键在 60 s 抑制窗内落盘多次 ⇒ 折叠没命中（11-24 实盘正是这个形状）。"""
    now = datetime(2026, 11, 24, 12, 0, 0)
    rows = [_row(now - timedelta(seconds=sec), arbitrations=100 - sec, conflicts=50 - sec,
                 logged=10, fold_keys=1)
            for sec in (50, 40, 30, 20, 10)]

    out = _collect(tmp_path, rows, now=now)

    assert out["fold"]["verdict"] == "repeat_inside_suppress_window"
    assert out["fold"]["max_repeat_in_suppress_window"] == 5
    assert _has(out["verdict"]["gaps"], "每键每窗一条")


def test_272_one_row_per_key_per_window_is_clean(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    rows = [
        _row(now - timedelta(seconds=300), arbitrations=100, conflicts=40, logged=1, fold_keys=1),
        _row(now - timedelta(seconds=200), symbol="SUI-USDT-SWAP", arbitrations=140,
             conflicts=45, logged=2, fold_keys=2),
        _row(now - timedelta(seconds=100), arbitrations=180, conflicts=50, logged=3, fold_keys=2),
    ]

    out = _collect(tmp_path, rows, now=now)

    assert out["fold"]["verdict"] == "per_key_fold_observed"
    assert not _has(out["verdict"]["gaps"], "每键每窗一条")


def test_272_single_slot_fold_detected_from_fold_keys(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    rows = [
        _row(now - timedelta(seconds=200), symbol="SUI-USDT-SWAP", arbitrations=140,
             conflicts=45, logged=2, fold_keys=1),
        _row(now - timedelta(seconds=100), arbitrations=180, conflicts=50, logged=3, fold_keys=1),
    ]

    out = _collect(tmp_path, rows, now=now)

    assert out["fold"]["distinct_keys_in_window"] == 2
    assert out["fold"]["reported_fold_keys"] == 1
    assert out["fold"]["verdict"] == "single_slot_fold"
    assert _has(out["verdict"]["gaps"], "折叠表仍是单槽")


def test_272_absent_fold_keys_field_is_disclosed_not_zero(tmp_path):
    """装载 #287 之前磁盘上没有 fold_keys——「规模不可读」必须自己说出来（#263）。"""
    now = datetime(2026, 11, 24, 12, 0, 0)
    rows = [_row(now - timedelta(seconds=90), arbitrations=60, conflicts=30, logged=1,
                 fold_keys=None)]

    out = _collect(tmp_path, rows, now=now)

    assert out["fold"]["reported_fold_keys"] is None
    assert out["fold"]["max_repeat_in_suppress_window"] == 1
    assert _has(out["verdict"]["gaps"], "缺少 fold_keys")


def test_272_suppress_window_prefers_in_process_stats(tmp_path):
    """抑制窗宽窄以 arbiter 上报为准；默认值只是兜底，且来源必须自证。"""
    now = datetime(2026, 11, 24, 12, 0, 0)
    rows = [_row(now - timedelta(seconds=sec), arbitrations=100 - sec, conflicts=50,
                 logged=9) for sec in (60, 30, 0)]

    tight = _collect(tmp_path, rows, now=now,
                     in_process_stats={"conflicts_total": 50, "arbitrations_total": 100,
                                       "repeat_suppress_seconds": 1.0})
    loose = _collect(tmp_path, rows, now=now)

    assert tight["fold"]["suppress_window_seconds"] == 1.0
    assert tight["fold"]["suppress_source"] == "in_process_stats"
    assert tight["fold"]["max_repeat_in_suppress_window"] == 1, "1 s 窗内不相邻 ⇒ 不算重复"
    assert loose["fold"]["suppress_source"] == "default"
    assert loose["fold"]["max_repeat_in_suppress_window"] == 3


def test_272_tail_truncation_is_disclosed(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    rows = [_row(now - timedelta(seconds=3600 - i * 60), arbitrations=i + 1, conflicts=i + 1,
                 logged=i + 1) for i in range(40)]

    out = _collect(tmp_path, rows, now=now, tail_bytes=1024)

    assert out["log"]["tail_truncated"] is True
    assert out["log"]["rows_scanned"] < len(rows)
    assert _has(out["verdict"]["gaps"], "#238"), "只读尾部不得被读成全量"


def test_272_rotated_siblings_are_listed(tmp_path):
    path = _log(tmp_path, [_row(datetime(2026, 11, 24, 12, 0, 0))])
    (tmp_path / "conflicts.jsonl.1").write_text("x\n", encoding="utf-8")

    out = collect_arbiter_audit(conflict_log_path=path)

    rotated = out["evidence_paths"]["rotated"]
    assert len(rotated) == 1
    assert rotated[0]["path"].endswith("conflicts.jsonl.1")
    assert rotated[0]["size_bytes"] > 0 and rotated[0]["mtime"]


# ── C. 进程内口径只是补充 ──────────────────────────────────────────────

def test_272_in_process_conflicts_delta_is_a_gap(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    out = _collect(
        tmp_path, [_row(now, arbitrations=100, conflicts=40, logged=5, fold_keys=2)], now=now,
        in_process_stats={"conflicts_total": 61, "arbitrations_total": 100,
                          "suppressed_repeats": 3,
                          "fold_keys": 2, "repeat_suppress_seconds": 60.0},
    )

    assert out["source"] == "disk_and_in_process"
    assert out["in_process"]["delta_conflicts"] == 21
    assert out["in_process"]["pending_unemitted"] == 3
    assert out["in_process"]["excess_conflicts"] == 18
    assert out["in_process"]["agreement"] is False
    assert _has(out["verdict"]["gaps"], "没有落盘证据")


def test_272_pending_fold_is_not_reported_as_lost_conflicts(tmp_path):
    """磁盘的 conflicts_total 只在**发射时**随行结转 ⇒ 「进程内比磁盘多」的正常滞后不是丢数。

    第72轮的 #297 正证先撞上这一条：把 `suppressed_repeats` 当累计值去核对，
    每个抑制窗都会凭空造出一条「有冲突未落盘」——#245/#266 同一课的自造缺陷。
    """
    now = datetime(2026, 11, 24, 12, 0, 0)
    out = _collect(
        tmp_path, [_row(now, arbitrations=90, conflicts=40, logged=5,
                        suppressed=1, fold_keys=2)], now=now,
        in_process_stats={"conflicts_total": 41, "arbitrations_total": 92,
                          "conflicts_logged": 5, "suppressed_repeats": 1,
                          "fold_keys": 2, "repeat_suppress_seconds": 60.0},
    )

    assert out["in_process"]["delta_conflicts"] == 1
    assert out["in_process"]["excess_conflicts"] == 0
    assert out["in_process"]["agreement"] is True
    assert not _has(out["verdict"]["gaps"], "没有落盘证据")


def test_272_absent_pending_field_cannot_prove_loss(tmp_path):
    """落盘方早于 #271 时 stats 里没有 `suppressed_repeats` ⇒ 只能说「无法核对」，不能说丢数。"""
    now = datetime(2026, 11, 24, 12, 0, 0)
    out = _collect(
        tmp_path, [_row(now, arbitrations=100, conflicts=40, logged=5, fold_keys=2)], now=now,
        in_process_stats={"conflicts_total": 61, "arbitrations_total": 100, "fold_keys": 2},
    )

    assert out["in_process"]["agreement"] is None
    assert "无法" in out["in_process"]["note"]
    assert not _has(out["verdict"]["gaps"], "没有落盘证据")


def test_272_disk_ahead_of_process_is_attributed_to_another_boot(tmp_path):
    """磁盘计数**大于**进程内＝读了另一个 boot 的残留，不能算成折叠滞后。"""
    now = datetime(2026, 11, 24, 12, 0, 0)
    out = _collect(
        tmp_path, [_row(now + timedelta(seconds=30), arbitrations=200,
                        conflicts=40, logged=5, fold_keys=2)], now=now,
        in_process_stats={"conflicts_total": 12, "arbitrations_total": 60,
                          "suppressed_repeats": 0, "fold_keys": 2,
                          "repeat_suppress_seconds": 60.0},
    )

    assert out["in_process"]["delta_conflicts"] == -28
    assert out["in_process"]["agreement"] is False
    assert _has(out["verdict"]["gaps"], "另一个 boot")


def test_272_cross_process_topology_is_normal_not_an_error(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    out = _collect(tmp_path, [_row(now, arbitrations=100, conflicts=40, logged=5, fold_keys=2)],
                   now=now)

    assert out["in_process"]["available"] is False
    assert out["in_process"]["agreement"] is None
    assert out["log"]["status"] == "ok"
    assert not _has(out["verdict"]["gaps"], "进程内 arbiter 不可用"), "跨进程是常态，不是缺陷"


def test_272_short_ring_does_not_contradict_disk(tmp_path):
    """deque(maxlen=200) 只回看几十分钟，够不着 1 h 窗 ⇒ 不得拿它去否证磁盘计数。"""
    now = datetime(2026, 11, 24, 12, 0, 0)
    ring = [{"ts": (now - timedelta(seconds=20)).isoformat(), "conflict": True},
            {"ts": (now - timedelta(seconds=10)).isoformat(), "conflict": True}]

    out = _collect(
        tmp_path,
        [_row(now - timedelta(seconds=sec), arbitrations=1000, conflicts=5, logged=1,
              fold_keys=1) for sec in (200, 100)],
        now=now,
        in_process_stats={"conflicts_total": 5, "arbitrations_total": 1000,
                          "total_arbitrations": 2, "repeat_suppress_seconds": 60.0},
        in_process_history=ring,
    )

    assert out["in_process_history"]["available"] is True
    assert out["in_process_history"]["covers_window"] is False
    assert out["in_process_history"]["ring_conflict_rate"] == 1.0
    assert not _has(out["verdict"]["gaps"], "环形冲突率")


def test_272_ring_rate_divergence_is_flagged_when_it_covers_the_window(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    ring = [{"ts": (now - timedelta(seconds=7200)).isoformat(), "conflict": True},
            {"ts": (now - timedelta(seconds=60)).isoformat(), "conflict": False}] * 2

    out = _collect(
        tmp_path,
        [_row(now - timedelta(seconds=60), arbitrations=1000, conflicts=900, logged=1,
              fold_keys=1)],
        now=now,
        in_process_stats={"conflicts_total": 900, "arbitrations_total": 1000,
                          "total_arbitrations": 4, "repeat_suppress_seconds": 60.0},
        in_process_history=ring,
    )

    assert out["in_process_history"]["covers_window"] is True
    assert out["in_process_history"]["ring_conflict_rate"] == 0.5
    assert _has(out["verdict"]["gaps"], "环形冲突率")


def test_272_non_list_history_and_empty_stats_are_honest_shapes(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    out = _collect(tmp_path, [_row(now, arbitrations=2, conflicts=1, logged=1, fold_keys=1)],
                   now=now, in_process_stats={}, in_process_history=None)

    assert out["in_process"]["available"] is False
    assert out["in_process_history"]["available"] is False
    assert out["source"] == "disk_tail"


# ── D. 只读契约 ────────────────────────────────────────────────────────

def test_272_audit_touches_nothing(tmp_path):
    now = datetime(2026, 11, 24, 12, 0, 0)
    path = _log(tmp_path, [_row(now, arbitrations=2, conflicts=1, logged=1, fold_keys=1)])
    (tmp_path / "conflicts.jsonl.1").write_text("x\n", encoding="utf-8")
    before_dir = sorted(os.listdir(tmp_path))
    before = {p: os.stat(p).st_mtime_ns for p in (path, path + ".1")}

    collect_arbiter_audit(conflict_log_path=path, now=now, tail_bytes=4096)

    assert sorted(os.listdir(tmp_path)) == before_dir, "审计口不得成为新的写入者"
    assert {p: os.stat(p).st_mtime_ns for p in (path, path + ".1")} == before


@pytest.mark.parametrize("rel", AUDITED_MODULES)
def test_272_source_contains_no_write_call(rel):
    """契约写在代码里而不是注释里：#251/#259 的教训是审计面一旦写盘就成了新的写主。"""
    code = _code_only(rel)

    for marker in WRITE_CALL_MARKERS:
        assert marker not in code, f"{rel} 出现写/动单调用的 {marker}"
    # 防「判据空洞」：聚合器必须自己 open 证据文件，路由必须把读盘委托出去——
    # 两者都算「有实现」，但路由里出现 open() 就是新的写主风险，需要单独盯。
    assert "open(" in code or "collect_arbiter_audit" in code, "判据本身不得是空实现"
    write_mode = re.search(r"""open\(\s*[^)]*?,\s*['"][^'"]*[wax+]""", code)
    assert write_mode is None, f"只读口不得以写模式打开证据文件：{write_mode and write_mode.group(0)}"


def test_272_route_cases_never_hardcode_a_calendar_now():
    """#227 复发的通用口：走路由的用例，时间戳必须来自真实时钟。

    路由把窗对齐到墙钟（`dashboard/regime_arbiter_routes.py` 调 `collect_arbiter_audit`
    时从不传 `now=`，见其 `moment = now or datetime.now()`），所以写死日历时间戳的用例
    只在"那一刻起 window_seconds 秒之内"为绿。第 73 轮 14:19 全量回归正是这样红的
    （r72 12:1x 绿、13:00 之后必红），而本判据在改前就会指出全部 3 个这样的用例。
    """
    tree = ast.parse(_code_only("tests/unit/test_r72_arbiter_visibility_272.py"))
    offenders = []
    for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef)):
        calls = list(ast.walk(fn))
        uses_route = any(isinstance(c, ast.Call)
                         and getattr(c.func, "id", "") == "_client" for c in calls)
        if not uses_route:
            continue
        fixed = [c for c in calls if isinstance(c, ast.Call)
                 and getattr(c.func, "id", "") == "datetime"
                 and c.args and isinstance(c.args[0], ast.Constant)]
        offenders.extend(f"{fn.name}:{c.lineno}" for c in fixed)
    assert offenders == [], f"路由用例写死日历时间戳（跨窗必红）: {offenders}"


# ── E. 路由：注册、只读、参数封顶 ──────────────────────────────────────

def _route_now():
    """路由用例的时间基准必须跟着墙钟走：路由不接 `now=`，窗是相对真实此刻算的。"""
    return datetime.now() - timedelta(seconds=30)


def _client(tmp_path, monkeypatch, *, log_path, stats=None, history=None, arbiter=None):
    from flask import Flask

    import dashboard.regime_arbiter_routes as routes

    app = Flask(__name__)
    routes.register_routes(app)
    monkeypatch.setattr(routes, "_conflict_log_path", lambda _arbiter=None: log_path)
    monkeypatch.setattr(routes, "_in_process_arbiter", lambda: arbiter)
    monkeypatch.setattr(routes, "_in_process_snapshot",
                        lambda _arbiter: (stats, history))
    return app.test_client()


def test_272_route_returns_the_audit(tmp_path, monkeypatch):
    now = _route_now()
    log = _log(tmp_path, [_row(now, arbitrations=10, conflicts=4, logged=2, fold_keys=2)])
    client = _client(tmp_path, monkeypatch, log_path=log,
                     stats={"conflicts_total": 4, "arbitrations_total": 10,
                            "repeat_suppress_seconds": 60.0})

    resp = client.get("/api/regime_gate/arbiter?window_seconds=3600")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True and body["readonly"] is True
    assert body["source"] == "disk_and_in_process"
    assert body["window"]["rows"] == 1
    assert body["log"]["path"] == os.path.abspath(log)


def test_272_route_only_accepts_get(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch, log_path=str(tmp_path / "absent.jsonl"))

    assert client.post("/api/regime_gate/arbiter").status_code == 405


def test_272_route_clamps_window_and_tail(tmp_path, monkeypatch):
    """参数必须封顶：335 MB 账本被一次 ?tail_bytes= 全量读进看板＝新的停摆源（#52/#60 同族）。"""
    now = _route_now()
    log = _log(tmp_path, [_row(now, arbitrations=10, conflicts=4, logged=2, fold_keys=2)])
    client = _client(tmp_path, monkeypatch, log_path=log)

    body = client.get("/api/regime_gate/arbiter?window_seconds=99999999&tail_bytes=-5").get_json()

    assert body["window"]["seconds"] == 24 * 3600
    assert body["log"]["tail_bytes_read"] <= 16 * 1024 * 1024


def test_272_route_survives_missing_log_with_verdict_not_500(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch, log_path=str(tmp_path / "absent.jsonl"))

    resp = client.get("/api/regime_gate/arbiter")

    assert resp.status_code == 200
    assert resp.get_json()["verdict"]["evidence_empty"] is True


def test_272_route_writes_nothing(tmp_path, monkeypatch):
    now = _route_now()
    log = _log(tmp_path, [_row(now, arbitrations=10, conflicts=4, logged=2, fold_keys=2)])
    before_dir = sorted(os.listdir(tmp_path))
    before = os.stat(log).st_mtime_ns
    client = _client(tmp_path, monkeypatch, log_path=log)

    assert client.get("/api/regime_gate/arbiter").status_code == 200

    assert sorted(os.listdir(tmp_path)) == before_dir
    assert os.stat(log).st_mtime_ns == before


def test_272_real_dashboard_app_registers_the_endpoint():
    """#258 的病根复用到这里：漏注册＝整轮交付在实盘上依然不可见，只能靠 404 现场发现。"""
    import dashboard_api

    rule = next(
        (r for r in dashboard_api.app.url_map.iter_rules()
         if r.rule == "/api/regime_gate/arbiter"),
        None,
    )
    assert rule is not None, "端点未注册进生产 app＝本轮交付在实盘上不可读"
    assert "GET" in rule.methods
    for verb in ("POST", "PUT", "DELETE"):
        assert verb not in rule.methods, "只读端点不得接受写动词"


def _consumer_hits(name):
    """生产面（排除定义所在文件）对该方法的引用数——含 `getattr(obj, "name")` 间接调用。

    第70轮的判据是「0 个消费方」，但当时的探针只数 `name(` 直连调用；#266 已经证明
    这种数法会把接线好的消费方读成缺席，所以这里两种写法都算。
    """
    hits = []
    for base in ("dashboard", "orchestration", "core", "risk", "services", "eval", "scripts"):
        root = os.path.join(REPO_ROOT, base)
        for dirpath, _dirs, files in os.walk(root):
            if "__pycache__" in dirpath:
                continue
            for fname in files:
                if not fname.endswith(".py"):
                    continue
                rel = os.path.join(dirpath, fname)
                if os.path.normpath(rel).endswith(os.path.join("services", "regime_arbiter.py")):
                    continue
                text = io.open(rel, encoding="utf-8", errors="replace").read()
                if name not in text:
                    continue
                code = _code_only(os.path.relpath(rel, REPO_ROOT).replace("\\", "/"))
                if f"{name}(" in code or f'"{name}"' in code:
                    hits.append(os.path.relpath(rel, REPO_ROOT))
    return hits


def test_272_the_two_accessors_now_have_a_production_consumer():
    """#272 的结案判据：`get_conflict_stats`/`get_arbiter_history` 的真实调用处 ≥1。"""
    stats_hits = _consumer_hits("get_conflict_stats")
    history_hits = _consumer_hits("get_arbiter_history")

    assert stats_hits, "get_conflict_stats 仍无生产消费方（#272 未结案）"
    assert history_hits, "get_arbiter_history 仍无生产消费方（#272 未结案）"
    assert any("regime_arbiter_routes" in h for h in stats_hits + history_hits)


# ── F. #297 正证：真实冲突写在 pytest 里真的会跑，且落的字段就是读的那批 ──

class _FakeMain:
    _base_symbol = "BTC-USDT-SWAP"

    def get_regime(self, *args, **kwargs):
        return {"regime": "range_bound", "confidence": 0.80, "strength": 0.6,
                "factor_scores": {}, "factor_weights": {}}

    def get_symbol_regime(self, symbol, *args, **kwargs):
        # 少了这个方法，带 symbol 的 arbitrate 会走 main_fallback（非冲突），
        # 「按 symbol 分键折叠」就永远测不到（#287 的键空间正是这个维度）。
        out = dict(self.get_regime())
        out["symbol"] = symbol
        return out


class _FakeDetector:
    def __init__(self, regime="reversal"):
        self.regime = regime

    def get_regime(self, *args, **kwargs):
        return {"regime": self.regime, "confidence": 0.55,
                "probabilities": {"reversal": 0.62}}


def _arbiter(tmp_path, detector=None):
    from services.regime_arbiter import RegimeArbiter

    return RegimeArbiter(
        main_engine=_FakeMain(),
        detector=detector or _FakeDetector(),
        config={
            "data_dir": str(tmp_path),
            "repeat_suppress_seconds": 60.0,
            "conflict_log_max_bytes": 20 * 1024 * 1024,
            "conflict_log_keep": 3,
            "history_len": 200,
        },
    )


def _read_rows(path):
    if not os.path.exists(path):
        return []
    return [json.loads(ln) for ln in open(path, encoding="utf-8").read().splitlines() if ln.strip()]


def test_297_real_conflict_write_lands_in_injected_sink(tmp_path):
    """#297：第71轮只有反证（实盘 data/ 没被动过），从没正证过「注入 tmp 目录后冲突写真的跑」。

    本用例让 arbiter 在 pytest 里真写一次，并断言落盘字段与 #272 读的字段**同一批**——
    否则读侧判据会与写侧脱钩，将来只改一边仍然自洽（假绿）。
    """
    arb = _arbiter(tmp_path)
    out = arb.arbitrate()                      # main=range_bound vs detector=reversal ⇒ 冲突

    rows = _read_rows(arb._conflict_log)
    assert out["arbiter_conflict"] is True
    assert os.path.isabs(arb._conflict_log), "#269/#264：证据路径必须绝对"
    assert str(tmp_path) in arb._conflict_log, "#285：测试会话必须落在注入目录"
    assert len(rows) == 1
    for key in ("ts", "symbol", "main_regime", "detector_regime", "resolved", "strategy",
                "conflict", "arbitrations_total", "conflicts_total", "conflicts_logged",
                "suppressed_repeats", "fold_keys", "conflict_log"):
        assert key in rows[0], f"写侧缺少 #272 读的字段 {key}"
    assert rows[0]["conflict_log"] == arb._conflict_log

    audit = collect_arbiter_audit(conflict_log_path=arb._conflict_log)
    assert audit["log"]["status"] == "ok"
    assert audit["boot_since_disk"]["conflict_rate_since_boot"] == pytest.approx(1.0)
    assert audit["fold"]["reported_fold_keys"] == 1


def test_297_second_conflict_is_suppressed_and_folded_per_key(tmp_path):
    """#287 的正证：同键窗内重复 ⇒ 不落第二行；换键 ⇒ 立即落，且不被前一键顶掉窗口。"""
    arb = _arbiter(tmp_path)
    arb.arbitrate()                            # 键 A：range_bound + reversal
    arb.arbitrate()                            # 同键 A ⇒ 折叠
    arb.arbitrate(symbol="SUI-USDT-SWAP")      # 键 B（同 main/det，但 symbol 不同）
    arb.arbitrate(symbol="SUI-USDT-SWAP")      # 同键 B ⇒ 折叠

    rows = _read_rows(arb._conflict_log)
    stats = arb.get_conflict_stats()

    assert len(rows) == 2, "四问两键 ⇒ 每键每窗一条"
    assert {r["symbol"] for r in rows} == {None, "SUI-USDT-SWAP"}
    assert stats["conflicts_total"] == 4
    assert stats["conflicts_logged"] == 2
    assert stats["fold_keys"] == 2, "折叠表按键存，单槽时代这里只会是 1"
    assert stats["repeat_suppress_seconds"] == 60.0
    # `suppressed_repeats` 是**上次落盘以来**的折叠数（`_record` 每次发射后清零），不是累计值。
    # 所以「不静默丢弃」的判据只能是恒等式：发射行数 + 行内已结转 + 内存待结转 == 冲突总数；
    # 把它当累计值去核对，会把正常语义读成丢数（#283 的核对式同一课）。
    assert stats["suppressed_repeats"] == 1, "最后一次发射后只折叠了 1 次（待结转）"
    assert (stats["conflicts_logged"] + sum(r["suppressed_repeats"] for r in rows)
            + stats["suppressed_repeats"]) == stats["conflicts_total"], "重复冲突被静默丢弃"

    audit = collect_arbiter_audit(conflict_log_path=arb._conflict_log,
                                  in_process_stats=stats)
    assert audit["fold"]["verdict"] == "per_key_fold_observed"
    assert not _has(audit["verdict"]["gaps"], "每键每窗一条")
    assert audit["in_process"]["agreement"] is True


def test_297_conflict_history_carries_non_conflict_denominator(tmp_path):
    """共识/回退仲裁不落盘，但进环形历史——这是磁盘上唯一没有的分母（#270 口径）。"""
    arb = _arbiter(tmp_path, detector=_FakeDetector(regime="ranging"))  # → range_bound＝共识
    arb.arbitrate()
    arb.arbitrate()

    history = arb.get_arbiter_history(200)
    rows = _read_rows(arb._conflict_log)

    assert len(history) == 2
    assert all(not h.get("conflict") for h in history)
    assert rows == [], "非冲突仲裁不得落盘"

    audit = collect_arbiter_audit(conflict_log_path=arb._conflict_log,
                                  in_process_history=history)
    assert audit["in_process_history"]["non_conflict_rows"] == 2
    assert audit["in_process_history"]["ring_conflict_rate"] == 0.0
    assert audit["log"]["status"] == "missing"
    assert audit["verdict"]["evidence_empty"] is True, "零行账本＝无证据，不是零冲突"


def test_297_no_test_session_writes_into_repo_data(tmp_path):
    """#285/#297 的兜底：测试会话把默认路径指回仓库 data/ 必须 fail-loud。"""
    from services.regime_arbiter import RegimeArbiter

    monkey_env = os.environ.get("OKQUANT_TEST_SESSION")
    os.environ["OKQUANT_TEST_SESSION"] = "1"
    try:
        with pytest.raises(RuntimeError, match="#285"):
            RegimeArbiter._resolve_conflict_log({"data_dir": os.path.join(REPO_ROOT, "data")})
    finally:
        if monkey_env is None:
            os.environ.pop("OKQUANT_TEST_SESSION", None)
        else:
            os.environ["OKQUANT_TEST_SESSION"] = monkey_env
