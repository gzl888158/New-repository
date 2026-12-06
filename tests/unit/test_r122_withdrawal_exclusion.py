"""r122: 提现不计入——划转跨停机回放 + 峰值下移 + 启动回撤宽限（红证先行）。

背景（12-06 事故）：22:37 提现 298.95 USDT 后引擎重启；旧实现首次轮询只建基线、
不回放停机期间流水，且外部划转只平移日/时/周起始权益、不下移 engine_peak →
重启后 15.98% 假回撤触发 TIER2 强平（实际平掉 BTC 0.02，实现 −0.0403 USDT）。
验证：
  ① 持久化水位后重启回放停机期间提现；
  ② 净流出按额下移三峰值并 floor 到当前权益（净流入不动峰值，只平移周期基线）；
  ③ 回放完成前（≤配置宽限）高回撤类处置暂缓，回放完成/超时/低回撤立即恢复执行。
"""
import asyncio
import json
import time

import pytest

from kernel.external_flow import ExternalTransferTracker, PeriodBaselineReanchor


class _Client:
    def __init__(self, bills):
        self.bills = list(bills)

    def _make_request(self, method, path):
        return {"code": "0", "data": list(self.bills)}


def _tracker(tmp_path, bills):
    return ExternalTransferTracker(
        _Client(bills), state_path=str(tmp_path / "flow.json"))


def test_replays_withdrawal_that_happened_while_down(tmp_path):
    """停机期间发生的提现，重启后首次轮询必须回放，不得只建基线。"""
    (tmp_path / "flow.json").write_text(
        json.dumps({"last_bill_ts": 1000, "recent_ids": ["1"]}), encoding="utf-8")
    bills = [
        {"billId": "1", "type": "130", "balChg": "5", "ts": "1000"},
        {"billId": "2", "type": "130", "balChg": "298.95", "ts": "2000"},  # 停机期间提现
    ]
    t = _tracker(tmp_path, bills)
    asyncio.run(t.poll())
    assert t.consume_risk_delta() == pytest.approx(-298.95)


def test_poll_persists_watermark_and_no_double_replay(tmp_path):
    """轮询后水位落盘；新实例（模拟重启）不重复回放同一批流水。"""
    (tmp_path / "flow.json").write_text(
        json.dumps({"last_bill_ts": 1000, "recent_ids": []}), encoding="utf-8")
    bills = [{"billId": "2", "type": "130", "balChg": "298.95", "ts": "2000"}]
    t = _tracker(tmp_path, bills)
    asyncio.run(t.poll())
    assert t.consume_risk_delta() == pytest.approx(-298.95)
    state = json.loads((tmp_path / "flow.json").read_text(encoding="utf-8"))
    assert int(state["last_bill_ts"]) == 2000

    t2 = _tracker(tmp_path, bills)
    asyncio.run(t2.poll())
    assert t2.consume_risk_delta() == pytest.approx(0.0)


def test_first_ever_poll_without_state_still_baselines_only(tmp_path):
    """无历史水位（首次安装）：只建基线不回放，但必须落盘水位。"""
    bills = [{"billId": "9", "type": "130", "balChg": "100", "ts": "5000"}]
    t = _tracker(tmp_path, bills)
    asyncio.run(t.poll())
    assert t.consume_risk_delta() == pytest.approx(0.0)
    assert (tmp_path / "flow.json").exists()
    assert int(json.loads((tmp_path / "flow.json").read_text(encoding="utf-8"))["last_bill_ts"]) == 5000


class _AM:
    def __init__(self, delta):
        self.delta = delta

    def consume_external_flow_delta(self):
        return self.delta


class _Risk:
    def __init__(self, delta):
        self._account_manager = _AM(delta)
        self._peak_equity = 700.0
        self._effective_peak = 700.0
        self._engine_peak_equity = 700.0
        self._engine_equity = 600.0
        self._last_known_equity = 700.0
        self._last_known_upl = 0.0
        self._daily_start_equity = 700.0
        self._hourly_start_equity = 700.0
        self._weekly_start_equity = 700.0


def test_withdrawal_downshifts_peaks_floored_at_equity():
    risk = _Risk(delta=-150.0)
    PeriodBaselineReanchor(0.05).apply(risk, equity=550.0, upl=0.0)
    assert risk._peak_equity == pytest.approx(550.0)
    assert risk._effective_peak == pytest.approx(550.0)
    assert risk._engine_peak_equity == pytest.approx(550.0)
    assert risk._daily_start_equity == pytest.approx(550.0)


def test_withdrawal_bigger_than_gap_floors_at_equity():
    """下移幅度超过峰值-权益缺口时，floor 到当前权益，绝不把峰值压到权益以下。"""
    risk = _Risk(delta=-300.0)
    PeriodBaselineReanchor(0.05).apply(risk, equity=600.0, upl=0.0)
    assert risk._peak_equity == pytest.approx(600.0)
    assert risk._effective_peak == pytest.approx(600.0)
    assert risk._engine_peak_equity == pytest.approx(600.0)


def test_deposit_does_not_move_peaks():
    risk = _Risk(delta=+50.0)
    PeriodBaselineReanchor(0.05).apply(risk, equity=750.0, upl=0.0)
    assert risk._engine_peak_equity == pytest.approx(700.0)
    assert risk._peak_equity == pytest.approx(700.0)
    assert risk._daily_start_equity == pytest.approx(750.0)


def test_grace_defers_only_high_drawdown_until_baseline_ready():
    """宽限只在「高回撤 + 回放未就绪 + 未超时」时暂缓处置。"""
    from risk.global_risk import GlobalRiskControl

    g = object.__new__(GlobalRiskControl)
    g._tier1_threshold = 0.10
    g._boot_flow_grace_until = time.monotonic() + 60

    class _AM2:
        ready = False

        def is_external_flow_baseline_ready(self):
            return self.ready

    g._account_manager = _AM2()
    assert g._defer_drawdown_actions(0.16) is True
    assert g._defer_drawdown_actions(0.05) is False   # 低于 tier1 不干预
    g._account_manager.ready = True
    assert g._defer_drawdown_actions(0.16) is False   # 回放完成立即恢复
    g._account_manager.ready = False
    g._boot_flow_grace_until = time.monotonic() - 1
    assert g._defer_drawdown_actions(0.16) is False   # 超时恢复


def test_risk_config_declares_external_flow():
    """schema 防回归：RiskConfig 必须显式声明 external_flow，否则 model_dump() 丢键（#499 同族）。"""
    from configs.settings import RiskConfig

    assert "external_flow" in RiskConfig.model_fields


class _FlakyClient:
    """前 N 次拉取直接抛异常，之后正常返回 bills。"""

    def __init__(self, bills, fail_times=1):
        self.bills = list(bills)
        self.fail_times = fail_times

    def _make_request(self, method, path):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("network down")
        return {"code": "0", "data": list(self.bills)}


def test_fetch_failure_must_not_mark_baseline_ready(tmp_path):
    """首次安装时拉取失败不得置 baseline_ready——否则下次成功会把历史流水全部当新划转回放。"""
    historical = [{"billId": "1", "type": "130", "balChg": "50", "ts": "100"}]
    client = _FlakyClient(historical, fail_times=1)
    tr = ExternalTransferTracker(client, state_path=str(tmp_path / "flow.json"))

    asyncio.run(tr.poll())  # 失败：不得置 ready、不得消费历史
    assert tr.baseline_ready is False
    assert tr.consume_risk_delta() == 0.0

    tr._last_fetch_ts = 0.0
    asyncio.run(tr.poll())  # 首次成功：只建基线
    assert tr.baseline_ready is True
    assert tr.consume_risk_delta() == 0.0

    client.bills.append({"billId": "2", "type": "131", "balChg": "-8", "ts": "200"})
    tr._last_fetch_ts = 0.0
    asyncio.run(tr.poll())  # 新流水正常入账
    assert tr.consume_risk_delta() == pytest.approx(8.0)
