"""r185：手动开单三连异常修复回归。

1. 盈利反而触发小时风控暂停（risk/global_risk.py + core/account_manager.py）：
   ext（框架外已实现盈亏）与 raw/ring/foreign_upl 必须在 AccountManager 同一 30s
   快照段内配对扣除；GlobalRisk 见 engine_equity_includes_external()=True 时不得再
   把本 tick 的新 ext 从旧 am 快照上叠减一次（13:10:13 现场：AM 快照 482.8449
   [ext=0] − 新 ext 3.0244 = 479.8205 → 伪 −0.83% 时亏暂停）。
2. 白名单持仓仍被挂 SL/TP（core/conditional_order_manager.py）：
   心跳补挂 SL/TP 前统一闸门 = manual_override 白名单 + 引擎台账归属
   （GlobalRisk.engine_book_symbols 注入）；手动仓在白名单登记前（NOT 0.25s）
   与登记后循环中（JELLY 3.4s）都不再被挂单；台账不可读 fail-closed 跳过本轮。
3. 「降低杠杆 10x→5x isolated」对 cross 仓位是空操作（core/okx_client.py +
   orchestration/scheduler/_signal_pipeline.py）：
   set_leverage 新增 mgn_mode（默认 isolated 不变）；风险降杠杆按交易所持仓实际
   mgnMode/posSide/lever 下发，已 ≤ 目标/无持仓/白名单/非法品种均跳过。
"""
import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from core.account_manager import AccountManager
from core.conditional_order_manager import ConditionalOrderManager
from core.okx_client import OKXClient
from kernel.manual_override_scope import set_protected_symbols
from kernel.models import AccountInfo
from orchestration.scheduler._signal_pipeline import SignalPipelineMixin

ROOT = Path(__file__).resolve().parents[2]
CONFIG_BUILDER_PATH = ROOT / "orchestration" / "scheduler" / "_config_builder.py"


@pytest.fixture(autouse=True)
def _clean_protected():
    set_protected_symbols(set())
    yield
    set_protected_symbols(set())


@pytest.fixture(autouse=True)
def _tmp_risk_journals(tmp_path, monkeypatch):
    """暂停台账落 tmp，不写实盘 data/pause_journal.jsonl。"""
    import risk.global_risk as _gr_mod
    monkeypatch.setattr(_gr_mod, "PAUSE_JOURNAL_PATH", str(tmp_path / "pause_journal.jsonl"))
    monkeypatch.setattr(_gr_mod, "RISK_CONTROL_JOURNAL_PATH", str(tmp_path / "risk_control_journal.jsonl"))


# ════════════════════════════════════════════════════════════════════════
# 1. r185 #1：引擎权益 ext 配对
# ════════════════════════════════════════════════════════════════════════

class _FakeMonitor:
    def __init__(self):
        self.adjustments = []
        self.feeds = []

    def set_equity_adjustment(self, value):
        self.adjustments.append(float(value))

    def feed(self, **kwargs):
        self.feeds.append(kwargs)
        return None


class _R185Client:
    """账户客户端桩：equity/positions 可动态改，模拟连续两个 AM tick。"""

    def __init__(self, equity, positions=None, upl=0.0):
        self.equity = float(equity)
        self.upl = float(upl)
        self.positions = list(positions or [])

    async def get_account_info_async(self):
        return {"totalEq": str(self.equity), "details": [{
            "ccy": "USDT", "eq": str(self.equity), "availBal": str(self.equity),
            "upl": str(self.upl), "availEq": str(self.equity), "frozenBal": "0",
            "smtSyncEq": "0", "spotCopyTradingEq": "0",
        }]}

    async def get_positions_async(self):
        return [{"symbol": p["symbol"]} for p in self.positions]

    def _parse_account_info(self, info):
        return AccountInfo(
            total_equity=self.equity, available_balance=self.equity, used_margin=5.0,
            unrealized_pnl=self.upl, margin_rate=0.1, timestamp=datetime.now())

    def _parse_position(self, pos_data):
        for p in self.positions:
            if p["symbol"] == pos_data["symbol"]:
                return SimpleNamespace(
                    symbol=p["symbol"], side=p.get("side", "short"),
                    quantity=p.get("qty", 1.0), unrealized_pnl=p.get("upl", 0.0),
                    margin=p.get("margin", 10.0), mark_price=p.get("mark", 1.0),
                    leverage=3)
        return None


def _am_config(tmp_path):
    return {
        "trading": {"total_capital": 100.0, "trading_capital_ratio": 0.8,
                    "max_total_leverage": 3, "grid_allocation": 0.3,
                    "trend_allocation": 0.3, "scalping_allocation": 0.2,
                    "arbitrage_allocation": 0.2},
        "execution": {"exchange_api_timeout": 1.0},
        "risk": {"external_flow": {
            "state_path": str(tmp_path / "ef_state.json"),
            "dir_path": str(tmp_path / "ef_dir"),
        }},
        "strategies": {},
        "currencies": {},
    }


def _build_am(tmp_path, client, book, monitor=None):
    monitor = monitor or _FakeMonitor()
    am = AccountManager(_am_config(tmp_path), client, MagicMock(), equity_monitor=monitor)
    am.set_engine_book_provider(lambda: book)
    am._external_flow_tracker.poll = AsyncMock(return_value=None)
    return am, monitor


def _gr_config(tmp_path):
    return {
        "trading": {"max_drawdown": 0.12, "daily_max_loss": 0.03,
                    "hourly_max_loss": 0.01, "weekly_max_loss": 0.06,
                    "max_consecutive_losses": 5},
        "risk": {
            "margin_call_threshold": 0.8, "margin_warning_threshold": 0.6,
            "position_loss_threshold": 0.5, "full_close_threshold": 0.8,
            "external_pnl_exclusion": {
                "enabled": True,
                "position_state_path": str(tmp_path / "position_state.json"),
            },
            "circuit_breakers": {
                "btc_movement_threshold": 0.05, "btc_movement_window": 300,
                "liquidation_volume_threshold": 1000000,
                "liquidation_window": 300, "api_timeout": 10,
                "network_timeout": 10, "cool_down_seconds": 300,
            },
        },
        "execution": {"exchange_api_timeout": 10.0},
    }


def _make_gr(tmp_path, am, engine_baseline, hourly_max_loss=0.007):
    from risk.global_risk import GlobalRiskControl

    cfg = _gr_config(tmp_path)
    cfg["trading"]["hourly_max_loss"] = hourly_max_loss
    gr = GlobalRiskControl(cfg, MagicMock(), MagicMock(), MagicMock())
    gr._account_manager = am
    gr._equity_initialized = True
    gr._effective_peak = engine_baseline
    gr._peak_equity = engine_baseline
    gr._daily_start_equity = engine_baseline
    gr._hourly_start_equity = engine_baseline
    gr._weekly_start_equity = engine_baseline
    gr._initial_equity = engine_baseline
    now = datetime.now()
    gr._last_daily_reset_date = now.date()
    gr._last_hourly_reset = now.replace(minute=0, second=0, microsecond=0)
    gr._last_weekly_reset_isoweek = now.isocalendar()[:2]  # (year, week) 与 _roll_period_baselines 口径一致
    gr._is_paused = False
    gr._alert_manager = None  # 告警协程不在本组断言范围
    return gr


class _StubExtTracker:
    """ext 读数桩：值由外部 holder 控制（模拟 tracker 在两次 AM tick 之间轮询到新成交）。"""

    def __init__(self, holder):
        self.holder = holder
        self.calls = 0

    def external_realized_since_boot(self):
        self.calls += 1
        return self.holder["v"]

    def diagnostics(self):
        return {"stub": True}


@pytest.mark.asyncio
async def test_am_snapshot_subtracts_ext_in_same_segment(tmp_path):
    """#1：ext 与 raw/ring/foreign_upl 在同一快照段扣除并打 paired 标记。"""
    client = _R185Client(
        equity=568.58,
        positions=[
            {"symbol": "BTC-USDT-SWAP", "side": "long", "qty": 1.0, "upl": -1.0},
            {"symbol": "ETH-USDT-SWAP", "side": "short", "qty": 68.16, "upl": -10.0},
        ])
    am, monitor = _build_am(tmp_path, client, book={"BTC-USDT-SWAP"})
    am.set_external_realized_provider(lambda: 3.0244)

    await am._update_account_status()

    # 568.58 − 0(ring) − (−10)(foreign) − 3.0244(ext) = 575.5556
    assert am.engine_equity_includes_external() is True
    assert am.get_external_realized_at_snapshot() == pytest.approx(3.0244)
    assert am.get_engine_equity() == pytest.approx(575.5556)
    # EquityMonitor 同口径：不再把手动已实现利润当引擎新峰值
    assert monitor.feeds[-1]["equity"] == pytest.approx(575.5556)
    assert monitor.adjustments[-1] == pytest.approx(0.0)
    assert am.get_equity_tick() == 1


@pytest.mark.asyncio
async def test_am_provider_missing_or_broken_keeps_legacy_formula(tmp_path):
    """#1：provider 未注入/抛异常/非有限数 ⇒ 不扣 ext、paired=False（GlobalRisk 回退旧公式）。"""
    positions = [
        {"symbol": "BTC-USDT-SWAP", "side": "long", "qty": 1.0, "upl": -1.0},
        {"symbol": "ETH-USDT-SWAP", "side": "short", "qty": 68.16, "upl": -10.0},
    ]

    # (a) 未注入
    am, _ = _build_am(tmp_path, _R185Client(568.58, positions), {"BTC-USDT-SWAP"})
    await am._update_account_status()
    assert am.engine_equity_includes_external() is False
    assert am.get_external_realized_at_snapshot() == pytest.approx(0.0)
    assert am.get_engine_equity() == pytest.approx(578.58)

    # (b) provider 抛异常
    am2, _ = _build_am(tmp_path, _R185Client(568.58, positions), {"BTC-USDT-SWAP"})
    am2.set_external_realized_provider(Mock(side_effect=RuntimeError("boom")))
    await am2._update_account_status()
    assert am2.engine_equity_includes_external() is False
    assert am2.get_engine_equity() == pytest.approx(578.58)

    # (c) provider 返回 NaN
    am3, _ = _build_am(tmp_path, _R185Client(568.58, positions), {"BTC-USDT-SWAP"})
    am3.set_external_realized_provider(lambda: float("nan"))
    await am3._update_account_status()
    assert am3.engine_equity_includes_external() is False
    assert am3.get_engine_equity() == pytest.approx(578.58)


@pytest.mark.asyncio
async def test_incident_1310_replay_no_false_hourly_pause(tmp_path):
    """#1 现场回放（12-17 13:10）：手动平仓 +3.0244 后，
    AM 旧快照(ext=0) 不再被 GlobalRisk 叠减新 ext → 不触发伪 −0.83% 时亏暂停；
    下一 AM tick 配对吸收 ext → 引擎权益回到 483.8356，仍不暂停。
    """
    book = {"BTC-USDT-SWAP"}
    client = _R185Client(
        equity=484.3448,
        positions=[{"symbol": "NOT-USDT-SWAP", "side": "short", "qty": 12500.0, "upl": 1.4999}],
    )
    am, monitor = _build_am(tmp_path, client, book=book)
    holder = {"v": 0.0}
    am.set_external_realized_provider(lambda: holder["v"])

    await am._update_account_status()
    # 484.3448 − 0 − 1.4999 − 0 = 482.8449（半平仓中间态快照）
    assert am.get_engine_equity() == pytest.approx(482.8449)
    assert am.engine_equity_includes_external() is True

    # 13:10:13.384 tracker 入库 3 笔框架外成交（ext=+3.0244），AM 尚未刷新
    holder["v"] = 3.0244
    gr = _make_gr(tmp_path, am, engine_baseline=483.8372, hourly_max_loss=0.007)
    gr._external_trade_tracker = _StubExtTracker(holder)
    gr._equity_monitor = monitor

    await gr._check_account_risk()

    # 修复前：482.8449 − 3.0244 = 479.8205 → −0.83% ≤ −0.70% 暂停
    # 修复后：配对快照原样 482.8449 → −0.205% 不暂停
    assert gr._engine_equity == pytest.approx(482.8449)
    assert gr._am_engine_includes_ext is True
    assert gr._foreign_upl_source == "account_tick"
    assert gr._foreign_unrealized_pnl == pytest.approx(1.4999)
    assert gr._hourly_pnl == pytest.approx(482.8449 - 483.8372)
    assert gr._is_paused is False
    # 断路器调整量 = raw − am_engine（不再叠 ext），监视器推 0（AM 已喂引擎口径）
    assert gr._circuit_breakers._equity_adjustment == pytest.approx(484.3448 - 482.8449)
    assert monitor.adjustments[-1] == pytest.approx(0.0)

    # 13:10:47 下一 AM tick：平仓完成 raw=486.86、foreign=0、ext=+3.0244
    client.equity = 486.86
    client.positions = []
    holder["v"] = 3.0244
    await am._update_account_status()
    assert am.get_engine_equity() == pytest.approx(486.86 - 3.0244)
    # EquityMonitor 喂的是引擎口径（不含手动已实现利润），不再出现 486.86 伪新高
    assert monitor.feeds[-1]["equity"] == pytest.approx(483.8356)
    await gr._check_account_risk()
    assert gr._engine_equity == pytest.approx(483.8356)
    assert gr._hourly_pnl == pytest.approx(483.8356 - 483.8372, abs=1e-4)
    assert gr._is_paused is False


class _AMEngineOnly:
    """#503 之前的快照桩：有 engine_equity 但无 engine_equity_includes_external getter。"""

    def __init__(self, equity, engine, foreign):
        self._equity = equity
        self._engine = engine
        self._foreign = foreign

    def get_total_equity(self):
        return self._equity

    def get_total_unrealized_pnl(self):
        return 0.0

    def is_equity_verified(self):
        return True

    def get_ringfenced_strategy_equity(self):
        return 0.0

    def get_engine_equity(self):
        return self._engine

    def get_foreign_unrealized_pnl(self):
        return self._foreign


@pytest.mark.asyncio
async def test_unpaired_am_stub_still_subtracts_fresh_ext(tmp_path):
    """#1 兼容：未配对（无 paired getter）的快照仍按旧公式 am_engine − ext 计算，fail-safe 不丢隔离。"""
    am = _AMEngineOnly(equity=484.3448, engine=482.8449, foreign=1.4999)
    gr = _make_gr(tmp_path, am, engine_baseline=483.8372, hourly_max_loss=0.007)
    holder = {"v": 3.0244}
    gr._external_trade_tracker = _StubExtTracker(holder)

    await gr._check_account_risk()

    assert gr._am_engine_includes_ext is False
    assert gr._engine_equity == pytest.approx(479.8205)
    assert gr._circuit_breakers._equity_adjustment == pytest.approx(
        (484.3448 - 482.8449) + 3.0244)
    # 旧口径下 −0.83% ≤ −0.70% 会暂停（fail-safe 仍保留：未配对时宁可保守）
    assert gr._is_paused is True


def test_global_risk_external_realized_since_boot_guards():
    """#1：外部已实现读数助手——关闭/无 tracker/异常/NaN 一律 0.0。"""
    from risk.global_risk import GlobalRiskControl

    gr = GlobalRiskControl.__new__(GlobalRiskControl)
    gr._external_pnl_exclusion_enabled = False
    gr._external_trade_tracker = SimpleNamespace(external_realized_since_boot=lambda: 9.9)
    assert gr.external_realized_since_boot() == 0.0

    gr._external_pnl_exclusion_enabled = True
    gr._external_trade_tracker = None
    assert gr.external_realized_since_boot() == 0.0

    gr._external_trade_tracker = SimpleNamespace(
        external_realized_since_boot=Mock(side_effect=RuntimeError("x")))
    assert gr.external_realized_since_boot() == 0.0

    gr._external_trade_tracker = SimpleNamespace(
        external_realized_since_boot=lambda: float("nan"))
    assert gr.external_realized_since_boot() == 0.0

    gr._external_trade_tracker = SimpleNamespace(external_realized_since_boot=lambda: 3.0244)
    assert gr.external_realized_since_boot() == pytest.approx(3.0244)


def test_builder_wires_r185_providers():
    """#1/#2 接线门禁：scheduler builder 注入 ext provider 与条件单引擎台账 provider。"""
    src = CONFIG_BUILDER_PATH.read_text(encoding="utf-8")
    assert ("self.account_manager.set_external_realized_provider("
            "self.global_risk.external_realized_since_boot)") in src
    assert ("self.conditional_order_manager.set_engine_book_provider("
            "self.global_risk.engine_book_symbols)") in src


# ════════════════════════════════════════════════════════════════════════
# 2. r185 #2：心跳补挂 SL/TP 的引擎台账归属闸门
# ════════════════════════════════════════════════════════════════════════

def _positions():
    return [
        {"instId": "JELLYJELLY-USDT-SWAP", "posSide": "short", "pos": "-125",
         "lever": "3", "markPx": "0.00045", "avgPx": "0.00045"},
        {"instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "10",
         "lever": "5", "markPx": "60000", "avgPx": "59000"},
        {"instId": "NOT-USDT-SWAP", "posSide": "short", "pos": "-12500",
         "lever": "3", "markPx": "0.00045", "avgPx": "0.0004526"},
    ]


def _make_com(book_provider=None, positions=None, active_orders=None):
    com = object.__new__(ConditionalOrderManager)
    com._okx_client = MagicMock()
    com._okx_client.get_positions_checked = Mock(return_value=positions or [])
    com._okx_client.contracts_to_coins = Mock(side_effect=lambda s, q: float(q))
    com._okx_client.coin_to_contracts = Mock(side_effect=lambda s, q: float(q))
    com._okx_client.round_quantity_to_lot = Mock(side_effect=lambda s, q: float(q))
    com._active_orders = dict(active_orders or {})
    com._heartbeat_enabled = True
    com._last_heartbeat_at = 0.0
    com._heartbeat_restored_count = 0
    com._last_heartbeat_duration = 0.0
    com._heartbeat_restore_latencies = []
    com._heartbeat_restore_latencies_max = 100
    com._sync_with_exchange = AsyncMock(return_value=True)
    com._calculate_stop_price = Mock(return_value=0.009)
    com._check_immediate_trigger = Mock(return_value=False)
    com._calculate_tp_prices = Mock(return_value=[])
    com._has_active_order = Mock(return_value=False)
    com._scan_position_age = Mock()
    com.place_stop_loss = AsyncMock(return_value="sl-1")
    com.place_take_profit = AsyncMock(return_value="tp-1")
    if book_provider is not None:
        com.set_engine_book_provider(book_provider)
    return com


@pytest.mark.asyncio
async def test_heartbeat_skips_foreign_symbol_even_when_not_protected():
    """#2：白名单还没登记（NOT 场景）/循环中未保护（JELLY 场景）时，
    非引擎台账持仓也不补挂 SL/TP；引擎自有仓照常补挂。"""
    com = _make_com(book_provider=lambda: {"BTC-USDT-SWAP"}, positions=_positions())

    restored = await com.heartbeat_check()

    assert restored == 1
    symbols = [c.kwargs.get("symbol") for c in com.place_stop_loss.await_args_list]
    assert symbols == ["BTC-USDT-SWAP"]
    assert "JELLYJELLY-USDT-SWAP" not in symbols
    assert "NOT-USDT-SWAP" not in symbols
    assert com.place_take_profit.await_count == 0


@pytest.mark.asyncio
async def test_heartbeat_pre_place_recheck_blocks_mid_loop_protection():
    """#2：循环开始后才进 manual_override 白名单（JELLY 21:41:49.851 注册）——
    SL 挂出前重查闸门必须拦下，不得 place_stop_loss。"""
    com = _make_com(book_provider=None, positions=[_positions()[0]])  # 无 provider：只靠白名单重查

    def _register_mid_loop(*args, **kwargs):
        set_protected_symbols({"JELLYJELLY-USDT-SWAP"})
        return False

    com._check_immediate_trigger = Mock(side_effect=_register_mid_loop)

    restored = await com.heartbeat_check()

    assert restored == 0
    com.place_stop_loss.assert_not_awaited()


@pytest.mark.asyncio
async def test_heartbeat_without_provider_keeps_legacy_behaviour():
    """#2 兼容：未注入 provider（单测/旧装配）⇒ 仅白名单守卫，不按台账过滤。"""
    com = _make_com(book_provider=None, positions=_positions())
    restored = await com.heartbeat_check()
    assert restored == 3
    symbols = [c.kwargs.get("symbol") for c in com.place_stop_loss.await_args_list]
    assert symbols == ["JELLYJELLY-USDT-SWAP", "BTC-USDT-SWAP", "NOT-USDT-SWAP"]


@pytest.mark.asyncio
async def test_heartbeat_engine_book_unavailable_fail_closed():
    """#2：台账不可读（provider 返回 None）⇒ fail-closed 跳过本轮补挂。"""
    com = _make_com(book_provider=lambda: None, positions=_positions())

    restored = await com.heartbeat_check()

    assert restored == 0
    com.place_stop_loss.assert_not_awaited()
    com.place_take_profit.assert_not_awaited()
    com._scan_position_age.assert_not_called()


@pytest.mark.asyncio
async def test_heartbeat_engine_book_provider_exception_fail_closed():
    """#2：provider 抛异常 ⇒ 同 fail-closed，且不打断心跳循环。"""
    com = _make_com(book_provider=Mock(side_effect=RuntimeError("disk")),
                    positions=_positions())
    assert await com.heartbeat_check() == 0
    com.place_stop_loss.assert_not_awaited()


@pytest.mark.asyncio
async def test_heartbeat_skips_tp_for_foreign_symbol_with_existing_sl():
    """#2：foreign 仓已有 SL 时进入 TP 分支，TP 挂出前重查同样拦下。"""
    pos = _positions()[0]
    active = {"sl1": {"symbol": "JELLYJELLY-USDT-SWAP", "type": "stop_loss", "side": "short"}}
    com = _make_com(book_provider=lambda: {"BTC-USDT-SWAP"}, positions=[pos],
                    active_orders=active)
    com._calculate_tp_prices = Mock(return_value=[(0.0005, 0.5)])

    restored = await com.heartbeat_check()

    assert restored == 0
    com.place_stop_loss.assert_not_awaited()
    com.place_take_profit.assert_not_awaited()


@pytest.mark.asyncio
async def test_heartbeat_restores_tp_for_engine_symbol():
    """#2 正向：引擎台账自有仓已有 SL 时 TP 正常补挂（闸门不误伤）。"""
    active = {"sl1": {"symbol": "BTC-USDT-SWAP", "type": "stop_loss", "side": "long"}}
    com = _make_com(book_provider=lambda: {"BTC-USDT-SWAP"},
                    positions=[_positions()[1]], active_orders=active)
    com._calculate_tp_prices = Mock(return_value=[(65000.0, 0.5)])

    restored = await com.heartbeat_check()

    assert restored == 1
    com.place_stop_loss.assert_not_awaited()
    com.place_take_profit.assert_awaited_once()
    assert com.place_take_profit.await_args.kwargs["symbol"] == "BTC-USDT-SWAP"


def test_heartbeat_resolve_stop_price_adaptive_and_fallback():
    """#2：SL 价格解析从 heartbeat_check 抽出后判据不变（自适应优先、失败回退静态）。"""
    com = object.__new__(ConditionalOrderManager)
    com._calculate_stop_price = Mock(return_value=0.7)

    class _Engine:
        def build_context(self, inst_id):
            return {"symbol": inst_id, "atr": 0.02}

        def compute(self, **kwargs):
            return {"stop_loss": 0.85}

    com._adaptive_tp_sl_engine = _Engine()
    assert com._heartbeat_resolve_stop_price("BTC-USDT-SWAP", "long", 1.0, 0.95, 3) == 0.85

    class _BoomEngine(_Engine):
        def compute(self, **kwargs):
            raise RuntimeError("no data")

    com._adaptive_tp_sl_engine = _BoomEngine()
    assert com._heartbeat_resolve_stop_price("BTC-USDT-SWAP", "long", 1.0, 0.95, 3) == 0.7
    # 无入场价 ⇒ 跳过自适应
    com._adaptive_tp_sl_engine = _Engine()
    assert com._heartbeat_resolve_stop_price("BTC-USDT-SWAP", "long", 1.0, 0.0, 3) == 0.7


# ════════════════════════════════════════════════════════════════════════
# 3. r185 #3：降低杠杆按持仓实际 mgnMode / posSide 下发
# ════════════════════════════════════════════════════════════════════════

def _okx_for_leverage_test(pos_mode="long_short_mode", resp=None):
    c = object.__new__(OKXClient)
    c._pos_mode = pos_mode
    c._make_request = Mock(return_value=resp or {
        "code": "0", "data": [{"lever": "5", "mgnMode": "cross",
                               "instId": "JELLYJELLY-USDT-SWAP", "posSide": "short"}]})
    return c


def test_set_leverage_default_isolated_unchanged():
    c = _okx_for_leverage_test()
    out = c.set_leverage("BTC-USDT-SWAP", 5)
    assert out == {"lever": "5", "mgnMode": "cross",
                   "instId": "JELLYJELLY-USDT-SWAP", "posSide": "short"}
    args = c._make_request.call_args.args
    assert args[0] == "POST" and args[1] == "/api/v5/account/set-leverage"
    body = json.loads(args[2])
    assert body == {"instId": "BTC-USDT-SWAP", "lever": "5", "mgnMode": "isolated"}


def test_set_leverage_cross_body_and_pos_side_rules():
    # 双向持仓：cross + posSide=short 原样下发
    c = _okx_for_leverage_test(pos_mode="long_short_mode")
    c.set_leverage("JELLYJELLY-USDT-SWAP", 5, pos_side="short", mgn_mode="cross")
    body = json.loads(c._make_request.call_args.args[2])
    assert body == {"instId": "JELLYJELLY-USDT-SWAP", "lever": "5",
                    "mgnMode": "cross", "posSide": "short"}

    # 净仓模式：禁止 posSide
    c2 = _okx_for_leverage_test(pos_mode="net_mode")
    c2.set_leverage("JELLYJELLY-USDT-SWAP", 5, pos_side="short", mgn_mode="cross")
    body2 = json.loads(c2._make_request.call_args.args[2])
    assert body2 == {"instId": "JELLYJELLY-USDT-SWAP", "lever": "5", "mgnMode": "cross"}


def test_set_leverage_unknown_mgn_mode_falls_back_isolated():
    c = _okx_for_leverage_test()
    c.set_leverage("BTC-USDT-SWAP", 5, mgn_mode="weird")
    body = json.loads(c._make_request.call_args.args[2])
    assert body["mgnMode"] == "isolated"
    c.set_leverage("BTC-USDT-SWAP", 5, mgn_mode="")
    body2 = json.loads(c._make_request.call_args.args[2])
    assert body2["mgnMode"] == "isolated"


def test_set_leverage_rejects_invalid_symbol():
    for bad in ("", "ALL", "BTCUSDT", None):
        c = _okx_for_leverage_test()
        assert c.set_leverage(bad, 5, mgn_mode="cross") is None
        c._make_request.assert_not_called()


class _LevClient:
    _DEFAULT = object()

    def __init__(self, positions, result=_DEFAULT, exc=None):
        self.positions = positions
        self.result = ({"lever": "5", "mgnMode": "cross",
                        "instId": "JELLYJELLY-USDT-SWAP", "posSide": "short"}
                       if result is self._DEFAULT else result)
        self.exc = exc
        self.get_positions_calls = 0
        self.set_calls = []

    def get_positions(self):
        self.get_positions_calls += 1
        return self.positions

    def set_leverage(self, symbol, leverage, pos_side=None, mgn_mode="isolated"):
        self.set_calls.append({"symbol": symbol, "leverage": leverage,
                               "pos_side": pos_side, "mgn_mode": mgn_mode})
        if self.exc:
            raise self.exc
        return self.result


def _alert(symbol):
    return SimpleNamespace(symbol=symbol, message=f"高杠杆重仓: {symbol} 10x杠杆, 占仓位 60%")


def _pip(client):
    pip = object.__new__(SignalPipelineMixin)
    pip.okx_client = client
    return pip


@pytest.mark.asyncio
async def test_risk_adjust_leverage_uses_position_mgn_mode_cross():
    """#3 主场景：cross 空仓 10x → 按持仓 mgnMode=cross / posSide=short 降 5x。"""
    client = _LevClient([{"instId": "JELLYJELLY-USDT-SWAP", "posSide": "short",
                          "pos": "-125", "lever": "10", "mgnMode": "cross"}])
    pip = _pip(client)

    await pip._on_risk_adjust_leverage(_alert("JELLYJELLY-USDT-SWAP"))

    assert client.set_calls == [{
        "symbol": "JELLYJELLY-USDT-SWAP", "leverage": 5,
        "pos_side": "short", "mgn_mode": "cross",
    }]


@pytest.mark.asyncio
async def test_risk_adjust_leverage_isolated_position_keeps_isolated():
    client = _LevClient([{"instId": "BTC-USDT-SWAP", "posSide": "long",
                          "pos": "10", "lever": "20", "mgnMode": "isolated"}])
    pip = _pip(client)

    await pip._on_risk_adjust_leverage(_alert("BTC-USDT-SWAP"))

    assert client.set_calls == [{
        "symbol": "BTC-USDT-SWAP", "leverage": 5,
        "pos_side": "long", "mgn_mode": "isolated",
    }]


@pytest.mark.asyncio
async def test_risk_adjust_leverage_skips_when_already_at_or_below_target():
    client = _LevClient([{"instId": "JELLYJELLY-USDT-SWAP", "posSide": "short",
                          "pos": "-125", "lever": "5", "mgnMode": "cross"}])
    pip = _pip(client)
    await pip._on_risk_adjust_leverage(_alert("JELLYJELLY-USDT-SWAP"))
    assert client.set_calls == []

    client2 = _LevClient([{"instId": "JELLYJELLY-USDT-SWAP", "posSide": "short",
                           "pos": "-125", "lever": "3", "mgnMode": "cross"}])
    await _pip(client2)._on_risk_adjust_leverage(_alert("JELLYJELLY-USDT-SWAP"))
    assert client2.set_calls == []


@pytest.mark.asyncio
async def test_risk_adjust_leverage_skips_when_no_position():
    # 已平仓（无该品种）或数量为 0 ⇒ 不调 set_leverage
    for positions in ([], [{"instId": "ETH-USDT-SWAP", "posSide": "long", "pos": "1",
                            "lever": "10", "mgnMode": "cross"}],
                      [{"instId": "JELLYJELLY-USDT-SWAP", "posSide": "short",
                        "pos": "0", "lever": "10", "mgnMode": "cross"}]):
        client = _LevClient(positions)
        await _pip(client)._on_risk_adjust_leverage(_alert("JELLYJELLY-USDT-SWAP"))
        assert client.set_calls == []


@pytest.mark.asyncio
async def test_risk_adjust_leverage_skips_protected_and_invalid_symbols():
    positions = [{"instId": "JELLYJELLY-USDT-SWAP", "posSide": "short",
                  "pos": "-125", "lever": "10", "mgnMode": "cross"}]
    # 手动白名单持仓：不碰（不查持仓也不下发）
    set_protected_symbols({"JELLYJELLY-USDT-SWAP"})
    client = _LevClient(positions)
    await _pip(client)._on_risk_adjust_leverage(_alert("JELLYJELLY-USDT-SWAP"))
    assert client.set_calls == [] and client.get_positions_calls == 0

    set_protected_symbols(set())
    for bad in ("ALL", "", "BTCUSDT"):
        client2 = _LevClient(positions)
        await _pip(client2)._on_risk_adjust_leverage(_alert(bad))
        assert client2.set_calls == [] and client2.get_positions_calls == 0


@pytest.mark.asyncio
async def test_risk_adjust_leverage_net_posside_normalized_none():
    client = _LevClient([{"instId": "BTC-USDT-SWAP", "posSide": "net",
                          "pos": "10", "lever": "10", "mgnMode": "cross"}])
    await _pip(client)._on_risk_adjust_leverage(_alert("BTC-USDT-SWAP"))
    assert client.set_calls == [{
        "symbol": "BTC-USDT-SWAP", "leverage": 5, "pos_side": None, "mgn_mode": "cross",
    }]


@pytest.mark.asyncio
async def test_risk_adjust_leverage_none_receipt_and_exception_do_not_raise():
    positions = [{"instId": "JELLYJELLY-USDT-SWAP", "posSide": "short",
                  "pos": "-125", "lever": "10", "mgnMode": "cross"}]
    client = _LevClient(positions, result=None)
    await _pip(client)._on_risk_adjust_leverage(_alert("JELLYJELLY-USDT-SWAP"))
    assert len(client.set_calls) == 1  # 试图下发过（返回 None 只记 ERROR，不抛）

    client2 = _LevClient(positions, exc=RuntimeError("network"))
    await _pip(client2)._on_risk_adjust_leverage(_alert("JELLYJELLY-USDT-SWAP"))
    assert len(client2.set_calls) == 1
