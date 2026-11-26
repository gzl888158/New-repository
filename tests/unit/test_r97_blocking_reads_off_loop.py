"""r97 #415/#416/#417/#418：四条链上的同步阻塞必须离开事件循环线程。

实盘证据（docs/ops/daily_report_2026-11-26.md §24.3/§24.4，r94 窗 24 份 loop_lag_monitor dump）：
- **#415** 网格自身：`_get_symbol_net_position` 2/24（其内含 `time.sleep(0.1)` 重试＝整段留在循环上）、
  `get_account_info`／`_get_effective_capital` 6/24；
- **#416** 贡献度分析链：`analyze → contribution_analyzer.py:879 get_positions → _make_request` 7/24
  （#400 只收了 `get_active_position_count` 那一处，不得读成 `get_positions` 已全下线）；
- **#417** 策略信号链：`_monitor_loop → _check_signals → _trend_base.py:229 _calculate_quantity
  → _get_effective_capital → get_account_info` 6/24；
- **#418** 优化链：`_analysis.py:227 _optimization_loop → optimize_all_strategies:275
  → analyze_all_strategies`（热点叶 `_calculate_max_drawdown`，重算而非 REST）。

**为什么既有守卫抓不到**：`scripts/blocking_rest_guard.py` 只抓 async 里**直接**调 okx_client，
`scripts/blocking_rest_transitive.py`（规则 D）只在**单个类体**内展开 self 调用——本批 16 个调用点的
宿主与 helper 分属同一条继承链上的不同 mixin 文件（`_grid_order.py` 调 `_config_init.py`、
`_check_signals` 调 `_trend_base.py`），两处守卫的公共盲区。⇒ 本文件用显式站点表把这 16 处钉成常驻门禁。

**修法的边界（不许越界）**：只把调用点搬进 `asyncio.to_thread`，helper 本体一字不改、
**仍是同步函数**（同步调用方含非 asyncio 路径要照常工作），不动任何阈值／护栏／下单参数。
"""
from __future__ import annotations

import ast
import asyncio
import threading
from pathlib import Path
from typing import Optional

import pytest

_REPO = Path(__file__).resolve().parents[2]

# (相对路径, 宿主 async 函数, 必须被卸载的同步 helper, 台账项)
BLOCKING_SITES = [
    ("strategies/grid_strategy/_grid_order.py", "_trigger_grid_order",
     "_get_existing_symbol_margin", "#415"),
    ("strategies/grid_strategy/_grid_strategy.py", "_rebuild_stale_grid",
     "_get_symbol_net_position", "#415"),
    ("strategies/grid_strategy/_stop_loss.py", "_trigger_stop_loss",
     "_get_symbol_side_position", "#415"),
    ("strategies/grid_strategy/_trend_mode.py", "_switch_to_trend_mode",
     "_get_effective_capital", "#415"),
    ("orchestration/quant_agi_orchestrator/_perception.py", "_perceive",
     "analyze", "#416"),
    ("orchestration/scheduler/_analysis.py", "_contribution_analysis_loop",
     "get_capital_reallocation_suggestions", "#416"),
    ("orchestration/scheduler/_analysis.py", "_contribution_analysis_loop",
     "persist_snapshot", "#416"),
    ("analysis/intelligent_analysis_agent.py", "generate_optimization_report",
     "get_capital_reallocation_suggestions", "#416"),
    ("analysis/intelligent_analysis_agent.py", "generate_analysis_report",
     "analyze_strategy_direction", "#416"),
    ("analysis/strategy_optimizer.py", "optimize_all_strategies",
     "analyze_all_strategies", "#418"),
    ("strategies/ema_trend_strategy.py", "_check_signals", "_calculate_quantity", "#417"),
    ("strategies/donchian_breakout_strategy.py", "_check_signals", "_calculate_quantity", "#417"),
    ("strategies/momentum_rotation_strategy.py", "_check_signals", "_calculate_quantity", "#417"),
    ("strategies/sniper_strategy.py", "_check_signals", "_calculate_quantity", "#417"),
    ("strategies/bollinger_mean_reversion_strategy.py", "_check_signals",
     "_calculate_quantity", "#417"),
    ("strategies/oscillation_harvest_strategy.py", "_check_signals", "_calculate_quantity", "#417"),
]


# --------------------------------------------------------------------------
# AST 谓词
# --------------------------------------------------------------------------
def _parse(rel: str) -> ast.Module:
    return ast.parse((_REPO / rel).read_text(encoding="utf-8-sig"))


def _async_fn(tree: ast.Module, name: str) -> Optional[ast.AsyncFunctionDef]:
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    return None


def _offloaded_subtrees(fn: ast.AST) -> set:
    """被 `asyncio.to_thread(...)`／`run_in_executor(...)` 包住的子树节点 id。"""
    off = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ("to_thread", "run_in_executor"):
            off.update(id(sub) for sub in ast.walk(node))
    return off


def _call_name(call: ast.Call) -> Optional[str]:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _classify(fn: ast.AST, helper: str):
    """返回 (直接调用点, 已卸载点)。已卸载＝在 to_thread 子树内，或作为 to_thread 的首个函数实参。"""
    direct, off = [], []
    off_ids = _offloaded_subtrees(fn)
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and _call_name(node) == helper:
            (off if id(node) in off_ids else direct).append(node)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "to_thread" and node.args:
            a0 = node.args[0]
            if (isinstance(a0, ast.Attribute) and a0.attr == helper) or \
               (isinstance(a0, ast.Name) and a0.id == helper):
                off.append(a0)
    return direct, off


def test_ast_predicate_is_falsifiable():
    """门禁自身必须可证伪：直接调用要被认出，卸载写法要被放行，缺站点要报零命中。"""
    bad = ast.parse(
        "class X:\n"
        "    async def run(self):\n"
        "        v = self._get_effective_capital()\n"
        "        return v\n")
    good = ast.parse(
        "class X:\n"
        "    async def run(self):\n"
        "        v = await asyncio.to_thread(self._get_effective_capital)\n"
        "        return v\n")
    absent = ast.parse("class X:\n    async def run(self):\n        return 1\n")
    fn_bad = _async_fn(bad, "run")
    fn_good = _async_fn(good, "run")
    fn_absent = _async_fn(absent, "run")
    assert _classify(fn_bad, "_get_effective_capital")[0], "直接调用没被抓出来＝门禁恒真"
    assert _classify(fn_good, "_get_effective_capital")[1], "to_thread 写法被误判成阻塞"
    d, o = _classify(fn_absent, "_get_effective_capital")
    assert not d and not o, "空函数不应命中"


@pytest.mark.parametrize("rel,fn_name,helper,item", BLOCKING_SITES)
def test_blocking_helper_call_is_offloaded(rel, fn_name, helper, item):
    tree = _parse(rel)
    fn = _async_fn(tree, fn_name)
    assert fn is not None, f"{rel} 里找不到 async def {fn_name} ⇒ 站点表已过期，请先修表"
    direct, off = _classify(fn, helper)
    assert off, f"{rel}:{fn_name}() 已不再调用 {helper}() ⇒ 站点表需同步更新（门禁不得静默空跑）"
    assert not direct, (
        f"{item} 回归：{rel}:{fn_name}() 第 {[c.lineno for c in direct]} 行又在事件循环线程上"
        f"直接调用同步 helper {helper}()（跨 mixin，规则 D 看不见）")


# --------------------------------------------------------------------------
# 运行时正证：真实调用链上，helper 的执行线程 ≠ 事件循环线程
# （判据用线程 ident，不用耗时阈值——耗时法在快机器上会假绿，#140 的教训）
# --------------------------------------------------------------------------
class _Probe(BaseException):
    """哨兵必须逃过生产代码里的 `except Exception`，才能停在被卸载的那一行。"""


def _main_ident():
    return threading.get_ident()


def test_grid_rebuild_reads_net_position_off_loop():
    from strategies.grid_strategy import GridStrategy

    seen = {}

    def _probe(symbol):
        seen["ident"] = threading.get_ident()
        raise _Probe("stop after the offloaded read")

    host = GridStrategy.__new__(GridStrategy)
    host._get_symbol_net_position = _probe
    with pytest.raises(_Probe):
        asyncio.run(host._rebuild_stale_grid("X-USDT-SWAP"))
    assert seen.get("ident") is not None, "网格重建没走到净持仓查询＝探针失去判别力"
    assert seen["ident"] != _main_ident(), "#415：_get_symbol_net_position 仍跑在事件循环线程上"


def test_agi_perception_analyze_runs_off_loop():
    from orchestration.quant_agi_orchestrator._perception import PerceptionMixin

    seen = {}

    def _probe(*args, **kwargs):
        seen["ident"] = threading.get_ident()
        raise _Probe("stop after the offloaded analyze")

    class _Analyzer:
        analyze = staticmethod(_probe)

    class _Host(PerceptionMixin):
        regime_arbiter = None
        regime_engine = None

    host = _Host()
    host.contribution_analyzer = _Analyzer()
    with pytest.raises(_Probe):
        asyncio.run(host._perceive())
    assert seen.get("ident") is not None, "感知阶段没调用 analyze＝探针失去判别力"
    assert seen["ident"] != _main_ident(), "#416：contribution_analyzer.analyze 仍跑在事件循环线程上"


def test_optimizer_analysis_runs_off_loop():
    from analysis.strategy_optimizer import StrategyOptimizer

    seen = {}

    def _probe(since=None):
        seen["ident"] = threading.get_ident()
        raise _Probe("stop after the offloaded analysis")

    class _Analyzer:
        analyze_all_strategies = staticmethod(_probe)

    host = StrategyOptimizer.__new__(StrategyOptimizer)
    host.analyzer = _Analyzer()
    with pytest.raises(_Probe):
        asyncio.run(host.optimize_all_strategies())
    assert seen.get("ident") is not None, "优化链没调用 analyze_all_strategies＝探针失去判别力"
    assert seen["ident"] != _main_ident(), "#418：7 天全量重算仍跑在事件循环线程上"


# --------------------------------------------------------------------------
# 语义不得改变：卸载只搬线程，结果与同步调用逐字段相同
# --------------------------------------------------------------------------
class _FakeClient:
    def __init__(self):
        self.thread_idents = []

    def get_account_info(self):
        self.thread_idents.append(threading.get_ident())
        return {"totalEq": "120.0", "details": [{"ccy": "USDT", "eq": "120.0"}]}

    def coin_to_contracts(self, symbol, coins):
        return coins * 100.0

    def round_quantity_to_lot(self, symbol, contracts, round_up=False):
        return float(int(contracts))

    def contracts_to_coins(self, symbol, contracts):
        return contracts / 100.0


def _trend_host():
    from strategies._trend_base import TrendStrategyBase

    class _Host(TrendStrategyBase):
        async def _check_signals(self):
            return None

        async def _manage_positions(self):
            return None

        def _get_risk_params(self):
            return {}

    host = _Host.__new__(_Host)
    host._strategy_name = "probe"
    host.okx_client = _FakeClient()
    host.config = {"trading": {"trading_capital_ratio": 0.95}, "currencies": {},
                   "leverage_tiers": {"absolute_max": 10}}
    host._cfg = {"max_position_usdt": 0}
    host._adaptive_controller = None
    host._capital_allocation = 0.2
    host._position_manager = None
    host._single_symbol_ratio = 0.25
    host._leverage = 3
    host._capital_cache_value = 0.0
    host._capital_cache_ts = 0.0
    host._capital_cache_ttl = 30.0
    return host


def test_calculate_quantity_result_identical_on_and_off_loop():
    host = _trend_host()
    sync_res = host._calculate_quantity("BTC-USDT-SWAP", 60000.0)
    host._capital_cache_ts = 0.0  # 让线程版重新取一次权益，比较的是完整路径
    async def _go():
        return await asyncio.to_thread(host._calculate_quantity, "BTC-USDT-SWAP", 60000.0)
    thread_res = asyncio.run(_go())
    assert thread_res == sync_res, f"#417 卸载改变了下单量：{sync_res} → {thread_res}"
    assert host.okx_client.thread_idents[-1] != _main_ident(), \
        "#417：_calculate_quantity 里的权益 REST 仍跑在事件循环线程上"


@pytest.mark.parametrize("host_and_name", [
    ("strategies._trend_base", "TrendStrategyBase", "_get_effective_capital"),
    ("strategies._trend_base", "TrendStrategyBase", "_calculate_quantity"),
    ("strategies.grid_strategy._config_init", "ConfigInitMixin", "_get_symbol_net_position"),
    ("strategies.grid_strategy._config_init", "ConfigInitMixin", "_get_existing_symbol_margin"),
    ("strategies.grid_strategy._config_init", "ConfigInitMixin", "_get_symbol_side_position"),
    ("analysis.contribution_analyzer", "ContributionAnalyzer", "analyze"),
    ("analysis.historical_analyzer", "HistoricalAnalyzer", "analyze_all_strategies"),
])
def test_helpers_stayed_sync(host_and_name):
    """卸载发生在调用点：helper 本体不得被改成 async（否则同步调用方全炸）。"""
    module_name, cls_name, meth = host_and_name
    mod = __import__(module_name, fromlist=[cls_name])
    fn = getattr(getattr(mod, cls_name), meth)
    assert not asyncio.iscoroutinefunction(fn), f"{cls_name}.{meth} 被改成了 async，越界"


def test_grid_net_position_retry_semantics_untouched():
    """`_get_symbol_net_position` 的「空结果 sleep 后重试一次」语义必须原样保留——本轮只搬线程。"""
    tree = _parse("strategies/grid_strategy/_config_init.py")
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_get_symbol_net_position")
    client_calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute) and n.func.attr == "get_positions"]
    sleeps = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
              and isinstance(n.func, ast.Attribute) and n.func.attr == "sleep"]
    assert len(client_calls) == 2 and len(sleeps) == 1, \
        f"重试语义被改动：get_positions×{len(client_calls)} sleep×{len(sleeps)}"
