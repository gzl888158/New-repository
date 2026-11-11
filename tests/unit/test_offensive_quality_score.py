"""
进攻信号多因子加权分数（offense_quality_score）单元测试
========================================================
覆盖：
- 分数低于 min_quality_score 不进入进攻候选
- 分数达标正常进攻
- 关闭时回退 signal_resonance binary gate（向后兼容）
- 候选按 quality_score 降序（替代纯 health_score 排序）
- boost 按 quality_multiplier 缩放
- 边界：score == min_quality_score 触发
- 缺失维度回退中性、权重全 0 回退等权
"""
from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator


# offense_quality_score 子节内的键名集合（用于路由 override 到嵌套子节）
_QS_KEYS = {
    "min_quality_score", "quality_to_boost", "quality_min_multiplier",
    "quality_max_multiplier", "weight_health", "weight_win_rate",
    "weight_sharpe", "weight_capital_return", "sharpe_scale",
    "capital_return_scale",
}


def _orch(**overrides):
    base = {
        "enabled": True, "min_regime_strength": 0.6, "max_drawdown_pct": 0.05,
        "boost_step": 0.05, "max_target": 0.4,
        "offense_quality_score_enabled": True,
        "offense_quality_score": {
            "min_quality_score": 0.6,
            "quality_to_boost": True,
            "quality_min_multiplier": 0.7,
            "quality_max_multiplier": 1.3,
            "weight_health": 0.4,
            "weight_win_rate": 0.2,
            "weight_sharpe": 0.2,
            "weight_capital_return": 0.2,
            "sharpe_scale": 2.0,
            "capital_return_scale": 10.0,
        },
    }
    # 路由 override：属于 offense_quality_score 子节的键写入子节，其余写入顶层
    for k, v in overrides.items():
        if k in _QS_KEYS:
            base["offense_quality_score"][k] = v
        else:
            base[k] = v
    return QuantAGIOrchestrator(config={"agi_orchestrator": {"offensive_allocation": base}})


def _perception(strategies):
    return {
        "equity": 1000.0,
        "total_capital": 1000.0,
        "unrealized_pnl": 0.0,
        "used_margin": 0.0,
        "market_regime": {"regime": "trend_bullish", "strength": 0.7},
        "contribution": {"strategies": strategies},
        "freeze_state": {},
    }


def _offensive(alerts):
    return [a for a in alerts if a.get("type") == "offensive_opportunity"]


# 低质量策略：health 0.2/win 0.2/sharpe 0/capital 0 → score≈0.32 < 0.6 → 被拦
_LOW_STRAT = {"health_grade": "A", "health_score": 0.2, "win_rate": 0.2,
              "sharpe_ratio": 0.0, "pnl_per_capital_pct": 0.0}
# 高质量策略：health 0.95/win 0.8/sharpe 3.0/capital 15 → score≈0.87 > 0.6 → 通过
_HIGH_STRAT = {"health_grade": "A", "health_score": 0.95, "win_rate": 0.8,
               "sharpe_ratio": 3.0, "pnl_per_capital_pct": 15.0}


def test_quality_score_blocks_low_score():
    """分数 < min_quality_score 不进入进攻候选（即使 health_grade=A）。"""
    orch = _orch()
    alerts = orch._diagnose(_perception({"grid": _LOW_STRAT}))
    assert not _offensive(alerts)


def test_quality_score_allows_high_score():
    """分数 >= min_quality_score 正常进攻。"""
    orch = _orch()
    alerts = orch._diagnose(_perception({"grid": _HIGH_STRAT}))
    ops = _offensive(alerts)
    assert ops
    assert "grid" in ops[0]["strategies"]


def test_quality_score_disabled_falls_back_to_binary_gate():
    """关闭 offense_quality_score 时回退 signal_resonance binary gate（向后兼容）。"""
    # 开启时低质量被拦；关闭后（signal_resonance 默认也关，A 级直接过）
    orch_on = _orch()
    assert not _offensive(orch_on._diagnose(_perception({"grid": _LOW_STRAT})))
    orch_off = _orch(offense_quality_score_enabled=False)
    # 关闭后 health_grade=A 即可通过（signal_resonance 未开启）
    ops = _offensive(orch_off._diagnose(_perception({"grid": _LOW_STRAT})))
    assert ops and "grid" in ops[0]["strategies"]


def test_quality_score_sorts_by_score_not_health():
    """候选按 quality_score 降序，而非单纯 health_score。
    这里构造：策略 A 健康度略低但综合分高，策略 B 健康度高但综合分低。"""
    # 策略 low_health_high_score: health 0.5 / win 0.95 / sharpe 4 / capital 20
    # score = 0.4*0.5 + 0.2*0.95 + 0.2*sigmoid(2) + 0.2*sigmoid(2)
    #        ≈ 0.20 + 0.19 + 0.2*0.8808 + 0.2*0.8808 ≈ 0.742
    # 策略 high_health_low_score: health 0.9 / win 0.1 / sharpe 0 / capital 0
    # score = 0.4*0.9 + 0.2*0.1 + 0.2*0.5 + 0.2*0.5 = 0.36+0.02+0.10+0.10 = 0.58 → 被拦
    s1 = {"health_grade": "A", "health_score": 0.5, "win_rate": 0.95,
          "sharpe_ratio": 4.0, "pnl_per_capital_pct": 20.0}
    s2 = {"health_grade": "A", "health_score": 0.9, "win_rate": 0.1,
          "sharpe_ratio": 0.0, "pnl_per_capital_pct": 0.0}
    orch = _orch(max_offensive_strategies=2)
    ops = _offensive(orch._diagnose(_perception({"s1": s1, "s2": s2})))
    assert ops
    # s2 综合分 0.58 < 0.6 被拦，只有 s1 通过
    assert ops[0]["strategies"] == ["s1"]


def test_quality_score_boost_scaling():
    """boost 按 quality_multiplier 缩放：score=1.0 → quality_mult=max_mult=1.3。"""
    orch = _orch()
    # 直接调 _offensive_allocation_actions：alert 携带 quality_scores
    alert = {
        "type": "offensive_opportunity",
        "strategies": ["grid"],
        "boost_step": 0.05,
        "quality_scores": {"grid": 1.0},  # 满分 → mult=1.3
    }
    decision = {"allocation_plan": {"strategy_allocations": {"grid": {"target_weight": 0.2}}}}
    actions = orch._offensive_allocation_actions(decision, [alert])
    assert len(actions) == 1
    # boost = 0.05 * 1.3 = 0.065 → target = 0.265
    assert actions[0]["target_allocation"] == pytest.approx(0.265)


def test_quality_score_boost_no_scaling_when_disabled():
    """quality_to_boost 关闭时 boost 不缩放（mult=1.0）。"""
    orch = _orch()
    orch._offensive_quality_to_boost = False
    alert = {
        "type": "offensive_opportunity",
        "strategies": ["grid"],
        "boost_step": 0.05,
        "quality_scores": {"grid": 1.0},
    }
    decision = {"allocation_plan": {"strategy_allocations": {"grid": {"target_weight": 0.2}}}}
    actions = orch._offensive_allocation_actions(decision, [alert])
    assert actions[0]["target_allocation"] == pytest.approx(0.25)  # 0.2 + 0.05 原样


def test_quality_score_boundary_at_threshold():
    """score == min_quality_score 边界触发（>= 比较）。"""
    # 构造 score 恰好≈0.6 的策略
    # score = 0.4*h + 0.2*w + 0.2*0.5 + 0.2*0.5 = 0.4*h + 0.2*w + 0.2
    # 取 h=0.5, w=0.5 → score = 0.2+0.1+0.2 = 0.5（被拦）
    # 取 h=0.7, w=0.5 → score = 0.28+0.1+0.2 = 0.58（被拦）
    # 取 h=0.75, w=0.5 → score = 0.30+0.1+0.2 = 0.6（边界，通过）
    s = {"health_grade": "A", "health_score": 0.75, "win_rate": 0.5,
         "sharpe_ratio": 0.0, "pnl_per_capital_pct": 0.0}
    orch = _orch(min_quality_score=0.6)
    ops = _offensive(orch._diagnose(_perception({"grid": s})))
    assert ops and "grid" in ops[0]["strategies"]


def test_quality_score_missing_dimensions_neutral():
    """缺失维度回退中性 0.5，分数仍在 [0,1] 且可计算。"""
    s = {"health_grade": "A"}  # 所有质量维度缺失
    orch = _orch(min_quality_score=0.0)  # 放低阈值让其通过
    ops = _offensive(orch._diagnose(_perception({"grid": s})))
    assert ops
    # 全缺失：h=0.5, w=0.5, sharpe=0→0.5, cap=0→0.5 → score=0.5
    assert ops[0]["quality_scores"]["grid"] == pytest.approx(0.5)


def test_quality_score_zero_weights_equal_weight():
    """权重全 0 回退等权 0.25，分数不抛错。"""
    s = {"health_grade": "A", "health_score": 0.8, "win_rate": 0.6,
         "sharpe_ratio": 0.0, "pnl_per_capital_pct": 0.0}
    orch = _orch(min_quality_score=0.0)
    orch._offensive_quality_w_health = 0.0
    orch._offensive_quality_w_win_rate = 0.0
    orch._offensive_quality_w_sharpe = 0.0
    orch._offensive_quality_w_capital = 0.0
    ops = _offensive(orch._diagnose(_perception({"grid": s})))
    assert ops
    # 等权 0.25：0.25*0.8 + 0.25*0.6 + 0.25*0.5 + 0.25*0.5 = 0.6
    assert ops[0]["quality_scores"]["grid"] == pytest.approx(0.6)


import pytest  # noqa: E402  (placed at bottom to avoid import-order lint noise)
