"""
AutoOptimizationCoordinator WF/MC 稳健性门禁（#4）单元测试
=============================================================
覆盖：
  - 数据不足时跳过门禁（放行但计数，不锁死自动上线）
  - Walk-Forward：正折占比 / OOS 衰减两类拒绝 + 正常通过
  - Monte-Carlo：参数针尖（邻域全负）/ 邻域中位数衰减 两类拒绝
  - fitness 异常与非有限值安全压零
  - 门禁开关关闭时不拦截
  - run_cycle 端到端：WF 拒绝时参数不写回生产且计入 wf_rejected
"""
from types import SimpleNamespace

import pytest

from core.auto_optimization_loop import AutoOptimizationCoordinator


BEST_PARAMS = {"atr_period": 14, "sl_mult": 2.0}


def _coordinator(gate=None, cooldown=3600.0):
    config = {"cooldown_seconds": cooldown}
    if gate is not None:
        config["robustness_gate"] = gate
    return AutoOptimizationCoordinator(config=config)


def _candles(seg_value=0, n=300):
    """合成蜡烛（list[dict]），用 seg 字段标识所属区段供 fitness 识别。"""
    return [{"seg": seg_value, "close": 100.0 + i} for i in range(n)]


def _seg_candles(seg_values, per_seg=100):
    out = []
    for seg in seg_values:
        out.extend(_candles(seg, per_seg))
    return out


# ── 前置条件：跳过不拒绝 ──────────────────────────────────────

def test_gate_skips_when_fitness_or_candles_missing():
    orch = _coordinator()
    passed, reason, kind = orch._robustness_gate(
        "grid", BEST_PARAMS, 1.0, None, None)
    assert passed is True and kind == "skip"
    assert orch._stats["gate_data_insufficient"] == 1

    passed, _, kind = orch._robustness_gate(
        "grid", BEST_PARAMS, 1.0, lambda p, d=None: 1.0, None)
    assert passed is True and kind == "skip"
    assert orch._stats["gate_data_insufficient"] == 2


def test_gate_skips_when_candles_too_short():
    orch = _coordinator()
    passed, _, kind = orch._robustness_gate(
        "grid", BEST_PARAMS, 1.0, lambda p, d=None: 1.0, _candles(n=80))
    assert passed is True and kind == "skip"
    assert orch._stats["gate_data_insufficient"] == 1


# ── Walk-Forward ──────────────────────────────────────────────

def test_wf_passes_when_all_folds_positive_and_neighborhood_robust():
    """折内与全量都给稳定正分（含 ±8% 邻域）：WF+MC 双通过。"""
    orch = _coordinator()

    def fitness(params, data=None):
        # 折内 1.0；全量按最优参数 2.0、扰动参数 1.2（邻域仍正且中位数达标）
        if data is not None:
            return 1.0
        return 2.0 if params == BEST_PARAMS else 1.2

    passed, reason, kind = orch._robustness_gate(
        "grid", BEST_PARAMS, 2.0, fitness, _seg_candles([0, 1, 2]))
    assert passed is True and kind == ""


def test_wf_rejects_when_only_minority_folds_positive():
    orch = _coordinator()
    # 3 折中仅第 2 折为正（seg==1）
    def fitness(params, data=None):
        if data is not None:
            return 1.0 if data[0]["seg"] == 1 else -1.0
        return 1.0

    passed, reason, kind = orch._robustness_gate(
        "grid", BEST_PARAMS, 1.0, fitness, _seg_candles([0, 1, 2]))
    assert passed is False and kind == "wf"
    assert "positive folds 1/3" in reason


def test_wf_rejects_when_oos_mean_decays_vs_insample():
    """3 折全正但折均分远低于样本内最优分（0.01 << 0.4*2.0）：衰减拒绝。"""
    orch = _coordinator()

    def fitness(params, data=None):
        return 0.01 if data is not None else 2.0

    passed, reason, kind = orch._robustness_gate(
        "grid", BEST_PARAMS, 2.0, fitness, _seg_candles([0, 1, 2]))
    assert passed is False and kind == "wf"
    assert "OOS mean" in reason


# ── Monte-Carlo ───────────────────────────────────────────────

def test_mc_rejects_parameter_needle():
    """WF 通过（折内恒正），但最优点是针尖：任何邻域扰动全负 → MC 拒绝。"""
    orch = _coordinator()

    def fitness(params, data=None):
        if data is not None:
            return 1.0
        return 2.0 if params == BEST_PARAMS else -1.0

    passed, reason, kind = orch._robustness_gate(
        "grid", BEST_PARAMS, 2.0, fitness, _seg_candles([0, 1, 2]))
    assert passed is False and kind == "mc"
    assert "positive ratio" in reason


def test_mc_rejects_when_neighborhood_median_decays():
    """WF 通过，邻域点多数为正但中位数低于最优点 50% → MC 拒绝。

    两个数值参数各 2 个扰动点共 4 点：3 点 0.3、1 点 0.9 → 正占比 100%，
    中位数 (0.3+0.3)/2=0.3 < 0.5×2.0=1.0。
    """
    orch = _coordinator()
    call = {"n": 0}

    def fitness(params, data=None):
        if data is not None:
            return 1.2
        call["n"] += 1
        return [0.3, 0.9, 0.3, 0.3][call["n"] - 1]

    passed, reason, kind = orch._robustness_gate(
        "grid", BEST_PARAMS, 2.0, fitness, _seg_candles([0, 1, 2]))
    assert passed is False and kind == "mc"
    assert "median" in reason


def test_integer_param_perturbation_kept_int_and_positive():
    """整数参数扰动取整且不得 <=0；小整数 ±8% 无变化时该点跳过不报错。"""
    orch = _coordinator(gate={"mc_perturb_pct": 0.08})
    seen = []

    def fitness(params, data=None):
        if data is not None:
            return 1.0
        seen.append(params.get("atr_period"))
        return 1.5

    # atr_period=14：±8% → 13/15 有效；sl_mult=2.0 → 1.84/2.16
    orch._robustness_gate(
        "grid", BEST_PARAMS, 2.0, fitness, _seg_candles([0, 1, 2]))
    assert 13 in seen and 15 in seen
    assert all(isinstance(v, int) for v in seen if v in (13, 15))


# ── 安全与开关 ────────────────────────────────────────────────

def test_fitness_exception_and_nonfinite_count_as_zero():
    orch = _coordinator()

    def fitness(params, data=None):
        if data is not None:
            raise RuntimeError("backtest boom")
        return float("nan")

    # 折内全异常→0 分：0/3 正折 → WF 拒绝（而非异常外抛）
    passed, _, kind = orch._robustness_gate(
        "grid", BEST_PARAMS, 1.0, fitness, _seg_candles([0, 1, 2]))
    assert passed is False and kind == "wf"


async def test_gate_disabled_allows_deploy_despite_oos_failure():
    """门禁关闭时：即便所有 OOS 折为负，参数仍可上线（开关真实生效）。"""
    optimizer = _FakeOptimizer()
    orch = AutoOptimizationCoordinator(
        param_optimizer=_FakeParamOptimizer(_opt_result()),
        optimizer=optimizer,
        recommendation_builder=lambda s, r: {"params": r.best_params},
        config={"cooldown_seconds": 3600.0,
                "robustness_gate": {"enabled": False}},
    )

    def fitness(params, data=None):
        return -1.0 if data is not None else 1.0

    result = await orch.run_cycle(
        "grid", fitness_fn=fitness, candles=_seg_candles([0, 1, 2]))
    assert result.status == "deployed"
    assert optimizer.applied_calls == 1
    assert orch._stats["wf_rejected"] == 0


# ── run_cycle 端到端 ──────────────────────────────────────────

class _FakeParamOptimizer:
    def __init__(self, result):
        self._result = result

    def set_fitness_fn(self, fn): pass
    def set_param_defs(self, p): pass
    def set_price_data(self, d): pass

    async def optimize(self, strategy_name):
        return self._result


class _FakeOptimizer:
    def __init__(self):
        self.applied_calls = 0

    async def apply_optimizations(self, recommendation):
        self.applied_calls += 1
        return {"total_applied": 1}


def _opt_result():
    return SimpleNamespace(
        phase=SimpleNamespace(value="complete"),
        final_fitness=1.0,
        best_params=dict(BEST_PARAMS),
        errors=[],
        total_evaluations=10,
    )


async def test_run_cycle_wf_rejection_blocks_deploy():
    orch = AutoOptimizationCoordinator(
        param_optimizer=_FakeParamOptimizer(_opt_result()),
        optimizer=_FakeOptimizer(),
        recommendation_builder=lambda s, r: {"params": r.best_params},
        config={"cooldown_seconds": 3600.0},
    )

    def fitness(params, data=None):
        # 全量样本内为正（能过门控 3），但每个 OOS 折都为负
        return -1.0 if data is not None else 1.0

    result = await orch.run_cycle(
        "grid", fitness_fn=fitness, candles=_seg_candles([0, 1, 2]))
    assert result.status == "deploy_rejected"
    assert result.deploy_decision == "rejected"
    assert "WF rejected" in result.deploy_reason
    assert orch._optimizer.applied_calls == 0
    assert orch._stats["wf_rejected"] == 1
    assert orch._stats["deploy_rejected"] == 1
