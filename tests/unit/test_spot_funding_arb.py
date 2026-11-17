"""现货长持资金费率套保：决策层 + 计划构建 + 费率历史取数的单测。

含「改前缺陷复刻反证」：把 11-17 在制品里实测到的两条真错（除零、解除套保读类默认值）
以最小复刻的形式钉在测试里，防止后人把公式改回去。
"""
import asyncio
import math

import pytest

from services.spot_funding_arb import (
    FundingArbConfig,
    build_hedge_plan,
    decide_funding_hedge,
    funding_arb_block,
)


def _cfg(**overrides):
    base = {
        "min_funding_rate": 0.0001,
        "exit_funding_rate": 0.00003,
        "min_hedge_ratio": 0.5,
        "max_hedge_ratio": 1.0,
        "hedge_lookback": 3,
        "min_positive_share": 0.6,
        "horizon_days": 7,
    }
    base.update(overrides)
    return FundingArbConfig.from_config(base)


# ==================== 改前缺陷复刻 ====================

def test_legacy_intensity_formula_divides_by_zero_when_threshold_is_zero():
    """反证：旧公式 `(avg - min) / (min * 2)` 在 min_funding_rate=0 时当场除零。

    这是 2026-11-17 对在制品实跑复现的真实异常（ZeroDivisionError: float division by zero），
    不是假设——配置写 0 的语义是「任何正费率都套保」，本应合法。
    """
    avg, legacy_min = 0.0002, 0.0
    with pytest.raises(ZeroDivisionError):
        _ = (avg - legacy_min) / (legacy_min * 2)


def test_min_funding_rate_zero_falls_back_to_default_and_decides():
    cfg = FundingArbConfig.from_config({"min_funding_rate": 0})
    assert cfg.min_funding_rate == FundingArbConfig.min_funding_rate
    decision = decide_funding_hedge(0.0009, [0.0009] * 5, 0.0014, config=cfg)
    assert math.isfinite(decision.avg_funding_rate)


def test_legacy_should_unwind_ignores_configured_exit_rate():
    """反证：旧实现拿 `FundingArbConfig.exit_funding_rate`（类默认 0.0001）判解除。

    配置把 exit 抬到 0.0002 时，均值 0.00015 的空头在旧口径下 `0.00015 < 0.0001` 为假
    → 永不解除，付费的对冲被留在场上。
    """
    legacy_exit_default, avg, configured_exit = 0.0001, 0.00015, 0.0002
    assert not (avg < legacy_exit_default)      # 旧判定：不解除（错）
    assert avg < configured_exit                # 新判定：解除


def test_should_unwind_uses_effective_exit_rate():
    decision = decide_funding_hedge(
        0.00015, [0.00015] * 6, 0.0014, config=_cfg(min_funding_rate=0.0005, exit_funding_rate=0.0002))
    assert decision.should_hedge is False
    assert decision.reason == "rate_below_exit"
    assert decision.should_unwind is True


# ==================== 输入安全 ====================

def test_no_funding_data_fails_closed():
    decision = decide_funding_hedge(None, [], 0.0014, config=_cfg())
    assert decision.should_hedge is False
    assert decision.reason == "no_funding_data"
    assert decision.hedge_ratio == 0.0


def test_garbage_history_falls_back_to_current_rate():
    decision = decide_funding_hedge(0.0009, ["", None, "nan", {}, 0.0008], 0.0001, config=_cfg())
    assert decision.samples >= 1
    assert decision.should_hedge is True


def test_negative_funding_never_hedges_and_says_unwind():
    """11-17 实测量级：SOL −0.00015/8h（−15.9% 年化），此刻空头是付费方。"""
    decision = decide_funding_hedge(-0.00015, [-0.00015] * 20, 0.0014, config=_cfg())
    assert decision.should_hedge is False
    assert decision.reason == "rate_below_exit"
    assert decision.should_unwind is True
    assert decision.annualized_yield < 0


# ==================== lookback 口径 ====================

def test_lookback_uses_most_recent_settlements_not_the_oldest():
    """交易所返回新→旧：取错端会用最久三次结算做决策，费率转负了还在套保。"""
    history = [0.0009, 0.0009, 0.0009] + [0.0] * 7   # 近 3 次很高，更早 7 次为 0
    decision = decide_funding_hedge(0.0009, history, 0.0014,
                                    config=_cfg(min_positive_share=0.0))
    assert abs(decision.avg_funding_rate - 0.0009) < 1e-12
    assert decision.should_hedge is True


def test_single_spike_is_rejected_by_positive_share_gate():
    """一次结算尖峰 + 长期零/负费率 → 符号不稳，不开对冲。"""
    history = [0.0030, 0.0000, -0.0002] + [0.0000] * 17
    decision = decide_funding_hedge(0.0030, history, 0.0014, config=_cfg())
    assert decision.should_hedge is False
    assert decision.reason == "funding_sign_unstable"
    assert decision.positive_share < 0.6


def test_hysteresis_band_neither_opens_nor_unwinds():
    decision = decide_funding_hedge(0.0001, [0.0001] * 6, 0.00005,
                                    config=_cfg(min_funding_rate=0.0003, exit_funding_rate=0.00003))
    assert decision.should_hedge is False
    assert decision.reason == "rate_in_hysteresis_band"
    assert decision.should_unwind is False


# ==================== 经济闸 ====================

def test_carry_below_roundtrip_cost_rejects_then_accepts_at_longer_horizon():
    """同样的费率，持有 1 天必亏、按 7 天计划持有才盖得住短腿一次往返成本。"""
    short = decide_funding_hedge(0.0001, [0.0001] * 10, 0.0014, config=_cfg(horizon_days=1))
    assert short.should_hedge is False
    assert short.reason == "carry_below_roundtrip_cost"
    assert short.net_carry_rate < 0

    long = decide_funding_hedge(0.0001, [0.0001] * 10, 0.0014, config=_cfg(horizon_days=7))
    assert long.should_hedge is True
    assert long.net_carry_rate > 0
    assert 0 < long.breakeven_days <= 7


def test_missing_cost_fails_closed():
    decision = decide_funding_hedge(0.0009, [0.0009] * 10, None, config=_cfg())
    assert decision.should_hedge is False
    assert decision.reason == "cost_unavailable"


def test_strong_trend_lowers_hedge_ratio_and_weakens_to_reject():
    cfg = _cfg()
    neutral = decide_funding_hedge(0.0001, [0.0001] * 10, 0.0005, config=cfg, trend_score=0.0)
    trending = decide_funding_hedge(0.0001, [0.0001] * 10, 0.0005, config=cfg, trend_score=0.4)
    assert neutral.should_hedge and trending.should_hedge
    assert neutral.hedge_ratio == pytest.approx(0.5)
    assert trending.hedge_ratio == pytest.approx(0.4)

    # 趋势把比例压到有效下限（0.2）以下 → 半吊子对冲不如不套，省一次全额往返成本
    extreme = decide_funding_hedge(0.0001, [0.0001] * 10, 0.0005,
                                   config=_cfg(min_hedge_ratio=0.3), trend_score=1.0)
    assert extreme.should_hedge is False
    assert extreme.reason == "hedge_ratio_below_min"


def test_hedge_survives_moderate_trend_at_threshold_rate():
    """费率刚达标 + 明显上升趋势：仍要给建议——否则等于「有趋势就永不套保」。"""
    decision = decide_funding_hedge(0.0001, [0.0001] * 10, 0.0005, config=_cfg(), trend_score=0.9)
    assert decision.should_hedge is True
    assert decision.hedge_ratio < 0.5



def test_breakeven_days_serializes_as_none_when_unreachable():
    decision = decide_funding_hedge(-0.0002, [-0.0002] * 5, 0.0014, config=_cfg())
    assert math.isinf(decision.breakeven_days)
    assert decision.to_dict()["breakeven_days"] is None


# ==================== 配置口径 ====================

def test_funding_arb_block_defaults_to_absent_and_disabled():
    assert funding_arb_block({}) == {}
    assert funding_arb_block({"strategies": {"spot_grid": {"funding_arb": "bad"}}}) == {}
    assert funding_arb_block({"strategies": {"spot_grid": {}}}) == {}
    cfg = FundingArbConfig.from_config(funding_arb_block({"strategies": {}}))
    assert cfg.enabled is False


def test_inconsistent_rates_fall_back_to_defaults():
    cfg = _cfg(min_funding_rate=0.0001, exit_funding_rate=0.0009)
    assert cfg.exit_funding_rate == FundingArbConfig.exit_funding_rate
    ratio_cfg = _cfg(min_hedge_ratio=0.9, max_hedge_ratio=0.2)
    assert ratio_cfg.min_hedge_ratio == FundingArbConfig.min_hedge_ratio


# ==================== 计划构建 ====================

def _good_funding():
    return (0.0002, [0.0002] * 10)


def test_build_hedge_plan_aggregates_sorts_and_attributes_rejections():
    config = {"strategies": {"spot_grid": {"funding_arb": {"horizon_days": 7}}}}
    holdings = {"XRP-USDT-SWAP": 40.0, "SOL-USDT-SWAP": 10.0, "MEME-USDT-SWAP": 5.0}
    funding = {
        "XRP-USDT-SWAP": _good_funding(),
        "SOL-USDT-SWAP": (0.0004, [0.0004] * 10),
        "MEME-USDT-SWAP": (-0.0005, [-0.0005] * 10),   # 负费率 → 拒
    }
    costs = {"XRP-USDT-SWAP": 0.0014, "SOL-USDT-SWAP": 0.0014, "MEME-USDT-SWAP": 0.0014}
    plan = build_hedge_plan(holdings, funding, costs, config=config)

    assert plan["summary"]["symbols_considered"] == 3
    assert plan["summary"]["symbols_to_hedge"] == 2
    assert plan["summary"]["rejected_by_reason"] == {"rate_below_exit": 1}
    assert plan["execution_wired"] is False
    # 被拒的标的要能逐条留痕（只有计数就没法区分「费率环境不行」和「口径算错」）
    assert [r["symbol"] for r in plan["rejects"]] == ["MEME-USDT-SWAP"]
    assert plan["rejects"][0]["reason"] == "rate_below_exit"
    assert plan["rejects"][0]["samples"] == 10
    # 排序按**绝对金额**（净 carry × 对冲名义），不是按费率：XRP 40 USDT 满仓套保的
    # 绝对收益高于费率更高但只有 10 USDT 的 SOL
    assert plan["items"][0]["symbol"] == "XRP-USDT-SWAP"
    for item in plan["items"]:
        assert item["hedge_notional"] == pytest.approx(item["spot_notional"] * item["hedge_ratio"], rel=1e-6)
    expected = sum(i["expected_net_carry_usdt"] for i in plan["items"])
    assert plan["summary"]["expected_net_carry_usdt"] == pytest.approx(expected, abs=1e-4)


def test_build_hedge_plan_ignores_zero_and_unknown_notional():
    plan = build_hedge_plan({"BTC-USDT-SWAP": 0.0, "": 5.0}, {}, {}, config=None)
    assert plan["items"] == []
    # 零名义/空标的不进决策，因此既不算考虑、也不算拒绝——否则输入噪声会伪装成策略判断
    assert plan["summary"]["symbols_considered"] == 0
    assert plan["summary"]["symbols_to_hedge"] == 0
    assert plan["summary"]["rejected_by_reason"] == {}


def test_build_hedge_plan_reports_missing_funding_per_symbol():
    plan = build_hedge_plan({"XRP-USDT-SWAP": 30.0}, {}, {"XRP-USDT-SWAP": 0.0014}, config=None)
    assert plan["summary"]["rejected_by_reason"] == {"no_funding_data": 1}
    assert plan["config_enabled"] is False


# ==================== 费率历史取数 ====================

def _client_stub():
    from core.okx_client import OKXClient

    client = object.__new__(OKXClient)   # 只测取数/缓存分支，不跑完整 __init__
    client._funding_history_cache = {}
    client._funding_history_cache_ttl = 1800.0
    return client


def test_funding_history_async_caches_and_parses_rows(monkeypatch):
    client = _client_stub()
    calls = {"n": 0}

    async def fake_request(method, path, *args, **kwargs):
        calls["n"] += 1
        return {"code": "0", "data": [{"fundingRate": "0.0001", "ts": "1"}, {"fundingRate": "-0.0002", "ts": "2"}]}

    monkeypatch.setattr(client, "_async_make_request", fake_request)
    rows = asyncio.run(client.get_funding_rate_history_async("XRP-USDT-SWAP", limit=30))
    assert [r["fundingRate"] for r in rows] == ["0.0001", "-0.0002"]
    again = asyncio.run(client.get_funding_rate_history_async("XRP-USDT-SWAP", limit=30))
    assert again is rows and calls["n"] == 1        # TTL 内命中缓存，不重复打交易所


def test_funding_history_async_fails_to_empty_list_without_poisoning_cache(monkeypatch):
    client = _client_stub()

    async def boom(method, path, *args, **kwargs):
        raise RuntimeError("proxy down")

    monkeypatch.setattr(client, "_async_make_request", boom)
    assert asyncio.run(client.get_funding_rate_history_async("XRP-USDT-SWAP")) == []

    async def ok(method, path, *args, **kwargs):
        return {"code": "0", "data": [{"fundingRate": "0.0003"}]}

    monkeypatch.setattr(client, "_async_make_request", ok)
    rows = asyncio.run(client.get_funding_rate_history_async("XRP-USDT-SWAP"))
    assert [r["fundingRate"] for r in rows] == ["0.0003"]   # 失败不留空缓存


# ==================== 只读运维脚本：现货口径与留痕输出 ====================

def _load_ops_script():
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "spot_funding_arb_plan", root / "scripts" / "ops" / "spot_funding_arb_plan.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_spot_notional_maps_ccy_to_inst_and_drops_cash():
    mod = _load_ops_script()
    details = [
        {"ccy": "USDT", "cashBal": "80", "eqUsd": "80"},      # 现金不是长持底仓
        {"ccy": "USDC", "cashBal": "5", "eqUsd": "5"},
        {"ccy": "XRP", "cashBal": "100", "eqUsd": "40.5"},
        {"ccy": "SOL", "cashBal": "0.1", "eqUsd": "12"},
        {"ccy": "", "cashBal": "1", "eqUsd": "9"},            # 脏行
    ]
    out = mod.spot_notional_by_symbol(details, total_equity=120.0)
    assert out == {"XRP-USDT-SWAP": 40.5, "SOL-USDT-SWAP": 12.0}


def test_spot_notional_floor_scales_with_equity():
    """地板取 max(1 USDT, 权益×0.5%)：尘埃币既进不了建议，也不该被当成可套保底仓。"""
    mod = _load_ops_script()
    details = [{"ccy": "MEME", "cashBal": "1", "eqUsd": "0.8"},
               {"ccy": "XRP", "cashBal": "1", "eqUsd": "1.5"}]
    assert mod.spot_notional_by_symbol(details, total_equity=0.0) == {"XRP-USDT-SWAP": 1.5}
    assert mod.spot_notional_by_symbol(details, total_equity=1000.0) == {}   # 地板抬到 5


def test_spot_notional_survives_garbage_fields():
    mod = _load_ops_script()
    details = [{"ccy": "XRP", "cashBal": "", "eqUsd": "5"},
               {"ccy": "SOL", "cashBal": "1", "eqUsd": None},
               {"ccy": "ETH", "cashBal": "-1", "eqUsd": "50"},
               {"ccy": "ADA", "cashBal": "2", "eqUsd": "7"}]
    assert mod.spot_notional_by_symbol(details, 100.0) == {"ADA-USDT-SWAP": 7.0}


def test_format_plan_reports_rejections_and_denies_wiring():
    mod = _load_ops_script()
    plan = build_hedge_plan({"XRP-USDT-SWAP": 40.0},
                            {"XRP-USDT-SWAP": (-0.0005, [-0.0005] * 5)},
                            {"XRP-USDT-SWAP": 0.0014}, config=None)
    text = mod.format_plan(plan, hypothetical=["SOL-USDT-SWAP"])
    assert "无套保建议" in text and "rate_below_exit" in text
    assert "执行接线=无" in text                     # 输出自带「没有执行路径」的口径
    assert "试算口径" in text and "趋势修正未参与" in text
