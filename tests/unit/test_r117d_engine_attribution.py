"""r117d（#503/#504）：引擎归属权益必须「同一账户 tick、同一本台账」计算。

背景（12-05 18:02–18:11 失败观察窗）：
- r117c 的 engine_equity 用 5s 持仓环的 foreign_upl 搭配 30s 的 raw/ring，
  跟单快速重估时拼出幻影 577→545→576，1% 时亏门与 rapid_drawdown 被击穿；
- data/position_state.json 被 sync_from_exchange 收编的跟单仓（strategy_name
  空串）使 is_foreign_position/classify_fill 把跟单仓当引擎自己的仓；
- 白名单重保护滞后 32s 的窗口里，position_manager 回撤减仓对跟单 ETH 市价
  减仓 25.06 张（−1.85 USDT）。

本文件钉死的契约：
1. EngineBookReader 只认有策略归属的台账条目（NON_ENGINE_STRATEGIES 全跳过）。
2. AccountManager 在 _update_account_status 同一同步段写
   _foreign_unrealized_pnl/_engine_equity/_equity_tick，并给 EquityMonitor
   喂引擎口径（调整量恒 0）。
3. GlobalRisk._check_account_risk 优先用 am 快照（am_engine − ext 已实现），
   断路器调整量 = raw − am_engine + ext；am 快照不可用才回退旧口径。
4. 风控下单原语对「只由框架外持有的品种」跳过（skipped:foreign_position）。
5. position_manager 回撤减仓跳过无策略归属持仓。
6. Builder 把 engine_book_symbols 注入 AccountManager（同源台账）。
"""
import ast
import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.account_manager import AccountManager
from kernel.external_trade_flow import EngineBookReader, NON_ENGINE_STRATEGIES
from kernel.manual_override_scope import set_protected_symbols
from kernel.models import AccountInfo

ROOT = Path(__file__).resolve().parents[2]
GLOBAL_RISK_PATH = ROOT / "risk" / "global_risk.py"
POSITION_MANAGER_PATH = ROOT / "core" / "position_manager.py"
CONFIG_BUILDER_PATH = ROOT / "orchestration" / "scheduler" / "_config_builder.py"


def _function_source(path, name):
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(src, node) or ""
    raise AssertionError(f"{path}:{name} not found")


# ── 1. 台账过滤：无策略归属的条目不是引擎仓 ───────────────────────────

def test_engine_book_reader_skips_all_unattributed_strategies(tmp_path):
    p = tmp_path / "position_state.json"
    positions = {}
    for i, strategy in enumerate(sorted(NON_ENGINE_STRATEGIES)):
        positions[f"X{i}-USDT-SWAP_short"] = {
            "symbol": f"X{i}-USDT-SWAP", "status": "active",
            "strategy_name": strategy,
        }
    positions["BTC-USDT-SWAP_long"] = {
        "symbol": "BTC-USDT-SWAP", "status": "active", "strategy_name": "grid"}
    p.write_text(__import__("json").dumps({"positions": positions}), encoding="utf-8")
    assert EngineBookReader(str(p), ttl=0.0).symbols() == {"BTC-USDT-SWAP"}


# ── 2. AccountManager：同一 tick 的 foreign/engine 快照 ────────────────

_PAYLOAD = {
    "totalEq": "568.58",
    "details": [{
        "ccy": "USDT", "eq": "568.58", "availBal": "500.00", "upl": "-11.0",
        "availEq": "500.00", "frozenBal": "0",
        "smtSyncEq": "73.63", "spotCopyTradingEq": "0",
    }],
}


class _FakeMonitor:
    def __init__(self):
        self.adjustments = []
        self.feeds = []

    def set_equity_adjustment(self, value):
        self.adjustments.append(float(value))

    def feed(self, **kwargs):
        self.feeds.append(kwargs)
        return None


def _pos(symbol, side, qty, upl, margin=50.0, mark=100.0):
    return SimpleNamespace(symbol=symbol, side=side, quantity=qty,
                           unrealized_pnl=upl, margin=margin,
                           mark_price=mark, leverage=3)


def _build_am(positions, book, payload=_PAYLOAD):
    config = {
        "trading": {"total_capital": 100.0, "trading_capital_ratio": 0.8,
                    "max_total_leverage": 3, "grid_allocation": 0.3,
                    "trend_allocation": 0.3, "scalping_allocation": 0.2,
                    "arbitrage_allocation": 0.2},
        "execution": {"exchange_api_timeout": 1.0},
        "strategies": {},
        "currencies": {},
    }
    parsed_positions = {p["symbol"]: _pos(**p) for p in positions}
    client = SimpleNamespace(
        get_account_info_async=AsyncMock(return_value=payload),
        get_positions_async=AsyncMock(return_value=positions),
        _parse_account_info=MagicMock(return_value=AccountInfo(
            total_equity=568.58, available_balance=500.0, used_margin=68.58,
            unrealized_pnl=-11.0, margin_rate=0.12, timestamp=datetime.now())),
        _parse_position=MagicMock(side_effect=lambda d: parsed_positions[d["symbol"]]),
    )
    monitor = _FakeMonitor()
    am = AccountManager(config, client, MagicMock(), equity_monitor=monitor)
    am.set_engine_book_provider(lambda: book)
    am._external_flow_tracker.poll = AsyncMock(return_value=None)
    return am, monitor


@pytest.mark.asyncio
async def test_account_tick_computes_engine_equity_in_same_segment():
    # 引擎仓 BTC（在台账），跟单仓 ETH（不在台账，upl −10）
    am, monitor = _build_am(
        positions=[
            {"symbol": "BTC-USDT-SWAP", "side": "long", "qty": 1.0, "upl": -1.0},
            {"symbol": "ETH-USDT-SWAP", "side": "short", "qty": 68.16, "upl": -10.0},
        ],
        book={"BTC-USDT-SWAP"},
    )
    await am._update_account_status()

    assert am.get_equity_tick() == 1
    assert am.get_foreign_unrealized_pnl() == pytest.approx(-10.0)
    # 568.58 − 73.63(ring) − (−10)(foreign) = 504.95
    assert am.get_engine_equity() == pytest.approx(504.95)
    # EquityMonitor 吃引擎口径，调整量归零（旧减法退役）
    assert monitor.adjustments[-1] == pytest.approx(0.0)
    assert monitor.feeds[-1]["equity"] == pytest.approx(504.95)
    # upl 也是引擎口径：−11 − (−10) = −1
    assert monitor.feeds[-1]["upl"] == pytest.approx(-1.0)

    await am._update_account_status()
    assert am.get_equity_tick() == 2


@pytest.mark.asyncio
async def test_account_tick_treats_whitelisted_active_position_as_foreign():
    """白名单是第二判据：即便台账里被收编，白名单持仓的 upl 仍算框架外。"""
    set_protected_symbols({"ETH-USDT-SWAP"})
    try:
        am, _ = _build_am(
            positions=[
                {"symbol": "ETH-USDT-SWAP", "side": "short", "qty": 68.16, "upl": -10.0},
            ],
            book={"BTC-USDT-SWAP", "ETH-USDT-SWAP"},
        )
        await am._update_account_status()
        assert am.get_foreign_unrealized_pnl() == pytest.approx(-10.0)
        assert am.get_engine_equity() == pytest.approx(504.95)
    finally:
        set_protected_symbols(set())


# ── 3. GlobalRisk：优先用账户 tick 快照，回退旧口径 ────────────────────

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


class _AMSnapshot:
    """带 r117d 快照接口的 AccountManager 桩。"""

    def __init__(self, equity, engine, foreign, ring=73.63):
        self._equity = equity
        self._engine = engine
        self._foreign = foreign
        self._ring = ring

    def get_total_equity(self):
        return self._equity

    def get_total_unrealized_pnl(self):
        return -11.0

    def is_equity_verified(self):
        return True

    def get_ringfenced_strategy_equity(self):
        return self._ring

    def get_engine_equity(self):
        return self._engine

    def get_foreign_unrealized_pnl(self):
        return self._foreign


def _make_gr(tmp_path, am, engine_baseline):
    from risk.global_risk import GlobalRiskControl

    gr = GlobalRiskControl(_gr_config(tmp_path), MagicMock(), MagicMock(), MagicMock())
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
    gr._last_weekly_reset_isoweek = now.isocalendar()[1]
    gr._is_paused = False
    return gr


@pytest.mark.asyncio
async def test_global_risk_prefers_account_tick_engine_equity(tmp_path):
    am = _AMSnapshot(equity=568.58, engine=504.95, foreign=-10.0)
    gr = _make_gr(tmp_path, am, engine_baseline=504.95)
    monitor = _FakeMonitor()
    gr._equity_monitor = monitor

    await gr._check_account_risk()

    assert gr._engine_equity == pytest.approx(504.95)
    assert gr._foreign_upl_source == "account_tick"
    assert gr._foreign_unrealized_pnl == pytest.approx(-10.0)
    assert gr._engine_peak_equity == pytest.approx(504.95)
    # 断路器调整量 = raw − am_engine + ext(=0) = 63.63
    assert gr._circuit_breakers._equity_adjustment == pytest.approx(63.63)
    # engine 模式：监视器不再叠加减法
    assert monitor.adjustments[-1] == pytest.approx(0.0)
    # 原始权益仍按 raw 记录（导出/排障口径不变）
    assert gr._current_equity == pytest.approx(568.58)
    assert gr._daily_pnl == pytest.approx(0.0)


class _AMOldOnly:
    """r117d 之前的接口面：没有 engine/foreign 快照 getter。"""

    def get_total_equity(self):
        return 10000.0

    def get_total_unrealized_pnl(self):
        return -200.0

    def is_equity_verified(self):
        return True

    def get_ringfenced_strategy_equity(self):
        return 0.0


@pytest.mark.asyncio
async def test_global_risk_falls_back_to_loop_foreign_when_tick_missing(tmp_path):
    gr = _make_gr(tmp_path, _AMOldOnly(), engine_baseline=10200.0)
    gr._foreign_unrealized_pnl = -200.0
    monitor = _FakeMonitor()
    gr._equity_monitor = monitor

    await gr._check_account_risk()

    assert gr._foreign_upl_source == "position_loop"
    assert gr._engine_equity == pytest.approx(10200.0)
    assert gr._circuit_breakers._equity_adjustment == pytest.approx(-200.0)
    assert monitor.adjustments[-1] == pytest.approx(-200.0)


# ── 4. 下单原语：框架外品种一律跳过 ───────────────────────────────────

def test_foreign_symbol_predicate_and_primitive_guards(tmp_path):
    from risk.global_risk import GlobalRiskControl

    p = tmp_path / "position_state.json"
    p.write_text(__import__("json").dumps({"positions": {
        "BTC-USDT-SWAP_long": {"symbol": "BTC-USDT-SWAP", "status": "active",
                               "strategy_name": "grid"},
        "ETH-USDT-SWAP_short": {"symbol": "ETH-USDT-SWAP", "status": "active",
                                "strategy_name": ""},
    }}), encoding="utf-8")
    gr = GlobalRiskControl.__new__(GlobalRiskControl)
    gr._engine_book = EngineBookReader(str(p), ttl=0.0)
    gr._external_pnl_exclusion_enabled = True

    set_protected_symbols(set())
    assert gr._is_foreign_symbol("ETH-USDT-SWAP") is True   # 收编残影 ⇒ 框架外
    assert gr._is_foreign_symbol("BTC-USDT-SWAP") is False  # 有归属 ⇒ 引擎
    assert gr._is_foreign_symbol("XRP-USDT-SWAP") is True   # 台账里根本没有

    # 台账不可读 ⇒ fail-safe 不新增跳过类别
    gr._engine_book = EngineBookReader(str(tmp_path / "missing.json"), ttl=0.0)
    assert gr._is_foreign_symbol("ETH-USDT-SWAP") is False

    for name in ("_close_position", "_reduce_position"):
        body = _function_source(GLOBAL_RISK_PATH, name)
        assert "skipped:foreign_position" in body


# ── 5. position_manager 回撤减仓：无归属持仓不下单 ────────────────────

@pytest.mark.asyncio
async def test_drawdown_reduce_skips_unattributed_positions():
    from core.position_manager import PositionManager, PositionSide

    pm = PositionManager.__new__(PositionManager)
    pm._emergency_reduce = False
    pm._drawdown_reduce_pct = 0.2
    pm._drawdown_residual_floor_usd = 5.0
    pm._exchange_api_timeout = 1.0
    pm._okx_client = MagicMock()
    pm._notify_risk_event = MagicMock()
    pm.config = {}
    fake = SimpleNamespace(symbol="ETH-USDT-SWAP", side=PositionSide.SHORT,
                           strategy_name="", quantity=68.16,
                           unrealized_pnl=-70.0, mark_price=1400.0, leverage=3)
    pm._positions = {"ETH-USDT-SWAP_short": fake}

    await pm._trigger_drawdown_reduce(0.06)

    pm._okx_client.place_reduce_market.assert_not_called()
    assert pm._emergency_reduce is False


# ── 6. Builder 接线门禁 ──────────────────────────────────────────────

def test_config_builder_wires_engine_book_provider():
    src = open(CONFIG_BUILDER_PATH, encoding="utf-8").read()
    assert ("set_engine_book_provider(self.global_risk.engine_book_symbols)"
            in src)
