"""r92 签字件：#397 关闸原因防降级覆盖 ＋ #400 持仓查询移出事件循环。

改前红证口径（在 eac03c2 树上跑必红）：
- 巡检的 `patrol_api_failed` 会覆盖启动硬锁原因，硬锁被「洗白」成可重开；
- `TradingGate.get_state()` 无关闸归因分类字段；
- `_run_rule_gate` 内联同步 REST（跑在事件循环线程上）；
- `_process_signal` 直接同步调用 `get_active_position_count`；
- 栈快照 15 帧在 urllib3/ssl 内截断，外层协程帧取不到，残余热点无法自证调用方。
"""
import ast
import inspect
import textwrap

import pytest

import kernel.loop_lag_monitor as loop_lag_monitor
from execution.order_persistence import OrderPatrolService, TradingGate
from services.signal_processor import SignalProcessor


class _Store:
    def get_open_orders(self):
        return []

    def transition_status(self, *_args, **_kwargs):
        return True


# ── #397：关闸归因与防降级 ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_patrol_api_failure_cannot_launder_startup_hardlock(monkeypatch):
    """启动硬锁（order_api_failed）后，巡检拉单失败不得把原因改写成可重开的巡检原因。"""
    calls = {"n": 0}

    def flaky(_client):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("ssl read timed out")
        return []

    monkeypatch.setattr("execution.order_persistence.fetch_open_orders", flaky)
    gate = TradingGate()
    gate.close("order_api_failed")
    service = OrderPatrolService(_Store(), gate, object())

    for _ in range(4):
        await service._patrol_once()

    state = gate.get_state()
    assert gate.is_blocked(), "硬锁被巡检『洗白』后重开＝fail-open"
    assert state["reason"] == "order_api_failed"
    assert state["reason_class"] == "hard"


def test_patrol_close_cannot_downgrade_hard_lock():
    gate = TradingGate()  # 初始 not_synced＝硬锁：启动同步从未跑过
    gate.close("patrol_api_failed", by_patrol=True)
    state = gate.get_state()
    assert state["reason"] == "not_synced"
    assert state["reason_class"] == "hard"


def test_startup_sync_close_still_replaces_not_synced():
    """启动同步自己的关闸（dirty_orders）不受防降级约束——自愈链的前提。"""
    gate = TradingGate()
    gate.close("dirty_orders")
    state = gate.get_state()
    assert state["reason"] == "dirty_orders"
    assert state["reason_class"] == "patrol"


def test_gate_state_reason_class_vocabulary():
    gate = TradingGate()
    assert gate.get_state()["reason_class"] == "hard"
    gate.close("dirty_orders")
    assert gate.get_state()["reason_class"] == "patrol"
    gate.open()
    assert gate.get_state()["reason_class"] == ""


def test_close_precedence_allows_upgrade_and_patrol_update():
    gate = TradingGate()
    gate.close("dirty_orders")  # 启动同步关闸：可覆盖 not_synced
    gate.close("patrol_api_failed", by_patrol=True)  # 巡检类之间：保留最新归因
    assert gate.get_state()["reason"] == "patrol_api_failed"
    gate.close("order_api_failed")  # 升级为硬锁
    assert gate.get_state()["reason"] == "order_api_failed"
    assert gate.get_state()["reason_class"] == "hard"


# ── #400：持仓查询不得在事件循环线程上同步执行 ──────────────────────


class _CapturingRuleEngine:
    def __init__(self):
        self.enriched = None

    def evaluate(self, enriched):
        self.enriched = dict(enriched)
        return []


class _RestForbiddenRiskGate:
    def get_active_position_count(self):
        raise AssertionError("持仓 REST 不得在事件循环线程上执行")


def _bare_signal_processor():
    sp = object.__new__(SignalProcessor)
    sp._rule_engine = _CapturingRuleEngine()
    sp._risk_gate = _RestForbiddenRiskGate()
    sp._account_manager = None
    return sp


def test_run_rule_gate_consumes_prefetched_count_without_rest_call():
    sp = _bare_signal_processor()
    reason = sp._run_rule_gate({"symbol": "BTC-USDT-SWAP", "direction": "long"}, 0.5, 7)
    assert reason == ""
    assert sp._rule_engine.enriched["current_position_count"] == 7


def test_rule_gate_skips_injection_when_count_unavailable():
    sp = _bare_signal_processor()
    assert sp._run_rule_gate({"symbol": "BTC-USDT-SWAP", "direction": "long"}, 0.5, None) == ""
    assert "current_position_count" not in sp._rule_engine.enriched


def test_run_rule_gate_has_no_position_rest_reference():
    src = textwrap.dedent(inspect.getsource(SignalProcessor._run_rule_gate))
    refs = [n for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.Attribute) and n.attr == "get_active_position_count"]
    assert refs == [], "_run_rule_gate 内联同步持仓 REST＝事件循环阻塞源"


def test_signal_path_offloads_every_position_rest():
    """#400：_process_signal 里每一次持仓查询都必须是 asyncio.to_thread 的直接实参。"""
    src = textwrap.dedent(inspect.getsource(SignalProcessor._process_signal))
    tree = ast.parse(src)
    refs = [n for n in ast.walk(tree)
            if isinstance(n, ast.Attribute) and n.attr == "get_active_position_count"]
    offloaded = {id(arg) for node in ast.walk(tree)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                 and node.func.attr == "to_thread"
                 for arg in node.args}
    assert refs, "信号路径应有持仓查询（容量预检与规则门）"
    bare = [n for n in refs if id(n) not in offloaded]
    assert bare == [], "存在未 offload 的同步持仓 REST"


def test_stack_dump_depth_reaches_async_caller():
    """#400：15 帧在 urllib3/ssl 内截断，外层协程帧不可见——加深后才能归因调用方。"""
    assert loop_lag_monitor.MAX_FRAMES_PER_THREAD >= 30