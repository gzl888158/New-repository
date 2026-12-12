"""r171 D4：risk_gate 端到端单笔绝对名义帽。

背景：
- 现有单笔帽 = max(risk.max_single_order_usd 8, 权益 × max_single_order_ratio 0.4)。
  50U 权益下为 max(8, 20.1)≈20.1U，`0.4→0.12` 也只能压到 max(8, 6.4)=8U，
  无法形成 5–6U 的第二道锁。
- 本层新增 `risk.max_single_order_absolute_usd`（0/缺省=关闭），对开仓取 min 语义；
  平仓不受该帽约束，避免大额减仓被误拦。
"""
import inspect

from core.risk_gate import PreTradeRiskChecker


def _cfg(absolute=None):
    risk = {
        "max_single_order_usd": 8.0,
        "max_single_order_ratio": 0.4,
        "max_symbol_position_ratio": 0.3,
    }
    if absolute is not None:
        risk["max_single_order_absolute_usd"] = absolute
    return {
        "trading": {
            "max_total_leverage": 2.0,
            "daily_max_loss": 0.02,
            "min_balance": 5.0,
        },
        "risk": risk,
    }


def _checker(absolute=None, equity=50.3):
    checker = PreTradeRiskChecker(_cfg(absolute))
    checker.update_account(equity=equity, available_margin=100.0,
                           daily_pnl=0.0, daily_start_equity=equity)
    return checker


def _signal(notional, reduce_only=False, signal_type="open_long", leverage=2.0):
    return {
        "symbol": "XRP-USDT-SWAP",
        "quantity": notional,
        "price": 1.0,
        "leverage": leverage,
        "reduce_only": reduce_only,
        "signal_type": signal_type,
    }


def test_default_is_disabled_and_ratio_cap_still_applies():
    # 权益 50.3：比例帽 max(8, 20.12)=20.12；15U 应通过
    result = _checker().check(_signal(15.0))
    assert result.passed


def test_open_above_absolute_cap_is_rejected():
    result = _checker(absolute=6.0).check(_signal(7.0))
    assert not result.passed
    assert result.details["max_single_order"] == 6.0


def test_open_within_absolute_cap_passes():
    result = _checker(absolute=6.0).check(_signal(5.5))
    assert result.passed


def test_close_is_exempt_from_absolute_cap():
    # 平仓 15U > 绝对帽 6U，但不应被单笔帽拦
    result = _checker(absolute=6.0).check(
        _signal(15.0, reduce_only=True, signal_type="close")
    )
    assert result.passed


def test_absolute_cap_only_tightens_never_loosens():
    # 绝对帽 100U 比比例帽 20.12U 更松时，仍以 20.12U 为准
    result = _checker(absolute=100.0).check(_signal(25.0))
    assert not result.passed
    assert result.details["max_single_order"] == 20.12


def test_invalid_or_nonpositive_absolute_cap_is_disabled():
    for bad in ("bad", -5, 0, None):
        result = _checker(absolute=bad).check(_signal(15.0))
        assert result.passed, f"absolute={bad!r} 应视为关闭"


def test_check_reads_absolute_cap():
    source = inspect.getsource(PreTradeRiskChecker.check)
    assert "absolute_cap" in source
    assert "min(cap, absolute_cap)" in source
