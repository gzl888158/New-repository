"""#132 改前必红反证（scratch，不提交；隔离构造，零 data/ 写入）

跑法：.venv/Scripts/python.exe -m pytest scripts/ops/_r132_red_test.py -q
四条全部针对「拟议改法」，改前必红。不放进 tests/，以免全量回归变红。
"""
import asyncio
import inspect
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from services.market_regime_engine import MarketRegime, MarketRegimeEngine

ROOT = Path(__file__).resolve().parents[2]
COVERED = {"trend_bullish", "trend_bearish", "range_bound", "breakout", "breakdown", "extreme_volatility"}


def _bare_engine(preds, current_price):
    """只装配判据所需字段，不跑 __init__（避免任何实盘 I/O）。"""
    eng = object.__new__(MarketRegimeEngine)
    eng._regime_predictions = preds
    eng._orderbook_cache = {"BTC-USDT-SWAP": {"last_price": current_price}}
    eng._base_symbol = "BTC-USDT-SWAP"
    eng._update_interval = 60
    eng._regime_accuracy_window = 20
    eng._last_accuracy_check = None
    return eng


def _pred(regime, price, age_min=25):
    return {"timestamp": datetime.now() - timedelta(minutes=age_min), "regime": regime,
            "confidence": 0.7, "price": price, "validated": False, "correct": None}


def _validate(eng):
    asyncio.run(eng._validate_regime_predictions())
    return eng._regime_predictions


def test_enum_has_labels_the_criterion_does_not_cover():
    """结构事实：9 个标签，判据只覆盖 6 个。"""
    values = {m.value for m in MarketRegime}
    assert len(values) == 9
    assert values - COVERED == {"reversal", "funding_crush", "liquidity_crisis"}


@pytest.mark.parametrize("label", ["reversal", "funding_crush", "liquidity_crisis"])
def test_uncovered_label_must_not_be_auto_correct(label):
    """改前必红：未覆盖标签走 else 兜底 |Δ|<0.10，价格不动即判「对」。

    拟议改法：记 unsupported，不进分母，单独计数。
    """
    eng = _bare_engine([_pred(label, 100.0)], current_price=100.0)
    p = _validate(eng)[0]
    assert p["correct"] is not True, f"{label} 在零位移下被判对＝不可证伪"


def test_zero_price_must_be_counted_not_silently_dropped():
    """改前必红：pred_price<=0 时 validated=True 后 continue，分母静默缩小且无计数。"""
    eng = _bare_engine([_pred("trend_bearish", 0.0)], current_price=100.0)
    _validate(eng)
    src = inspect.getsource(MarketRegimeEngine._validate_regime_predictions)
    assert "abstained" in src or "unsupported" in src, "缺 abstained/unsupported 计数口径"


def test_accuracy_log_must_expose_per_label_denominators():
    """改前必红：只打一个标量 ⇒ 今日 44/44=100% 的成因不可判定。"""
    src = inspect.getsource(MarketRegimeEngine._validate_regime_predictions)
    assert "by_label" in src or "labels=" in src, "日志缺 per-label 分子/分母"


def test_lineage_inputs_must_carry_strength_and_confidence():
    """改前必红：引擎已算出 strength/confidence 并打日志，lineage 却不落。"""
    d = json.loads((ROOT / "data" / "agi_decision_lineage.json").read_text(encoding="utf-8"))
    keys = set((d[-1].get("inputs") or {}).keys())
    assert {"strength", "confidence"} <= keys, f"lineage inputs 只有 {sorted(keys)}"


def test_criterion_ignores_confidence_entirely():
    """改前必红：confidence 0.05 与 0.95 的同标签预测被判据同等对待。"""
    lo = _pred("trend_bearish", 100.0); lo["confidence"] = 0.05
    hi = _pred("trend_bearish", 100.0); hi["confidence"] = 0.95
    eng = _bare_engine([lo, hi], current_price=97.0)
    out = _validate(eng)
    src = inspect.getsource(MarketRegimeEngine._validate_regime_predictions)
    assert "confidence" in src, "判据完全不读 confidence ⇒ 无法按置信度分层"
    assert out[0]["correct"] == out[1]["correct"]