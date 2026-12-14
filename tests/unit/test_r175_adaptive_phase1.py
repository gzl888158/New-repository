"""r175 阶段1（P0 资金安全）— 回撤分母统一 / 外部流自动重锚 / 手动仓风险告警。

现场缺口（2026-12-14 09:03，只读日志）：
1. D6 峰值口径分叉：账户已切到子账户（~30.66 USDT），`effective_peak` 已被
   `_initialize_equity` 重置为 30.62，但 `external_pnl_exclusion.enabled=true`
   分支仍用残留的 `engine_peak_equity=55.31` 当分母 ⇒ 44.65% 假回撤 → 引擎
   自暂停。分母必须与 effective_peak 同一口径。
2. 停机窗资金变化（充值/提现/框架外成交）没有自动重锚：重启后第一次 tick
   仍可能拿旧峰值算回撤；EquityMonitor 判定外部划转后也只重锚自己的基准，
   不同步 GlobalRisk 的峰值族。
3. D5 手动白名单持仓（AT 曾浮亏 27%）在 `_check_position_risk` 中只有
   `skipped:manual_override` 日志与通用 LIQUIDATION_WARNING；浮亏达阈值时
   没有独立告警通道，风险自担提示不显式。
4. 恢复服务的第三处消费端（10:21 现场）：boot 首同步前 `current_equity=0.0`
   被 `_detect_problems` 当真实低权益 → `close_all_positions`；有引擎仓时
   boot 即被市价全平。权益 0 属同步瞬态，必须跳过（真实低权益仍触发）。

本组测试锁定上述三条的判据与边界：分母统一（含真实亏损仍要触发）、
外部流回调单次生效（与 PeriodBaselineReanchor 去重）、停机窗缺口重锚
只在“上进程无引擎持仓 + 当前台账为空”时执行、手动仓告警 CRITICAL 且
按 symbol 限频，不产生任何自动减仓动作。
"""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.equity_monitor import EquityEventType, EquityMonitor
from risk.global_risk import GlobalRiskControl

SYMBOL = "AT-USDT-SWAP"


def _risk(**overrides):
    """最小 GlobalRiskControl 实例：只装配本组判据用到的状态。"""
    r = GlobalRiskControl.__new__(GlobalRiskControl)
    base = {
        "_external_pnl_exclusion_enabled": True,
        "_effective_peak": 30.615982936717113,
        "_engine_peak_equity": 55.31166848153401,
        "_peak_equity": 909.4969693027576,
        "_current_equity": 30.665142789926776,
        "_engine_equity": 30.665142789926776,
        "_transfer_detect_threshold": 0.05,
        "_boot_gap_reanchor_pending": False,
        "_boot_prior_engine_equity": 0.0,
        "_boot_prior_positions_empty": None,
        "_engine_book": None,
        "_peak_flow_marker": None,
        "_manual_risk_alert_ts": {},
        "_alert_manager": None,
    }
    base.update(overrides)
    for key, value in base.items():
        setattr(r, key, value)
    return r


# ── T1.1：回撤分母统一 ────────────────────────────────────────────

def test_drawdown_uses_effective_peak_not_stale_engine_peak():
    """09:03 现场：engine_peak 55.31 是上上进程残留；分母统一后回撤≈0。"""
    r = _risk()

    drawdown = r._compute_drawdown_basis(30.665142789926776, 30.665142789926776)

    assert drawdown == pytest.approx(0.0, abs=1e-9), \
        "effective_peak=30.62 已被 boot 重置，不得再用 engine_peak=55.31 制造 44.65% 假回撤"
    assert r._effective_peak == pytest.approx(30.665142789926776), \
        "引擎权益创新高时 effective_peak 必须跟随，不能被历史裸峰值冻结"


def test_real_engine_loss_still_trips_drawdown():
    """统一分母不得掩盖真实亏损：100 → 85 必须报 15%。"""
    r = _risk(_effective_peak=100.0, _engine_peak_equity=100.0)

    assert r._compute_drawdown_basis(85.0, 85.0) == pytest.approx(0.15)


def test_missing_engine_equity_is_not_a_total_loss():
    """瞬时读数为 0 不能算成 100% 回撤（fail-safe：缺数据不触发强平）。"""
    r = _risk(_effective_peak=100.0, _engine_peak_equity=100.0)

    assert r._compute_drawdown_basis(0.0, 0.0) == pytest.approx(0.0)


def test_exclusion_off_keeps_raw_account_denominator():
    r = _risk(_external_pnl_exclusion_enabled=False, _effective_peak=100.0)

    assert r._compute_drawdown_basis(85.0, 85.0) == pytest.approx(0.15)


def test_recovery_drawdown_uses_effective_peak_not_stale_engine_peak(tmp_path, monkeypatch):
    """T1.1 消费端：trading_recovery 也不得用残留 engine_peak 当分母。

    09:43 现场：boot 恢复服务独立重算 (55.31-30.61)/55.31=44.66%，依次执行
    reduce_positions(50%)/clear_pending_orders/close_all_positions——本次恰好
    无引擎持仓才未成交；有仓时会被假回撤市价处置。分母必须与引擎同口径。
    """
    from services.trading_recovery import TradingRecoveryService

    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    status_path = tmp_path / "data" / "risk_status.json"

    def _write(effective_peak, engine_equity, current_drawdown):
        status_path.write_text(json.dumps({
            "current_equity": engine_equity,
            "effective_peak": effective_peak,
            "current_drawdown": current_drawdown,
            "external_pnl_exclusion": {
                "enabled": True,
                "engine_equity": engine_equity,
                "engine_peak_equity": 55.31166848153401,  # 旧规模残留（仅诊断）
            },
        }), encoding="utf-8")

    svc = TradingRecoveryService(config={})

    _write(30.6128, 30.6128, 0.0)
    assert asyncio.run(svc._get_current_drawdown()) == pytest.approx(0.0, abs=1e-9), \
        "假回撤 44.66% 会升级成 50% 市价减仓/全平，恢复服务必须用 effective_peak 口径"

    _write(100.0, 85.0, 0.15)
    assert asyncio.run(svc._get_current_drawdown()) == pytest.approx(0.15), \
        "统一分母不得掩盖真实亏损"

    # boot 首写瞬态：current_equity=0 ⇒ 文件 current_drawdown=1.0。引擎权益缺失时
    # 回撤必须报“不可用”（None），不得回退到 1.0 触发 100% 假回撤减仓/全平。
    _write(30.6998, 0.0, 1.0)
    assert asyncio.run(svc._get_current_drawdown()) is None, \
        "引擎权益缺失（首 tick）时回退 current_drawdown=1.0 会触发 100% 假回撤处置"


def test_low_equity_boot_transient_is_skipped_not_close_all(tmp_path, monkeypatch):
    """T1.1 第三处消费端（10:21 现场）：boot 首同步前 current_equity=0.0。

    旧路径把它当真实低权益 → `close_all_positions`（恢复批次 10:21:28 实际执行，
    本次恰好无引擎台账仓才零动作；有仓时 boot 即被市价全平）。权益 0 属同步瞬态
    （与 #486「权益未可信」同族），必须跳过；真实低权益（0<eq<门限）仍须触发。
    """
    from services.trading_recovery import TradingRecoveryService

    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    status_path = tmp_path / "data" / "risk_status.json"

    def _write(equity):
        status_path.write_text(json.dumps({"current_equity": equity}), encoding="utf-8")

    svc = TradingRecoveryService(config={"trading": {"total_capital": 100}})
    triggered = []

    async def fake_trigger(problems):
        triggered.append(problems)

    async def no_drawdown():
        return None

    async def no_trade():
        return None

    monkeypatch.setattr(svc, "_get_current_drawdown", no_drawdown)
    monkeypatch.setattr(svc, "_get_last_trade_time", no_trade)
    monkeypatch.setattr(svc, "_trigger_recovery", fake_trigger)

    _write(0.0)
    asyncio.run(svc._detect_problems())
    assert triggered == [], \
        "boot 首写 equity=0 触发 low_equity→close_all_positions 会在有仓时市价全平"

    _write(2.0)
    asyncio.run(svc._detect_problems())
    assert triggered and triggered[0][0]["type"] == "low_equity", \
        "真实低权益（0 < eq < 门限）不得被瞬态豁免掩盖"


# ── T1.2：停机窗缺口与外部流自动重锚 ────────────────────────────

def test_boot_gap_reanchors_when_prior_book_was_empty():
    """12-12→12-14：上进程无引擎持仓，权益 55.31→30.67 全是框架外/手动成交。"""
    r = _risk(
        _boot_gap_reanchor_pending=True,
        _boot_prior_engine_equity=55.31166848153401,
        _boot_prior_positions_empty=True,
        _engine_book=Mock(symbols=lambda: set()),
    )

    assert r._maybe_reanchor_boot_gap(30.674773572730217) is True

    assert r._engine_peak_equity == pytest.approx(30.674773572730217)
    assert r._effective_peak == pytest.approx(30.674773572730217)
    assert r._boot_gap_reanchor_pending is False


def test_boot_gap_waits_when_book_unreadable_and_skips_when_occupied():
    r = _risk(
        _boot_gap_reanchor_pending=True,
        _boot_prior_engine_equity=55.31,
        _boot_prior_positions_empty=True,
        _engine_book=Mock(symbols=lambda: None),
    )
    assert r._maybe_reanchor_boot_gap(30.67) is False
    assert r._engine_peak_equity == pytest.approx(55.31166848153401)
    assert r._boot_gap_reanchor_pending is True, "台账读不出必须等下一 tick，不得凭猜测重锚"

    r2 = _risk(
        _boot_gap_reanchor_pending=True,
        _boot_prior_engine_equity=55.31,
        _boot_prior_positions_empty=True,
        _engine_book=Mock(symbols=lambda: {"ETH-USDT-SWAP"}),
    )
    assert r2._maybe_reanchor_boot_gap(30.67) is False
    assert r2._engine_peak_equity == pytest.approx(55.31166848153401), \
        "当前仍有引擎持仓时权益下跌可能是真实亏损，不得重锚"
    assert r2._boot_gap_reanchor_pending is False


def test_boot_gap_requires_empty_book_at_shutdown():
    r = _risk(
        _boot_gap_reanchor_pending=True,
        _boot_prior_engine_equity=55.31,
        _boot_prior_positions_empty=False,
        _engine_book=Mock(symbols=lambda: set()),
    )
    assert r._maybe_reanchor_boot_gap(30.67) is False


def test_external_flow_callback_shifts_peaks_once():
    """EquityMonitor 判定提现后，峰值族按额下移；同一笔不得二次下移。"""
    r = _risk(_effective_peak=55.31, _engine_peak_equity=55.31, _peak_equity=55.31)

    assert r.reanchor_peaks_from_external_flow(-24.65, 30.67, "withdrawal") is True
    assert r._engine_peak_equity == pytest.approx(30.67)
    assert r._effective_peak == pytest.approx(30.67)
    assert r._peak_equity == pytest.approx(30.67)

    assert r.reanchor_peaks_from_external_flow(-24.65, 30.67, "withdrawal") is False, \
        "PeriodBaselineReanchor 与 EquityMonitor 双通道必须只生效一次"


def test_peak_flow_marker_is_single_use():
    r = _risk()

    r._note_peak_flow(-8.44)

    assert r._peak_flow_seen(-8.44) is True
    assert r._peak_flow_seen(-8.44) is False


def test_equity_monitor_external_event_notifies_global_risk_callback():
    m = EquityMonitor({})
    calls = []
    m.set_external_flow_callback(
        lambda amount, equity, etype: calls.append((amount, equity, etype)))
    m.feed(equity=55.30, upl=0.0)

    event = m.feed(equity=30.66, upl=0.0)

    assert event is not None and event.event_type == EquityEventType.WITHDRAWAL
    assert calls, "外部资金事件必须回调 GlobalRisk，不得只重锚 EquityMonitor 自己"
    amount, equity, etype = calls[0]
    assert amount == pytest.approx(-24.64, abs=0.02)
    assert equity == pytest.approx(30.66, abs=0.02)
    assert etype == "withdrawal"


def test_set_equity_monitor_registers_callback():
    r = _risk()
    monitor = Mock()

    r.set_equity_monitor(monitor)

    monitor.set_external_flow_callback.assert_called_once_with(
        r.reanchor_peaks_from_external_flow)


# ── T1.3：手动仓风险独立告警 ────────────────────────────────────

class _RecordingAlerts:
    def __init__(self):
        self.sent = []

    async def send_alert(self, alert_type, message, severity="INFO", symbol="", metadata=None):
        self.sent.append({
            "alert_type": alert_type, "message": message, "severity": severity,
            "symbol": symbol, "metadata": metadata,
        })


def test_manual_position_risk_alert_is_critical_and_throttled():
    alerts = _RecordingAlerts()
    r = _risk(_alert_manager=alerts)
    pos = SimpleNamespace(symbol=SYMBOL, side="short", mark_price=1.234)

    async def _run():
        assert r._maybe_alert_manual_position_risk(pos, 0.27, 0.40) is True
        assert r._maybe_alert_manual_position_risk(pos, 0.27, 0.40) is False, \
            "同一 symbol 300s 内只发一条，避免把告警刷成噪声"
        await asyncio.sleep(0)

    asyncio.run(_run())

    assert len(alerts.sent) == 1
    sent = alerts.sent[0]
    assert sent["alert_type"] == "MANUAL_POSITION_RISK"
    assert sent["severity"] == "CRITICAL"
    assert sent["symbol"] == SYMBOL
    assert "风险自担" in sent["message"]
    assert "manual_override" in sent["message"]


def test_manual_position_risk_alert_thresholds():
    alerts = _RecordingAlerts()
    r = _risk(_alert_manager=alerts)
    pos = SimpleNamespace(symbol=SYMBOL, side="short", mark_price=1.234)

    async def _run():
        # 浮亏 20%、距强平 15%：未达告警线
        assert r._maybe_alert_manual_position_risk(pos, 0.20, 0.15) is False
        # 距强平 8%：达线
        assert r._maybe_alert_manual_position_risk(pos, 0.05, 0.08) is True
        await asyncio.sleep(0)

    asyncio.run(_run())
    assert len(alerts.sent) == 1


def test_manual_position_alert_survives_missing_alert_manager():
    r = _risk(_alert_manager=None)
    pos = SimpleNamespace(symbol=SYMBOL, side="short", mark_price=1.0)

    async def _run():
        assert r._maybe_alert_manual_position_risk(pos, 0.30, 0.20) is True
        await asyncio.sleep(0)

    asyncio.run(_run())


def test_alert_throttle_expires(monkeypatch):
    r = _risk(_alert_manager=_RecordingAlerts())
    pos = SimpleNamespace(symbol=SYMBOL, side="short", mark_price=1.0)
    r._manual_risk_alert_ts[SYMBOL] = time.time() - 301.0

    async def _run():
        assert r._maybe_alert_manual_position_risk(pos, 0.30, 0.20) is True
        await asyncio.sleep(0)

    asyncio.run(_run())
