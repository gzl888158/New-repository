"""#60 变异反证：逐个撤掉修复的 6 个要件，证明每一处都 individually 必要。

变异体由「工作区源码字符串替换后 exec」得到，不修改任何生产文件。
依赖型变异（GA/_offload）通过临时替换 sys.modules 注入，再 exec 当前编排器源码。
M1 恢复 gather 真并发 → fitness 并发度峰值>1（回测引擎非线程安全）
M2 撤 GA 注入        → GA 阶段重新冻结循环
M3 撤 BO 注入        → BO 阶段重新冻结循环
M4 撤 WF offload     → WF 阶段重新冻结循环
M5 撤 MC offload     → MC 阶段重新冻结循环
M6 撤协程函数透传    → 异步 fitness 双层协程，适应度被判 -inf
"""
import asyncio
import contextlib
import importlib
import importlib.util
import pathlib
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

PKG = "analysis.parameter_optimization"
PKG_PATH = "analysis/parameter_optimization"
REL = {
    "orch": f"{PKG_PATH}/orchestrator.py",
    "ga": f"{PKG_PATH}/genetic_optimizer.py",
    "off": f"{PKG_PATH}/_offload.py",
}
MOD = {"orch": f"{PKG}.orchestrator", "ga": f"{PKG}.genetic_optimizer", "off": f"{PKG}._offload"}
SRC = {k: (ROOT / v).read_text(encoding="utf-8") for k, v in REL.items()}

SEQ_LOOP = """        for ind in population:
            ind.fitness = await self._evaluate_individual(ind)
            self._eval_count += 1
"""
GATHER_LOOP = """        results = await asyncio.gather(
            *[self._evaluate_individual(i) for i in population], return_exceptions=True)
        for ind, r in zip(population, results):
            ind.fitness = float('-inf') if isinstance(r, Exception) else float(r)
            self._eval_count += 1
"""

MUTANTS = [
    ("M1_恢复gather真并发", "ga", [(SEQ_LOOP, GATHER_LOOP)]),
    ("M2_撤GA注入", "orch", [("self._ga.set_fitness_fn(offload_fitness(self._fitness_fn))",
                              "self._ga.set_fitness_fn(self._fitness_fn)")]),
    ("M3_撤BO注入", "orch", [("self._bo.set_fitness_fn(offload_fitness(self._fitness_fn))",
                              "self._bo.set_fitness_fn(self._fitness_fn)")]),
    ("M4_撤WF_offload", "orch", [("asyncio.to_thread(asyncio.run, self._wf.analyze())",
                                  "self._wf.analyze()")]),
    ("M5_撤MC_offload", "orch", [("asyncio.to_thread(asyncio.run, self._mc.validate())",
                                  "self._mc.validate()")]),
    ("M6_撤协程透传", "off", [("if fn is None or inspect.iscoroutinefunction(fn):",
                               "if fn is None:")]),
]


def exec_mod(key, src, name):
    mod = types.ModuleType(name)
    mod.__file__ = str(ROOT / REL[key])
    mod.__package__ = PKG
    exec(compile(src, mod.__file__, "exec"), mod.__dict__)
    return mod


@contextlib.contextmanager
def patched(key, mod):
    name = MOD[key]
    parent = importlib.import_module(PKG)
    attr = name.rsplit(".", 1)[1]
    old_sys = sys.modules.get(name)
    old_attr = getattr(parent, attr, None)
    sys.modules[name] = mod
    setattr(parent, attr, mod)
    try:
        yield
    finally:
        if old_sys is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = old_sys
        setattr(parent, attr, old_attr)


def build_orch(target, pairs):
    src = SRC[target]
    for old, new in pairs:
        if old not in src:
            raise RuntimeError(f"替换锚点未命中: {old!r}")
        src = src.replace(old, new, 1)
    if target == "orch":
        return exec_mod("orch", src, "mut_orch")
    dep = exec_mod(target, src, f"mut_{target}")
    with patched(target, dep):
        return exec_mod("orch", SRC["orch"], "mut_orch")


def make(orch_mod, tmp, fitness):
    o = orch_mod.ParameterOptimizationOrchestrator(t._cfg(tmp))
    o.set_fitness_fn(fitness)
    o.set_param_defs(o.define_strategy_params("trend"))
    import numpy as np
    o.set_price_data(np.linspace(100.0, 110.0, 60))
    return o


def check_concurrency(om, tmp):
    live = {"now": 0, "peak": 0}

    def counting(params, data=None):
        live["now"] += 1
        live["peak"] = max(live["peak"], live["now"])
        try:
            return t._spin_fitness(params, data)
        finally:
            live["now"] -= 1

    orch = make(om, tmp, counting)
    res = om.OptimizationPipelineResult(strategy_name="trend", strategy="ga_only")
    asyncio.run(orch._run_ga_phase(res))
    return live["peak"] > 1, f"fitness 并发度峰值={live['peak']}（>1 即被抓住）"


def check_lag(om, tmp, phase):
    orch = make(om, tmp, t._spin_fitness)
    res = om.OptimizationPipelineResult(strategy_name="trend", strategy="full_pipeline")

    async def go():
        if phase == "ga":
            await orch._run_ga_phase(res)
        elif phase == "bo":
            await orch._run_bo_phase(res)
        elif phase == "wf":
            await orch._run_wf_phase(res)
        else:
            res.best_params = {pd.name: (pd.low + pd.high) / 2 for pd in orch._param_defs}
            await orch._run_mc_phase(res)

    ml, n, err = asyncio.run(t._measure(go))
    caught = ml >= t.MAX_LAG_S or n < 3
    return caught, f"{phase} max_lag={ml*1000:.2f}ms 心跳={n} err={err!r}"


def check_async_fitness(om, tmp):
    async def afn(params):
        await asyncio.sleep(0)
        return 2.5

    orch = make(om, tmp, afn)
    res = om.OptimizationPipelineResult(strategy_name="trend", strategy="ga_only")
    asyncio.run(orch._run_ga_phase(res))
    got = res.final_fitness
    return got != 2.5, f"异步 fitness 期望 2.5，实得 {got}（双层协程被判 -inf）"


def main():
    import psutil
    p = psutil.Process()
    p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
    print(f"priority={p.nice()} pid={p.pid}  阈值 max_lag<{t.MAX_LAG_S*1000:.0f}ms / 并发度==1 / 异步 fitness==2.5")
    ok = True
    for name, target, pairs in MUTANTS:
        om = build_orch(target, pairs)
        with tempfile.TemporaryDirectory() as d:
            tmp = pathlib.Path(d)
            if name.startswith("M1"):
                caught, detail = check_concurrency(om, tmp)
            elif name.startswith("M6"):
                caught, detail = check_async_fitness(om, tmp)
            else:
                caught, detail = check_lag(om, tmp, {"M2": "ga", "M3": "bo", "M4": "wf", "M5": "mc"}[name[:2]])
        ok = ok and caught
        print(f"{name:<20}{'被抓住(红)' if caught else '未被抓住(漏!)':<12}  {detail}")
    print("结论:", "6/6 变异体全部被测试抓住＝修复要件无冗余" if ok else "存在漏网变异体，测试判别力不足")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())