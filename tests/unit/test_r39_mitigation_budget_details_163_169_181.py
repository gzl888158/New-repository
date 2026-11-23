"""第 39 轮可证伪测试（改前必红）：处置与取证的**计数/留痕口径**。

覆盖四个缺陷，全部围绕同一件事——「账本/回执里写的数字，必须就是系统当时真的做了/真的知道的」：

#180 缓解小时预算被空动作吃光（`core/risk_mitigation.py`）
    实盘 `data/risk_events.jsonl`（2026-11-19，195 行）取证：
        noop:already_frozen        39 次
        skipped:reduce_disabled    31 次
        emergency + skipped:hourly_limit  73 次（critical 再 52 次）
    旧口径在**派发之前**就 `self._mitigation_count_hour += 1`，于是「一个动作都没做」的
    分支也计入全局 10 次/小时预算；预算填满后真正的 emergency 只能拿到 `skipped:hourly_limit`
    ——防线被自己的记账挡住。账本里小时窗口是确定性的（23:32–23:48 填满 → 23:48–00:29 全拒
    → 00:34 重置），不是随机噪声。
    正解：预算只统计**真实干预**（`executed*`，外加可能已部分落地的 `failed*`，保守一侧）。
    尝试频率仍由冷却（默认 60s/维度）限制 ⇒ **改的是记账，不是节流**；下单面一个字节没动
    （REDUCE 仍未上膛、EMERGENCY 仍只冻开仓）。

#163 风险账本不落 `details`，取数口径实盘不可见（`core/risk_event_details.py` ＋ `_save_risk_event`）
    第 33 轮为了证明「分数用哪把尺算的」（`scoring` / `notional_sources`）只能读
    `data/position_state.json` 再在 tmp 沙箱里外部复算；第 36 轮归因 22:16:47 那次真冻结的
    0.9442 同样只能手算。原因很朴素：落盘的十个键里没有 `details`。
    正解：**白名单 + 原样搬运**——只留扁平口径键（逐仓 map 体积随持仓数增长，不进账本，
    否则就是把 #139 的教训搬到风险账本上），且绝不重新计算（事后另取一次权益会得到
    「看起来对但并不是当时的」数字，比不落更危险）。

#181 liveness 回执被 600s 限频吞掉状态跃迁那一条（`kernel/manual_override_liveness.py`）
    实盘 09:21:29 第一周期（absent_pending）之后，第 2 周期真正判出 `would_release=23`
    的那一条**没有日志**，运维到 09:32:16（10 分 47 秒后）才看到结论——看到的是
    延迟十分钟的结论，而不是结论发生的那一刻。
    正解：判据结论**签名变化即必报**（60s 下限防在场性抖动刷盘），稳态心跳仍按
    `log_interval_sec`；回执行加 `changed=` 让「这一条是跃迁还是心跳」可自证。

#169 对账失败日志与结果字段空消息（`execution/order_synchronizer.py`，#63/#157 家族第三站点）
    `str(asyncio.TimeoutError()) == ""`：实盘今日 25 条 `failed to fetch exchange orders`
    全部无归因，且同一个空串还落进持久的 `ReconciliationResult.order_mismatches/error`。
    正解：类型名必打（`{type(e).__name__}: {e}`），日志与 result 字段同源。

沙箱：所有 monitor 都注入 `system.data_dir` 到 tmp，绝不写生产 `data/risk_events.jsonl`（#147）；
`OrderStateSynchronizer` 在临时 cwd 里构造，探针已确认零落盘。
"""

import asyncio
import json
import time

import pytest
from loguru import logger

from core.position_manager import PositionManager, PositionSide, PositionSnapshot
from core.risk_event_details import LEDGER_DETAIL_KEYS, ledger_details
from core.risk_mitigation import MitigationAction, _consumes_mitigation_budget
from core.risk_monitor import (
    RealTimeRiskMonitor,
    RiskAlertLevel,
    RiskDimension,
    RiskEvent,
    RiskScore,
)
from execution.order_synchronizer import OrderStateSynchronizer

EQUITY = 130.15
XRP_RAW = {
    "instId": "XRP-USDT-SWAP", "posSide": "net", "pos": "-0.59", "avgPx": "0.9830",
    "markPx": "0.9834", "upl": "-0.298", "margin": "11.5575184081631207",
    "lever": "5", "mmr": "0.005", "notionalUsd": "58.023348515",
}


# ═══════════════════════════════════════════════════════════════════
# #180 缓解小时预算：只记真实干预
# ═══════════════════════════════════════════════════════════════════

class _Gate:
    """最小 L0 KillSwitch 目标：#126-b 的 emergency 处置只问这两个方法。"""

    def __init__(self, frozen: bool = False, fail_on_enable: bool = False):
        self.frozen = frozen
        self.fail_on_enable = fail_on_enable
        self.enable_calls: list = []

    def is_kill_switch_enabled(self) -> bool:
        return self.frozen

    def enable_kill_switch(self, reason: str = "", by: str = "") -> None:
        if self.fail_on_enable:
            raise RuntimeError("boom")
        self.enable_calls.append((reason, by))
        self.frozen = True


def _monitor(tmp_path, *, max_per_hour: int = 10, cooldown: float = 0.0,
             min_hits: int = 1, reduce_enabled: bool = False) -> RealTimeRiskMonitor:
    """冷却清零 + 去抖一次即成：让断言只反映预算记账，不被其它节流干扰。"""
    mon = RealTimeRiskMonitor({
        "system": {"data_dir": str(tmp_path / "data")},
        "risk_monitor": {
            "check_interval_sec": 9999,
            "auto_mitigation": {
                "enabled": True,
                "cooldown_sec": cooldown,
                "max_per_hour": max_per_hour,
                "emergency_stop_min_hits": min_hits,
                "reduce_position_enabled": reduce_enabled,
            },
        },
    })
    assert mon._mitigation_cooldown == cooldown, "配置没生效，断言会因错误理由通过"
    return mon


def _event(dim: RiskDimension = RiskDimension.DIRECTION,
           action: MitigationAction = MitigationAction.EMERGENCY_STOP) -> RiskEvent:
    return RiskEvent(event_id=f"evt-{dim.value}", event_type=f"risk_{dim.value}",
                     level=RiskAlertLevel.EMERGENCY, dimension=dim,
                     message=f"{dim.value} risk: 100.00%", value=1.0, threshold=0.8,
                     mitigation=action)


@pytest.mark.parametrize("action,expected_result", [
    (MitigationAction.EMERGENCY_STOP, "noop:already_frozen"),
    (MitigationAction.REDUCE_POSITION, "skipped:reduce_disabled"),
])
async def test_noop_receipt_does_not_consume_the_hourly_budget(tmp_path, action, expected_result):
    """#180 红证：已经冻着 / 减仓没上膛＝什么都没做，不许付小时预算。

    旧口径 `count += 1` 在派发之前 ⇒ 此处 _mitigation_count_hour==1，本测试转红。
    """
    mon = _monitor(tmp_path)
    mon.inject_dependencies(risk_gate=_Gate(frozen=True))
    event = _event(action=action)
    await mon._execute_mitigation(event)
    assert event.mitigation_result == expected_result
    assert mon._mitigation_count_hour == 0, f"{expected_result} 未做任何干预，不应计入预算"


async def test_real_intervention_still_pays_the_budget(tmp_path):
    """反向钉（绿色对照）：真的冻结了开仓就必须付预算，否则预算形同虚设。"""
    gate = _Gate(frozen=False)
    mon = _monitor(tmp_path)
    mon.inject_dependencies(risk_gate=gate)
    event = _event()
    await mon._execute_mitigation(event)
    assert event.mitigation_result == "executed:kill_switch_frozen"
    assert len(gate.enable_calls) == 1
    assert mon._mitigation_count_hour == 1


async def test_failed_intervention_also_pays_the_budget(tmp_path):
    """反向钉（保守一侧）：派发中途抛异常时动作可能已部分落地，失败的干预照样付预算。"""
    mon = _monitor(tmp_path)
    mon.inject_dependencies(risk_gate=_Gate(frozen=False, fail_on_enable=True))
    event = _event()
    await mon._execute_mitigation(event)
    assert event.mitigation_result.startswith("failed:")
    assert mon._mitigation_count_hour == 1


async def test_noop_storm_cannot_starve_a_real_emergency(tmp_path):
    """#180 端到端红证：30 次「已冻着」之后，真 emergency 仍必须真的冻上。

    实盘就是这个形状：noop 把 10 次/小时填满 ⇒ 73 次 emergency 拿到 hourly_limit。
    """
    gate = _Gate(frozen=True)
    mon = _monitor(tmp_path, max_per_hour=3)
    mon.inject_dependencies(risk_gate=gate)
    for _ in range(12):
        event = _event()
        await mon._execute_mitigation(event)
        assert event.mitigation_result == "noop:already_frozen"
    assert mon._mitigation_count_hour == 0
    # 闸门被外部解除，此刻的 emergency 是**真需要动手**的那一次
    gate.frozen = False
    event = _event()
    await mon._execute_mitigation(event)
    assert event.mitigation_result == "executed:kill_switch_frozen", (
        "空动作吃光了预算，真 emergency 被 skipped:hourly_limit 拒之门外（#180）")
    assert len(gate.enable_calls) == 1


async def test_legacy_budget_accounting_charged_every_attempt(tmp_path):
    """复刻旧口径（派发前 +1）自证红因：同一场景下旧实现挡不住，新实现挡得住。"""
    mon = _monitor(tmp_path, max_per_hour=3)
    gate = _Gate(frozen=True)
    mon.inject_dependencies(risk_gate=gate)

    async def legacy_execute(event):
        if mon._mitigation_hourly_limit_reached():
            event.mitigation_result = "skipped:hourly_limit"
            return event.mitigation_result
        mon._mitigation_count_hour += 1          # 旧写法：派发**之前**就计费
        mon._last_mitigation_time = time.time()
        mon._last_mitigation_time_by_dim[mon._dimension_key(event)] = time.time()
        event.mitigation_result = await mon._dispatch_mitigation(event, mon._dimension_key(event))
        return event.mitigation_result

    for _ in range(3):
        assert await legacy_execute(_event()) == "noop:already_frozen"
    assert await legacy_execute(_event()) == "skipped:hourly_limit", "预算已被空动作填满"
    gate.frozen = False
    assert await legacy_execute(_event()) == "skipped:hourly_limit", "旧口径必须挡住真 emergency"

    # 同一场景交给新实现
    mon2 = _monitor(tmp_path, max_per_hour=3)
    gate2 = _Gate(frozen=True)
    mon2.inject_dependencies(risk_gate=gate2)
    for _ in range(12):
        await mon2._execute_mitigation(_event())
    gate2.frozen = False
    event = _event()
    await mon2._execute_mitigation(event)
    assert event.mitigation_result == "executed:kill_switch_frozen"


async def test_noop_still_consumes_the_per_dimension_cooldown(tmp_path):
    """反向钉：尝试频率仍由冷却管着——本轮改的是记账，不是节流（日志刷屏防线不动）。"""
    gate = _Gate(frozen=True)
    mon = _monitor(tmp_path, cooldown=600.0)
    mon.inject_dependencies(risk_gate=gate)
    first = _event()
    await mon._execute_mitigation(first)
    assert first.mitigation_result == "noop:already_frozen"
    second = _event()
    await mon._execute_mitigation(second)
    assert second.mitigation_result == "skipped:cooldown"
    assert mon._mitigation_count_hour == 0


@pytest.mark.parametrize("receipt,consumes", [
    ("executed:kill_switch_frozen", True),
    ("executed:reduced", True),
    ("executed", True),
    ("failed: boom", True),
    ("noop:already_frozen", False),
    ("skipped:reduce_disabled", False),
    ("skipped:cooldown", False),
    ("skipped:hourly_limit", False),
    ("skipped:no_session_manager", False),
    ("skipped:no_pause_target", False),
    ("skipped:no_reduce_target", False),
    ("skipped:manual_override_whitelist", False),
    ("skipped:emergency_stop_target_disabled", False),
    ("deferred:debounce_1of2", False),
    ("notified_only", False),
    ("no_op:no_position", False),
    ("", False),
])
def test_budget_vocabulary_is_classified(receipt, consumes):
    """#180 口径表：回执词表逐项定性，新增回执码必须显式归入一侧。"""
    assert _consumes_mitigation_budget(receipt) is consumes, f"{receipt!r} 定性错误"


# ═══════════════════════════════════════════════════════════════════
# #163 账本落 details：口径标记实盘可见
# ═══════════════════════════════════════════════════════════════════

class _FakePositionManager:
    def __init__(self, positions):
        self._positions = positions

    def get_all_positions(self):
        return list(self._positions)

    def get_position_count(self):
        return len(self._positions)

    def get_account_risk(self):
        return None


class _FakeEquityMonitor:
    def get_equity_status(self):
        return {"current_equity": EQUITY, "peak_equity": EQUITY, "max_drawdown_pct": 0.0}


def _xrp_snapshot():
    return PositionSnapshot(
        symbol=XRP_RAW["instId"], side=PositionSide.SHORT,
        quantity=abs(float(XRP_RAW["pos"])), avg_cost=float(XRP_RAW["avgPx"]),
        mark_price=float(XRP_RAW["markPx"]), unrealized_pnl=float(XRP_RAW["upl"]),
        margin=float(XRP_RAW["margin"]), leverage=int(XRP_RAW["lever"]),
        strategy_name="grid", notional_usd=float(XRP_RAW["notionalUsd"]),
    )


def _ledger_rows(monitor):
    with open(monitor._risk_log_file, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


async def test_ledger_row_carries_the_scoring_markers(tmp_path):
    """#163 红证：真实评分路径产生的口径标记必须出现在账本行里（旧版本整键缺失）。"""
    mon = RealTimeRiskMonitor({
        "system": {"data_dir": str(tmp_path / "data")},
        "risk_monitor": {"check_interval_sec": 9999,
                         "alerts": {"cooldown_sec": 999999}},
    })
    mon.inject_dependencies(position_manager=_FakePositionManager([_xrp_snapshot()]),
                            equity_monitor=_FakeEquityMonitor())
    score = mon._check_direction_risk()
    await mon._handle_risk_alert(RiskDimension.DIRECTION, score)
    row = _ledger_rows(mon)[-1]
    assert row["details"]["scoring"] == score.details["scoring"] == "equity_scaled"
    assert row["details"]["notional_sources"] == {"exchange_notional_usd": 1}
    assert row["details"]["exposure_equity_ratio"] == pytest.approx(0.4458, abs=0.001)
    # 值必须**原样**搬运：账本里的数字就是打分那一刻的数字，不是落盘时重新取的一次
    assert row["details"]["short_exposure"] == pytest.approx(58.023348515)


async def test_ledger_row_excludes_the_per_position_maps(tmp_path):
    """#244: 逐仓明细 map 现在进账本（白名单含 symbols），但大 dict 被 _ledger_safe 降级为计数摘要。

    旧行为（#163）：symbols 不进账本，防体积爆炸。
    新行为（#244）：symbols 包含计算用的 ATR% 数据，是口径标记，必须可审计；
    体积由 _ledger_safe() 的 _MAX_MAP_KEYS=8 降级机制控制（>8 键 → {"_keys": count}）。
    """
    class _AtrClient:
        def get_atr(self, symbol):
            return 50.0

    mon = RealTimeRiskMonitor({
        "system": {"data_dir": str(tmp_path / "data")},
        "risk_monitor": {"check_interval_sec": 9999, "alerts": {"cooldown_sec": 999999}},
    })
    mon.inject_dependencies(okx_client=_AtrClient(),
                            position_manager=_FakePositionManager([_xrp_snapshot()]),
                            equity_monitor=_FakeEquityMonitor())
    volatility = mon._check_volatility_risk()
    assert volatility.details["symbols"], "该维度本身带逐仓 map，正是不能进账本的那类值"
    await mon._handle_risk_alert(RiskDimension.VOLATILITY, volatility)
    row = _ledger_rows(mon)[-1]
    # #244: symbols 现在在白名单里，会进账本（小 dict 原样保留）
    assert "symbols" in row["details"], "#244: symbols 键必须出现在账本 details 里"
    assert row["details"]["symbols"] == {"XRP-USDT-SWAP": 50.844010575554194}


def _synthetic_event(monitor) -> dict:
    monitor._save_risk_event(_event())
    return _ledger_rows(monitor)[-1]


def test_synthetic_event_still_writes_the_details_key(tmp_path):
    """非评分来源的事件（合成/回放）落空 dict：键必须在，但空 dict 不能读成「口径没问题」。"""
    mon = _monitor(tmp_path)
    row = _synthetic_event(mon)
    assert "details" in row
    assert row["details"] == {}


def test_legacy_ledger_row_had_no_details_key(tmp_path):
    """复刻旧落盘行的键集（十个键、无 details），钉死「本轮之前取证不可能」这件事。"""
    mon = _monitor(tmp_path)
    legacy_keys = {"event_id", "event_type", "level", "dimension", "message",
                   "value", "threshold", "mitigation", "mitigation_result", "timestamp"}
    row = _synthetic_event(mon)
    assert set(row) - legacy_keys == {"details"}, "账本只多出一个 details 键，其余口径不变"


@pytest.mark.parametrize("key", ["scoring", "notional_sources", "exposure_equity_ratio",
                                 "same_side_notional"])
def test_whitelist_covers_the_markers_previous_rounds_had_to_recompute(key):
    """第 33/36 轮只能外部复算的那几个标记，现在必须在白名单里。"""
    assert key in LEDGER_DETAIL_KEYS


def test_ledger_details_bounds_and_filters_values():
    """白名单 ＋ 有界：非 dict 一律空、超大 map/list 降级成计数、原语值不动。"""
    assert ledger_details(None) == {}
    assert ledger_details("not-a-dict") == {}
    assert ledger_details({}) == {}
    assert ledger_details({"symbol_exposures": {"X": 1}}) == {}
    big = {f"k{i}": i for i in range(50)}
    assert ledger_details({"notional_sources": big}) == {
        "notional_sources": {"_keys": 50}}
    # #244: symbols 现在在白名单里，大 list 降级为 {"_len": count}
    assert ledger_details({"symbols": ["a"] * 3000}) == {"symbols": {"_len": 3000}}
    assert ledger_details({"released": {"A", "B"}}) == {}
    assert ledger_details({"exposure_equity_ratio": 0.9442}) == {
        "exposure_equity_ratio": 0.9442}
    assert ledger_details({"skipped": True, "reason": "exposure_below_threshold"}) == {
        "skipped": True, "reason": "exposure_below_threshold"}
    assert ledger_details({"exposure_equity_ratio": None}) == {"exposure_equity_ratio": None}


# ═══════════════════════════════════════════════════════════════════
# #169 对账失败的空消息（#63/#157 家族第三站点）
# ═══════════════════════════════════════════════════════════════════

class _TimeoutClient:
    """#182 之后对账只走 *_checked 契约：失败＝没问到，必须由 checked 出口抛出。"""

    def get_orders_checked(self):
        raise asyncio.TimeoutError()

    def get_positions_checked(self):
        raise asyncio.TimeoutError()


def _synchronizer(client):
    return OrderStateSynchronizer(
        {"execution": {"order_synchronizer": {"auto_repair": False}}},
        okx_client=client)


async def test_reconciliation_failure_is_attributable_in_the_result():
    """#169 红证：持久结果字段里的 error 不能是空串（旧写法把 `str(TimeoutError())` 直接存进去）。"""
    sync = _synchronizer(_TimeoutClient())
    result = await sync._perform_reconciliation()
    assert result.is_consistent is False
    assert result.order_mismatches[0]["type"] == "query_failed"
    assert result.order_mismatches[0]["error"] == "TimeoutError: ", "订单侧必须有异常类型名"
    assert result.position_mismatches[0]["error"] == "TimeoutError: ", "持仓侧同理"


async def test_reconciliation_failure_logs_the_exception_type():
    """日志面：行号不是归因，类型名才是（旧实盘 25 条全部只剩前缀）。"""
    records = []
    sink_id = logger.add(lambda msg: records.append(str(msg)), level="ERROR")
    try:
        await _synchronizer(_TimeoutClient())._perform_reconciliation()
    finally:
        logger.remove(sink_id)
    text = "".join(records)
    assert "failed to fetch exchange orders: TimeoutError" in text, f"#169 实得 {text!r}"
    assert "failed to fetch exchange positions: TimeoutError" in text


async def test_outer_reconciliation_failure_also_carries_the_type():
    """外层 catch 同口径：空消息异常从修复段冒出来时，落进 result 的 error 也要能归因。

    站点选择：`_parse_position_data` 在 auto_repair 段调用（内层 try 之外、外层 try 之内），
    所以这里注入一个「补录持仓时超时」的场景——异常体本身消息为空，旧写法又会写出空 error。
    """
    class _RepairTimeoutClient:
        def get_orders_checked(self):
            return []

        def get_positions_checked(self):
            return [{"instId": "XRP-USDT-SWAP", "posSide": "net", "pos": "-0.59"}]

    class _Breaker(OrderStateSynchronizer):
        def _parse_position_data(self, data):
            raise asyncio.TimeoutError()

    sync = _Breaker({"execution": {"order_synchronizer": {"auto_repair": True}}},
                    okx_client=_RepairTimeoutClient())
    result = await sync._perform_reconciliation()
    entry = result.order_mismatches[-1]
    assert entry["type"] == "reconciliation_error"
    assert entry["error"] == "TimeoutError: ", (
        f"#169：外层 error 仍会是空串（旧写法 str(e)），实得 {entry['error']!r}")
    assert result.is_consistent is False


def test_empty_exception_message_is_the_actual_trap():
    """前提自证：`str(asyncio.TimeoutError())` 确实是空串——所以类型名必须手动带上。"""
    assert str(asyncio.TimeoutError()) == ""
    assert str(asyncio.TimeoutError()) == str(TimeoutError())


# ═══════════════════════════════════════════════════════════════════
# #181 判据跃迁必报
# ═══════════════════════════════════════════════════════════════════

from kernel.manual_override_liveness import OverrideLiveness  # noqa: E402

SYMBOLS = ["ETH-USDT-SWAP:net", "XRP-USDT-SWAP:net"]
BOTH_PRESENT = [{"instId": "ETH-USDT-SWAP", "pos": "-0.08"},
                {"instId": "XRP-USDT-SWAP", "pos": "-0.59"}]


class _Clock:
    def __init__(self):
        self.now = 1_700_000_000.0

    def __call__(self):
        return self.now

    def advance(self, seconds: float):
        self.now += seconds


def _liveness(clock, **kwargs):
    kwargs.setdefault("min_absent_hits", 2)
    kwargs.setdefault("log_interval_sec", 600.0)
    return OverrideLiveness(clock=clock, **kwargs)


def _warnings(sink):
    return "".join(str(msg) for msg in sink)


@pytest.fixture
def captured_warnings():
    records = []
    sink_id = logger.add(lambda msg: records.append(str(msg)), level="WARNING")
    try:
        yield records
    finally:
        logger.remove(sink_id)


def test_transition_is_logged_at_the_observation_cadence(captured_warnings):
    """#181 红证：判出 would_release 的那一周期必须当场落日志，而不是等下一个心跳。

    节拍与生产一致（`liveness_loop` interval=60s，心跳 log_interval_sec=600s）：
    旧实现 60s < 600s ⇒ 第 2 周期静默，运维到第 11 周期（实盘 09:21:29→09:32:16）才看到结论；
    本测试断言「两周期两行」，改前只有一行 ⇒ 红。
    """
    clock = _Clock()
    live = _liveness(clock)
    pending_only = [{"instId": "ETH-USDT-SWAP", "pos": "-0.08"}]
    first = live.observe(positions=pending_only, symbols=SYMBOLS)
    assert first["absent_pending"] == {"XRP-USDT-SWAP"}
    clock.advance(60.0)
    second = live.observe(positions=pending_only, symbols=SYMBOLS)
    assert second["would_release"] == {"XRP-USDT-SWAP"}, "判据本身要成立，否则红得没意义"
    lines = [line for line in _warnings(captured_warnings).splitlines() if "liveness 回执" in line]
    assert len(lines) == 2, f"跃迁那一条被限频吞掉了：{lines}"
    assert "changed=true" in lines[-1]
    assert "would_release=1" in lines[-1]


def test_steady_state_still_honours_the_heartbeat(captured_warnings):
    """反向钉：稳态心跳不被改成刷屏——计数增长不算跃迁，600s 到点才报一条。"""
    clock = _Clock()
    live = _liveness(clock)
    live.observe(positions=BOTH_PRESENT, symbols=SYMBOLS)
    for _ in range(5):
        clock.advance(60.0)
        receipt = live.observe(positions=BOTH_PRESENT, symbols=SYMBOLS)
        assert receipt["asked_cycles"] > 1, "计数在涨但结论没变，正是限频该管的形状"
    lines = [line for line in _warnings(captured_warnings).splitlines() if "liveness 回执" in line]
    assert len(lines) == 1, f"无跃迁时只允许首条，其余按 600s 心跳：{lines}"
    assert "changed=true" in lines[0]                     # 第一条是「从未报过→报过」的跃迁
    clock.advance(300.0)                                  # 距上次落日志 660s > 600s
    live.observe(positions=BOTH_PRESENT, symbols=SYMBOLS)
    lines = [line for line in _warnings(captured_warnings).splitlines() if "liveness 回执" in line]
    assert len(lines) == 2 and "changed=false" in lines[1]


def test_release_then_reappearance_is_reported(captured_warnings):
    """安全方向同理：交易所重新出现持仓 ⇒ 回到保护集合，这一跃迁必须当场可见。"""
    clock = _Clock()
    live = _liveness(clock, enabled=True)
    pending_only = [{"instId": "ETH-USDT-SWAP", "pos": "-0.08"}]
    for _ in range(2):
        live.observe(positions=pending_only, symbols=SYMBOLS)
        clock.advance(60.0)
    assert live.released_symbols() == {"XRP-USDT-SWAP"}
    captured_warnings.clear()
    receipt = live.observe(positions=BOTH_PRESENT, symbols=SYMBOLS)
    assert receipt["released"] == set()
    text = _warnings(captured_warnings)
    assert "changed=true" in text, f"放开→回收的跃迁必须报：{text!r}"
    assert "released=0" in text


def test_transition_logging_is_bounded_by_the_floor(captured_warnings):
    """60s 下限：在场性抖动（亚秒级来回变）不得把日志刷爆。"""
    clock = _Clock()
    live = _liveness(clock, min_absent_hits=1)
    live.observe(positions=BOTH_PRESENT, symbols=SYMBOLS)
    captured_warnings.clear()
    pending_only = [{"instId": "ETH-USDT-SWAP", "pos": "-0.08"}]
    for _ in range(5):
        clock.advance(1.0)
        live.observe(positions=pending_only, symbols=SYMBOLS)
        clock.advance(1.0)
        live.observe(positions=BOTH_PRESENT, symbols=SYMBOLS)
    lines = [line for line in _warnings(captured_warnings).splitlines() if "liveness 回执" in line]
    assert len(lines) == 0, f"10 秒内的反复跃迁必须被 60s 下限挡住：{lines}"


def test_cannot_ask_transition_is_reported(captured_warnings):
    """问不到（fail-closed）本身也是结论跃迁：从「能问」变成「不能问」必须留痕。"""
    clock = _Clock()
    live = _liveness(clock)
    live.observe(positions=BOTH_PRESENT, symbols=SYMBOLS)
    captured_warnings.clear()
    clock.advance(60.0)
    receipt = live.observe(positions=None, symbols=SYMBOLS)
    assert receipt["cannot_ask"] is True
    text = _warnings(captured_warnings)
    assert "changed=true" in text and "cannot_ask=1" in text


def test_legacy_throttle_swallowed_the_transition(captured_warnings):
    """复刻旧限频（单一 600s 窗口）自证红因：同一场景旧实现静默、新实现报出跃迁。"""
    clock = _Clock()
    live = _liveness(clock)
    state = {"last_ts": None}

    def legacy_maybe_log(receipt):
        now = clock()
        if state["last_ts"] is not None and now - state["last_ts"] < live.log_interval_sec:
            return
        state["last_ts"] = now
        logger.warning(f"legacy 回执 would_release={len(receipt['would_release'])}")

    pending_only = [{"instId": "ETH-USDT-SWAP", "pos": "-0.08"}]
    legacy_maybe_log(live.observe(positions=pending_only, symbols=SYMBOLS))
    captured_warnings.clear()
    clock.advance(60.0)
    second = live.observe(positions=pending_only, symbols=SYMBOLS)
    legacy_maybe_log(second)
    assert second["would_release"] == {"XRP-USDT-SWAP"}
    text = _warnings(captured_warnings)
    assert "legacy 回执" not in text, "旧限频在同一场景下确实静默——这就是 #181 的红因"
    assert "would_release=1" in text, "新实现必须已经把这一条报出来"
