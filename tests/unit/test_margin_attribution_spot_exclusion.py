"""#134+#116 协调修复：现货排除 + 外部残差。

#134：现货名义（SUI 9.0864）是权益不是保证金，不得计入 strategy_used_margin。
#116 D4：外部保证金改从残差算（used − strategy_used），不再依赖 P7-4 造的 placeholder 行。

改前必红：现货被计入 strategy_used ⇒ delta 超容差 fail-closed；修复后现货排除、外部残差、
delta=0 且 managed>used 的毛超额仍被检出。
"""
import pytest

from risk.margin_attribution import split_margin_attribution


def _spot(symbol="SUI-USDT", margin=9.0864):
    return {"symbol": symbol, "side": "long", "strategy_name": "spot_grid",
            "quantity": 12.62, "margin": margin, "filled_price": 0.72}


def _swap(symbol="ETH-USDT-SWAP", margin=3.24):
    return {"symbol": symbol, "side": "short", "strategy_name": "ema_trend",
            "quantity": 0.008, "margin": margin, "filled_price": 1801.71}


def _placeholder(symbol="XRP-USDT-SWAP", margin=14.47):
    return {"symbol": symbol, "side": "long", "strategy_name": "sync",
            "quantity": 154.0, "margin": margin, "filled_price": None}


def test_spot_excluded_and_external_from_placeholder():
    # SUI 现货（排除）＋ ETH swap（策略）＋ XRP sync 占位（框架外，计入外部桶）
    records = [_spot(), _swap(), _placeholder()]
    split = split_margin_attribution(records, 17.71)
    assert split.strategy_used_margin == pytest.approx(3.24)          # 现货不再计入
    assert split.framework_external_margin == pytest.approx(14.47)    # sync 占位行计入外部
    assert split.delta == pytest.approx(0.0)
    assert split.ok is True


def test_spot_excluded_alone_leaves_gap_if_no_placeholder():
    # 无占位行时，外部桶为 0，delta 反映真实缺口（现货排除只解决现货误计，不掩盖外部缺口）
    split = split_margin_attribution([_spot(), _swap()], 17.71)
    assert split.strategy_used_margin == pytest.approx(3.24)
    assert split.framework_external_margin == 0.0
    assert split.delta == pytest.approx(3.24 - 17.71)
    assert split.ok is False


def test_managed_over_report_still_caught():
    # strategy_used > used（毛超额）⇒ 残差被 clamp 到 0，delta>0 仍检出
    split = split_margin_attribution([_swap(margin=20.0)], 3.24)
    assert split.strategy_used_margin == pytest.approx(20.0)
    assert split.framework_external_margin == pytest.approx(0.0)
    assert split.delta == pytest.approx(16.76)
    assert split.ok is False


def test_unfilled_never_enters_any_bucket():
    split = split_margin_attribution([{**_spot(), "filled_price": None}], 0.0)
    assert split.strategy_used_margin == 0.0
    assert split.ok is True
