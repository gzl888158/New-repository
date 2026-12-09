"""账户间划转账单识别（/api/v5/asset/bills type 130/131）。

背景：小额划转（如 8.44/719≈1.17%）落在 5% 百分比阈值盲区，会被引擎误计为交易盈亏，
污染 hourly_pnl 与 equity 峰值。账单流水是资金账户视角的 balChg：
  type=130 交易账户→资金账户（balChg 为正）→ 交易账户权益 -balChg
  type=131 资金账户→交易账户（balChg 为负）→ 交易账户权益 -balChg
验证：首次只建基线不回放历史；之后按 billId 去重并累计增量；GlobalRisk/EquityMonitor 分头消费。
"""
from __future__ import annotations

import asyncio

import pytest

from kernel.models import AccountInfo


@pytest.fixture(autouse=True)
def _sandbox_data_dir(tmp_path, monkeypatch):
    """r139：AccountManager 装配 ExternalFlowLedger 后，账户 tick 会驱动账本轮询。
    测试 cwd 落 tmp（建 data/），杜绝向实盘 data/external_flows 写水位。"""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


class _Cache:
    def set_account_info(self, account):
        pass


class _BillClient:
    def __init__(self, payload, bills=None):
        self._payload = payload
        self.bills = list(bills or [])

    async def get_account_info_async(self):
        return self._payload

    async def get_positions_async(self):
        return []

    def _make_request(self, method, path):
        return {"code": "0", "data": list(self.bills)}

    def _parse_account_info(self, info):
        if not info:
            return None
        eq = float(info.get("totalEq") or 0)
        return AccountInfo(total_equity=eq, available_balance=eq, used_margin=0.0,
                           unrealized_pnl=0.0, margin_rate=0.0,
                           timestamp=__import__("datetime").datetime.now())


class _Monitor:
    def __init__(self):
        self.feeds = []

    def feed(self, **kwargs):
        self.feeds.append(kwargs)
        return None


def _mgr(payload, bills=None, monitor=None):
    from core.account_manager import AccountManager

    cfg = {"trading": {"total_capital": 52.0, "trading_capital_ratio": 0.8,
                       "max_total_leverage": 3}}
    return AccountManager(cfg, okx_client=_BillClient(payload, bills),
                          redis_cache=_Cache(), equity_monitor=monitor)


def _poll(mgr):
    mgr._external_flow_tracker._last_fetch_ts = 0.0
    asyncio.run(mgr._external_flow_tracker.poll())


def test_first_poll_only_builds_baseline():
    """重启后首次轮询只登记既有 billId，不回放历史划转。"""
    old = {"billId": "1", "type": "131", "balChg": "-8.44", "ts": "1"}
    mgr = _mgr({"totalEq": "719.0"}, bills=[old])

    _poll(mgr)

    assert mgr._external_flow_tracker._baseline_ready is True
    assert "1" in mgr._external_flow_tracker._seen_bill_ids
    assert mgr.consume_external_flow_delta() == pytest.approx(0.0)


def test_new_transfer_bill_accumulates_delta_and_dedupes():
    """新流水按 -balChg 折算增量；同一 billId 不重复入账。"""
    old = {"billId": "1", "type": "130", "balChg": "4.5", "ts": "1"}
    mgr = _mgr({"totalEq": "719.0"}, bills=[old])
    _poll(mgr)  # 建基线

    mgr.okx_client.bills = [
        old,
        {"billId": "2", "type": "131", "balChg": "-8.44", "ts": "2"},
        {"billId": "3", "type": "130", "balChg": "2.25", "ts": "3"},
    ]
    _poll(mgr)

    # 131 入金 +8.44，130 出金 -2.25 → 净 +6.19
    assert mgr.consume_external_flow_delta() == pytest.approx(6.19)
    # 已消费清零
    assert mgr.consume_external_flow_delta() == pytest.approx(0.0)

    _poll(mgr)  # 同一批 billId 不重复累计
    assert mgr.consume_external_flow_delta() == pytest.approx(0.0)


def test_update_account_status_feeds_external_flow_once():
    """轮询到的划转作为 external_flow 传给 EquityMonitor，且只喂一次。"""
    mon = _Monitor()
    mgr = _mgr({"totalEq": "719.0"}, bills=[], monitor=mon)
    asyncio.run(mgr._update_account_status())  # 首轮建基线并正常喂入

    mgr.okx_client._payload = {"totalEq": "727.44"}
    mgr.okx_client.bills = [{"billId": "9", "type": "131", "balChg": "-8.44", "ts": "9"}]
    mgr._external_flow_tracker._last_fetch_ts = 0.0
    asyncio.run(mgr._update_account_status())

    assert mon.feeds[-1]["external_flow"] == pytest.approx(8.44)

    mgr._external_flow_tracker._last_fetch_ts = 0.0
    asyncio.run(mgr._update_account_status())
    assert mon.feeds[-1]["external_flow"] == pytest.approx(0.0)


def test_non_transfer_bill_types_are_ignored():
    """充值/提现/手续费等非 130/131 流水不进入划转增量。"""
    mgr = _mgr({"totalEq": "719.0"}, bills=[])
    _poll(mgr)  # 建基线

    mgr.okx_client.bills = [
        {"billId": "20", "type": "1", "balChg": "100", "ts": "20"},
        {"billId": "21", "type": "2", "balChg": "-50", "ts": "21"},
    ]
    _poll(mgr)

    assert mgr.consume_external_flow_delta() == pytest.approx(0.0)
