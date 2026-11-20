"""第 43 轮 #202 减仓量纲族：交易所张数被当成币数喂给下单入口。

实盘口径（本轮由 `core/okx_client.py` 与 `execution/order_executor/*` 的读码确认）：

- `_parse_position().quantity`、WS `pos`、`PositionSnapshot.quantity` = **合约张数**；
- `OKXClient.place_order(quantity=)` 对非现货会 `coin_to_contracts`（:2171 除以 ctVal），
  即它期望的是**币数**；执行器的 `quantity_coins` 命名与 `_close_qty_guard` 的
  `contracts_to_coins` 裁剪都按这个契约写。

把张数直接递进去，下单量放大 1/ctVal（ETH-USDT-SWAP 10×、BTC-USDT-SWAP 100×），后果分两种：
带 `reduce_only` 时被交易所截断成**整仓平掉**（ratio 语义消失），不带时按 side 反推 posSide
**朝反方向开出等量新仓**。这正是 #153/#175/#136 那一族的最后一块。

全部使用假 `okx_client`：不触网、不写 `data/`。
"""
import asyncio
import functools
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from core.account_manager import AccountManager
from core.okx_client import OKXClient
from core.position_manager import PositionManager, PositionSide
from kernel.manual_override_scope import set_protected_symbols
from risk.black_swan_protection import BlackSwanProtection
from risk.correlation_risk import CorrelationRiskControl
from risk.global_risk import GlobalRiskControl

SYMBOL = "ETH-USDT-SWAP"
OTHER = "XRP-USDT-SWAP"
# ETH-USDT-SWAP 真实规格：ctVal=0.1 币/张，lotSz=0.1 张
INSTR = {"ctVal": "0.1", "lotSz": "0.1", "minSz": "0.1"}


@pytest.fixture(autouse=True)
def _clean_registry():
    set_protected_symbols(set())
    yield
    set_protected_symbols(set())


class DoorClient:
    """真实正门 + 记录用 place_order：量纲换算走生产实现，网络出口是假的。

    正门延迟到属性查找时才绑定生产实现：改前（HEAD）没有 `place_reduce_market`，
    类体绑定会让整份文件在收集期崩掉，本文件的数值/结构性反证就全被 import 错误吞了。
    用桩替它同样不行——那等于把被测对象桩掉（#191 的反面教训）。
    """

    def __init__(self, instrument=None):
        self.placed = []
        self._instrument = instrument if instrument is not None else dict(INSTR)

    def __getattr__(self, name):
        if name != "place_reduce_market":
            raise AttributeError(name)
        door = getattr(OKXClient, "place_reduce_market", None)
        assert door is not None, "#202 正门缺失：生产仍把张数直喂 place_order"
        return functools.partial(door, self)

    def get_instrument_info(self, symbol):
        return dict(self._instrument)

    def contracts_to_coins(self, symbol, contracts):
        return float(contracts) * float(self._instrument["ctVal"])

    def coin_to_contracts(self, symbol, coins):
        return float(coins) / float(self._instrument["ctVal"])

    def round_quantity_to_lot(self, symbol, quantity, round_up=False):
        return float(quantity)

    def place_order(self, **kwargs):
        self.placed.append(kwargs)
        return {"sCode": "0", "ordId": "123"}


def _last(call_log):
    assert call_log, "没有任何下单记录"
    return call_log[-1]


# ════════════════════════════════════════════════════════════════
# 1. 正门本体：张数 → 币数、夹到持仓上限、无仓/零目标回执
# ════════════════════════════════════════════════════════════════

def test_front_door_contracts_contracts_to_coins_for_partial_reduce():
    client = DoorClient()
    result = client.place_reduce_market(SYMBOL, "sell", position_contracts=8.0,
                                        target_contracts=1.6, leverage=3,
                                        clOrdId="okxqttest", reason="unit")
    assert not result.get("_failed"), result
    order = _last(client.placed)
    # 1.6 张 × 0.1 = 0.16 币；修复前这条链会把 1.6 直接当币数喂进去 → 下单 16 张
    assert order["quantity"] == pytest.approx(0.16), order
    assert order["reduce_only"] is True
    assert order["order_type"] == "market"
    assert order["clOrdId"] == "okxqttest"


def test_front_door_target_none_is_full_close():
    client = DoorClient()
    client.place_reduce_market(SYMBOL, "sell", position_contracts=8.0, leverage=3)
    order = _last(client.placed)
    assert order["quantity"] == pytest.approx(0.8), order


def test_front_door_refuses_oversize_without_touching_the_exchange():
    """目标张数 > 持仓张数＝量纲又错位：宁可不动单，也不许把反方向仓开出去。"""
    client = DoorClient()
    result = client.place_reduce_market(SYMBOL, "sell", position_contracts=8.0,
                                        target_contracts=80.0, leverage=3, reason="bug-replay")
    assert result.get("_failed") is True
    assert result.get("sCode") == "oversize_reduce", result
    assert client.placed == [], client.placed


def test_front_door_receipts_for_absent_position_and_zero_target():
    client = DoorClient()
    assert client.place_reduce_market(SYMBOL, "sell", position_contracts=0.0)["_failed"] is True
    assert client.place_reduce_market(SYMBOL, "sell", position_contracts=0.0)["sCode"] == "no_position"
    assert client.place_reduce_market(SYMBOL, "sell", position_contracts=8.0,
                                      target_contracts=0.0)["sCode"] == "zero_target"
    assert client.placed == [], client.placed


# ════════════════════════════════════════════════════════════════
# 2. global_risk：executor 信号与直发回退都必须按币数说话
# ════════════════════════════════════════════════════════════════

def _global_risk(position, executor=None):
    gr = object.__new__(GlobalRiskControl)
    gr.config = {"trading": {}, "risk": {}, "execution": {"idempotency_prefix": "okxqt"}}
    gr.okx_client = DoorClient()
    gr._order_executor = executor
    gr._is_manual_override = Mock(return_value=False)
    gr._account_manager = None
    return gr


def _position(symbol=SYMBOL, qty=8.0, side="long"):
    return SimpleNamespace(symbol=symbol, side=side, quantity=qty, mark_price=2600.0,
                           leverage=3, margin=0.7, avg_cost=2550.0)


def test_global_risk_reduce_signal_carries_coins_not_contracts():
    """ratio=0.2 的 8 张仓＝1.6 张＝0.16 币。旧写法把 1.6 当币数，会被执行器裁剪成 0.8 币＝全平。"""
    signals = []

    async def _handle(signal):
        signals.append(signal)

    executor = MagicMock()
    executor.handle_signal = AsyncMock(side_effect=_handle)
    gr = _global_risk(_position(), executor=executor)

    assert asyncio.run(gr._reduce_position(_position(), 0.2)) is True
    assert len(signals) == 1
    assert signals[0]["quantity"] == pytest.approx(0.16), signals[0]


def test_global_risk_fallback_reduce_uses_front_door_and_reflects_receipt():
    gr = _global_risk(_position(), executor=None)
    assert asyncio.run(gr._reduce_position(_position(), 0.2)) is True
    order = _last(gr.okx_client.placed)
    assert order["quantity"] == pytest.approx(0.16), order
    assert str(order["clOrdId"]).lower().startswith("okxqt"), order

    # 交易所拒单 ⇒ 不能报「已减仓」（缓解预算 #180 同族）
    gr2 = _global_risk(_position(), executor=None)
    gr2.okx_client.place_order = Mock(return_value={"_failed": True, "sCode": "51113", "sMsg": "x"})
    assert asyncio.run(gr2._reduce_position(_position(), 0.2)) is False


def test_global_risk_close_signal_carries_coins():
    signals = []

    async def _handle(signal):
        signals.append(signal)

    executor = MagicMock()
    executor.handle_signal = AsyncMock(side_effect=_handle)
    gr = _global_risk(_position(), executor=executor)

    asyncio.run(gr._close_position(_position(), ratio=0.5))
    assert signals[0]["quantity"] == pytest.approx(0.4), signals[0]
    assert signals[0]["signal_type"] == "reduce_position"


# ════════════════════════════════════════════════════════════════
# 3. correlation_risk：减仓比例语义
# ════════════════════════════════════════════════════════════════

def _corr_host(executor=None):
    crc = object.__new__(CorrelationRiskControl)
    crc.config = {"execution": {"idempotency_prefix": "okxqt"}}
    crc._threshold = 0.7
    crc._reduce_ratio = 0.3
    crc._min_margin = 0.0
    crc.order_executor = executor
    crc.okx_client = DoorClient()
    crc.alert_manager = None
    return crc


def _corr_pos(symbol=SYMBOL, qty=8.0):
    return SimpleNamespace(symbol=symbol, side="long", quantity=qty, margin=25.0,
                           leverage=3, mark_price=2600.0)


def test_correlation_reduce_signal_carries_coins():
    signals = []

    async def _handle(signal):
        signals.append(signal)

    executor = MagicMock()
    executor.handle_signal = AsyncMock(side_effect=_handle)
    crc = _corr_host(executor)

    asyncio.run(crc._reduce_high_corr_positions(
        [_corr_pos(SYMBOL), _corr_pos(OTHER)],
        {tuple(sorted([SYMBOL, OTHER])): 0.95}, total_equity=100.0))

    assert signals, "相关性减仓没有发出信号"
    assert signals[0]["quantity"] == pytest.approx(0.24), signals[0]  # 8 张 ×30% = 2.4 张 = 0.24 币


def test_correlation_reduce_counts_failure_as_not_reduced():
    """正门返回拒单回执时必须真的重试（修复前把回执当成功，一次就 break 并记 reduced）。"""
    crc = _corr_host(executor=None)
    crc.okx_client.place_order = Mock(return_value={"_failed": True, "sCode": "51113", "sMsg": "bad"})

    asyncio.run(crc._reduce_high_corr_positions(
        [_corr_pos(SYMBOL), _corr_pos(OTHER)],
        {tuple(sorted([SYMBOL, OTHER])): 0.95}, total_equity=100.0))

    calls = crc.okx_client.place_order.call_count
    assert calls == 6, f"每个 symbol 应重试 3 次，实得 {calls}"


# ════════════════════════════════════════════════════════════════
# 4. 回撤逐档减仓：张数正门 + 回执判成败
# ════════════════════════════════════════════════════════════════

def _pm_host(positions, place_reduce_result=None):
    pm = object.__new__(PositionManager)
    pm.config = {"execution": {"idempotency_prefix": "okxqt"}}
    pm._positions = positions
    pm._emergency_reduce = False
    pm._emergency_reason = ""
    pm._drawdown_reduce_pct = 0.5
    pm._drawdown_residual_floor_usd = 1.0
    pm._exchange_api_timeout = 5.0
    pm._okx_client = DoorClient()
    if place_reduce_result is not None:
        pm._okx_client.place_order = Mock(return_value=place_reduce_result)
    pm._notify_risk_event = Mock()
    pm._save_state = Mock()
    pm._account_risk = MagicMock()
    return pm


def _snapshot(symbol=SYMBOL, qty=8.0, pnl=-10.0):
    return SimpleNamespace(symbol=symbol, side=PositionSide.LONG, quantity=qty,
                           mark_price=2600.0, leverage=3, unrealized_pnl=pnl,
                           strategy_name="ema_trend")


def test_drawdown_ladder_orders_coins_with_own_prefix():
    pos = _snapshot()
    pm = _pm_host({f"{SYMBOL}:long": pos})

    asyncio.run(pm._trigger_drawdown_reduce(0.13))

    order = _last(pm._okx_client.placed)
    # 8 张 ×50% = 4 张 = 0.4 币；修复前这里是 4.0「币」＝40 张＝5 倍仓
    assert order["quantity"] == pytest.approx(0.4), order
    assert order["reduce_only"] is True
    assert str(order["clOrdId"]).lower().startswith("okxqt"), order


def test_drawdown_ladder_does_not_report_success_on_refused_order():
    pos = _snapshot()
    pm = _pm_host({f"{SYMBOL}:long": pos},
                  place_reduce_result={"_failed": True, "sCode": "51113", "sMsg": "x"})

    asyncio.run(pm._trigger_drawdown_reduce(0.13))

    pm._notify_risk_event.assert_not_called()


# ════════════════════════════════════════════════════════════════
# 5. 黑天鹅批量全平：单体里不得出现二次换算（#202-b）
# ════════════════════════════════════════════════════════════════

def test_black_swan_batch_body_uses_exchange_contracts():
    bsp = object.__new__(BlackSwanProtection)
    bsp.config = {"risk": {"black_swan": {}}}
    bsp.order_executor = None
    bsp.okx_client = MagicMock()
    bsp.okx_client.get_positions = Mock(return_value=[
        {"instId": SYMBOL, "posSide": "long", "pos": "8"}])
    # 真实的 1/ctVal 换算：修复前会先除一次再把结果当张数发出（8 → 80 张）
    bsp.okx_client.coin_to_contracts = Mock(side_effect=lambda s, q: q / 0.1)
    bsp.okx_client.round_quantity_to_lot = Mock(side_effect=lambda s, q, round_up=True: float(q))
    bsp.okx_client.place_batch_orders = Mock(return_value=[{"sCode": "0"}])

    asyncio.run(bsp._direct_close_all())

    bodies = bsp.okx_client.place_batch_orders.call_args.args[0]
    assert bodies[0]["sz"] == "8.0", bodies
    bsp.okx_client.coin_to_contracts.assert_not_called()


# ════════════════════════════════════════════════════════════════
# 6. 账户级站点结构性收口：这些函数不许再直喂 place_order
# ════════════════════════════════════════════════════════════════

# (类, 函数名) —— 本轮迁完的减仓/全平出口，必须走正门且不再直连 place_order
_FRONT_DOOR_SITES = [
    (AccountManager, "_reduce_exposure"),
    (AccountManager, "_reduce_strategy_margin"),
    (GlobalRiskControl, "_reduce_position"),
    (GlobalRiskControl, "_close_position"),
    (CorrelationRiskControl, "_reduce_high_corr_positions"),
    (PositionManager, "_trigger_drawdown_reduce"),
]


@pytest.mark.parametrize("cls,name", _FRONT_DOOR_SITES)
def test_account_level_reduce_sites_use_the_front_door(cls, name):
    src = inspect.getsource(getattr(cls, name))
    assert "place_reduce_market" in src, f"{cls.__name__}.{name} 没有走 #202 正门"
    assert ".place_order" not in src, f"{cls.__name__}.{name} 仍直连 place_order：量纲必须由正门统一"


def test_black_swan_batch_site_has_no_second_conversion():
    """#202-b：批量全平自己拼订单体，`pos` 已是张数，不能再 coin_to_contracts。"""
    src = inspect.getsource(BlackSwanProtection._direct_close_all)
    # 只禁「调用」形态：解释这条禁令的注释里必然出现该方法名。
    assert "coin_to_contracts(" not in src, src
