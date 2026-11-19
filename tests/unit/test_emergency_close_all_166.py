"""#166：L5/合约风险「紧急全平」与「缩仓 30%」历史上不查归属，会把用户手动仓市价平掉。

实盘证据（`logs/trading_2026-11-10.log`）：
- 13:46:49 `!!! 紧急熔断触发 !!! 原因: [network_timeout] 网络断开 305 秒`
- 同秒 `_emergency_close_all` 派发 → `ORD00000006 strategy=system sell 19.0 SUI-USDT-SWAP`
- 13:47:03 **filled**（`cl_ord_id=None`）——平仓数量取自 `okx_client.get_positions()`，即交易所**全量**持仓

生产接线（不是死代码）：`orchestration/scheduler/_scheduler.py:242`
`set_emergency_callbacks(close_all_cb=self._emergency_close_all, ...)`，
外加 `_signal_pipeline.py:251` ContractRiskAnalyzer 的 `on_emergency_close` /
`on_reduce_size` 两条回调（`_config_builder.py:808-812`）。

三条判据：
1. 手动开单豁免合约整体不碰（与 #96/#98/#115/#124 同一口径、同一函数）。
2. `strategy_name="system"` 属账户级风控单 ⇒ 进 `ACCOUNT_RISK_STRATEGIES`，
   让 #124 的「提交出口重问归属」覆盖这条链（判定与提交实测隔 13s，豁免可能刚登记）。
3. 派发需要事件循环；无循环时**明确 fail-closed 并留痕**，而不是靠
   `asyncio.create_task` 抛 `no running event loop` 这种偶然事故替账户挡住一次全平。
"""
import asyncio
import threading

import pytest
from loguru import logger

import kernel.manual_override_scope as mos
from kernel.manual_override_scope import ACCOUNT_RISK_STRATEGIES, is_unowned_risk_order
from orchestration.scheduler._signal_pipeline import SignalPipelineMixin
from orchestration.scheduler._task_infra import TaskInfraMixin

MANUAL = "SUI-USDT-SWAP"   # 手动开单仓（豁免表内）
OURS = "PEPE-USDT-SWAP"    # 框架内持仓（豁免表外）


@pytest.fixture(autouse=True)
def _clean_scope():
    mos.set_protected_symbols((MANUAL,))
    mos._notice_ts.clear()
    yield
    mos.set_protected_symbols(())
    mos._notice_ts.clear()


@pytest.fixture
def _logs():
    rows = []
    handler_id = logger.add(rows.append, level="DEBUG", format="{level} {message}")
    yield rows
    logger.remove(handler_id)


class _Pos:
    def __init__(self, symbol, quantity=19.0, side="long"):
        self.symbol = symbol
        self.quantity = quantity
        self.side = side
        self.mark_price = 1.0
        self.leverage = 3


class _Client:
    def __init__(self, symbols):
        self._symbols = symbols

    def get_positions(self):
        # 交易所原始形态：_emergency_close_all 用 _parse_position，_on_risk_reduce_size 直接读 pos/posSide
        return [{"instId": s, "pos": 19.0, "posSide": "long"} for s in self._symbols]

    def _parse_position(self, raw):
        return _Pos(raw["instId"])

    def contracts_to_coins(self, _symbol, qty):
        return qty


class _Executor:
    def __init__(self):
        self.signals = []

    async def handle_signal(self, signal):
        self.signals.append(signal)
        return True


def _scheduler(symbols, with_executor=True):
    sch = object.__new__(TaskInfraMixin)
    sch.okx_client = _Client(symbols)
    sch._tasks = {}
    sch.order_executor = _Executor() if with_executor else object()
    return sch


async def _drain(sch):
    """让 _register_task 派生的协程真正跑一轮。"""
    for task in list(sch._tasks.values()):
        await task
    await asyncio.sleep(0)


def _receipt(lines):
    hits = [l for l in lines if "Emergency close_all receipt:" in l]
    return hits[-1] if hits else ""


# ---------------------------------------------------------------- 归属门禁

@pytest.mark.asyncio
async def test_close_all_skips_manual_override_symbol(_logs):
    """豁免合约即便出现在交易所全量持仓里，也不得派发平仓单。"""
    sch = _scheduler([MANUAL, OURS])
    sch._emergency_close_all("network_timeout 305s")
    await _drain(sch)

    dispatched = [s["symbol"] for s in sch.order_executor.signals]
    assert dispatched == [OURS], f"手动开单仓被派发平仓: {dispatched}"
    assert "skipped_protected=1" in _receipt(_logs)
    assert "dispatched=1" in _receipt(_logs)


@pytest.mark.asyncio
async def test_close_all_protects_everything_when_all_whitelisted(_logs):
    """实盘今日形态：引擎自有 ETH/XRP 空单也落在豁免合约上 ⇒ 这条链整体不动手。

    这是刻意的保守侧：宁缺不误伤用户的钱；引擎侧闪崩平仓改由交易所侧 SL/TP 承担（#166 决策项）。
    """
    sch = _scheduler(["ETH-USDT-SWAP", "XRP-USDT-SWAP"])
    mos.set_protected_symbols(("ETH-USDT-SWAP", "XRP-USDT-SWAP"))
    sch._emergency_close_all("flash_crash -12%")
    await _drain(sch)
    assert sch.order_executor.signals == []
    assert "dispatched=0" in _receipt(_logs)


@pytest.mark.asyncio
async def test_close_all_never_claims_dispatch_without_executor(_logs):
    """order_executor 没有 handle_signal 时旧代码照样打「Emergency close dispatched」——假回执。"""
    sch = _scheduler([OURS], with_executor=False)
    sch._emergency_close_all("network_timeout")
    await asyncio.sleep(0)

    assert "dispatched=0" in _receipt(_logs), _receipt(_logs)
    assert not [l for l in _logs if "Emergency close dispatched" in l], "无出口仍打已派发日志"


# ---------------------------------------------------------------- 事件循环缺失

def test_close_all_without_running_loop_is_fail_closed(_logs):
    """停栈/线程态下无运行循环：必须显式不派发并留痕，不能靠 create_task 抛异常蒙对。"""
    sch = _scheduler([OURS])
    box = {}

    def _run():
        try:
            sch._emergency_close_all("network_timeout 305s")
        except Exception as exc:  # noqa: BLE001 - 事故面本身就是要断言的东西
            box["exc"] = exc

    thread = threading.Thread(target=_run)
    thread.start()
    thread.join(timeout=5)

    assert sch.order_executor.signals == []
    assert "skipped_no_loop=1" in _receipt(_logs), _receipt(_logs)
    assert any("no running event loop" in l and "fail-closed" in l for l in _logs)
    assert "exc" not in box, f"回调不得把异常抛给熔断链: {box.get('exc')}"


@pytest.mark.asyncio
async def test_close_all_dispatches_inside_running_loop(_logs):
    """同一份代码在有循环时必须真的派发——证明上一条是「无循环」导致，不是恒不派发。"""
    sch = _scheduler([OURS])
    sch._emergency_close_all("network_timeout 305s")
    await _drain(sch)
    assert [s["symbol"] for s in sch.order_executor.signals] == [OURS]
    assert "skipped_no_loop=0" in _receipt(_logs)


# ---------------------------------------------------------------- #124 出口复核覆盖

def test_system_strategy_is_covered_by_submit_exit_recheck():
    """`strategy_name="system"` 必须在 ACCOUNT_RISK_STRATEGIES 内，否则 #124 出口复核形同虚设。"""
    assert "system" in ACCOUNT_RISK_STRATEGIES
    assert is_unowned_risk_order("system", MANUAL) is True
    assert is_unowned_risk_order("system", OURS) is False


def test_strategy_owned_closes_still_pass_exit_recheck():
    """加 "system" 不得波及策略自身出场：非账户级策略名恒不判为越权单。"""
    assert is_unowned_risk_order("grid_strategy", MANUAL) is False


# ---------------------------------------------------------------- 缩仓 30% 同族站点

class _Alert:
    symbol = MANUAL
    message = "contract_risk: 单币风险过高"


class _ScanClient(_Client):
    async def get_ticker_async(self, symbol):
        return {"last": 1.0}


@pytest.mark.asyncio
async def test_reduce_size_skips_manual_override_symbol():
    pip = object.__new__(SignalPipelineMixin)
    pip.okx_client = _ScanClient([MANUAL])
    pip.order_executor = _Executor()
    pip._last_reduce_size_ts = {}
    pip._reduce_size_cooldown = 60

    await pip._on_risk_reduce_size(_Alert())
    await asyncio.sleep(0)

    assert pip.order_executor.signals == [], "缩仓 30% 对豁免合约下单＝吃掉用户手动仓"


@pytest.mark.asyncio
async def test_reduce_size_still_works_for_our_position():
    pip = object.__new__(SignalPipelineMixin)
    pip.okx_client = _ScanClient([OURS])
    pip.order_executor = _Executor()
    pip._last_reduce_size_ts = {}
    pip._reduce_size_cooldown = 60

    await pip._on_risk_reduce_size(type("A", (), {"symbol": OURS, "message": "x"})())
    await asyncio.sleep(0)

    assert [s["symbol"] for s in pip.order_executor.signals] == [OURS]
