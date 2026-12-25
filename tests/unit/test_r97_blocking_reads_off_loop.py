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

**r98 追加（#428/#429/#430/#433/#437/#438，见 docs/ops/daily_report_2026-11-27.md §三）**：
装载 `b98be65` 后的观察窗里又抓到两份 MainThread dump——08:59:53 落在
`pnl_reconciler.py:267` 的 `checked_query()`，09:04:37 落在 `notebook_fallback.py:101` 的
`_is_laptop()`，09:05:08 落在 `get_kline_async` 的同步降级。两处新盲区一并钉住：
①**动态取名**——`getattr(self.okx_client, "get_positions_checked", None)` 之后再调用，
   `blocking_rest_guard` 的接收者白名单只有 `okx_client`/`_okx_client`（RECEIVER_NAMES），
   变量名一变即隐身；
②**客户端类内部**——同一个原因，`core/okx_client.py` 里 `async def get_kline_async` 的
   `self._make_request(...)` 同步降级、`get_positions_async` 的 `self._is_net_mode()`
   都以 `self` 为接收者，两把尺都不认，于是 3 处从未被登记。
"""
from __future__ import annotations

import ast
import asyncio
import subprocess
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
    # ---- r98 追加（装载 b98be65 后仍在盘上抓到的停摆，详 docs/ops/daily_report_2026-11-27.md §三）----
    # #428：06:30–06:35 那波 64 次／146 s 突发的栈顶就是 notebook_fallback.py:359 → subprocess.run
    ("risk/notebook_fallback.py", "_check_battery", "_laptop_probe_cached", "#428"),
    ("risk/notebook_fallback.py", "_sleep_prevention_loop", "_prevent_sleep", "#428"),
    # #437：`getattr(self.okx_client, "get_positions_checked", None)` 再 `checked_query()`——
    # 两把旧尺都只认 `self.okx_client.<method>` 的字面属性调用，动态取名 100% 隐身。
    ("risk/pnl_reconciler.py", "_reconcile_open_positions", "checked_query", "#437"),
    # #429：同一个宿主函数在启动路径（_monitoring.py:64）和 15 min 自动恢复循环（:606）各调一次
    ("orchestration/scheduler/_monitoring.py", "_start_monitoring_components",
     "_reconcile_event_order_state", "#429"),
    ("orchestration/scheduler/_monitoring.py", "_auto_recovery_loop",
     "_reconcile_event_order_state", "#429"),
    # #430：名字带 `_async` 的 get_positions_async 内部打同步 `_is_net_mode → _make_request`
    ("core/okx_client.py", "get_positions_async", "_is_net_mode", "#430"),
    # #438：同族第二处——`get_kline_async` 的「异步失败后降级到同步请求」直接坐在循环上，
    # 09:05:08 那份 dump 的叶子是 `_make_request → _probe_proxy_recovery → requests.get`。
    ("core/okx_client.py", "get_kline_async", "_make_request", "#438"),
    # #433：`psutil.cpu_percent(interval=0.5)` 的语义就是「睡够 0.5 s 再返回」
    ("risk/contract_risk_analyzer.py", "scan_technical_risks", "check_compute", "#433"),
    # ---- r99 追加 ----
    # #441：断连恢复后的撤单扇出＝`get_orders()` ＋ 每张挂单一次 `cancel_order()` 的同步 REST。
    # 它在 `core/okx_client.py` 内部隔了三跳（`_async_make_request_inner → _on_network_success
    # → _cancel_all_orders_after_disconnect → get_orders/cancel_order`）且接收者全是 `self`，
    # 规则 D 只展开一层、`blocking_rest_guard` 只认字面属性调用 ⇒ 两把尺同时隐身。
    # 表钉在**调用点**（`_async_make_request_inner` 里的 `to_thread(self._on_network_success)`）
    # 而不是恢复入口内部：入口只有一个名字、同步路径必须就地调用，把 async def 写进表就等于
    # 允许再长出一个「异步入口」——第 99 轮那对代理降级用例正是因为桩只认 `_on_network_success`
    # 这一个接缝而被新名字绕过（接缝分裂的代价，见 docs/ops/_r99b_red_stub_seam.txt）。
    ("core/okx_client.py", "_async_make_request_inner", "_on_network_success", "#441"),
    # ---- r102 追加（boot `9486b01` 后 95 min 窗内 10 份 MainThread dump 实测，详日报 §十三）----
    # #451：8/10 份栈都是网格 fills-history，一次对账把循环按住 2.0–3.0 s（12:27:24/12:31:30 等同族连报）。
    ("strategies/spot_grid_strategy.py", "_check_position_pnl", "_reconcile_entry_price", "#451"),
    # #456：同一个 helper 的现货马丁孪生——今日 MainThread 0 命中＝消雷，不得记成「已验通」。
    ("strategies/spot_martingale_strategy.py", "_load_active_positions",
     "_reconcile_position_from_fills", "#456"),
    # #444：#140 只收了 `_ghost_cleanup.py:52`，同一个 `_get_positions_checked` 还漏三处 async 宿主。
    ("execution/order_executor/_order_tracking.py", "_track_active_orders",
     "_get_positions_checked", "#444"),
    ("execution/order_executor/_position_eviction.py", "_verify_position_exists",
     "_get_positions_checked", "#444"),
    ("execution/order_executor/_post_order_ops.py", "_retry_conditional_orders_background",
     "_get_positions_checked", "#444"),
    # #445：维护循环里两个同步持久化。
    ("orchestration/scheduler/_signal_pipeline.py", "_algo_orders_maintenance_loop",
     "persist_monitor_state", "#445"),
    ("orchestration/scheduler/_signal_pipeline.py", "_algo_orders_maintenance_loop",
     "_persist_quality_monitor_state", "#445"),
    # #443：`psutil.cpu_percent(interval=0.1)`／`virtual_memory()` 的语义就是睡够再返回。
    ("kernel/apm_monitor.py", "monitor_loop", "_update_resource_metrics", "#443"),
    ("monitoring/metrics_collector.py", "_collect_system_metrics", "virtual_memory", "#443"),
    # ---- r105 追加（预取证 docs/ops/_stall_attr_20261127_tables.txt §四–§八／§十一）----
    # #465：300 s 审计链落盘循环裸调 persist_audit_chain（open('w')+json.dump(indent=2)，
    # 盘上 5,485,221 B／3,687 条，满 cap 10,000 时离线量到 ≈0.49 s/tick）。
    ("orchestration/scheduler/_decision_loops.py", "_audit_chain_persist_loop",
     "persist_audit_chain", "#465"),
    # #468：async def _maybe_vacuum 里 sqlite3.connect/PRAGMA/cursor.execute("VACUUM") 全同步，
    # 四次实测 1.75–2.46 s 只回收 156–240 KB；表钉在新 helper `_vacuum_blocking` 的卸载点。
    ("core/data_cleaner.py", "_maybe_vacuum", "_vacuum_blocking", "#468"),
    # #466：只卸载**只读取数**（equity/positions），门禁本体 check_prelaunch_gate 仍留循环
    # ＝blocking_rest_guard 头部「这 8 处故意留着」的显式决策；反向约束钉在
    # tests/unit/test_r105_loop_offload_batch.py::test_466_gate_body_stays_on_loop。
    ("core/strategy_stress_opening_gate.py", "_prefetch_stress_gate_inputs",
     "_collect_stress_gate_inputs", "#466"),
    # #471：boot 权益同步 future.result(timeout=10) 在循环线程上阻塞等 REST（3/3 次 boot 命中），
    # 整段挪到 main() 的 to_thread；顺序（预取先于 TradingScheduler 构造）另钉在 r105 用例里。
    ("main.py", "main", "fetch_boot_account_info_blocking", "#471"),
    # ---- r106 追加（预取证 docs/ops/_r106_pre_evidence.txt §二／§三）----
    # #479：persist_audit_chain 全仓三个调用点，r105 只卸载了 :1088 那一处。
    # :717 在 async _decision_engine_loop 里每 300 s（60 s × persist_counter>=5）
    # 于循环线程上写 5.5 MB（单线程实测 0.25 s），且成功时零日志。
    # 卸载它的前置条件＝#481 先把两个写者串行化（无锁 open('w') 交错写，
    # 载荷分歧 1 条即可复现坏文件 8/12，见 docs/ops/_r106_persist_race_probe.py.txt）。
    ("orchestration/scheduler/_decision_loops.py", "_decision_engine_loop",
     "persist_audit_chain", "#479"),
    # ---- r108 追加（#490：r486-load 装载窗 12:11:03 dump，boot `00a3f3c`）----
    # 栈＝`Scheduler.start → _monitoring:74 _start_monitoring_components →
    # _reconcile_stop_loss_states:89 → get_positions:1972 → _make_request`，同步 REST 按住循环 2.49 s。
    # `orchestration/` 整个目录不在 blocking_rest_guard 的 PRODUCTION_DIRS 里——两把旧尺对这里失明，
    # 与 #415 的「跨 mixin 看不见」是同一族盲区的又一档。
    ("orchestration/scheduler/_monitoring.py", "_start_monitoring_components",
     "_reconcile_stop_loss_states", "#490"),
    # ---- r109 追加（#482/#483：r106 boot 11:27:33 起 14.38 s 窗口里的同步段）----
    # #482：同步 __init__ 链上 load_audit_chain 读 5.2 MB／3,687 条（≈147 ms 构造）按住循环；
    # #483：prefetch_fee→get_account_trade_fee→_make_request→proxy 同链（12:09:39 dump 的栈叶）。
    # 两处都搬到 Scheduler.start() 首步 to_thread；helper 本体保持同步（test_helpers_stayed_sync 钉）。
    ("orchestration/scheduler/_scheduler.py", "start", "load_audit_chain", "#482"),
    ("orchestration/scheduler/_scheduler.py", "start", "prefetch_fee", "#483"),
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
    """被 `asyncio.to_thread(...)`／`run_in_executor(...)`／`critical_to_thread(owner, ...)` 包住的子树节点 id。"""
    off = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Attribute)
                    and f.attr in ("to_thread", "run_in_executor", "critical_to_thread")) \
                    or (isinstance(f, ast.Name) and f.id == "critical_to_thread"):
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
        elif isinstance(node, ast.Call) and node.args:
            f = node.func
            is_offload = (isinstance(f, ast.Attribute)
                          and f.attr in ("to_thread", "critical_to_thread")) \
                or (isinstance(f, ast.Name) and f.id == "critical_to_thread")
            if is_offload:
                for a in node.args:
                    if (isinstance(a, ast.Attribute) and a.attr == helper) or \
                       (isinstance(a, ast.Name) and a.id == helper):
                        off.append(a)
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
    # #435：先判「有没有直接调用」，再判「站点还在不在」。原顺序会把「未卸载」报成
    # 「站点表已过期」（改前红证 19 条全是后者），误导下轮把修好的表再改一遍。
    assert not direct, (
        f"{item} 回归：{rel}:{fn_name}() 第 {[c.lineno for c in direct]} 行又在事件循环线程上"
        f"直接调用同步 helper {helper}()（跨 mixin，规则 D 看不见）")
    assert off, f"{rel}:{fn_name}() 已不再调用 {helper}() ⇒ 站点表需同步更新（门禁不得静默空跑）"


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
    ("risk.notebook_fallback", "NotebookFallbackControl", "_is_laptop"),
    ("risk.notebook_fallback", "NotebookFallbackControl", "_laptop_probe_cached"),
    ("risk.notebook_fallback", "NotebookFallbackControl", "_prevent_sleep"),
    ("orchestration.scheduler._monitoring", "MonitoringMixin", "_reconcile_event_order_state"),
    ("orchestration.scheduler._monitoring", "MonitoringMixin", "_reconcile_stop_loss_states"),
    ("core.okx_client", "OKXClient", "_is_net_mode"),
    ("core.okx_client", "OKXClient", "_make_request"),
    ("core.okx_client", "OKXClient", "get_positions_checked"),
    ("risk.contract_risk_analyzer", "TechnicalRiskDetector", "check_compute"),
    # r99 #441：入口按调用方分两个（同步就地撤／异步卸载），两个 helper 本体都得留在同步形态
    ("core.okx_client", "OKXClient", "_on_network_success"),
    ("core.okx_client", "OKXClient", "_cancel_all_orders_after_disconnect"),
    # r109 #482/#483：两个 boot helper 本体保持同步（卸载只发生在 start() 调用点）
    ("decision.intelligent_decision_engine", "IntelligentDecisionEngine", "load_audit_chain"),
    ("core.trade_cost_analyzer", "TradeCostAnalyzer", "prefetch_fee"),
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


# --------------------------------------------------------------------------
# r98 追加：运行时正证 + 「只搬线程/加缓存，不改判定」语义钉
# --------------------------------------------------------------------------
def test_battery_probe_runs_off_loop():
    """#428：`_check_battery` 的笔记本探测（powercfg 子进程）必须离开事件循环线程。"""
    from risk.notebook_fallback import NotebookFallbackControl

    seen = {}

    def _probe():
        seen["ident"] = threading.get_ident()
        raise _Probe("stop inside the laptop probe")

    host = NotebookFallbackControl.__new__(NotebookFallbackControl)
    host._is_laptop = _probe
    with pytest.raises(_Probe):
        asyncio.run(host._check_battery())
    assert seen.get("ident") is not None, "电池探测没被调用＝探针失去判别力"
    assert seen["ident"] != _main_ident(), "#428：_is_laptop 仍跑在事件循环线程上"


def test_sleep_prevention_runs_off_loop():
    """#428：`_prevent_sleep` 的三次 powercfg 同样不得压在循环上（每 60 s 一轮）。"""
    from risk.notebook_fallback import NotebookFallbackControl

    seen = {}

    def _probe():
        seen["ident"] = threading.get_ident()
        raise _Probe("stop inside prevent-sleep")

    host = NotebookFallbackControl.__new__(NotebookFallbackControl)
    host._prevent_sleep = _probe
    host._sleep_prevention_active = True
    host._running = True
    with pytest.raises(_Probe):
        asyncio.run(host._sleep_prevention_loop())
    assert seen.get("ident") is not None, "防休眠没被调用＝探针失去判别力"
    assert seen["ident"] != _main_ident(), "#428：_prevent_sleep 仍跑在事件循环线程上"


def test_pnl_reconciler_positions_query_runs_off_loop():
    """#437：`getattr(self.okx_client,'get_positions_checked')` 之后再调用——旧尺看不见，本轮钉住。"""
    from risk.pnl_reconciler import PnLReconciler

    seen = {}

    def _checked():
        seen["ident"] = threading.get_ident()
        raise _Probe("stop inside the checked positions query")

    class _Client:
        get_positions_checked = staticmethod(_checked)

    host = PnLReconciler.__new__(PnLReconciler)
    host.okx_client = _Client()
    with pytest.raises(_Probe):
        asyncio.run(host._reconcile_open_positions())
    assert seen.get("ident") is not None, "对账没走持仓查询＝探针失去判别力"
    assert seen["ident"] != _main_ident(), "#437：get_positions_checked 仍跑在事件循环线程上"


def test_net_mode_query_runs_off_loop():
    """#430：`get_positions_async` 里的 `_is_net_mode` 会打同步 REST，TTL 过期即冻循环。"""
    from core.okx_client import OKXClient

    class _Stub:
        def __init__(self):
            self.ident = None

        async def _async_make_request(self, method, path, params=None, body=None):
            return {"code": "0", "data": [{"pos": "1"}]}

        def _is_net_mode(self):
            self.ident = threading.get_ident()
            raise _Probe("stop inside the posMode query")

        def _normalize_net_positions(self, rows):
            return rows

    stub = _Stub()
    with pytest.raises(_Probe):
        asyncio.run(OKXClient.get_positions_async(stub))
    assert stub.ident is not None, "净仓模式判定没被调用＝探针失去判别力"
    assert stub.ident != _main_ident(), "#430：_is_net_mode 仍跑在事件循环线程上"


def test_kline_sync_fallback_runs_off_loop():
    """#438：`get_kline_async` 的同步降级（09:05:08 那份 dump 的现场）必须整段离开循环。"""
    from core.okx_client import OKXClient

    class _Stub:
        def __init__(self):
            self.ident = None
            self._kline_cache = {}
            self._network_healthy = True

        def __getattr__(self, name):
            return lambda *a, **k: None

        async def _async_make_request(self, method, path, params=None, body=None):
            return None  # 与 09:05:08 那份 dump 同形：异步请求返回 None 才触发同步降级

        def _make_request(self, method, path, params=None, body=None):
            self.ident = threading.get_ident()
            raise _Probe("stop inside the sync kline fallback")

    stub = _Stub()
    with pytest.raises(_Probe):
        asyncio.run(OKXClient.get_kline_async(stub, "BTC-USDT-SWAP", "5m", 100))
    assert stub.ident is not None, "异步失败后没走同步降级＝探针失去判别力"
    assert stub.ident != _main_ident(), "#438：_make_request 同步降级仍跑在事件循环线程上"


def test_laptop_probe_only_reachable_via_cache():
    """#428 的收口点：`_is_laptop` 只允许被 `_laptop_probe_cached` 调用，别处再调即红。"""
    tree = _parse("risk/notebook_fallback.py")
    callers = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and _call_name(call) == "_is_laptop" \
                        and node.name != "_is_laptop":
                    callers.append(node.name)
    assert callers == ["_laptop_probe_cached"], f"_is_laptop 出现新调用点：{callers}"


def test_laptop_probe_cached_across_battery_checks(monkeypatch):
    """#428 的缓存只是「别每次都 spawn 子进程」：判定值必须与直调一致，且失败仍按原样回 True。"""
    import risk.notebook_fallback as nb

    calls = []

    def _fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="Scheme Aliases\n", stderr="")

    monkeypatch.setattr(nb.subprocess, "run", _fake_run)
    monkeypatch.setattr(nb.platform, "system", lambda: "Windows")
    monkeypatch.setattr(nb.psutil, "sensors_battery", lambda: None)

    host = nb.NotebookFallbackControl.__new__(nb.NotebookFallbackControl)
    host._battery_critical, host._battery_warning, host._battery_normal = 10, 30, 50
    host._is_battery_mode, host._battery_level = False, 100

    direct = host._is_laptop()
    calls.clear()  # 只计「循环侧」的 spawn：两轮 _check_battery 合计必须 ≤1 次
    asyncio.run(host._check_battery())
    asyncio.run(host._check_battery())
    assert direct is False, "无 Battery 字样应判非笔记本（本轮不得改判定）"
    assert host._laptop_probe_cached() is direct, "缓存值与直调不一致＝判定被改动"
    assert len([c for c in calls if c[:2] == ["powercfg", "/query"]]) == 1, \
        f"#428：电池探测每 10 s 重复 spawn 子进程（本轮共 {len(calls)} 次）"

    boom = []

    def _raise(cmd, **kwargs):
        boom.append(list(cmd))
        raise OSError("powercfg unavailable")

    host2 = nb.NotebookFallbackControl.__new__(nb.NotebookFallbackControl)
    host2._battery_critical, host2._battery_warning, host2._battery_normal = 10, 30, 50
    host2._is_battery_mode, host2._battery_level = False, 100
    monkeypatch.setattr(nb.subprocess, "run", _raise)
    assert host2._is_laptop() is True, "探测失败必须仍按笔记本处理（fail-open，不得借本轮削弱）"


# --------------------------------------------------------------------------
# r108 追加：#490 启动对账的持仓查询必须离开事件循环线程
# --------------------------------------------------------------------------
def test_startup_stop_loss_reconcile_runs_off_loop():
    """#490：boot 启动对账的 get_positions 是同步 REST（12:11:03 dump 按住循环 2.49 s）。"""
    from orchestration.scheduler._monitoring import MonitoringMixin

    seen = {}

    def _probe():
        seen["ident"] = threading.get_ident()
        raise _Probe("stop inside the stop-loss reconcile")

    class _Metrics:
        def start_collection(self, interval_seconds=60):
            pass

    host = MonitoringMixin.__new__(MonitoringMixin)
    host.metrics_collector = _Metrics()
    host._register_task = lambda name, coro: coro.close()
    host.wire_authorization_chain = lambda: False
    host._reconcile_event_order_state = lambda from_ts=None: None
    host._reconcile_stop_loss_states = _probe
    with pytest.raises(_Probe):
        asyncio.run(host._start_monitoring_components())
    assert seen.get("ident") is not None, "启动对账没被调用＝探针失去判别力"
    assert seen["ident"] != _main_ident(), \
        "#490：_reconcile_stop_loss_states（get_positions）仍跑在事件循环线程上"

