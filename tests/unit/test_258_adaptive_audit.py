# -*- coding: utf-8 -*-
"""#258：#251 的账本闭合率与 #252 的下发回执必须「在看板上可只读查询」，而不是只活在日志里。

判据全部来自 11-23 实测（第 69 轮改前取证，`docs/ops/_r69_probe_preboot.txt`）：

* `risk/_adaptive_tuning_closed_loop.py get_tuning_status()`（含 `closure` 桶）在 444 个
  生产 `.py` 文件里**真实调用处 = 0**（只有定义那一行）⇒ #251 交付的「闭合率」在
  任何接口上都读不到，只有 `tests/unit/test_251_*` 造它自己消费的假对象。
* 实盘 GET 取证（带 token，只读）：`/api/adaptive_tuning/audit` → **404**；
  `/api/capital_utilization` → 200 且 30 个键里**没有** `signal_threshold_adaptation`
  / `signal_threshold_adaptation_stats` / `closure` / `ledger` ⇒ #252 落盘的决策快照
  同样没有出口。也就是说每轮验证只能靠扫 50 万行日志考古（`_r67_*`、`_r68_*` 探针）。

本轮取向＝**接线而不是删码**：#251/#252 的回执本身有价值，缺的是消费方。
方向上是纯可见性：只读两份既有 JSON 快照 + 可选进程内 `get_tuning_status()`，
不新增写点、不动阈值、不加闸门（零资金动作）。

fixture 的行形状严格照抄写入者（`_record_tuning`：`ts/strategy/param/old/new/reason/
source/direction/pid/status` + 可选 `chain_gap/runtime/note`；`_persist_tuning_ledger`：
`ledger/cooldown/retention/dropped_rows/written_at`），否则测试会验一个生产不存在的口径。

设计上必须守住的诚实口径（#245/#238 那一课：结论必须自带证据面）：
文件缺失 ≠ 计数为 0；「没评估过」≠「被抹掉」≠「写入方没装载」；账本年龄不代表引擎存活，
而利用率状态文件的年龄**代表**（它每 30 s 必然重写）。第 71 轮把同一条口径补到两处：
**键缺失 ≠ 值为 0**（#263：旧 schema 没有 `dropped_rows`，折叠成 0 就是「retention 从没丢行」
的假结论）；**证据路径必须绝对**（#264：`data/xxx.json` 依赖看板进程 CWD，读者无法复核读的是
哪个文件——与 #242 的相对路径绕过 data_dir 同一族）。
"""

import json
import os
from datetime import datetime, timedelta

import pytest

from core.adaptive_audit import collect_adaptive_audit

LEDGER_NAME = "adaptive_tuning_ledger.json"
STATE_NAME = "capital_utilization_state.json"

def _now():
    """夹具时间锚点必须取自挂钟，不能写死日历时间。

    第 74 轮 #311：`dashboard/adaptive_audit_routes.py:121` 调聚合器时**不传** `now=`，
    聚合器内部 `moment = now or datetime.now()`，于是窗与文件年龄一律对齐真实挂钟
    （`core/adaptive_audit.py:163` 用 mtime 算年龄、`:315` 拿它比 `UTILIZATION_STALE_AFTER_SECONDS=180`）。
    写死的锚点会让同一份磁盘快照「5 秒前刚写」被读成「过期 65062 秒」——正证见
    `docs/ops/_r74_route_clock_proof.txt`；常驻门禁见 `tests/unit/test_r74_calendar_coupling_gate_311.py`。
    """
    return datetime.now()


# #263：旧 schema 的账本压根没有 dropped_rows 这个键（不是值为 0），需要能造出这种形状
_ABSENT = object()


def _row(
    *,
    strategy="scalping",
    outcome="applied",
    with_runtime=True,
    direction="loosen",
    source="signal_relaxation",
    status="receipt",
    chain_gap=None,
    ts=None,
):
    """一条 #251 权威写点落账的账本行（字段与 `_record_tuning` 逐字对齐）。"""
    row = {
        "ts": ts or "2026-11-23T21:00:00",
        "strategy": strategy,
        "param": "min_signal_quality",
        "old": 0.35,
        "new": 0.45,
        "reason": f"signal_relaxation:{strategy}",
        "source": source,
        "direction": direction,
        "pid": 64316,
        "status": status,
        "baseline_win_rate": 0.5,
        "baseline_trades": 0,
    }
    if with_runtime:
        reached = outcome in ("applied", "already_in_sync", "unchanged")
        row["runtime"] = {
            "outcome": outcome,
            "instance_found": outcome != "no_instance",
            "hot_update_api": outcome not in ("no_instance", "no_hot_update_api"),
            "attr_before": 0.35,
            "attr_after": 0.45 if reached else None,
        }
    if chain_gap:
        row["chain_gap"] = chain_gap
    return row


def _ledger(tmp_path, rows, **meta):
    payload = {
        "ledger": rows,
        "cooldown": meta.get("cooldown", {}),
        "retention": meta.get("retention", 400),
        "dropped_rows": meta.get("dropped_rows", 0),
        "written_at": meta.get("written_at", "2026-11-23T21:00:00"),
    }
    if meta.get("dropped_rows") is _ABSENT:  # 旧 schema：键不存在（#263 的反例形状）
        payload.pop("dropped_rows")
    path = tmp_path / LEDGER_NAME
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _state(tmp_path, payload=None, *, age_seconds=5, anchor=None):
    anchor = anchor or _now()
    if payload is None:
        payload = {
            "utilization_rate": 0.1,
            "status": "low",
            "timestamp": (anchor - timedelta(seconds=age_seconds)).isoformat(timespec="seconds"),
        }
    path = tmp_path / STATE_NAME
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.utime(path, (anchor.timestamp(), anchor.timestamp() - age_seconds))
    return str(path)


def _collect(
    tmp_path,
    rows=(),
    *,
    ledger_meta=None,
    state_payload=None,
    state_age_seconds=5,
    in_process_status=None,
    tail=10,
):
    anchor = _now()  # 同一份夹具的 mtime 与 now= 必须同源，否则年龄自相矛盾
    return collect_adaptive_audit(
        ledger_path=_ledger(tmp_path, list(rows), **(ledger_meta or {})),
        state_path=_state(tmp_path, state_payload, age_seconds=state_age_seconds, anchor=anchor),
        in_process_status=in_process_status,
        now=anchor,
        tail=tail,
    )


# ── A. 账本闭合性必须能从磁盘直接读出来 ────────────────────────────────

def test_ledger_closure_buckets_come_from_disk(tmp_path):
    rows = [
        _row(),
        _row(strategy="grid", direction="tighten", source="restore_initial_threshold"),
        _row(strategy="ema_trend", outcome="no_hot_update_api", with_runtime=True),
    ]
    out = _collect(tmp_path, rows)

    closure = out["ledger"]
    assert closure["status"] == "ok"
    assert closure["rows"] == 3
    assert closure["by_direction"] == {"loosen": 2, "tighten": 1}
    assert closure["by_source"] == {"signal_relaxation": 2, "restore_initial_threshold": 1}
    assert closure["chain_gap_rows"] == 0 and closure["clean"] == 3
    assert closure["written_at"] == "2026-11-23T21:00:00"
    assert closure["retention"] == 400 and closure["dropped_rows"] == 0
    assert closure["last_rows"][-1]["new"] == 0.45, (
        "尾部预览必须保留生产行字段，否则端点读到的只是聚合数、无法逐行取证"
    )


def test_chain_gap_rows_are_counted_not_silently_clean(tmp_path):
    rows = [
        _row(),
        _row(strategy="scalping", chain_gap={"kind": "unaccounted_write", "pid": 64316}),
    ]
    out = _collect(tmp_path, rows)

    assert out["ledger"]["chain_gap_rows"] == 1
    assert out["ledger"]["clean"] == 1
    assert any("chain_gap" in g or "断裂" in g for g in out["verdict"]["gaps"]), (
        "账本里的断裂行必须出现在缺口清单里，否则闭合率就成了自说自话"
    )


def test_runtime_receipt_coverage_says_zero_before_activation(tmp_path):
    """改前实盘正是这一形状：`_r68_dispatch_probe.py` D1＝50 行里 0 行带 runtime。"""
    out = _collect(tmp_path, [_row(with_runtime=False) for _ in range(50)])

    runtime = out["ledger"]["runtime"]
    assert runtime["with_receipt"] == 0
    assert runtime["without_receipt"] == 50
    assert runtime["coverage_pct"] == 0.0
    assert any("runtime" in g or "回执" in g for g in out["verdict"]["gaps"])


def test_dispatch_outcomes_split_reached_from_not_reached(tmp_path):
    rows = [
        _row(outcome="applied"),
        _row(strategy="grid", outcome="already_in_sync"),
        _row(strategy="trend", outcome="unchanged"),
        _row(strategy="ema_trend", outcome="no_hot_update_api"),
        _row(strategy="donchian_breakout", outcome="no_hot_update_api"),
        _row(strategy="spot_grid", outcome="key_ignored"),
        _row(strategy="scalping", outcome="apply_failed:RuntimeError"),
    ]
    out = _collect(tmp_path, rows)

    runtime = out["ledger"]["runtime"]
    assert runtime["reached"] == 3, "只有 applied/already_in_sync/unchanged 才算真到达实例"
    assert runtime["not_reached"] == 4
    assert runtime["outcomes"]["no_hot_update_api"] == 2
    assert runtime["outcomes"]["key_ignored"] == 1
    assert runtime["outcomes"]["apply_failed:RuntimeError"] == 1


def test_dispatch_vocabulary_must_stay_in_sync_with_the_writer():
    """#252 的字面量是探针与本端点分组口径的共同契约：改名即漂移，必须当场红。"""
    from risk.adaptive_controller import AdaptiveController

    from core.adaptive_audit import NOT_REACHED_OUTCOMES_PREFIXES, REACHED_OUTCOMES

    assert REACHED_OUTCOMES == {
        AdaptiveController._DISPATCH_APPLIED,
        AdaptiveController._DISPATCH_IN_SYNC,
        AdaptiveController._DISPATCH_UNCHANGED,
    }
    for name in ("_DISPATCH_NO_INSTANCE", "_DISPATCH_NO_API", "_DISPATCH_KEY_IGNORED"):
        assert getattr(AdaptiveController, name) in NOT_REACHED_OUTCOMES_PREFIXES
    for prefix in ("apply_failed", "mismatch_after"):
        assert any(prefix in p for p in NOT_REACHED_OUTCOMES_PREFIXES), (
            f"{prefix}:<异常类型> 是带后缀的动态字面量，必须按前缀归类"
        )


def test_retention_truncation_is_visible_as_dropped_not_as_fewer_writes(tmp_path):
    out = _collect(
        tmp_path,
        [_row() for _ in range(3)],
        ledger_meta={"retention": 400, "dropped_rows": 118},
    )

    assert out["ledger"]["dropped_rows"] == 118
    assert out["ledger"]["retention"] == 400
    assert any("dropped" in g or "滚动丢弃" in g for g in out["verdict"]["gaps"]), (
        "被 retention 滚掉的行不得伪装成「没发生写入」"
    )


def test_old_schema_without_dropped_rows_is_unreadable_not_zero(tmp_path):
    """#263（第 71 轮）：`dropped_rows` 键缺失 ≠ 「retention 从没丢行」。

    写入者 `risk/_adaptive_tuning_closed_loop.py:507` 从 #251 起才落这个键，之前的账本
    没有它。旧口径 `_as_int(None)` 把它折叠成 0，于是 11-23 的 50 行账本被读成
    「丢弃 0 行」——证据缺失伪装成干净结论，与 #262 的「把代码搬出口径」同一族。
    """
    out = _collect(
        tmp_path,
        [_row() for _ in range(2)],
        ledger_meta={"retention": 400, "dropped_rows": _ABSENT},
    )

    assert out["ledger"]["rows"] == 2
    assert out["ledger"]["dropped_rows"] is None, "键缺失必须读成 None，不能是 0"
    assert any(
        "dropped_rows" in g and ("不可读" in g or "旧 schema" in g)
        for g in out["verdict"]["gaps"]
    ), "丢弃量不可读必须自己说出来，否则缺口消失"


def test_numeric_zero_dropped_rows_stays_zero_not_unreadable(tmp_path):
    """正反例成对：显式 `dropped_rows: 0` 是真「没丢」，不得被 #263 的 None 口径吞掉。"""
    out = _collect(
        tmp_path, [_row()], ledger_meta={"retention": 400, "dropped_rows": 0}
    )

    assert out["ledger"]["dropped_rows"] == 0
    assert not any("不可读" in g for g in out["verdict"]["gaps"])


def test_evidence_paths_are_absolute_regardless_of_cwd(tmp_path, monkeypatch):
    """#264（第 71 轮）：证据路径必须绝对——实盘 `config.yaml:359` 的 `db_path: data/trading.db`

    只能推出 `data/adaptive_tuning_ledger.json`，读的人不知道看板进程 CWD 就无法复核
    「到底是哪个文件被读了」（#242 同族：运营者配置的相对路径绕过 data_dir 沙箱）。
    """
    anchor = _now()
    ledger = _ledger(tmp_path, [_row()])
    state = _state(tmp_path, anchor=anchor)
    monkeypatch.chdir(tmp_path)

    out = collect_adaptive_audit(
        ledger_path=os.path.basename(ledger), state_path="capital_utilization_state.json",
        now=anchor,
    )

    assert out["evidence_paths"] == {"ledger": ledger, "state": state}
    assert all(os.path.isabs(v) for v in out["evidence_paths"].values())
    assert out["ledger"]["path"] == ledger and out["utilization_loop"]["path"] == state


def test_missing_evidence_names_an_absolute_path(tmp_path, monkeypatch):
    """缺文件时缺口文案也必须给绝对路径，否则「不存在」无法复核。"""
    monkeypatch.chdir(tmp_path)

    out = collect_adaptive_audit(
        ledger_path="no_such_ledger.json", state_path="no_such_state.json", now=_now()
    )

    gaps = " ".join(out["verdict"]["gaps"])
    assert str(tmp_path) in gaps
    assert out["evidence_paths"]["ledger"] == os.path.join(str(tmp_path), "no_such_ledger.json")


# ── B. 阈值放松决策快照：四种磁盘形态必须彼此可区分 ────────────────────

def test_threshold_decisions_and_stats_surface(tmp_path):
    state = {
        "utilization_rate": 0.1,
        "status": "low",
        "timestamp": _now().isoformat(timespec="seconds"),
        "signal_threshold_adaptation": {
            "scalping": {"reason": "non_relaxable_rejections_dominant", "non_relaxable_rejections": 9}
        },
        "signal_threshold_adaptation_stats": {
            "evaluated": 24318,
            "allowed": 0,
            "blocked": 24318,
            "by_reason": {"non_relaxable_rejections_dominant": 24318},
            "pid": 64316,
        },
    }
    out = _collect(tmp_path, state_payload=state)

    threshold = out["threshold_adaptation"]
    assert threshold["status"] == "evaluated"
    assert threshold["stats"]["evaluated"] == 24318
    assert threshold["snapshot_nonempty"] is True


def test_never_evaluated_is_not_reported_as_missing_field(tmp_path):
    state = {
        "utilization_rate": 0.1,
        "status": "low",
        "timestamp": _now().isoformat(timespec="seconds"),
        "signal_threshold_adaptation": {
            "_state": "never_evaluated",
            "pid": 64316,
            "note": "本进程从未评估过阈值放松",
        },
        "signal_threshold_adaptation_stats": {"evaluated": 0, "allowed": 0, "blocked": 0},
    }
    out = _collect(tmp_path, state_payload=state)

    assert out["threshold_adaptation"]["status"] == "never_evaluated"
    assert out["threshold_adaptation"]["snapshot_nonempty"] is False, (
        "`_state`/`pid`/`note` 都是自证元数据，不是决策；计入非空就是把自证读成证据"
        "（第 68 轮探针 C1 留下的坑）"
    )


def test_marker_and_scalar_entries_are_never_decisions(tmp_path):
    """两道守卫各自都要有人管：下划线标记键（哪怕值是 dict）与标量值都不得算决策。"""
    state = {
        "utilization_rate": 0.1,
        "status": "low",
        "timestamp": _now().isoformat(timespec="seconds"),
        "signal_threshold_adaptation": {
            "_state": "never_evaluated",
            "_audit": {"reason": "自证元数据不该被当成策略决策"},
            "pid": 64316,
            "note": "标量值不是决策条目",
        },
        "signal_threshold_adaptation_stats": {"evaluated": 0, "allowed": 0, "blocked": 0},
    }
    out = _collect(tmp_path, state_payload=state)

    assert out["threshold_adaptation"]["decisions"] == {}, (
        "决策条目必须同时满足「非下划线标记键」与「值为 dict」，缺一即把自证读成证据"
    )
    assert out["threshold_adaptation"]["snapshot_nonempty"] is False


def test_absent_stats_field_means_the_writer_is_not_loaded(tmp_path):
    """改前磁盘形状：state 文件在写，但没有 stats 字段 ⇒ 必须显式命名，不能报 0。"""
    out = _collect(tmp_path, [_row()])  # 默认 state 只含 utilization_rate/status/timestamp

    assert out["threshold_adaptation"]["status"] == "writer_not_loaded"
    assert out["threshold_adaptation"]["stats"].get("evaluated") is None


def test_allowed_plus_blocked_must_equal_evaluated(tmp_path):
    state = {
        "utilization_rate": 0.1,
        "status": "low",
        "timestamp": _now().isoformat(timespec="seconds"),
        "signal_threshold_adaptation": {"scalping": {"reason": "x"}},
        "signal_threshold_adaptation_stats": {
            "evaluated": 10, "allowed": 3, "blocked": 5,
            "by_reason": {"non_relaxable_rejections_dominant": 5},
        },
    }
    out = _collect(tmp_path, state_payload=state)

    assert out["verdict"]["threshold_counts_reconcile"] is False
    assert any("evaluated" in g for g in out["verdict"]["gaps"])


def test_evaluated_but_empty_snapshot_is_called_out(tmp_path):
    """#252 的原始症状复发形状：计数在涨、快照被周期重建抹掉。"""
    state = {
        "utilization_rate": 0.1,
        "status": "low",
        "timestamp": _now().isoformat(timespec="seconds"),
        "signal_threshold_adaptation": {},
        "signal_threshold_adaptation_stats": {"evaluated": 120, "allowed": 0, "blocked": 120},
    }
    out = _collect(tmp_path, state_payload=state)

    assert out["threshold_adaptation"]["snapshot_nonempty"] is False
    assert any("抹掉" in g for g in out["verdict"]["gaps"])


# ── C. 证据面诚实：缺失/坏文件/存活判据 ────────────────────────────────

def test_missing_files_are_missing_not_zero(tmp_path):
    out = collect_adaptive_audit(
        ledger_path=str(tmp_path / "nope_ledger.json"),
        state_path=str(tmp_path / "nope_state.json"),
        now=_now(),
    )

    assert out["ledger"]["status"] == "missing"
    assert out["threshold_adaptation"]["status"] == "file_missing"
    assert out["ledger"]["rows"] == 0
    assert out["verdict"]["evidence_empty"] is True, (
        "两份证据都不存在时必须自报「无证据」，否则 0/0 会被读成「一切正常」"
    )


def test_parse_error_names_the_exception(tmp_path):
    broken = tmp_path / LEDGER_NAME
    broken.write_text("{not json", encoding="utf-8")
    out = collect_adaptive_audit(
        ledger_path=str(broken), state_path=_state(tmp_path), now=_now()
    )

    assert out["ledger"]["status"] == "parse_error"
    assert out["ledger"]["error"].startswith("JSONDecodeError"), (
        "空消息异常＝不可归因（#63/#157/#169 同一课）"
    )


def test_utilization_state_age_is_a_liveness_signal_but_ledger_age_is_not(tmp_path):
    anchor = _now()  # mtime 与 now= 同源 ⇒ 年龄恰好等于 age_seconds，判据可复现
    stale = collect_adaptive_audit(
        ledger_path=_ledger(tmp_path, [_row()]),
        state_path=_state(
            tmp_path,
            {
                "utilization_rate": 0.1,
                "status": "low",
                "timestamp": (anchor - timedelta(seconds=600)).isoformat(timespec="seconds"),
            },
            age_seconds=600,
            anchor=anchor,
        ),
        now=anchor,
    )

    assert stale["utilization_loop"]["stale"] is True
    assert stale["utilization_loop"]["age_seconds"] > 300
    assert stale["ledger"]["stale"] is None, (
        "账本只在调参事件时重写，年龄不代表引擎存活；利用率状态每 30 s 必写，才代表"
    )
    assert any("未更新" in g or "30 s" in g for g in stale["verdict"]["gaps"])


def test_fresh_state_file_is_not_reported_as_stale(tmp_path):
    out = _collect(tmp_path, [_row()], state_age_seconds=12)

    assert out["utilization_loop"]["stale"] is False
    assert out["utilization_loop"]["age_seconds"] <= 60


# ── D. 进程内 get_tuning_status 必须真的被消费，并与磁盘对账 ────────────

def test_in_process_status_is_consumed_and_reconciled(tmp_path):
    """#258 的原始症状＝`get_tuning_status()` 零调用方。这里把它接上并做交叉核对。"""
    out = _collect(
        tmp_path,
        [_row(), _row(strategy="grid")],
        in_process_status={
            "ledger": [_row(strategy="scalping", ts="2026-11-23T21:29:00")],
            "cooldown": {"scalping": "2026-11-23T21:35:00"},
            "closure": {"rows": 3, "chain_gap": 0, "clean": 3, "dropped_rows": 0},
        },
    )

    assert out["in_process"]["available"] is True
    assert out["in_process"]["closure"]["rows"] == 3
    assert out["in_process"]["rows_delta"] == 1, "内存 3 行 vs 磁盘 2 行 ⇒ 有行尚未落盘"
    assert out["in_process"]["match"] is False
    assert any("落盘" in g or "delta" in g for g in out["verdict"]["gaps"])


def test_cross_process_is_the_normal_topology_and_still_works(tmp_path):
    """生产是「引擎写盘、看板独立进程读盘」，拿不到 scheduler 才是常态。"""
    out = _collect(tmp_path, [_row()], in_process_status=None)

    assert out["in_process"]["available"] is False
    assert out["in_process"]["rows_delta"] is None
    assert out["ledger"]["rows"] == 1, "跨进程读取必须是完备路径，不能因为拿不到内存态就报错"
    # 第72轮扩面后重锚（#292 同一课）：本用例守的是**内存账本 vs 磁盘账本**这条判据，
    # 而 #284/#298 新增的「落盘方未装载」属于仓位口径与暂停口径两段，不得被本谓词顺带否证。
    assert not any(
        "账本" in g and "落盘" in g for g in out["verdict"]["gaps"]
    ), "跨进程常态不得被读成账本未落盘"


# ── E. 路由：只读、注册成功、不写盘 ────────────────────────────────────

def _client(tmp_path, monkeypatch, *, ledger_path, state_path, in_process=None):
    from flask import Flask

    import dashboard.adaptive_audit_routes as routes

    app = Flask(__name__)
    routes.register_routes(app)
    # 第72轮 #298 把证据面从 2 个文件扩到 5 个（risk_status / intervention_signal /
    # intervention_history）；路由按 5 元组解包，桩必须同步扩面，否则 unpack 异常会被
    # 兜底分支吞成「200 + evidence_empty」，让只读契约用例假绿。
    monkeypatch.setattr(
        routes, "_audit_paths",
        lambda: (ledger_path, state_path,
                 str(tmp_path / "risk_status.json"),
                 str(tmp_path / "intervention_signal.json"),
                 str(tmp_path / "intervention_history.json")),
    )
    monkeypatch.setattr(routes, "_in_process_tuning_status", lambda: in_process)
    return app.test_client()


def test_route_is_registered_and_returns_the_audit(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path, [_row()])
    state = _state(tmp_path)
    client = _client(tmp_path, monkeypatch, ledger_path=ledger, state_path=state)

    resp = client.get("/api/adaptive_tuning/audit")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ledger"]["rows"] == 1
    assert body["threshold_adaptation"]["status"] in (
        "evaluated", "never_evaluated", "writer_not_loaded"
    )
    assert set(body["evidence_paths"]) == {
        "ledger", "state", "risk_status", "intervention_signal", "intervention_history",
    }, "证据面扩到 5 个文件后，路径清单必须逐条可复核（#264 绝对路径契约）"
    assert body["evidence_paths"]["ledger"] == ledger
    assert body["pause_criterion"]["requested"] is True
    # #311 正证：路由不传 `now=`，年龄按真实挂钟算 ⇒ 刚写的快照必须是「新鲜」。
    # 夹具锚点一旦写死成日历时间，这条会从 False 静默翻成 True（5s 被读成 65062s 过期）。
    assert body["utilization_loop"]["stale"] is False, (
        f"经路由读到的利用率快照被判过期（age={body['utilization_loop']['age_seconds']}s）"
        "⇒ 夹具锚点没有跟着挂钟走"
    )


def test_route_only_accepts_get(tmp_path, monkeypatch):
    client = _client(
        tmp_path, monkeypatch,
        ledger_path=_ledger(tmp_path, [_row()]), state_path=_state(tmp_path),
    )

    assert client.post("/api/adaptive_tuning/audit").status_code == 405


def test_route_never_writes_anything(tmp_path, monkeypatch):
    """审计端点自己不得成为第二个写主（#251/#259 的教训：写点必须可枚举）。"""
    ledger = _ledger(tmp_path, [_row()])
    state = _state(tmp_path)
    before_dir = sorted(os.listdir(tmp_path))
    before = {p: os.stat(p).st_mtime_ns for p in (ledger, state)}
    client = _client(tmp_path, monkeypatch, ledger_path=ledger, state_path=state)

    resp = client.get("/api/adaptive_tuning/audit")

    assert resp.status_code == 200
    assert sorted(os.listdir(tmp_path)) == before_dir, "不得新增文件"
    assert {p: os.stat(p).st_mtime_ns for p in (ledger, state)} == before, "不得改写既有快照"


def test_route_survives_unreadable_files_with_a_verdict_not_a_500(tmp_path, monkeypatch):
    """看板读磁盘快照失败是常态（引擎正在原子替换），不能把诊断口变成 500。"""
    client = _client(
        tmp_path, monkeypatch,
        ledger_path=str(tmp_path / "absent.json"), state_path=str(tmp_path / "absent2.json"),
    )

    resp = client.get("/api/adaptive_tuning/audit")

    assert resp.status_code == 200
    assert resp.get_json()["verdict"]["evidence_empty"] is True


def test_real_dashboard_app_registers_the_endpoint():
    """#258 的病根是「有回执、没消费方」——注册这一步必须有用例守着，而不是靠人肉试 404。

    第 69 轮改前实盘取证：`GET /api/adaptive_tuning/audit` 返回 404，`closure`/`ledger`
    /`signal_threshold_adaptation*` 在任何 200 端点的键里都不存在。漏注册＝整轮交付归零，
    所以这里直接查真 `dashboard_api.app` 的路由表，并锁死「只读」这一半契约。
    """
    import dashboard_api

    rule = next(
        (r for r in dashboard_api.app.url_map.iter_rules()
         if r.rule == "/api/adaptive_tuning/audit"),
        None,
    )
    assert rule is not None, "端点未注册进生产 app＝本轮交付在实盘上依然不可见"
    assert "GET" in rule.methods
    assert "POST" not in rule.methods and "PUT" not in rule.methods and "DELETE" not in rule.methods
