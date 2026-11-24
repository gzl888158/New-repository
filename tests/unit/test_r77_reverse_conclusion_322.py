# -*- coding: utf-8 -*-
"""#322：审计口的「反向结论」必须按证据来源分三态，不能由「末行缺 criterion」推导出「未装载」。

= 实盘取证（第 76 轮装载后，不是推测）=
`docs/ops/_r76_post_load_http.txt` 同一次响应里：

* `:192` `risk_status.writer_field_present = true`（`writer = {claimed: true, entry:
  "main.py", pid: 66360, role: "engine"}`，`:187-191`）——#298/#288 的落盘侧**明明在**；
* `:165` 与 `:198` 却印着「暂停下发只带了 value（operator_r76_restart_reassert），没有
  criterion 块 ⇒ **#298 未装载**」。

机制：`criterion` 块只有引擎自暂停路径会产生（`eval/alert_evaluator.py:415-422` 组装、
`:435` 落 signal、`:456` 落 history）。**运营者/手动 REST 出口（`dashboard/intervention_routes.py`）
天然不带它**，装载前的历史行也不带。所以「缺 criterion」有两组与装载状态无关的成因，把它读成
「未装载」= 把判词的缺席读成结论（#290 的同一形态，r76 在实盘复发）。

= 取向 =
**接线而不是加严**：零阈值改动、零拦截改动、零动单语义改动。只把一条 gap 的**来源**分列成三态，
并补一个「本次读到的行来自哪里」的字段（顺带修 `signal.payload` 被 history 末行覆盖的同源混淆）。

= 本文件的判据 =
* [三态] `dispatch.criterion_absence_reading` 只能取闭集
  `not_a_load_signal` / `load_signal_agrees` / `not_judgeable`；有 criterion 时为 `None`。
* [不越权] writer 块在 ⇒ 任何 gap（含并进 verdict 的那条）都不得出现「未装载」。
* [不自废] writer 块确认缺失 ⇒ 装载推断仍必须给出（否则本轮就把反向结论修成了反向沉默）。
* [读不到] risk_status 读不到时，装载与来源**两个问题都算未测**，不得各自作答（#284/#263 同族）。
* [措辞] 末行给出的是 `reason` 不是 `value`；判词不得把 reason 文本标成 value（同一条 f-string 的缺陷）。
* [实盘复现] 用 r76 那一刻的真实数值重建三份磁盘形状，判词必须与上面的取证相反（即已修）。
* [自证] 每条判词都带自己的分母（扫描/命中/闭集成员），空判词与正确判词不得同形（#309/#327）。
"""
import json
import os
import re
import sys
from datetime import datetime

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from core.adaptive_audit import collect_adaptive_audit  # noqa: E402

READINGS = ("not_a_load_signal", "load_signal_agrees", "not_judgeable")
# r76 实盘那一刻（`_r76_post_load_http.txt:174-191`）——不是夹具，是被取证到的形状
LIVE_WRITER = {"claimed": True, "entry": "main.py", "pid": 66360, "role": "engine"}
LIVE_RISK_STATUS = {
    "effective_peak": 29.65605802231273,
    "peak_equity": 156.97316417947096,
    "initial_capital": 29.654723533112616,
    "current_equity": 29.657255871262144,
    "current_drawdown": -4.03913746227528e-05,
    "is_paused": True,
    "pause_reason": "[干预·dashboard_web] operator_r76_restart_reassert",
    "pause_time": "2026-11-24T17:57:45.558171",
    "writer": LIVE_WRITER,
}
LIVE_OPERATOR_ROW = {
    "timestamp": datetime.now().isoformat(),
    "action": "global_pause",
    "reason": "operator_r76_restart_reassert",
}


@pytest.fixture(autouse=True)
def _sandbox_cwd(tmp_path, monkeypatch):
    """本模块内所有 `data/*.json` 都落 tmp（#301 同口径，绝不写实盘状态文件）。"""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


def _audit(tmp_path, *, risk_status=None, history=None, signal=None):
    paths = {
        "ledger_path": str(tmp_path / "data" / "adaptive_tuning_ledger.json"),
        "state_path": str(tmp_path / "data" / "capital_utilization_state.json"),
        "risk_status_path": str(tmp_path / "data" / "risk_status.json"),
        "intervention_signal_path": str(tmp_path / "data" / "intervention_signal.json"),
        "intervention_history_path": str(tmp_path / "data" / "intervention_history.json"),
    }
    for name, payload in (("risk_status.json", risk_status),
                          ("intervention_signal.json", signal),
                          ("intervention_history.json", history)):
        target = tmp_path / "data" / name
        # 传 None ＝「这个文件不存在」，必须真的删掉：同一次用例里复用 tmp_path 时，
        # 留着上一形状的文件会把「读不到」测成「读到了」（#309 空分母同一族）。
        if payload is None:
            if target.exists():
                target.unlink()
            continue
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
    return collect_adaptive_audit(**paths, tail=5)


def _pause_gaps(out):
    return list(out["pause_criterion"]["gaps"])


def _all_gaps(out):
    return _pause_gaps(out) + list(out["verdict"]["gaps"])


# ---------------------------------------------------------------------------
# 实盘复现：writer 在 ⇒ 缺 criterion 不是装载判据
# ---------------------------------------------------------------------------
def test_322_live_r76_shape_must_not_claim_not_loaded(tmp_path):
    out = _audit(tmp_path, risk_status=LIVE_RISK_STATUS,
                 history=[dict(LIVE_OPERATOR_ROW)])
    pause = out["pause_criterion"]
    assert pause["risk_status"]["writer_field_present"] is True, pause["risk_status"]
    assert pause["dispatch"]["criterion_field_present"] is False

    # 改前红证：这两条正是 `_r76_post_load_http.txt:165/:198` 的原样判词
    offending = [g for g in _all_gaps(out) if "未装载" in g]
    assert offending == [], (
        f"#322 反向结论复发：writer 块在同一次读数里存在，却仍被印成未装载 {offending}"
    )
    assert pause["dispatch"]["criterion_absence_reading"] == "not_a_load_signal", (
        f"判词来源未分列：{pause['dispatch']}。闭集={READINGS}"
    )
    assert any("operator_r76_restart_reassert" in g for g in _pause_gaps(out)), (
        "缺 criterion 仍是一条缺口（不得反向沉默），只是不能推装载"
    )


def test_322_reason_mislabeled_as_value_is_fixed(tmp_path):
    out = _audit(tmp_path, risk_status=LIVE_RISK_STATUS, history=[dict(LIVE_OPERATOR_ROW)])
    gaps = _pause_gaps(out)
    wrong = [g for g in gaps if "只带了 value" in g]
    assert wrong == [], f"末行给的是 reason 不是 value（同一条 f-string 的措辞缺陷）: {wrong}"
    assert any("只带了 reason" in g for g in gaps), (
        f"来源措辞必须改出来，否则无法区分「没测」与「测了是别的原因」: {gaps}"
    )


# ---------------------------------------------------------------------------
# 三个方向的判据：不能只修「不越权」而把「不自废」一起改掉
# ---------------------------------------------------------------------------
def test_322_both_load_signals_absent_still_infers_not_loaded(tmp_path):
    """writer 块确认缺失（且末行无 criterion）⇒ 装载推断必须仍在。

    这条是**反向自检**：把 #322 修成「永远不提装载」同样是缺陷（#290 的另一半）。
    r72 的 `test_298_audit_flags_cross_process_drawdown_divergence` 后半段用同一形状，
    它断言的是「没有 criterion 块」这条子串——所以新判词必须保留该子串。
    """
    no_writer = {k: v for k, v in LIVE_RISK_STATUS.items() if k != "writer"}
    out = _audit(tmp_path, risk_status=no_writer, history=[dict(LIVE_OPERATOR_ROW)])
    pause = out["pause_criterion"]
    assert pause["risk_status"]["writer_field_present"] is False
    assert pause["dispatch"]["criterion_absence_reading"] == "load_signal_agrees"
    assert any("没有 criterion 块" in g for g in _pause_gaps(out)), _pause_gaps(out)
    assert any("未装载" in g for g in _pause_gaps(out)), (
        f"两个装载信号同向缺席时仍须给出推断（仍是推断，不是正证）: {_pause_gaps(out)}"
    )


def test_322_unreadable_risk_status_answers_neither_question(tmp_path):
    """risk_status 读不到 ⇒ 装载与来源都算未测，两个都不能作答（#284/#263 同族）。"""
    out = _audit(tmp_path, risk_status=None, history=[dict(LIVE_OPERATOR_ROW)])
    pause = out["pause_criterion"]
    assert pause["risk_status"]["status"] == "missing"
    assert pause["dispatch"]["criterion_absence_reading"] == "not_judgeable"
    assert not any("未装载" in g for g in _all_gaps(out)), (
        f"读不到 risk_status 时不得断言装载状态: {_all_gaps(out)}"
    )


def test_322_row_with_criterion_carries_no_absence_reading(tmp_path):
    """正证：真带 criterion 的行（引擎自暂停）不得留下任何「缺失」判词。"""
    row = dict(LIVE_OPERATOR_ROW)
    row["reason"] = "[自动告警] 回撤超限 (value=0.7007, threshold=0.25)"
    row["criterion"] = {
        "metric": "drawdown_pct", "value": 0.7007, "numerator": 29.93,
        "denominator": 100.0, "denominator_shape": "ok",
    }
    # 磁盘侧用 r72 取证过的真实值（peak 30.02837 / equity 29.96177 ⇒ 重算 0.002218），
    # 下发 0.7007 与之差 ≥10× ⇒ #298 的跨进程不一致必须仍然自己喊出来。
    risk_status = dict(LIVE_RISK_STATUS, effective_peak=30.028376772379342,
                       current_equity=29.96176859283409)
    out = _audit(tmp_path, risk_status=risk_status, history=[row])
    pause = out["pause_criterion"]
    assert pause["dispatch"]["criterion_field_present"] is True
    assert pause["dispatch"]["criterion_absence_reading"] is None
    assert not any("criterion 块" in g for g in _pause_gaps(out)), _pause_gaps(out)
    # 跨进程不一致仍须自己喊出来（#298 的既有承诺不得被本轮顺手削弱）
    assert any("跨进程不一致" in g for g in _pause_gaps(out)), _pause_gaps(out)


# ---------------------------------------------------------------------------
# 来源混淆：signal.payload 不得被 history 末行覆盖
# ---------------------------------------------------------------------------
def test_322_selected_row_is_not_written_into_the_signal_slot(tmp_path):
    """r76 实盘：`signal.status="missing"`（`:162`）而 `signal.payload` 里躺着 history 末行
    （`:158-161`）——同一份证据里两个字段互相矛盾，读侧无法知道自己看的是哪个文件。"""
    out = _audit(tmp_path, risk_status=LIVE_RISK_STATUS, history=[dict(LIVE_OPERATOR_ROW)])
    dispatch = out["pause_criterion"]["dispatch"]
    assert dispatch["signal"]["status"] == "missing"
    assert dispatch["signal"]["payload"] is None, (
        f"#322 同源混淆：文件读不到却把 history 的行写进 signal.payload {dispatch['signal']}"
    )
    assert dispatch["selected_row"] == dict(LIVE_OPERATOR_ROW) or (
        dispatch["selected_row"] or {}
    ).get("reason") == "operator_r76_restart_reassert", dispatch.get("selected_row")
    assert "history" in str(dispatch["source"]), dispatch["source"]


def test_322_signal_sourced_row_keeps_its_own_payload(tmp_path):
    """另一侧正证：信号文件真在时，signal.payload 就是它自己，selected_row 与之一致。"""
    signal_row = {"action": "global_pause", "reason": "operator_manual", "timestamp": 1.0}
    out = _audit(tmp_path, risk_status=LIVE_RISK_STATUS,
                 signal=signal_row, history=[dict(LIVE_OPERATOR_ROW)])
    dispatch = out["pause_criterion"]["dispatch"]
    assert dispatch["signal"]["status"] == "ok"
    assert dispatch["signal"]["payload"] == signal_row
    assert dispatch["selected_row"] == signal_row


# ---------------------------------------------------------------------------
# 常驻门禁：判词三态是闭集，且判据不空转
# ---------------------------------------------------------------------------
def test_322_reading_is_a_closed_set_with_its_own_denominator(tmp_path):
    shapes = [
        ("writer_ok_operator_row", dict(risk_status=LIVE_RISK_STATUS,
                                       history=[dict(LIVE_OPERATOR_ROW)]), "not_a_load_signal"),
        ("no_writer_row", dict(risk_status={k: v for k, v in LIVE_RISK_STATUS.items() if k != "writer"},
                               history=[dict(LIVE_OPERATOR_ROW)]), "load_signal_agrees"),
        ("risk_status_missing", dict(risk_status=None,
                                     history=[dict(LIVE_OPERATOR_ROW)]), "not_judgeable"),
    ]
    rows = []
    for name, kwargs, expected in shapes:
        out = _audit(tmp_path, **kwargs)
        got = out["pause_criterion"]["dispatch"]["criterion_absence_reading"]
        rows.append((name, got))
        assert got == expected, f"{name}: 期望 {expected} 实得 {got}"
    assert len(rows) == 3, rows
    assert {r[1] for r in rows} == set(READINGS), (
        f"三态必须各被真实走到一次（空判词与正确判词同形＝#309）: {rows}"
    )


def test_322_every_load_inference_in_the_pause_function_is_guarded():
    """常驻判据：`_summarize_pause_criterion` 里每一句「未装载」都必须绑在 writer 证据上。

    与 #284/#252 的区别正是 #322 的内容：那两处的「块缺席」**就是**落盘方的证据
    （装载了就会写），而 criterion 的缺席不是——它的生产者只在引擎自暂停时才写。
    所以门禁按函数作用域判，而不是全仓数文本（全仓数会把合法推断读成缺陷）。
    分母＝该函数源码行数，命中＝含「未装载」的行，登记＝2 处（writer 槽 + criterion 槽），
    「命中多于登记」与「登记命中不到」都判红（双向棘轮，#314/#316 同口径）。
    """
    import ast

    path = os.path.join(ROOT, "core", "adaptive_audit.py")
    with open(path, encoding="utf-8-sig") as fh:
        src = fh.read()
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_summarize_pause_criterion")
    segment = ast.get_source_segment(src, fn) or ""
    seg_lines = segment.splitlines()
    assert len(seg_lines) > 60, f"函数体解析异常（分母只有 {len(seg_lines)} 行）＝判据空转"

    hits = [(i, ln) for i, ln in enumerate(seg_lines) if "未装载" in ln]
    assert len(hits) == 2, (
        f"#322 登记册：本函数允许 2 处装载推断（writer 槽、criterion 槽），实得 {len(hits)}: "
        f"{[(i, ln.strip()[:80]) for i, ln in hits]}"
    )
    guard_tokens = ("writer_field_present", "load_signal_agrees")
    for idx, line in hits:
        indent = len(line) - len(line.lstrip())
        guard = ""
        for back in range(idx - 1, -1, -1):
            cand = seg_lines[back]
            if not cand.strip():
                continue
            cand_indent = len(cand) - len(cand.lstrip())
            if cand_indent < indent and cand.lstrip().startswith(("if ", "elif ")):
                guard = cand
                break  # 只认**最近**一层守卫；再往上找会把外层无关的 if 读成证据（#327 第四形态同族）
            if cand.lstrip().startswith("def "):
                break
        assert any(tok in guard for tok in guard_tokens), (
            f"#322 复发：第 {idx} 行的装载推断没有绑 writer 证据，守卫行＝{guard.strip()[:100]!r}"
        )
    assert any("def _criterion_absence_reading" in ln or "_criterion_absence_reading(" in ln
               for ln in src.splitlines()), "来源三态必须由独立谓词给出，不能就地硬编码"

