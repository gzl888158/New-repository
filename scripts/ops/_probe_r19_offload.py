"""#60 改前/改后同口径实测：四阶段事件循环最大滞后（只读探针，永不提交）。

改前版本从 git HEAD 取源码加载成独立模块，不触碰工作区生产文件；
改后版本用工作区当前实现。两者共用同一套自旋 fitness 与 50Hz 心跳。
"""
import asyncio
import importlib.util
import pathlib
import subprocess
import sys
import tempfile
import types

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from loguru import logger
logger.remove()
logger.add(sys.stderr, level="ERROR")

spec = importlib.util.spec_from_file_location(
    "t_offload", ROOT / "tests" / "unit" / "test_param_opt_loop_offload.py")
t = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t)

import analysis.parameter_optimization.orchestrator as cur


def load_prefix():
    """改前＝HEAD 的编排器 + HEAD 的 GA（含假并行 gather 分支），整对加载。"""
    pkg = "analysis.parameter_optimization"
    pkg_path = "analysis/parameter_optimization"

    def head(name):
        rel = f"{pkg_path}/{name}.py"
        src = subprocess.run(["git", "show", f"HEAD:{rel}"], cwd=ROOT,
                             capture_output=True, text=True, encoding="utf-8").stdout
        if not src.strip():
            raise RuntimeError(f"git show 取不到改前源码: {rel}")
        m = types.ModuleType(f"{pkg}.{name}")
        m.__file__ = str(ROOT / rel)
        m.__package__ = pkg
        exec(compile(src, m.__file__, "exec"), m.__dict__)
        return m

    import analysis.parameter_optimization as parent
    ga = head("genetic_optimizer")          # 必须先于编排器 exec
    ga_name = f"{pkg}.genetic_optimizer"
    old = sys.modules.get(ga_name)
    old_attr = getattr(parent, "genetic_optimizer", None)
    sys.modules[ga_name] = ga
    parent.genetic_optimizer = ga
    try:
        return head("orchestrator")
    finally:
        if old is None:
            sys.modules.pop(ga_name, None)
        else:
            sys.modules[ga_name] = old
        parent.genetic_optimizer = old_attr


def build(cls, tmp):
    o = cls(t._cfg(tmp))
    o.set_fitness_fn(t._spin_fitness)
    o.set_param_defs(o.define_strategy_params("trend"))
    import numpy as np
    o.set_price_data(np.linspace(100.0, 110.0, 60))
    return o


def measure(phase, tmp, mod):
    orch = build(mod.ParameterOptimizationOrchestrator, tmp)
    result = mod.OptimizationPipelineResult(strategy_name="trend", strategy="full_pipeline")

    async def go():
        if phase == "ga":
            await orch._run_ga_phase(result)
        elif phase == "bo":
            await orch._run_bo_phase(result)
        elif phase == "wf":
            await orch._run_wf_phase(result)
        else:
            result.best_params = {pd.name: (pd.low + pd.high) / 2 for pd in orch._param_defs}
            await orch._run_mc_phase(result)

    async def timed():
        w0 = asyncio.get_running_loop().time()
        lag, n, err = await t._measure(go)
        return lag, n, err, asyncio.get_running_loop().time() - w0

    return asyncio.run(timed())


def main():
    import psutil
    p = psutil.Process()
    p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
    pre = load_prefix()
    print(f"priority={p.nice()} pid={p.pid}（BelowNormal，不饿死实盘心跳）")
    print(f"SPIN={t.SPIN_S*1000:.0f}ms  心跳={1/t.TICK_S:.0f}Hz  阈值={t.MAX_LAG_S*1000:.0f}ms")
    hdr = f"{'阶段':<5}{'改前wall':>10}{'改前max_ms':>12}{'前心跳':>8}{'改后wall':>10}{'改后max_ms':>12}{'后心跳':>8}{'改善':>9}"
    print(hdr)
    for phase in ("ga", "bo", "wf", "mc"):
        with tempfile.TemporaryDirectory() as d:
            tmp = pathlib.Path(d)
            l0, n0, e0, w0 = measure(phase, tmp, pre)
            l1, n1, e1, w1 = measure(phase, tmp, cur)
        ratio = f"{l0/l1:.1f}x" if l1 > 0 else "n/a"
        print(f"{phase:<5}{w0:>10.3f}{l0*1000:>12.2f}{n0:>8}{w1:>10.3f}{l1*1000:>12.2f}{n1:>8}{ratio:>9}")
        if e0 or e1:
            print(f"      异常 pre={e0!r} post={e1!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())