"""r141（B3-P1）单一出场仲裁器：优先级仲裁 + 60s 冷却 + 安全旁路 + 决策日志。红证先行。

对 HEAD（r140 收口 fce9dcc）预期全红：
- `kernel/exit_arbiter.py` 不存在（模块/语义类测试红）；
- 三处闸门（handle_signal / 直排队列两条 / execute_order）与条件单成交换锚未接线（布线类测试红）。
"""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

try:  # 红证期容忍模块缺失：每个用例自行断言可读的失败消息
    from kernel import exit_arbiter as _ea
except Exception:  # pragma: no cover - 红证路径
    _ea = None

from core.conditional_order_manager import ConditionalOrderManager
from execution.order_executor._signal_handling import SignalHandlingMixin


def _ea_mod():
    assert _ea is not None, "kernel/exit_arbiter.py 未实现（B3-P1 红证）"
    return _ea


def _source(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _func_segment(rel: str, name: str) -> str:
    src = _source(rel)
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(src, node) or ""
    raise AssertionError(f"{rel} 中找不到函数 {name}")


def _alloc(tmp_path, **overrides):
    """构造出一次性 ExitArbiter：默认开启、冷却 60s、日志落 tmp。"""
    mod = _ea_mod()
    cfg = {"enabled": True, "cooldown_seconds": 60, "decision_log": str(tmp_path / "exit_decisions.jsonl")}
    cfg.update(overrides)
    return mod.ExitArbiter({"exit_arbiter": cfg})


def _rows(path: Path):
    import json
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _sig(symbol="SUI-USDT-SWAP", pos_side="long", strategy="profit_lock",
         signal_type="take_profit", exit_reason="profit_lock_breakeven", **extra):
    d = {"symbol": symbol, "pos_side": pos_side, "strategy_name": strategy,
         "signal_type": signal_type, "exit_reason": exit_reason}
    d.update(extra)
    return d


# ---------------------------------------------------------------- 优先级与分类

def test_priority_table_exact():
    mod = _ea_mod()
    assert tuple(mod.EXIT_SOURCE_PRIORITY.items()) == (
        (mod.SOURCE_SAFETY, 0),
        (mod.SOURCE_EXCHANGE_CONDITIONAL, 1),
        (mod.SOURCE_BREAKEVEN, 2),
        (mod.SOURCE_PARTIAL, 3),
        (mod.SOURCE_TRAILING, 4),
        (mod.SOURCE_STRATEGY_TP, 5),
    )


def test_classify_profit_lock_reasons():
    mod = _ea_mod()
    assert mod.classify_exit_signal(_sig(exit_reason="profit_lock_breakeven")) == mod.SOURCE_BREAKEVEN
    assert mod.classify_exit_signal(_sig(exit_reason="profit_lock_partial")) == mod.SOURCE_PARTIAL
    assert mod.classify_exit_signal(_sig(exit_reason="profit_lock_trailing")) == mod.SOURCE_TRAILING
    # 未知 profit_lock 原因回退 partial（中间优先级，文档口径）
    assert mod.classify_exit_signal(_sig(exit_reason="")) == mod.SOURCE_PARTIAL


@pytest.mark.parametrize("sig_dict", [
    _sig(strategy="risk_l3", signal_type="stop_loss", exit_reason=""),
    _sig(strategy="system", signal_type="reduce_position", exit_reason=""),
    _sig(strategy="blacklist", signal_type="stop_loss", exit_reason=""),
    _sig(strategy="session_drain", signal_type="emergency_close", exit_reason=""),
    _sig(strategy="trend", signal_type="stop_loss", exit_reason=""),
    _sig(strategy="trend", signal_type="dynamic_tp1_breakeven_stop", exit_reason=""),
    _sig(strategy="grid", signal_type="close", exit_reason=""),
    _sig(strategy="arbitrage", signal_type="close", exit_reason=""),
])
def test_classify_safety_sources(sig_dict):
    mod = _ea_mod()
    assert mod.classify_exit_signal(sig_dict) == mod.SOURCE_SAFETY


@pytest.mark.parametrize("sig_dict", [
    _sig(strategy="trend", signal_type="take_profit", exit_reason="tp_tp1"),
    _sig(strategy="trend", signal_type="tp_tp2", exit_reason=""),
    _sig(strategy="agi_profit_take", signal_type="take_profit", exit_reason="agi_profit_take"),
    _sig(strategy="grid", signal_type="take_profit", exit_reason="reversal_full_exit"),
])
def test_classify_profit_sources(sig_dict):
    mod = _ea_mod()
    assert mod.classify_exit_signal(sig_dict) == mod.SOURCE_STRATEGY_TP


# ---------------------------------------------------------------- 冷却与仲裁语义

def test_first_allowed_second_denied_then_allowed_after_cooldown(tmp_path):
    arb = _alloc(tmp_path)
    ok, reason = arb.check_and_record(_sig(), now=1000.0)
    assert (ok, reason) == (True, "allowed")
    ok, reason = arb.check_and_record(_sig(exit_reason="profit_lock_partial"), now=1030.0)
    assert (ok, reason) == (False, "cooldown_active")
    # 拒绝不移动锚：60s 从首笔放行起算，60.0s 整仍在冷却（< 边界），61s 放行
    ok, _ = arb.check_and_record(_sig(exit_reason="profit_lock_partial"), now=1059.0)
    assert ok is False
    ok, reason = arb.check_and_record(_sig(exit_reason="profit_lock_partial"), now=1061.0)
    assert (ok, reason) == (True, "allowed")


def test_key_isolation_symbol_and_side(tmp_path):
    arb = _alloc(tmp_path)
    assert arb.check_and_record(_sig(symbol="SUI-USDT-SWAP", pos_side="long"), now=1000.0)[0]
    assert arb.check_and_record(_sig(symbol="ETH-USDT-SWAP", pos_side="long"), now=1005.0)[0]
    assert arb.check_and_record(_sig(symbol="SUI-USDT-SWAP", pos_side="short"), now=1006.0)[0]
    assert arb.check_and_record(_sig(symbol="SUI-USDT-SWAP", pos_side="long"), now=1010.0)[0] is False


def test_safety_bypass_always_allowed_and_anchors(tmp_path):
    arb = _alloc(tmp_path)
    # 风控减仓（安全旁路）放行并设锚 → 10s 后保本被拒
    ok, reason = arb.check_and_record(
        _sig(strategy="risk_l3", signal_type="reduce_position", exit_reason=""), now=1000.0)
    assert (ok, reason) == (True, "safety_bypass")
    ok, reason = arb.check_and_record(_sig(), now=1010.0)
    assert (ok, reason) == (False, "cooldown_active")
    # 安全信号在冷却中仍放行（连续两步紧急减仓不受仲裁）
    ok1, _ = arb.check_and_record(_sig(strategy="system", signal_type="emergency_close",
                                       exit_reason=""), now=1012.0)
    ok2, _ = arb.check_and_record(_sig(strategy="system", signal_type="emergency_close",
                                       exit_reason=""), now=1013.0)
    assert ok1 is True and ok2 is True


def test_exchange_fill_anchor_blocks_local_profit_exit(tmp_path):
    arb = _alloc(tmp_path)
    arb.note_exchange_fill("SUI-USDT-SWAP", "long", kind="tp", now=1000.0)
    ok, reason = arb.check_and_record(_sig(), now=1005.0)
    assert (ok, reason) == (False, "cooldown_active")
    ok, _ = arb.check_and_record(_sig(), now=1061.0)
    assert ok is True


def test_wildcard_key_blocks_both_sides(tmp_path):
    arb = _alloc(tmp_path)
    # 无 pos_side 的减仓请求写通配锚，两侧保护性出场都被冷却
    arb.check_and_record(_sig(symbol="SUI-USDT-SWAP", pos_side="", strategy="x",
                              signal_type="reduce_position", exit_reason=""), now=1000.0)
    assert arb.check_and_record(_sig(pos_side="long"), now=1005.0)[0] is False
    assert arb.check_and_record(_sig(pos_side="short"), now=1006.0)[0] is False


# ---------------------------------------------------------------- 决策日志

def test_decision_log_rows_cover_all_verdicts(tmp_path):
    log = tmp_path / "exit_decisions.jsonl"
    arb = _alloc(tmp_path)
    arb.check_and_record(_sig(trace_id="tr-1"), now=1000.0)                       # allow
    arb.check_and_record(_sig(exit_reason="profit_lock_partial"), now=1010.0)     # deny
    arb.check_and_record(_sig(strategy="risk_l3", signal_type="reduce_position",
                              exit_reason=""), now=1012.0)                        # safety
    arb.note_exchange_fill("ETH-USDT-SWAP", "short", kind="tp", now=1015.0)      # anchor row
    rows = _rows(log)
    assert len(rows) == 4
    for r in rows:
        assert r["schema"] == "exit_decision.v1"
        for field in ("ts", "key", "symbol", "pos_side", "source", "priority", "verdict",
                      "reason", "strategy", "signal_type", "exit_reason",
                      "anchor_source", "anchor_age_s", "cooldown_s", "trace_id"):
            assert field in r, f"日志缺字段 {field}"
    assert rows[0]["verdict"] == "allow" and rows[0]["reason"] == "allowed"
    assert rows[0]["trace_id"] == "tr-1"
    assert rows[1]["verdict"] == "deny" and rows[1]["reason"] == "cooldown_active"
    assert rows[1]["anchor_source"] == "breakeven" and abs(rows[1]["anchor_age_s"] - 10.0) < 1e-6
    assert rows[2]["reason"] == "safety_bypass"
    assert rows[3]["source"] == "exchange_conditional" and rows[3]["reason"] == "exchange_fill_anchor"


def test_decision_log_io_fail_open(tmp_path):
    blocker = tmp_path / "blocked"
    blocker.write_text("file-not-dir", encoding="utf-8")
    arb = _alloc(tmp_path, decision_log=str(blocker / "x" / "exit_decisions.jsonl"))
    ok, reason = arb.check_and_record(_sig(), now=1000.0)
    assert ok is True and reason == "allowed"  # 写日志失败绝不阻塞出场
    ok, _ = arb.check_and_record(_sig(exit_reason="profit_lock_partial"), now=1005.0)
    assert ok is False  # 冷却依然生效


def test_disabled_zero_change_and_no_log(tmp_path):
    log = tmp_path / "exit_decisions.jsonl"
    arb = _alloc(tmp_path, enabled=False)
    for i in range(3):
        ok, reason = arb.check_and_record(_sig(exit_reason="profit_lock_partial"), now=1000.0 + i)
        assert (ok, reason) == (True, "disabled")
    assert _rows(log) == []


def test_cooldown_zero_never_denies(tmp_path):
    arb = _alloc(tmp_path, cooldown_seconds=0)
    for i in range(3):
        assert arb.check_and_record(_sig(), now=1000.0 + i)[0] is True


# ---------------------------------------------------------------- 执行器布线

def test_mixin_gate_deny_allow_fail_open():
    fn = getattr(SignalHandlingMixin, "_exit_arbiter_pass", None)
    assert fn is not None, "SignalHandlingMixin._exit_arbiter_pass 未实现（B3-P1 红证）"

    class _FakeArb:
        def __init__(self):
            self.seq = [(False, "cooldown_active"), (True, "allowed"), RuntimeError("boom")]

        def check_and_record(self, signal_data, now=None):
            item = self.seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    duck = object.__new__(SignalHandlingMixin)
    duck.config = {}
    duck._exit_arbiter = _FakeArb()
    assert duck._exit_arbiter_pass({"symbol": "SUI"}) is False
    assert duck._exit_arbiter_pass({"symbol": "SUI"}) is True
    assert duck._exit_arbiter_pass({"symbol": "SUI"}) is True  # 仲裁器异常 → fail-open 放行


def test_mixin_lazy_creates_arbiter(tmp_path):
    fn = getattr(SignalHandlingMixin, "_exit_arbiter_pass", None)
    assert fn is not None, "SignalHandlingMixin._exit_arbiter_pass 未实现（B3-P1 红证）"
    arb_cls = _ea_mod().ExitArbiter
    duck = object.__new__(SignalHandlingMixin)
    duck.config = {"exit_arbiter": {"enabled": False}}
    assert duck._exit_arbiter_pass({"symbol": "SUI"}) is True
    assert isinstance(duck._exit_arbiter, arb_cls)


def test_handle_signal_gate_after_burst_dedup_ast():
    body = _func_segment("execution/order_executor/_signal_handling.py", "handle_signal")
    guard = body.find("_close_signal_guard.get")
    gate = body.find("self._exit_arbiter_pass(")
    assert guard != -1, "handle_signal 突发去重段缺失"
    assert gate != -1, "handle_signal 未接出场仲裁闸门"
    assert gate > guard, "仲裁闸门必须在 3s 突发去重之后"


def test_direct_enqueue_gates_ast():
    dyn = _func_segment("execution/order_executor/_signal_handling.py", "_check_dynamic_stop_loss")
    assert "self._exit_arbiter_pass(" in dyn, "动态止损直排队列未过仲裁闸门"
    assert dyn.find("self._exit_arbiter_pass(") < dyn.find("_order_queue.add_order(close_signal")
    tp = _func_segment("execution/order_executor/_signal_handling.py", "_handle_take_profit_action")
    assert "self._exit_arbiter_pass(" in tp, "阶梯TP直排队列未过仲裁闸门"
    assert tp.find("self._exit_arbiter_pass(") < tp.find("_order_queue.add_order(tp_signal")


def test_execute_order_gate_ast():
    body = _func_segment("execution/order_executor/_executor.py", "execute_order")
    gate = body.find("self._exit_arbiter_pass(")
    assert gate != -1, "execute_order 未接出场仲裁闸门"
    assert gate < body.find("_order_queue.add_order(order_data)")


def test_conditional_manager_fill_anchor_runtime():
    setter = getattr(ConditionalOrderManager, "set_exit_arbiter", None)
    assert setter is not None, "ConditionalOrderManager.set_exit_arbiter 未实现（B3-P1 红证）"

    class _StubClient:
        def contracts_to_coins(self, symbol, contracts):
            return contracts

    class _Recorder:
        def __init__(self):
            self.calls = []

        def note_exchange_fill(self, symbol, pos_side, kind="tp", now=None):
            self.calls.append((symbol, pos_side, kind))

    mgr = object.__new__(ConditionalOrderManager)
    mgr._okx_client = _StubClient()
    mgr._fill_quality_tracker = None
    mgr._trade_journal = None
    mgr._exit_arbiter = _Recorder()
    detail = {"ordId": "o1", "side": "sell", "avgPx": "2.5", "accFillSz": "3",
              "fee": "0.01", "tradeId": "t1", "lever": "5"}
    mgr._persist_algo_fill("SUI-USDT-SWAP", {"posSide": "long", "actualSide": "tp",
                                             "algoId": "a1", "tpTriggerPx": "2.5"}, detail)
    # 净持仓模式（posSide 缺失）：按平仓方向推导——sell 平多 / buy 平空
    mgr._persist_algo_fill("ETH-USDT-SWAP", {"posSide": "", "actualSide": "sl",
                                             "algoId": "a2", "tpTriggerPx": ""},
                           dict(detail, ordId="o2", side="buy"))
    assert mgr._exit_arbiter.calls == [
        ("SUI-USDT-SWAP", "long", "tp"),
        ("ETH-USDT-SWAP", "short", "sl"),
    ]


def test_config_builder_wires_arbiter():
    text = _source("orchestration/scheduler/_config_builder.py")
    assert "set_exit_arbiter(" in text, "条件单成交换锚未接线"
    assert "get_exit_arbiter(" in text, "执行器仲裁器未接线"


def test_config_yaml_exit_arbiter_block():
    lines = _source("config.yaml").splitlines()
    idx = next((i for i, ln in enumerate(lines) if ln.startswith("exit_arbiter:")), None)
    assert idx is not None, "config.yaml 缺 exit_arbiter 块"
    block_lines = []
    for ln in lines[idx + 1:]:
        if ln and not ln.startswith((" ", "\t", "#")):
            break
        block_lines.append(ln)
    block = "\n".join(block_lines)
    assert "enabled: true" in block
    assert "cooldown_seconds: 60" in block
    assert "decision_log:" in block


# ---------------------------------------------------------------- 审计脚本（只读 DB 口径）

def _audit_mod():
    path = ROOT / "scripts" / "ops" / "exit_arbiter_audit.py"
    assert path.exists(), "scripts/ops/exit_arbiter_audit.py 未实现（B3-P1 红证）"
    spec = importlib.util.spec_from_file_location("exit_arbiter_audit_r141", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_audit_script_classify_family():
    mod = _audit_mod()
    assert mod.classify_family("profit_lock_breakeven") == "breakeven"
    assert mod.classify_family("dynamic_tp1_breakeven_stop") == "breakeven"
    assert mod.classify_family("profit_lock_partial") == "partial"
    assert mod.classify_family("profit_lock_trailing") == "trailing"
    assert mod.classify_family("tp_tp1") == "tp_direct"
    assert mod.classify_family("take_profit") == "tp_direct"
    assert mod.classify_family("stop_loss") == "stop_loss"
    assert mod.classify_family("grid_layer_exit") == "grid"
    assert mod.classify_family("risk_reduce") == "risk"
    assert mod.classify_family("dynamic_tp2_sl_uplift_stop") == "other"
    assert mod.classify_family("unknown") == "other"


def test_audit_script_reproduces_r134_baseline():
    mod = _audit_mod()
    # r134 §2.1 30d 实测分布：保本 30（含 dynamic_tp1_breakeven_stop 26）＋分批 13＋移动 11＝54/117
    dist = {
        "dynamic_tp1_breakeven_stop": 26, "stop_loss": 20, "profit_lock_partial": 13,
        "take_profit": 11, "profit_lock_trailing": 11, "tp_tp1": 10,
        "grid_layer_exit": 9, "risk_reduce": 6, "profit_lock_breakeven": 4,
        "unknown": 3, "tp_tp2": 3, "dynamic_tp2_sl_uplift_stop": 1,
    }
    rows = []
    base = f"2026-11-15 00:00:{0:02d}"
    n = 0
    for reason, cnt in dist.items():
        for i in range(cnt):
            rows.append((f"SYM{n % 7}", base, reason))
            n += 1
    summary = mod.summarize(rows)
    assert summary["total"] == 117
    assert abs(summary["protective_share"] - 54 / 117) < 1e-4
    assert summary["families"]["breakeven"] == 30
    assert summary["families"]["partial"] == 13
    assert summary["families"]["trailing"] == 11


def test_audit_script_dup60_detection():
    mod = _audit_mod()
    rows = [
        # 同 symbol 27s 后本地 tp_tp1 二次减仓 → 违规
        ("SUI-USDT-SWAP", "2026-11-20 10:00:00", "tp_tp1"),
        ("SUI-USDT-SWAP", "2026-11-20 10:00:27", "tp_tp1"),
        # 同 symbol 90s 后 → 不算
        ("SUI-USDT-SWAP", "2026-11-20 10:01:57", "profit_lock_partial"),
        # 交易所条件单成交（take_profit）作为后一笔 → 仲裁器不可及，不计违规
        ("ETH-USDT-SWAP", "2026-11-20 11:00:00", "tp_tp1"),
        ("ETH-USDT-SWAP", "2026-11-20 11:00:20", "take_profit"),
    ]
    summary = mod.summarize(rows)
    assert summary["dup60"] == 1


def test_audit_script_verify_rc(tmp_path):
    mod = _audit_mod()
    good = {"total": 100, "protective_share": 0.20, "dup60": 0}
    bad_share = dict(good, protective_share=0.30)
    bad_dup = dict(good, dup60=2)
    assert mod.verify_rc(good) == 0
    assert mod.verify_rc(bad_share) == 1
    assert mod.verify_rc(bad_dup) == 1
    # 基线文件缺失 → fail-honest rc=2（同 r140a 口径）
    assert mod.load_baseline(tmp_path / "nope.json") is None
    assert mod.verify_rc(good, baseline=None) == 2
