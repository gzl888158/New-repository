# -*- coding: utf-8 -*-
"""#298/#284：暂停判据与仓位生效口径必须有**磁盘上可读**的出口。

= 实盘取证（不是推测）=
11-24 10:24:29 实盘 `global_pause` 的判据是 `drawdown_pct=0.7007`，而同一时刻磁盘上唯一
可读的 `current_drawdown` 是 **0.0015**——差约 450 倍。事后只能靠
`(100.0−29.93)/100.0` 反推才知道分母被单测 fixture 顶掉了（#301）。当时**没有任何接口**
能回答「这个 0.7007 是谁、按哪个分子/分母、用多新的数据算出来的」：

* `risk/global_risk.py::_export_risk_status()` 落盘的快照没有写主身份（#288），
  三个分母（`effective_peak` / `peak_equity` / `initial_capital`）也只在引擎内存里；
* `eval/alert_evaluator.py`（看板进程）的分子是**看板自己的** `get_account_snapshot()`
  权益、分母是引擎文件的 `effective_peak`——两个进程各算各的，`_read_risk_baseline` 的
  60 s 新鲜度门（`dashboard/engine.py:1565-1592`）对 14 s 的污染窗形同虚设；
* `core/adaptive_position_sizer.py:524 get_config_summary()` 生产 **0 个消费方**（#258 同形）
  ⇒ 第70轮 #267「regime 放大默认禁用」这条安全承诺在看板上读不到。

= 取向 =
**接线而不是加严**：本轮零新拦截、零阈值改动、零动单语义改动，只把已有的内存事实搬到
只读快照里，并把「读不到」按形状分列（missing / parse_error / field_absent /
sizer_not_wired / summary_error）——折叠成一个默认值就是把缺陷读成结论（#263/#245 同一课）。

= 本文件的判据 =
* [引擎侧] `_export_risk_status()` 必须落 `writer` 块与三值 `drawdown_basis.denominators`。
* [看板侧] `_drawdown_criterion()` 必须把分子/分母/来源/新鲜度/写主与 `recomputed` 一起给出，
  且用 #301 的真实数值（100.0 / 29.93 / 0.7007）自证它复现的是实盘那一刻的算术。
* [审计侧] `collect_adaptive_audit()` 读不到时给诚实形状，读到 0.7007 vs 磁盘 0.0015 时
  必须自己喊出「跨进程不一致」，而不是要运营者反推。
* [#284] 默认配置下 `sizing_config.regime_amplify_allowed is False` 必须从快照里读得出来。
* [只读契约] 本批新代码不得引入 `atomic_write_json` / `open(...,"w")` 到审计与看板读侧。
"""
import ast
import json
import os
import re
import sys
from datetime import datetime
from unittest.mock import MagicMock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from core.adaptive_audit import collect_adaptive_audit  # noqa: E402
from risk.global_risk import GlobalRiskControl  # noqa: E402

# #301 实盘那一次：分母被 fixture 顶成 100.0，分子是看板自己的 29.93
LIVE_FIXTURE_PEAK = 100.0
LIVE_DASHBOARD_EQUITY = 29.93
LIVE_DISPATCH_VALUE = 0.7007


@pytest.fixture(autouse=True)
def _sandbox_cwd(tmp_path, monkeypatch):
    """本模块内 `./data/*.json` 全部改落 tmp（#301 同口径，绝不写实盘状态文件）。"""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


def _risk_config():
    return {
        "trading": {
            "max_drawdown": 0.25, "daily_max_loss": 0.03, "hourly_max_loss": 0.025,
            "weekly_max_loss": 0.06, "max_consecutive_losses": 5, "total_capital": 44,
        },
        "risk": {
            "margin_call_threshold": 0.8, "margin_warning_threshold": 0.6,
            "position_loss_threshold": 0.5, "full_close_threshold": 0.8,
            "circuit_breakers": {
                "btc_movement_threshold": 0.08, "btc_movement_window": 300,
                "liquidation_volume_threshold": 100, "liquidation_window": 300,
                "api_timeout": 30, "network_timeout": 30,
            },
        },
        "sqlite": {"db_path": ":memory:"},
    }


def _make_risk():
    risk = GlobalRiskControl(_risk_config(), MagicMock(), MagicMock())
    risk._effective_peak = LIVE_FIXTURE_PEAK
    risk._peak_equity = 156.97316
    risk._current_equity = LIVE_DASHBOARD_EQUITY
    return risk


def _read_lived(tmp_path, name):
    with open(os.path.join(str(tmp_path), "data", name), encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# 引擎侧：risk_status.json 必须自带写主与分母口径
# ---------------------------------------------------------------------------
def test_298_risk_status_export_carries_writer_and_denominators(tmp_path):
    risk = _make_risk()
    risk._export_risk_status()
    status = _read_lived(tmp_path, "risk_status.json")

    writer = status.get("writer")
    assert isinstance(writer, dict), (
        f"#298 复现：落盘快照没有 writer 块 ⇒ 这份 current_drawdown 无法归主"
        f"（键名相同、两个进程两个分母，见 #282/#301）。实际键={sorted(status)[:8]}..."
    )
    assert set(writer) >= {"role", "pid", "claimed"}, f"#298 writer 形状不完整: {writer}"
    # 单测进程从未 claim ⇒ claimed=False 是**有效结论**，不是本用例的失败
    assert writer["claimed"] is False

    basis = status.get("drawdown_basis") or {}
    denoms = basis.get("denominators") or {}
    assert denoms.get("effective_peak") == LIVE_FIXTURE_PEAK
    assert denoms.get("peak_equity") == 156.97316
    assert denoms.get("initial_capital") == 44, (
        "#298 三个分母必须并列落盘：只报 effective_peak 就无法解释"
        "「为什么同一个键名能算出 0.0015 与 0.7007」"
    )
    assert basis.get("engine_denominator") == "effective_peak"
    # 自证：文件里的 current_drawdown 就是用这套分母算的
    assert status["current_drawdown"] == pytest.approx(
        (LIVE_FIXTURE_PEAK - LIVE_DASHBOARD_EQUITY) / LIVE_FIXTURE_PEAK, abs=1e-9
    )


# ---------------------------------------------------------------------------
# 看板侧：判据证据必须能复现实盘那一刻的算术
# ---------------------------------------------------------------------------
def test_298_dashboard_criterion_reproduces_the_live_arithmetic(tmp_path):
    from eval.alert_evaluator import _drawdown_criterion

    os.makedirs("data", exist_ok=True)
    with open("data/risk_status.json", "w", encoding="utf-8") as fh:
        json.dump({
            "effective_peak": LIVE_FIXTURE_PEAK,
            "peak_equity": 156.97316,
            "initial_capital": 44,
            "current_equity": 29.9617,
            "current_drawdown": 0.0015,
            "is_paused": True,
            "last_update": datetime.now().isoformat(),
        }, fh)

    crit = _drawdown_criterion(LIVE_DASHBOARD_EQUITY, LIVE_DISPATCH_VALUE)
    assert crit["denominator"] == LIVE_FIXTURE_PEAK
    assert crit["denominator_source"].endswith("#effective_peak")
    assert crit["denominator_shape"] == "ok"
    assert os.path.isabs(crit["denominator_source"]), (
        f"#264 同口径：证据里的路径必须是绝对量，否则换 CWD 就不可复核: {crit['denominator_source']}"
    )
    assert crit["denominator_writer"]["field_present"] is False, (
        "#298 落盘方未带 writer 块时必须如实标 field_present=False，"
        "不得替实盘猜测写主"
    )
    assert crit["engine_reported_current_drawdown"] == 0.0015
    assert crit["recomputed"] == pytest.approx(LIVE_DISPATCH_VALUE, abs=1e-4), (
        f"#298 判据自证失败：看板按 (peak−equity)/peak 重算应复现实盘下发的 "
        f"{LIVE_DISPATCH_VALUE}，实得 {crit.get('recomputed')}"
    )
    assert crit["recomputed_matches"] is True
    assert crit["numerator_source"] and crit["collected_by"]["claimed"] is False
    assert crit["denominators_not_used"]["peak_equity"] == 156.97316


def test_298_risk_status_evidence_honest_shapes(tmp_path):
    from eval.alert_evaluator import _risk_status_evidence

    missing = _risk_status_evidence()
    assert missing["shape"] == "file_missing", missing
    assert missing["current_drawdown"] is None
    assert missing["writer"]["claimed"] is False, (
        "#298：file_missing 形状下 writer 块也必须在——消费方不该拿到 None 再自己兜底"
    )

    os.makedirs("data", exist_ok=True)
    with open("data/risk_status.json", "w", encoding="utf-8") as fh:
        fh.write('{"effective_peak": ')  # 写入瞬间的撕裂读
    torn = _risk_status_evidence()
    assert torn["shape"] == "parse_error"
    assert torn["writer"]["field_present"] is False
    assert torn["error"], "#263/#157 同一课：读不到必须报出原因，空原因＝没有证据"


# ---------------------------------------------------------------------------
# 审计侧：读不到要说读不到；读到了就要自己发现跨进程不一致
# ---------------------------------------------------------------------------
def _audit(tmp_path, *, state=None, risk_status=None, history=None):
    paths = {
        "ledger_path": str(tmp_path / "data" / "adaptive_tuning_ledger.json"),
        "state_path": str(tmp_path / "data" / "capital_utilization_state.json"),
        "risk_status_path": str(tmp_path / "data" / "risk_status.json"),
        "intervention_signal_path": str(tmp_path / "data" / "intervention_signal.json"),
        "intervention_history_path": str(tmp_path / "data" / "intervention_history.json"),
    }
    for name, payload in (("capital_utilization_state.json", state),
                          ("risk_status.json", risk_status),
                          ("intervention_history.json", history)):
        if payload is not None:
            with open(tmp_path / "data" / name, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
    return collect_adaptive_audit(**paths, tail=5)


def test_298_audit_reports_missing_pause_evidence_as_shape_not_zero(tmp_path):
    out = _audit(tmp_path)
    pause = out["pause_criterion"]
    assert pause["risk_status"]["status"] == "missing"
    assert pause["dispatch"]["history"]["status"] == "missing"
    assert pause["dispatch"]["criterion"] is None
    assert any("risk_status.json missing" in g for g in pause["gaps"]), pause["gaps"]
    assert out["evidence_paths"]["risk_status"] == str(tmp_path / "data" / "risk_status.json")
    assert out["verdict"]["gaps"], "缺口必须并进 verdict，否则审计口绿得没有内容（#132 同一课）"


def test_298_audit_flags_cross_process_drawdown_divergence(tmp_path):
    history = [{
        "timestamp": datetime.now().isoformat(),
        "action": "global_pause",
        "reason": "[自动告警] 回撤超限 (value=0.7007, threshold=0.25)",
        "criterion": {
            "metric": "drawdown_pct", "value": LIVE_DISPATCH_VALUE,
            "numerator": LIVE_DASHBOARD_EQUITY, "denominator": LIVE_FIXTURE_PEAK,
            "denominator_shape": "ok",
        },
    }]
    risk_status = {
        "effective_peak": 30.028376772379342,
        "current_equity": 29.96176859283409,
        "peak_equity": 156.97316,
        "current_drawdown": 0.0015,
        "is_paused": True,
        "last_update": datetime.now().isoformat(),
    }
    out = _audit(tmp_path, risk_status=risk_status, history=history)
    pause = out["pause_criterion"]
    assert pause["dispatch"]["criterion_field_present"] is True
    assert pause["dispatch"]["history"]["last_rows"][0]["value"] == LIVE_DISPATCH_VALUE
    assert pause["risk_status"]["recomputed_drawdown"] == pytest.approx(0.002218, abs=1e-5)
    ratio = pause["dispatch"]["criterion"]["dispatch_over_risk_status_ratio"]
    assert ratio >= 10, f"#298 判据：0.7007 与磁盘重算值应差 ≥10×，实得 {ratio}"
    assert any("跨进程不一致" in g for g in pause["gaps"]), pause["gaps"]

    # 没有 criterion 块时（#298 未装载）也必须变红，而不是安静地给出 0
    out2 = _audit(tmp_path, risk_status=risk_status,
                  history=[{"action": "global_pause", "reason": "旧口径只有 value"}])
    assert out2["pause_criterion"]["dispatch"]["criterion_field_present"] is False
    assert any("没有 criterion 块" in g for g in out2["pause_criterion"]["gaps"])


def test_298_history_list_payload_is_not_read_as_parse_error(tmp_path):
    """顶层是 list 的账本不得被折叠成 parse_error（#245 假缺席同一课）。"""
    out = _audit(tmp_path, history=[{"action": "global_pause"}])
    assert out["pause_criterion"]["dispatch"]["history"]["status"] == "ok"
    assert out["pause_criterion"]["dispatch"]["history"]["rows_total"] == 1


# ---------------------------------------------------------------------------
# #284：仓位生效口径（regime 放大开没开）必须能从快照读出来
# ---------------------------------------------------------------------------
class _FakeController:
    """只借用 mixin 的读取路径——不构造 AdaptiveController，避免拉起引擎副作用。

    方法体里取 mixin，是为了让 #284 的落盘方缺失时**逐条用例红**（判据可归因），
    而不是整个文件在收集期炸掉（#222 静默不执行同一课）。
    """

    def _sizing_config_summary(self):
        from risk._adaptive_capital_utilization import AdaptiveCapitalUtilizationMixin

        return AdaptiveCapitalUtilizationMixin._sizing_config_summary(self)


def _sizer_config():
    return {"adaptive_kelly": {}, "min_notional_usd": 5.0}


def test_284_sizer_summary_default_is_amplify_off_and_readable():
    """正证：默认配置下生效口径就是「禁用放大」，而且读得到（#267 的安全承诺可复核）。"""
    from core.adaptive_position_sizer import AdaptivePositionSizer

    summary = AdaptivePositionSizer(_sizer_config()).get_config_summary()
    assert summary["kelly"]["regime_amplify_allowed"] is False

    ctl = _FakeController()
    ctl._adaptive_position_sizer = AdaptivePositionSizer(_sizer_config())
    block = ctl._sizing_config_summary()
    assert block["shape"] == "ok"
    assert block["regime_amplify_allowed"] is False
    assert block["writer"]["claimed"] is False
    assert block["kelly_unknown_baseline"] == 0.80


def test_284_allow_amplify_true_is_visible_too():
    from core.adaptive_position_sizer import AdaptivePositionSizer

    cfg = _sizer_config()
    cfg["adaptive_kelly"]["kelly_allow_regime_amplify"] = True
    ctl = _FakeController()
    ctl._adaptive_position_sizer = AdaptivePositionSizer(cfg)
    assert ctl._sizing_config_summary()["regime_amplify_allowed"] is True


def test_284_unwired_and_error_shapes_are_distinct():
    ctl = _FakeController()
    ctl._adaptive_position_sizer = None
    assert ctl._sizing_config_summary()["shape"] == "sizer_not_wired"

    class _Boom:
        def get_config_summary(self):
            raise RuntimeError("契约变了")

    ctl._adaptive_position_sizer = _Boom()
    boom = ctl._sizing_config_summary()
    assert boom["shape"] == "summary_error"
    assert "RuntimeError" in boom["error"], "#63/#157 同一课：异常必须带类型与消息"

    class _NotDict:
        def get_config_summary(self):
            return ["不是 dict"]

    ctl._adaptive_position_sizer = _NotDict()
    assert ctl._sizing_config_summary()["shape"] == "summary_not_dict"


def test_284_audit_exposes_amplify_state_from_the_snapshot(tmp_path):
    block = {
        "shape": "ok", "regime_amplify_allowed": False,
        "kelly_unknown_baseline": 0.80, "writer": {"role": "engine", "pid": 65972,
                                                   "claimed": True},
        "collected_at": datetime.now().isoformat(),
        "kelly": {"regime_amplify_allowed": False}, "risk_fraction": {"min_notional_usd": 5.0},
    }
    out = _audit(tmp_path, state={"utilization_rate": 0.1, "sizing_config": block})
    sizing = out["sizing_config"]
    assert sizing["status"] == "ok"
    assert sizing["regime_amplify_allowed"] is False
    assert "禁用" in sizing["effective_semantics"]
    assert sizing["writer"]["pid"] == 65972

    # 快照里没有这块 ⇒ 只能说「落盘方未装载」，不能说「放大是关的」
    out2 = _audit(tmp_path, state={"utilization_rate": 0.1})
    assert out2["sizing_config"]["field_present"] is False
    assert any("sizing_config" in g for g in out2["sizing_config"]["gaps"])
    assert any("sizing_config" in g for g in out2["verdict"]["gaps"])

    # 读到了但键名不对 ⇒ 也不能给出布尔结论
    out3 = _audit(tmp_path, state={"utilization_rate": 0.1,
                                   "sizing_config": {"shape": "ok"}})
    assert out3["sizing_config"]["regime_amplify_allowed"] is None
    assert any("regime_amplify_allowed" in g for g in out3["sizing_config"]["gaps"])


# ---------------------------------------------------------------------------
# 结构门禁 + 只读契约
# ---------------------------------------------------------------------------
def _src(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def _code_only(rel):
    """去掉 docstring 与注释，只留代码——本模块的文档正是用散文描述这些禁止调用的。

    #279/#266 同一课：文本匹配的门禁会把自己写的说明读成违规。
    """
    src = _src(rel)
    lines = src.splitlines()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", None)
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                for idx in range(body[0].lineno - 1, body[0].end_lineno):
                    lines[idx] = ""
    return "\n".join("" if ln.strip().startswith("#") else ln for ln in lines)


def test_298_route_passes_all_five_evidence_paths():
    src = _src(os.path.join("dashboard", "adaptive_audit_routes.py"))
    assert re.search(r"def _audit_paths\(\)", src)
    for name in ("RISK_STATUS_FILENAME", "INTERVENTION_SIGNAL_FILENAME",
                 "INTERVENTION_HISTORY_FILENAME"):
        assert name in src, f"#298 接线被回退：审计路由缺 {name}"
    for kwarg in ("risk_status_path=", "intervention_signal_path=", "intervention_history_path="):
        assert kwarg in src, f"#298 接线被回退：collect_adaptive_audit 未传 {kwarg}"


def test_298_alert_loop_still_stamps_criterion_into_both_files():
    src = _src(os.path.join("eval", "alert_evaluator.py"))
    assert '"criterion": criterion' in src, "#298 下发口不再带判据证据"
    assert src.count('"criterion": criterion') >= 2, (
        "#298 signal 与 history 必须同时带 criterion：signal 消费即删，"
        "只写一处等于事后无从复核"
    )


@pytest.mark.parametrize("rel", [
    os.path.join("core", "adaptive_audit.py"),
    os.path.join("dashboard", "adaptive_audit_routes.py"),
])
def test_298_audit_surface_stays_read_only(rel):
    """审计口一旦写盘就成了新的未记账写入者（#251/#259 的教训）。"""
    src = _code_only(rel)
    assert "atomic_write_json(" not in src.replace("import atomic_write_json", "")
    assert not re.search(r"open\([^)]*,\s*[\"']w", src), f"{rel} 出现写文件调用"
    assert "os.replace(" not in src
    assert "send_command" not in src
