"""#409 签字件：资金基数口径（totalEq）＋策略帽必须在信号阶段约束最终数量。

实盘因果（2026-11-26 12:07–12:08）：
  策略 `_trigger_grid_order` 把 ETH-USDT 买单压到 0.82 USDT（USDT 现金腿 eq 5.1533 × 0.95 × 1/6）；
  `signal_processor` 的统一仓位提供者把数量覆盖成 4.18→6.41；执行器再判 6.41 ≥ 5.0 放行。
  策略帽在现货信号路径上是名义值，不是闸门。

签字口径：
  ① 资金基数＝账户总权益 totalEq（USDT 现金腿只作回退，可买性仍由 _get_available_usdt_balance 把关）；
  ② 策略帽随信号携带（max_notional_usdt），统一仓位之后仍须被它钳制；
  ③ 帽 < 执行器同一把尺的最小名义额 ⇒ 写 INIT 之前拒绝，落
     execution_gate/strategy_cap_below_min_notional（#395：不让注定被拒的单烧订单槽）。
另含 #412：敞口循环对「正在查的币已在 _active_positions」时引用未定义的 ref_price
（NameError 会把整次下单尝试打断）。
"""
import asyncio
from types import SimpleNamespace

import pytest

import strategies.spot_grid_capital as sgc_mod
from core.models import Signal
from services.signal_processor import SignalProcessor
from services.signal_sizing_gate import enforce_strategy_cap
from strategies.spot_grid_strategy import SpotGridStrategy

ACCOUNT = {
    "totalEq": "29.1118",
    "details": [
        {"ccy": "USDT", "eq": "5.1533"},
        {"ccy": "ETH", "eq": "0.01"},
    ],
}

BASE_SIGNAL = {
    "symbol": "ETH-USDT",
    "strategy_name": "spot_grid",
    "signal_type": "spot_grid_trade",
    "direction": "buy",
    "price": 1701.74,
    "quantity": 0.0005,
}


class _Okx:
    def get_account_info(self):
        return ACCOUNT


# ─────────────────────────── ① 资金基数口径 ───────────────────────────


def _capital_strategy():
    s = object.__new__(SpotGridStrategy)
    s.okx_client = _Okx()
    s._capital_cache_value = 0.0
    s._capital_cache_ts = 0.0
    s._capital_cache_ttl = 30.0
    return s


def test_effective_capital_uses_total_eq_not_cash_leg():
    """实盘同参：totalEq 29.1118（现金腿仅 5.1533）⇒ 基数取 29.1118。"""
    assert _capital_strategy()._get_effective_capital() == pytest.approx(29.1118)


def test_effective_capital_falls_back_to_usdt_when_total_missing():
    s = _capital_strategy()
    s.okx_client = type("X", (), {
        "get_account_info": lambda self: {"details": [{"ccy": "USDT", "eq": "5.1533"}]},
    })()
    assert s._get_effective_capital() == pytest.approx(5.1533)


def test_effective_capital_fail_closed_on_empty():
    s = _capital_strategy()
    s.okx_client = type("X", (), {"get_account_info": lambda self: {}})()
    assert s._get_effective_capital() == 0.0


# ─────────────────────────── ② 信号携带策略帽 ───────────────────────────


def test_signal_carries_strategy_cap_field():
    sig = Signal(
        symbol="ETH-USDT", strategy_name="spot_grid", signal_type="spot_grid_trade",
        direction="buy", price=1701.74, quantity=0.0005, leverage=1,
        max_notional_usdt=4.61,
    )
    assert sig.max_notional_usdt == pytest.approx(4.61)


def test_direct_handler_copies_strategy_cap():
    """dataclass→dict 白名单不得吞掉新字段（#409-B 接线点）。"""
    captured = []

    async def _rec(sd):
        captured.append(sd)
        return True

    sp = object.__new__(SignalProcessor)
    sp._process_signal = _rec
    sp.setup_signal_routing([])
    sig = Signal(
        symbol="ETH-USDT", strategy_name="spot_grid", signal_type="spot_grid_trade",
        direction="buy", price=1701.74, quantity=0.0005, leverage=1,
        max_notional_usdt=4.61,
    )
    assert asyncio.run(sp._signal_callback(sig)) is True
    assert captured and captured[0]["max_notional_usdt"] == pytest.approx(4.61)


# ─────────────────────────── ③ 信号阶段执行策略帽 ───────────────────────────


class _Exec:
    def __init__(self, ruler=5.0, fail=False):
        self._ruler = ruler
        self._fail = fail

    def _get_min_notional(self, symbol, price, strategy_name=""):
        if self._fail:
            raise RuntimeError("ruler down")
        return self._ruler


@pytest.fixture(autouse=True)
def _no_flow_stats(monkeypatch):
    # 观测设施旁路：单测不得在实盘 data/ 落任何文件
    monkeypatch.setattr("kernel.signal_flow_stats.record_signal_flow_event",
                        lambda *a, **k: None)


def _processor(ruler=5.0, fail=False):
    sp = object.__new__(SignalProcessor)
    sp._order_executor = _Exec(ruler, fail)
    sp._dead_letters = []
    sp._max_dead_letters = 100
    sp._event_bus = None
    return sp


def test_cap_below_min_notional_rejects_before_order():
    """实盘同参：帽 0.82/4.61 < 最小名义额 5.0 ⇒ 拒单并落 execution_gate 码。"""
    for cap in (0.82, 4.61):
        sp = _processor()
        sd = dict(BASE_SIGNAL, max_notional_usdt=cap)
        assert asyncio.run(enforce_strategy_cap(sd, executor=sp._order_executor, reject=sp._push_dead_letter)) is False
        assert sp._dead_letters, "拒单必须进死信队列"
        assert "strategy_cap_below_min_notional" in sp._dead_letters[-1]["reject_reason"]


def test_cap_above_min_allows_and_clamps_quantity():
    sp = _processor()
    sd = dict(BASE_SIGNAL, quantity=0.005, max_notional_usdt=6.0)
    assert asyncio.run(enforce_strategy_cap(sd, executor=sp._order_executor, reject=sp._push_dead_letter)) is True
    assert sd["quantity"] * sd["price"] <= 6.0 + 1e-6
    assert not sp._dead_letters


def test_no_cap_keeps_legacy_behavior():
    sp = _processor()
    sd = dict(BASE_SIGNAL, quantity=0.005)
    before = sd["quantity"]
    assert asyncio.run(enforce_strategy_cap(sd, executor=sp._order_executor, reject=sp._push_dead_letter)) is True
    assert sd["quantity"] == before


def test_ruler_failure_fail_open_but_clamp_still_applies():
    sp = _processor(fail=True)
    sd = dict(BASE_SIGNAL, quantity=0.005, max_notional_usdt=6.0)
    assert asyncio.run(enforce_strategy_cap(sd, executor=sp._order_executor, reject=sp._push_dead_letter)) is True
    assert sd["quantity"] * sd["price"] <= 6.0 + 1e-6


# ─────────────────────── 策略侧接线（含 #412 ref_price） ───────────────────────


class _OkxStrategy(_Okx):
    async def get_ticker_async(self, symbol):
        return {"last": "1701.74"}

    async def get_instrument_info_async(self, symbol):
        return {"lotSz": "0.0001"}

    async def get_spot_balance(self, ccy):
        return {"available": "100.0"}


def _strategy(monkeypatch, active_positions=None):
    async def _dust(client, symbol, qty, price):
        return qty * price

    monkeypatch.setattr(sgc_mod, "dust_adjusted_exposure", _dust)

    s = object.__new__(SpotGridStrategy)
    s.config = {
        "trading": {"trading_capital_ratio": 0.95},
        "currencies": {
            "tier1_symbols": ["ETH"],
            "tier2_symbols": [],
            "tier3_symbols": [],
            "tier1_settings": {"position_limit": 1.0},
            "tier2_settings": {"position_limit": 1.0},
            "tier3_settings": {"position_limit": 1.0},
        },
        "strategies": {"spot_grid": {"max_order_usdt": 8.0}},
    }
    s.okx_client = _OkxStrategy()
    s._adaptive_controller = None
    s._active_positions = active_positions or {}
    s._entry_price_cache = {}
    s._reconciled_symbols = set()
    s._signal_callback = None
    s._capital_cache_value = 0.0
    s._capital_cache_ts = 0.0
    s._capital_cache_ttl = 30.0

    s._validate_symbol = lambda sym: True
    s._validate_direction = lambda d: True
    s._validate_price = lambda p: True
    s._get_allocation = lambda symbol=None: 1.0 / 6.0
    s._increment_metric = lambda *a, **k: None
    s._record_metric = lambda *a, **k: None
    s._log_throttled = lambda *a, **k: None

    async def _trend(symbol, side):
        return SimpleNamespace(allow_new_entry=True, core_ratio=0.0, sellable_ratio=0.0,
                               mode=SimpleNamespace(value="neutral"), trend_score=0.0)

    async def _holdings(symbol):
        return 0.0

    async def _avail():
        return 100.0

    async def _qprec(symbol):
        return 4

    s._grid_trend_decision = _trend
    s._get_current_holdings = _holdings
    s._get_available_usdt_balance = _avail
    s._get_quantity_precision = _qprec
    return s


def test_buy_signal_carries_remaining_strategy_cap(monkeypatch):
    """实盘同参：totalEq 29.1118 × 0.95 × 1/6 = 4.61 ⇒ 信号必须携带该帽。"""
    s = _strategy(monkeypatch)
    captured = []

    async def _cb(sig):
        captured.append(sig)

    s._signal_callback = _cb
    asyncio.run(s._trigger_grid_order("ETH-USDT", "buy", 1701.74, 1))

    assert captured, "策略帽允许时必须发出信号"
    assert captured[0].max_notional_usdt == pytest.approx(4.61, rel=1e-3)
    assert captured[0].quantity * captured[0].price <= captured[0].max_notional_usdt + 1e-6


def test_exposure_loop_handles_queried_symbol_already_held(monkeypatch):
    """#412：正在查的币已在 _active_positions 时不得因 ref_price 未定义抛 NameError。"""
    s = _strategy(monkeypatch, active_positions={
        "ETH-USDT": {"quantity": 0.01, "avg_price": 1700.0},
    })
    captured = []

    async def _cb(sig):
        captured.append(sig)

    s._signal_callback = _cb
    asyncio.run(s._trigger_grid_order("ETH-USDT", "buy", 1701.74, 1))

    # 持仓市值 17.02 > 策略帽 4.61 ⇒ 应被 skip：既不发信号，也不抛异常
    assert captured == []