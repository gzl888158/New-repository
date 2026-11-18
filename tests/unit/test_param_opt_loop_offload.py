"""#60 改前必红：参数优化四阶段（GA/BO/WF/MC）不得冻结事件循环。

病灶：orchestrator 把同步 fitness 直接注入 GA/BO，GA genetic_optimizer.py:291 与
BO bayesian_optimizer.py:456 在事件循环线程上同步调用它；WF/MC 经 _eval_fitness
同样同步。fitness 内部是 backtest_engine 的纯 Python 逐 bar 回测（GIL 密集）。

实测（scripts/ops 只读基准，1000 次 × 7.85ms，BelowNormal，8 核）：
    sync          max 滞后 8114.77ms，8.1s 内心跳只挤进 1 次
    thread_batch  max   48.92ms
    thread_each   max   27.34ms（mean 0.74ms，p95 5.25ms）
    process       max  458.45ms，wall +95%（Windows spawn 重跑 import 链）
⇒ config.yaml:1473「线程受 GIL 制约无效」被证伪；to_thread 足够，无需独立进程。

修复：删掉 GA 的假并行 gather 分支（改串行评估）＋编排器经 _offload.offload_fitness 注入
（同步 fn → partial(asyncio.to_thread, fn)；协程函数原样透传，避免双层协程）；
WF/MC 整段搬进专用线程的独立事件循环。GA/BO/WF/MC 本体零改动。

本测试用纯 Python 自旋模拟 GIL 密集回测（不用 time.sleep——它释放 GIL，会假绿）。
"""
from __future__ import annotations

import asyncio
import time

import numpy as np
import pytest

from analysis.parameter_optimization.orchestrator import (
    ParameterOptimizationOrchestrator, OptimizationPipelineResult,
)

SPIN_S = 0.05          # 单次 fitness 的 CPU 自旋时长
MAX_LAG_S = 0.25       # 允许的最大单次循环滞后（= 5 次自旋；改前各阶段均超）
TICK_S = 0.02          # 心跳 50Hz，对齐交易循环量级


def _run(coro):
    return asyncio.run(coro)


def _spin_fitness(params, data=None):
    """纯 Python 忙等＝GIL 密集，忠实代表 backtest_engine.run_with_candles。"""
    t0 = time.perf_counter()
    x = 0.0
    while time.perf_counter() - t0 < SPIN_S:
        x += 1.0
    return 1.0 + (x % 7) * 1e-9


def _cfg(tmp_path, **overrides):
    cfg = {
        "parameter_optimization": {
            "enabled": True,
            "persist_dir": str(tmp_path / "opt"),   # 绝不写实盘 data/
            "default_strategy": "full_pipeline",
            "timeout_seconds": 120,
            "seed": 7,
        },
        # pop=16 ⇒ 改前单次连续阻塞 16×50ms≈800ms，是阈值的 3.2 倍（判别力充足）
        "genetic_optimizer": {"population_size": 16, "generations": 2,
                              "elite_count": 2, "seed": 7},
        "bayesian_optimizer": {"n_initial_points": 3, "n_iterations": 3,
                               "n_acquisition_samples": 40, "seed": 7},
        "walk_forward": {"train_window_days": 20, "test_window_days": 10,
                         "step_size_days": 10},
        "monte_carlo_validator": {"n_perturbation_samples": 4, "n_bootstrap_samples": 4,
                                  "n_noise_levels": 2, "n_cv_folds": 2},
    }
    cfg.update(overrides)
    return cfg


def _orch(tmp_path, **overrides):
    o = ParameterOptimizationOrchestrator(_cfg(tmp_path, **overrides))
    o.set_fitness_fn(_spin_fitness)
    o.set_param_defs(o.define_strategy_params("trend"))
    o.set_price_data(np.linspace(100.0, 110.0, 60))
    return o


async def _measure(coro_factory):
    """跑目标协程，同时用 50Hz 心跳量事件循环被饿的最长单次时间。"""
    lags = []
    stop = asyncio.Event()

    async def hb():
        while not stop.is_set():
            t0 = time.perf_counter()
            try:
                await asyncio.wait_for(stop.wait(), timeout=TICK_S)
            except asyncio.TimeoutError:
                pass
            lags.append(max(0.0, time.perf_counter() - t0 - TICK_S))

    task = asyncio.create_task(hb())
    await asyncio.sleep(0.1)
    lags.clear()
    err = None
    try:
        await coro_factory()
    except Exception as e:            # 阶段内部异常不该让滞后断言失效
        err = e
    stop.set()
    await task
    return (max(lags) if lags else 0.0), len(lags), err


def _assert_responsive(phase, tmp_path, **overrides):
    orch = _orch(tmp_path, **overrides)
    result = OptimizationPipelineResult(strategy_name="trend", strategy="full_pipeline")

    async def go():
        if phase == "ga":
            await orch._run_ga_phase(result)
        elif phase == "bo":
            await orch._run_bo_phase(result)
        elif phase == "wf":
            await orch._run_wf_phase(result)
        elif phase == "mc":
            result.best_params = {pd.name: (pd.low + pd.high) / 2
                                  for pd in orch._param_defs}
            await orch._run_mc_phase(result)
        else:
            raise AssertionError(phase)

    max_lag, n, err = _run(_measure(go))
    assert err is None, f"{phase} 阶段抛异常: {err!r}"
    assert n >= 3, f"{phase} 心跳样本仅 {n} 个——循环被整段冻结（正是 #60 病灶）"
    assert max_lag < MAX_LAG_S, (
        f"{phase} 阶段冻结事件循环 {max_lag*1000:.1f}ms（阈值 {MAX_LAG_S*1000:.0f}ms，"
        f"心跳 {n} 次）——同步 fitness 仍在循环线程上跑")


def test_ga_phase_does_not_freeze_loop(tmp_path):
    _assert_responsive("ga", tmp_path)


def test_bo_phase_does_not_freeze_loop(tmp_path):
    _assert_responsive("bo", tmp_path)


def test_wf_phase_does_not_freeze_loop(tmp_path):
    _assert_responsive("wf", tmp_path)


def test_mc_phase_does_not_freeze_loop(tmp_path):
    _assert_responsive("mc", tmp_path)


def test_ga_evaluation_stays_sequential(tmp_path):
    """GA 种群评估不得引入真并发：backtest_engine 非线程安全。

    原 gather 分支是假并行（协程从不清让）；offload 后若恢复 gather 会变成真并发。
    用「同时在跑的 fitness 数」断言并发度恒为 1。
    """
    orch = _orch(tmp_path)
    live = {"now": 0, "peak": 0}

    def counting(params, data=None):
        live["now"] += 1
        live["peak"] = max(live["peak"], live["now"])
        try:
            return _spin_fitness(params, data)
        finally:
            live["now"] -= 1

    orch.set_fitness_fn(counting)
    result = OptimizationPipelineResult(strategy_name="trend", strategy="ga_only")
    _run(orch._run_ga_phase(result))
    assert live["peak"] == 1, f"fitness 并发度峰值 {live['peak']}＞1＝引入了新的线程竞争"
    assert live["now"] == 0


def test_ga_fitness_values_still_assigned(tmp_path):
    """offload 不得改变适应度赋值与评估计数（顺序/确定性保持）。"""
    orch = _orch(tmp_path)
    seen = []

    def recording(params, data=None):
        seen.append(dict(params))
        return _spin_fitness(params, data)

    orch.set_fitness_fn(recording)
    result = OptimizationPipelineResult(strategy_name="trend", strategy="ga_only")
    _run(orch._run_ga_phase(result))
    assert len(seen) >= 6, f"评估次数 {len(seen)} 少于种群量"
    assert result.ga_result is not None
    assert result.ga_result.total_evaluations == len(seen)
    assert np.isfinite(result.final_fitness)


def test_async_fitness_fn_still_supported(tmp_path):
    """GA/BO 原本支持可 await 的 fitness；offload 包装不得破坏该通路。"""
    orch = _orch(tmp_path)

    async def afn(params):
        await asyncio.sleep(0)
        return 2.5

    orch.set_fitness_fn(afn)
    result = OptimizationPipelineResult(strategy_name="trend", strategy="ga_only")
    _run(orch._run_ga_phase(result))
    assert result.ga_result is not None
    assert result.final_fitness == pytest.approx(2.5)


def test_orchestrator_writes_only_tmp_persist_dir(tmp_path):
    """构造与落盘都不得触碰实盘 data/parameter_optimization。"""
    orch = _orch(tmp_path)
    assert orch._persist_dir == str(tmp_path / "opt")
    result = OptimizationPipelineResult(strategy_name="trend", strategy="ga_only")
    _run(orch._run_ga_phase(result))
    assert (tmp_path / "opt").is_dir()