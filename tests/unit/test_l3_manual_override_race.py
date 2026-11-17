"""#124 手动开单仓的下单出口归属复核：豁免登记晚于风控判定，队列里的单照样把用户仓平掉。

实盘 2026-11-17 17:20 因果链（`logs/trading_2026-11-17.log`）：
- 17:20:39.101 `L3 Position Risk: 警告: MMT-USDT-SWAP 距强平9.00%，减仓50%`（此刻 MMT 还没被识别为手动仓）
- 17:20:42.315 对账发现框架外持仓 MMT long qty=261.0；17:20:42.460 明确「不平仓，登记 manual_override」
- 17:20:42.565 已经排队的 risk_l3 减仓单出队；17:20:52.775 市价 reduceOnly 卖 26 张成交 → 261 张变 235 张

判据只在风控循环开头问过一次性（`_position_risk_monitor_loop` step 2.6），而决策与提交之间隔着
队列和 10 秒级的事件循环停摆。修法因此两处：提交出口重问归属；登记方落库后立即发布豁免。
"""
import json

import pytest
from loguru import logger

import kernel.manual_override_scope as mos
from execution.order_executor._executor import OrderExecutor
from kernel.manual_override_scope import ACCOUNT_RISK_STRATEGIES, is_unowned_risk_order

MANUAL = "MMT-USDT-SWAP"
OURS = "SUI-USDT-SWAP"


@pytest.fixture(autouse=True)
def _clean_scope():
    mos.set_protected_symbols(())
    mos._notice_ts.clear()
    yield
    mos.set_protected_symbols(())
    mos._notice_ts.clear()


class _Bucket:
    async def acquire(self):
        return True


class _Lifecycle:
    def __init__(self):
        self.statuses = []

    async def create_order(self, _order_data):
        return True

    async def update_status(self, _order_id, status, _phase=None):
        self.statuses.append(status)
        return True


class _Queue:
    def __init__(self):
        self.statuses = []

    async def update_order_status(self, _order_id, status):
        self.statuses.append(status)


def _executor():
    ex = object.__new__(OrderExecutor)
    ex._token_bucket = _Bucket()
    ex._lifecycle_manager = _Lifecycle()
    ex._order_queue = _Queue()
    ex._persist_order_init = lambda _od: None
    ex.rejected = []
    ex._persist_order_rejected = lambda od: ex.rejected.append(od.get("strategy_name", ""))
    return ex


def _risk_signal(strategy="risk_l3", symbol=MANUAL):
    return {
        "signal_type": "reduce_position", "symbol": symbol, "direction": "sell", "pos_side": "long",
        "reduce_only": True, "reduce_ratio": 0.5, "price": 0.1136, "quantity": 26.0, "leverage": 10,
        "strategy_name": strategy, "reason": "距强平9.00%，减仓50%", "order_id": "ORD00000003",
    }


@pytest.mark.asyncio
async def test_submit_exit_drops_queued_risk_order_on_whitelisted_symbol():
    """实盘复现：豁免已登记，队列里那条 risk_l3 减仓单必须在提交出口被丢弃。"""
    mos.set_protected_symbols({MANUAL})
    ex = _executor()
    assert await ex._prelude(_risk_signal()) is None
    assert ex.rejected == ["risk_l3"]
    assert ex._order_queue.statuses == ["cancelled"]


async def _prelude_past_guard(ex, signal):
    """跑到归属判据之后的环节就允许因协作者未注入而中断：这里只关心归属判据有没有丢弃单子。"""
    try:
        await ex._prelude(signal)
    except (AttributeError, KeyError, TypeError) as e:
        assert "manual_override" not in str(e)
    return ex


@pytest.mark.asyncio
async def test_submit_exit_does_not_strand_strategy_own_exits():
    """出口复核只收紧账户级风控单：策略自己账本里的出场不能被豁免表卡死。"""
    mos.set_protected_symbols({MANUAL})
    ex = await _prelude_past_guard(_executor(), _risk_signal(strategy="grid"))
    assert ex.rejected == []
    assert ex._order_queue.statuses == []


@pytest.mark.asyncio
async def test_submit_exit_still_submits_risk_reduction_for_framework_positions():
    """非白名单标的不能被这道闸拦住，否则风控自己的减仓也一起失效。"""
    mos.set_protected_symbols({MANUAL})
    ex = await _prelude_past_guard(_executor(), _risk_signal(symbol=OURS))
    assert ex.rejected == []
    assert ex._order_queue.statuses == []


@pytest.mark.asyncio
async def test_drop_leaves_critical_trace_but_not_one_per_order():
    """跳过要留 CRITICAL 痕迹，但按 symbol 限频，不能 5 秒一条刷满日志。"""
    seen = []
    sink_id = logger.add(lambda m: seen.append(str(m)), level="CRITICAL", format="{message}")
    try:
        mos.set_protected_symbols({MANUAL})
        ex = _executor()
        for _ in range(3):
            await ex._prelude(_risk_signal())
    finally:
        logger.remove(sink_id)
    hits = [s for s in seen if "risk_l3 下单出口" in s]
    assert len(hits) == 1, f"归属跳过留痕异常：{hits}"


def test_all_account_level_risk_submitters_are_covered():
    """表内名字必须覆盖全部按交易所全量持仓下单的账户级动作；漏一个就等于本轮没修。"""
    assert ACCOUNT_RISK_STRATEGIES >= {
        "risk_l3", "global_risk", "profit_lock", "correlation_risk", "blacklist", "agi_profit_take",
    }
    assert is_unowned_risk_order("scalping", MANUAL) is False


@pytest.mark.asyncio
async def test_orphan_registration_publishes_exemption_immediately(tmp_path):
    """登记手动仓的那一刻就发布豁免，不等 scheduler 下一轮同步（间隔 5s）。"""
    from execution.order_executor._reconciliation import ReconciliationMixin

    class _RecHost(ReconciliationMixin):
        def __init__(self, path):
            self._manual_override_positions = {}
            self._manual_override_file = str(path)
            self.config = {"execution": {"orphan_position_auto_close": False}}
            self.sqlite_storage = type("S", (), {"save_risk_event": lambda self, _e: None})()
            self._alert_manager = None

    pos = type("P", (), {"symbol": MANUAL, "side": "long", "quantity": 261.0})()
    path = tmp_path / "manual_override_positions.json"
    host = _RecHost(path)

    await host._handle_orphan_positions([pos])

    assert MANUAL in mos.protected_symbols(), "登记完却没发布豁免，队列里的减仓单仍会成交"
    assert MANUAL in host.get_manual_override_symbols()
    assert json.loads(path.read_text(encoding="utf-8")), "豁免表未落盘"


@pytest.mark.asyncio
async def test_global_risk_reports_skip_instead_of_fake_reduction():
    """守卫跳过时不得记成「已减仓」：17:25:59 实盘打印了 reduced 100% qty=235，账本与事实相反。"""
    from risk.global_risk import GlobalRiskControl

    gr = object.__new__(GlobalRiskControl)
    gr._order_executor = None
    seen = []
    sink_id = logger.add(lambda m: seen.append(str(m)), level="INFO", format="{message}")
    try:
        mos.set_protected_symbols({MANUAL})
        gr.okx_client = type("C", (), {
            "get_positions": lambda self: [{"instId": MANUAL}],
            "_parse_position": lambda self, _r: type("P", (), {"symbol": MANUAL, "side": "long",
                                                                "quantity": 235.0, "mark_price": 0.1136,
                                                                "leverage": 10, "unrealized_pnl": -1.65})(),
            "place_order": lambda *a, **k: seen.append("SUBMIT"),
        })()
        gr.set_manual_override_symbols({MANUAL})
        await gr._reduce_all_positions(1.0, "daily_loss_circuit_breaker")
    finally:
        logger.remove(sink_id)
    assert "SUBMIT" not in seen
    lines = [s for s in seen if "daily_loss_circuit_breaker" in s]
    assert any("SKIPPED" in s for s in lines), lines
    assert not any("reduced MMT" in s for s in lines), lines
