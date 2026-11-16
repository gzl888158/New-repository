"""P0 #96：GlobalRiskControl 对「手动开单白名单」持仓的归属豁免。

2026-11-16 实盘事故：引擎重启后 90 秒内，`_check_position_risk` 的亏损减仓分支
每 30 秒对用户手动开的 AZTEC-USDT-SWAP 多单发一次 50% 减仓，把 527 张合约吃到 503 张。
根因是 manual_override 白名单只同步给了 risk_gate(L3)/reconciliation/AGI，
`risk/global_risk.py` 的 `_close_position`/`_reduce_position` 两条下单原语完全不查归属。

**How to apply**：豁免加在下单原语（唯一收口），而不是加在各调用分支——
新增调用点不可能"忘记"检查。断言用 call_count==0，只 mock 不真下单。
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from kernel.models import Position
from kernel.manual_override_scope import set_protected_symbols
from risk.global_risk import GlobalRiskControl

SYMBOL = "AZTEC-USDT-SWAP"
OTHER = "ETH-USDT-SWAP"


@pytest.fixture(autouse=True)
def _clean_registry():
    """豁免表是进程级单例：每条用例前后都清空，避免互相污染。"""
    set_protected_symbols(set())
    yield
    set_protected_symbols(set())


def _config():
    return {
        "trading": {
            "max_drawdown": 0.25,
            "daily_max_loss": 0.03,
            "hourly_max_loss": 0.02,
            "weekly_max_loss": 0.06,
            "max_consecutive_losses": 5,
        },
        "risk": {
            "margin_call_threshold": 0.8,
            "margin_warning_threshold": 0.6,
            "position_loss_threshold": 0.5,
            "full_close_threshold": 0.8,
            "circuit_breakers": {
                "btc_movement_threshold": 0.08,
                "btc_movement_window": 300,
                "liquidation_volume_threshold": 100,
                "liquidation_window": 300,
                "api_timeout": 30,
                "network_timeout": 30,
            },
        },
        "sqlite": {"db_path": ":memory:"},
    }


def _position(symbol=SYMBOL, upl=-9.0, margin=10.0, qty=503.0):
    return Position(
        symbol=symbol, side="long", quantity=qty, avg_cost=0.0101, mark_price=0.00999,
        unrealized_pnl=upl, margin=margin, leverage=10, maintenance_margin_rate=0.005,
        notional_usd=500.0, liquidation_price=0.0,
    )


def _grc(positions, executor=None):
    okx = MagicMock()
    okx.get_positions.return_value = [{"instId": p.symbol} for p in positions]
    okx._parse_position.side_effect = lambda raw: next(
        p for p in positions if p.symbol == raw["instId"]
    )
    okx.get_account_info.return_value = {"totalEq": "200"}
    okx.place_order.return_value = {"sCode": "0"}
    grc = GlobalRiskControl(_config(), redis_cache=MagicMock(), okx_client=okx)
    if executor is not None:
        grc.set_order_executor(executor)
    return grc


def test_whitelisted_symbol_is_never_reduced():
    grc = _grc([_position()])
    grc.set_manual_override_symbols({SYMBOL})

    async def _run():
        await grc._reduce_position(_position(), 0.5)

    asyncio.run(_run())
    assert grc.okx_client.place_order.call_count == 0


def test_whitelisted_symbol_is_never_closed():
    grc = _grc([_position()])
    grc.set_manual_override_symbols({SYMBOL})

    async def _run():
        await grc._close_position(_position(), ratio=1.0)

    asyncio.run(_run())
    assert grc.okx_client.place_order.call_count == 0


def test_position_loss_branch_skips_whitelisted_but_still_reduces_others():
    """完整复现事故路径：L3 亏损检查遍历交易所持仓，白名单币种零动作，其他币种照常减仓。"""
    executor = MagicMock()
    executor.handle_signal = AsyncMock()
    grc = _grc([_position(), _position(symbol=OTHER)], executor=executor)
    grc.set_manual_override_symbols({SYMBOL})

    asyncio.run(grc._check_position_risk())

    symbols = [c.args[0]["symbol"] for c in executor.handle_signal.call_args_list]
    assert SYMBOL not in symbols
    assert OTHER in symbols


def test_no_guard_when_whitelist_empty():
    """白名单为空时不得改变原有风控行为（豁免只针对显式登记的手动仓）。"""
    executor = MagicMock()
    executor.handle_signal = AsyncMock()
    grc = _grc([_position()], executor=executor)
    grc.set_manual_override_symbols(set())

    asyncio.run(grc._check_position_risk())

    assert executor.handle_signal.call_count > 0


def test_force_liquidation_skips_whitelisted():
    """极端回撤全平也不得吞掉用户手动仓（归属优先于自动清理）。"""
    executor = MagicMock()
    executor.handle_signal = AsyncMock()
    grc = _grc([_position(), _position(symbol=OTHER)], executor=executor)
    grc.set_manual_override_symbols({SYMBOL})

    async def _run():
        await grc._force_liquidation()

    asyncio.run(_run())
    symbols = [c.args[0]["symbol"] for c in executor.handle_signal.call_args_list]
    assert SYMBOL not in symbols
    assert OTHER in symbols
