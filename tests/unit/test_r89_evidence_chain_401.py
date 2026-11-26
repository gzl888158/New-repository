# -*- coding: utf-8 -*-
"""r89 签字件：`scripts/export_evidence.py` 的逐信号链导出（#401「已实现只是没接」的接法）。

只签一件事：`order_attempts` 这张已存在的逐信号审计表能否被正确、只读地拼进举证包。
关键回归是时间列：`order_attempts.ts` 是 ISO 文本（`T` 分隔），若沿用空格分隔的边界，
`'T' > ' '` 会让窗口下界形同失效、整天全中——本文件第 1 条用例专门钉住这一点。
"""
import importlib.util
import json
import os
import sqlite3

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))


def _load_mod():
    path = os.environ.get("EVIDENCE_MOD_PATH") or os.path.join(
        _ROOT, "scripts", "export_evidence.py")
    spec = importlib.util.spec_from_file_location("export_evidence_r89", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_DDL = """
create table order_attempts (
    id integer primary key, ts text, event_type text, trace_id text, symbol text,
    strategy text, signal_type text, direction text, side text, is_close integer,
    layer text, reason_code text, reason text, order_type text, price real,
    filled_price real, quantity real, created_at text, regime_confidence real,
    regime_phase text
)
"""

_ROWS = [
    # (ts, event_type, trace_id, symbol, strategy, layer, reason_code, reason, confidence)
    # REGIME_SWITCH 的列位必须照抄 `execution/order_attempt_tracker.py:149-156` 的真实写法：
    # layer='regime'、reason_code=regime 名、reason='regime=... confidence=... phase=...'。
    ("2026-11-26T00:05:00", "signal_rejected", "evt-a", "SUI-USDT-SWAP", "scalping",
     "signal_processor", "high_value_symbol_low_equity", "equity too low", None),
    ("2026-11-26T12:31:12", "signal_rejected", "evt-b", "SUI-USDT-SWAP", "scalping",
     "capital_allocation", "capital_focus_strategy_not_focused", "focus=spot_grid/SUI", None),
    ("2026-11-26T12:31:13", "REGIME_SWITCH", "", "SUI-USDT-SWAP", "", "regime",
     "range_bound", "regime=range_bound confidence=0.47 phase=", 0.47),
    ("2026-11-26T12:40:00", "order_placed", "evt-c", "ETH-USDT-SWAP", "trend",
     "execution", "", "", None),
    ("2026-11-26T12:40:05", "order_filled", "evt-c", "ETH-USDT-SWAP", "trend",
     "execution", "", "", None),
    ("2026-11-26T12:45:00", "order_rejected", "evt-d", "XRP-USDT-SWAP", "scalping",
     "execution_gate", "execution_unavailable:trading_gate_closed:patrol_api_failed",
     "gate closed", None),
]


def _make_db(path):
    db = str(path)
    con = sqlite3.connect(db)
    con.execute(_DDL)
    for (ts, ev, tid, sym, strat, layer, code, reason, conf) in _ROWS:
        con.execute(
            "insert into order_attempts(ts,event_type,trace_id,symbol,strategy,layer,"
            "reason_code,reason,regime_confidence) values(?,?,?,?,?,?,?,?,?)",
            (ts, ev, tid, sym, strat, layer, code, reason, conf),
        )
    con.commit()
    con.close()
    return db


def test_iso_window_bound_excludes_early_morning_rows(tmp_path):
    """窗口 12:00→ 必须只装下午的行：若误用空格分隔边界，`'T' > ' '` 会把 00:05 那条也算进来。"""
    mod = _load_mod()
    db = _make_db(tmp_path / "att_window.db")
    out = mod.attempts(db, "2026-11-26", "12:00:00", "23:59:59")
    assert out["by_event"] == {"signal_rejected": 1, "REGIME_SWITCH": 1,
                               "order_placed": 1, "order_filled": 1, "order_rejected": 1}
    assert out["by_event"].get("signal_rejected") == 1  # 00:05 那条被正确挡在外面


def test_reject_reasons_keyed_by_layer_and_code(tmp_path):
    """#394 的词表能否被直接读出：layer 与 reason_code 必须成对呈现，不能只剩 reason。"""
    mod = _load_mod()
    db = _make_db(tmp_path / "att_reasons.db")
    out = mod.attempts(db, "2026-11-26", "00:00:00", "23:59:59")
    assert out["reject_reasons"]["capital_allocation:capital_focus_strategy_not_focused"] == 1
    assert out["reject_reasons"]["execution_gate:execution_unavailable:trading_gate_closed:patrol_api_failed"] == 1
    assert "signal_processor:high_value_symbol_low_equity" in out["reject_reasons"]


def test_switches_parsed_from_reason_and_keep_confidence(tmp_path):
    """切换证据（指令第 3/4 步）：时刻按 `T` 分隔裁出，置信度原样带出。"""
    mod = _load_mod()
    db = _make_db(tmp_path / "att_switch.db")
    out = mod.attempts(db, "2026-11-26", "00:00:00", "23:59:59")
    assert len(out["switches"]) == 1
    row = out["switches"][0]
    assert row["t"] == "12:31:13" and row["symbol"] == "SUI-USDT-SWAP"
    assert "range_bound" in row["regime"] and abs(row["confidence"] - 0.47) < 1e-9


def test_traces_only_keep_multi_step_or_placed(tmp_path):
    """时序链只装「有信息量」的 trace：单步纯拒绝的行归入计数，不进举证正文。"""
    mod = _load_mod()
    db = _make_db(tmp_path / "att_traces.db")
    out = mod.attempts(db, "2026-11-26", "00:00:00", "23:59:59")
    ids = {t["trace_id"] for t in out["traces"]}
    assert ids == {"evt-c"}
    assert [s["event"] for s in out["traces"][0]["steps"]] == ["order_placed", "order_filled"]
    assert out["trace_count"] == 4


def test_missing_db_degrades_without_raising(tmp_path):
    mod = _load_mod()
    out = mod.attempts(str(tmp_path / "nope.db"), "2026-11-26", "00:00:00", "23:59:59")
    assert out["available"] is False
    assert out["by_event"] == {} and out["traces"] == []


def test_jsonl_rows_day_filter_excludes_other_days(tmp_path):
    """`control_audit.jsonl` 跨天追加：只比时刻会把「昨天 13:09」读成「今天窗口内」。

    本轮在实盘文件上真实踩到：`--since 12:27:50` 报出「审计行 9」，逐行看全是往日的
    `kill_switch_toggle`（时刻恰好落在 12:27:50 之后）。⇒ 举证包里的人工控制命令必须按日筛。
    """
    import datetime as dt

    mod = _load_mod()
    path = str(tmp_path / "control_audit.jsonl")
    yesterday = dt.datetime(2026, 11, 25, 13, 9, 15).timestamp()
    today = dt.datetime(2026, 11, 26, 13, 9, 15).timestamp()
    with open(path, "w", encoding="utf-8") as fh:
        for ts in (yesterday, today):
            fh.write(json.dumps({"ts": ts, "action": "kill_switch_toggle",
                                 "result": "disabled", "payload": {}}) + "\n")
    assert len(mod.jsonl_rows(path, "12:00:00", "14:00:00", "2026-11-26")) == 1
    assert len(mod.jsonl_rows(path, "12:00:00", "14:00:00")) == 2  # 旧口径：跨天全中


def test_load_proof_resolves_when_invoked_as_script(tmp_path):
    """脚本式调用（`python scripts/export_evidence.py`）也必须拿得到装载证明。

    该形态下 `sys.path[0]` 是 `scripts/`，`import utils` 会失败；此前 `load_proof()`
    静默返回 `{"error": "ModuleNotFoundError..."}`，而举证包照样写盘——把「装载证明缺失」
    读成「装载没问题」是举证面最危险的一种假空值。故用子进程复现真实调用形态。
    """
    import json as _json
    import subprocess
    import sys

    out = tmp_path / "dossier.json"
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "scripts/export_evidence.py",
         "--date", "2026-11-26", "--since", "00:00:00", "--until", "00:00:01",
         "--out", str(out)],
        cwd=_ROOT, capture_output=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")[-400:]
    dossier = _json.loads(out.read_text(encoding="utf-8"))
    assert "error" not in dossier["load_proof"], dossier["load_proof"]


def test_build_exposes_signal_chain(tmp_path, monkeypatch):
    """`build()` 必须把逐信号链并进同一个举证包（指令第 4 步要求「一键导出」）。"""
    mod = _load_mod()
    root = tmp_path
    (root / "logs").mkdir()
    (root / "data").mkdir()
    _make_db(root / "data" / "trading.db")
    dossier = mod.build("2026-11-26", "00:00:00", "23:59:59", root=str(root))
    assert dossier["signal_chain"]["available"] is True
    assert dossier["signal_chain"]["by_event"]["order_filled"] == 1
    assert "switches" in dossier["signal_chain"]
