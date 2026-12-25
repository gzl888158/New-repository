"""第 33 轮 #153/#154/#156/#157 可证伪性测试（改前必红）。

实盘反例（2026-11-19 17:17 只读探针，权益 130.15 USDT，全部空向）：
  ETH-USDT-SWAP  pos=-0.08 张(ctVal 0.1)  mark≈1801.25  lever=3  margin=4.7977  notionalUsd=14.41
  XRP-USDT-SWAP  pos=-0.59 张(ctVal 100)  mark≈0.9834   lever=5  margin=11.5575 notionalUsd=58.02

旧敞口口径 `quantity × mark_price × leverage` 把合约**张数**当币数、又把杠杆二次乘
（margin 已是 名义/杠杆）：ETH 得 432.2（真实名义 14.41，高 30×）、XRP 得 2.9
（真实名义 58.02，低 20×），合计 435.1 ＝ 3.34×权益 ⇒ #145 的 `min(1, 敞口/权益)`
恒饱和，direction/concentration/correlation 每 300s 各写一行 emergency（#126 因此无法接线）。
本文件把「名义敞口必须等于交易所 notionalUsd」与「correlation 必须可被对冲结构证伪」钉死。

沙箱：全部注入 `system.data_dir` 到 tmp 且打桩 `_save_risk_event`，禁止写生产 data/。
（`RealTimeRiskMonitor({})` 的裸构造被 `test_live_ledger_isolation` 静态门禁判为 offender——
缺 data_dir 即回退 CWD 相对 `data`，正是 #147 的事故面；故本文件统一注入 tmp 目录。）
"""
import atexit
import asyncio
import shutil
import tempfile
import time

import pytest

from core.position_manager import PositionManager, PositionSide, PositionSnapshot
from core.risk_monitor import (
    MitigationAction,
    RealTimeRiskMonitor,
    RiskAlertLevel,
    RiskEvent,
)
from kernel.models import Position

EQUITY = 130.15

# 测试面持久化目录：异步/告警落盘路径只会落这里，绝不落生产 data/（#147）
_TMP_DATA_DIR = tempfile.mkdtemp(prefix="r33_notional_")
atexit.register(shutil.rmtree, _TMP_DATA_DIR, True)

ETH = {
    "instId": "ETH-USDT-SWAP", "posSide": "net", "pos": "-0.08", "avgPx": "1800.0",
    "markPx": "1801.25", "upl": "-0.0323", "margin": "4.7977066666666667",
    "lever": "3", "mmr": "0.004", "notionalUsd": "14.4100047792", "liqPx": "3000.0",
    "mgnRatio": "27.1",
}
XRP = {
    "instId": "XRP-USDT-SWAP", "posSide": "net", "pos": "-0.59", "avgPx": "0.9830",
    "markPx": "0.9834", "upl": "-0.298", "margin": "11.5575184081631207",
    "lever": "5", "mmr": "0.005", "notionalUsd": "58.023348515", "liqPx": "1.6",
    "mgnRatio": "11.2",
}


def _snapshot(raw, strategy_name="grid"):
    """按生产同步路径的字段语义构造快照：quantity 是张数，margin/leverage 来自交易所。"""
    return PositionSnapshot(
        symbol=raw["instId"],
        side=PositionSide.SHORT if float(raw["pos"]) < 0 else PositionSide.LONG,
        quantity=abs(float(raw["pos"])),
        avg_cost=float(raw["avgPx"]),
        mark_price=float(raw["markPx"]),
        unrealized_pnl=float(raw["upl"]),
        margin=float(raw["margin"]),
        leverage=int(raw["lever"]),
        strategy_name=strategy_name,
        notional_usd=float(raw["notionalUsd"]),
    )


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


def _monitor(positions, equity_available=True):
    monitor = RealTimeRiskMonitor({
        "system": {"data_dir": _TMP_DATA_DIR},
        "risk_monitor": {"check_interval_sec": 9999, "alerts": {"cooldown_sec": 999999}},
    })
    monitor.inject_dependencies(
        position_manager=_FakePositionManager(positions),
        equity_monitor=_FakeEquityMonitor() if equity_available else None,
    )
    # 沙箱：测试绝不写生产风险账本
    monitor._save_risk_event = lambda event: None
    return monitor


# ═══════════════════════════════════════════════════════════════════
# #153 名义敞口口径
# ═══════════════════════════════════════════════════════════════════

def test_position_snapshot_carries_exchange_notional():
    """PositionSnapshot 必须携带交易所 notionalUsd（已含 ctVal），否则风控只能瞎猜单位。"""
    snap = _snapshot(XRP)
    assert snap.notional_usd == pytest.approx(58.023348515)


def test_notional_prefers_exchange_notional_usd():
    """优先级 1：notional_usd 存在则用它，绝不再乘杠杆（旧口径 ETH 高报 30×）。"""
    monitor = _monitor([_snapshot(ETH), _snapshot(XRP)])
    notional, source = monitor._position_notional(_snapshot(ETH))
    assert source == "exchange_notional_usd"
    assert notional == pytest.approx(14.41, abs=0.01)
    assert notional < 20.0, "旧口径给 432.2，任何 >20 都说明杠杆被二次乘或 ctVal 被漏乘"


def test_notional_falls_back_to_margin_times_leverage():
    """优先级 2：交易所未给 notionalUsd 时，用 margin×leverage（保证金反推名义）。"""
    pos = _snapshot(XRP)
    pos.notional_usd = 0.0
    monitor = _monitor([pos])
    notional, source = monitor._position_notional(pos)
    assert source == "margin_x_leverage"
    assert notional == pytest.approx(57.7876, abs=0.05)


def test_notional_legacy_branch_does_not_multiply_leverage():
    """优先级 3：两者皆缺 → |张数|×mark 且显式标 legacy，不得再乘杠杆。"""
    pos = PositionSnapshot(
        symbol="BTC-USDT-SWAP", side=PositionSide.LONG, quantity=2.0, avg_cost=10.0,
        mark_price=10.0, unrealized_pnl=0.0, margin=0.0, leverage=20, notional_usd=0.0,
    )
    monitor = _monitor([pos])
    notional, source = monitor._position_notional(pos)
    assert source == "legacy_qty_x_mark"
    assert notional == pytest.approx(20.0), "2 张 ×10 USDT＝20，杠杆 20 倍不得把名义算成 400"


def test_total_exposure_is_true_notional_not_levered_contracts():
    """_calculate_total_exposure 必须≈72.43（交易所名义合计），而不是 435.1。"""
    monitor = _monitor([_snapshot(ETH), _snapshot(XRP)])
    total = monitor._calculate_total_exposure()
    assert total == pytest.approx(72.43, abs=0.05)
    assert total < EQUITY, "旧口径 435.1＝3.34×权益，导致 min(1,敞口/权益) 恒饱和"


def test_direction_score_no_longer_saturated_on_live_book():
    """实盘双空仓：direction 应≈0.556（<0.6 critical），不再恒 1.0 emergency。"""
    monitor = _monitor([_snapshot(ETH), _snapshot(XRP)])
    score = monitor._check_direction_risk()
    assert score.details["long_exposure"] + score.details["short_exposure"] == pytest.approx(72.43, abs=0.05)
    assert score.score == pytest.approx(0.5565, abs=0.01)
    assert score.score < 0.6, "旧实现恒 1.0 ⇒ 每周期一行 emergency，掩盖真实方向风险"


def test_concentration_score_no_longer_saturated_on_live_book():
    monitor = _monitor([_snapshot(ETH), _snapshot(XRP)])
    score = monitor._check_concentration_risk()
    assert score.details["max_symbol_exposure"] == pytest.approx(58.02, abs=0.05)
    assert score.score < 0.5, f"旧实现恒 1.0（实盘 critical 落盘 4929 条），实际集中度仅约半成权益"


def test_liquidity_uses_notional_value():
    """流动性维度按 USDT 名义判：XRP 0.59 张的名义是 58 USDT，不是 0.58。"""
    monitor = _monitor([_snapshot(XRP)])
    score = monitor._check_liquidity_risk()
    assert score.details["XRP-USDT-SWAP"]["position_value"] == pytest.approx(58.02, abs=0.05)
    assert score.score == 0.0


def test_missing_equity_falls_back_fail_closed_and_is_labelled():
    """权益未知 → direction 回退旧自归一（宁可高估），但必须打 legacy_no_equity 标记。"""
    monitor = _monitor([_snapshot(ETH), _snapshot(XRP)], equity_available=False)
    direction = monitor._check_direction_risk()
    concentration = monitor._check_concentration_risk()
    correlation = monitor._check_correlation_risk()
    assert direction.details["scoring"] == "legacy_no_equity"
    assert concentration.details["scoring"] == "legacy_no_equity"
    assert correlation.details["scoring"] == "legacy_no_equity"


# ═══════════════════════════════════════════════════════════════════
# #153 传播链：两条生产同步路径都必须把 notionalUsd 带进快照
# ═══════════════════════════════════════════════════════════════════

def _sandbox_manager(tmp_path):
    config = {"system": {"data_dir": str(tmp_path)}, "position_manager": {"enabled": False}}
    return PositionManager(config, okx_client=None)


def test_ws_sync_populates_notional_usd(tmp_path):
    pm = _sandbox_manager(tmp_path)
    pm.update_position_from_ws([XRP])
    snap = pm.get_all_positions()[0]
    assert snap.notional_usd == pytest.approx(58.023348515)
    assert snap.quantity == pytest.approx(0.59), "quantity 是张数，不能被当成币数"


@pytest.mark.asyncio
async def test_rest_sync_populates_notional_usd(tmp_path):
    class _FakeRestClient:
        def get_positions(self):
            return [ETH, XRP]

        def _parse_position(self, raw):
            return Position(
                symbol=raw["instId"], side=raw["posSide"], quantity=float(raw["pos"]),
                avg_cost=float(raw["avgPx"]), mark_price=float(raw["markPx"]),
                unrealized_pnl=float(raw["upl"]), margin=float(raw["margin"]),
                leverage=int(raw["lever"]), maintenance_margin_rate=float(raw["mmr"]),
                notional_usd=float(raw["notionalUsd"]),
            )

    pm = _sandbox_manager(tmp_path)
    pm._okx_client = _FakeRestClient()
    await pm._sync_positions()
    notionals = {p.symbol: p.notional_usd for p in pm.get_all_positions()}
    assert notionals["XRP-USDT-SWAP"] == pytest.approx(58.023348515)
    assert notionals["ETH-USDT-SWAP"] == pytest.approx(14.4100047792)


# ═══════════════════════════════════════════════════════════════════
# #154 correlation 维度必须可证伪
# ═══════════════════════════════════════════════════════════════════

def _long(raw):
    pos = _snapshot(raw)
    pos.side = PositionSide.LONG
    return pos


def test_tiny_two_position_book_is_not_correlation_emergency():
    """旧实现：2 笔同向仓 ⇒ max(long,short)/len＝1.0 结构性 emergency。名义口径必须给出低分。"""
    small = []
    for raw, scale in ((ETH, 0.02), (XRP, 0.5)):
        pos = _snapshot(raw)
        pos.notional_usd = scale
        pos.margin = scale / pos.leverage
        small.append(pos)
    score = _monitor(small)._check_correlation_risk()
    assert score.score < 0.6, f"两笔合计名义 0.52 USDT／权益 130，correlation 却恒 1.0 即 #154"


def test_hedged_book_scores_lower_than_one_sided_book():
    """同一名义规模，多空对冲必须比单边押注更「不相关」——计数比无法表达这一点。"""
    one_sided = [_snapshot(ETH), _snapshot(XRP)]
    hedged = [_snapshot(ETH), _long(XRP)]
    oned = _monitor(one_sided)._check_correlation_risk()
    h = _monitor(hedged)._check_correlation_risk()
    assert h.score < oned.score
    assert oned.score == pytest.approx(0.5565, abs=0.01)
    # 取「同向名义的最大值」而非净额：对冲后大边仍是 58.02（保证金/强平压力按大边算），
    # 但单边押注要计两侧之和 72.43 ⇒ 对冲结构确实拉低分数（0.4458 < 0.5565）。
    assert h.score == pytest.approx(58.023348515 / EQUITY, abs=0.01)


def test_correlation_saturates_only_at_full_equity_exposure():
    """只有同向名义 ≥ 权益时才允许打满 1.0（阈值 0.8 emergency 才有 USDT 含义）。

    r204：单品种组合判 N/A（见 test_r204_*），打满必须发生在 ≥2 个品种的书上。
    """
    book = [_snapshot(ETH), _snapshot(XRP)]
    for pos in book:
        pos.notional_usd = EQUITY * 0.6
        pos.margin = pos.notional_usd / pos.leverage
    score = _monitor(book)._check_correlation_risk()
    assert score.score == pytest.approx(1.0)
    assert score.details["same_side_notional"] == pytest.approx(EQUITY * 1.2)


# ═══════════════════════════════════════════════════════════════════
# #156 缓解结论必须可审计
# ═══════════════════════════════════════════════════════════════════

def _event(dimension="direction", mitigation=MitigationAction.EMERGENCY_STOP):
    return RiskEvent(
        event_id=f"e-{dimension}", event_type=dimension, level=RiskAlertLevel.EMERGENCY,
        dimension=dimension, value=1.0, threshold=0.85, message="test",
        mitigation=mitigation,
    )


@pytest.mark.asyncio
async def test_cooldown_records_reason_instead_of_empty_string():
    """实盘取证：同周期 concentration/correlation 两行 mitigation_result="" —— 不可审计。

    #126-b 之后冷却默认按维度分窗，所以两个时间戳都要喂：
    `_last_mitigation_time` 是 per_dimension_cooldown=false 时的全局窗口，
    `_last_mitigation_time_by_dim[dim]` 是本轮生效的分维窗口。
    """
    monitor = _monitor([_snapshot(ETH)])
    monitor._last_mitigation_time = time.time()
    monitor._last_mitigation_time_by_dim["concentration"] = time.time()
    event = _event("concentration")
    await monitor._execute_mitigation(event)
    assert event.mitigation_result == "skipped:cooldown"


@pytest.mark.asyncio
async def test_hourly_limit_records_reason_instead_of_empty_string():
    monitor = _monitor([_snapshot(ETH)])
    monitor._last_mitigation_time = 0.0
    monitor._mitigation_count_hour = monitor._max_mitigations_per_hour
    monitor._mitigation_hour_start = time.time()
    event = _event("correlation")
    await monitor._execute_mitigation(event)
    assert event.mitigation_result == "skipped:hourly_limit"


# ═══════════════════════════════════════════════════════════════════
# #157 空消息异常（str(asyncio.TimeoutError())==''）
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_pending_orders_failure_logs_exception_type():
    from loguru import logger

    records = []

    class _TimeoutClient:
        def get_orders(self):
            raise asyncio.TimeoutError()

    from core.account_manager import AccountManager

    manager = AccountManager.__new__(AccountManager)
    manager.okx_client = _TimeoutClient()
    manager._exchange_api_timeout = 5.0
    manager._pending_orders = {"stale": {}}
    manager._pending_orders_margin = 1.0

    sink_id = logger.add(lambda msg: records.append(str(msg)), level="ERROR")
    try:
        await manager._update_pending_orders()
    finally:
        logger.remove(sink_id)

    text = "".join(records)
    assert "TimeoutError" in text, f"#157：`{{e}}` 打印空串，52 条/日的 ERROR 无法归因（实得 {text!r}）"
