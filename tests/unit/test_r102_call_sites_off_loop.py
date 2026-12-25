"""r102 调用点卸载批（#451／#456／#444／#445／#443）：九处同步调用必须离开事件循环线程。

**实测出处**＝`logs/trading_2026-11-27.log` 里 boot 件 `9486b01`（11:40:41→13:12:26，92 min）
`kernel.loop_lag_monitor` 打出的 **10 份 MainThread dump**（窗内 20 条停摆行、`blocked_total` 增量
43.6 s、`stalls` 计数 +19、最大 lag 3.00 s；dump 受 `dump_min_interval=30 s` 节流，
故「份数」与「秒数」两把尺必须一起引用）：

| 时刻 | 深帧（装载件行号） | 链 |
|---|---|---|
| 11:40:43 | `_config_builder.py:271` | boot 一次性，非本轮对象 |
| 11:47:59 / 11:55:21 / 12:27:24 / 12:31:30 / 12:33:12 / 12:34:50 / 12:44:16 / 13:05:07 | `core/okx_client.py:1233 session.get` | **`spot_grid_strategy.py:943 _position_monitor_loop → :1053 _check_position_pnl → :976 _reconcile_entry_price → :956 _fetch_recent_fills_from_okx`＝#451，8/10 份** |
| 12:42:16 | `core/okx_client.py:1206 time.sleep` | `_trend_base.py:601 _monitor_loop → ema_trend_strategy.py:98 → :332 _round_price → round_price_to_tick:1874 → get_instrument_info:1748`＝限速器就地睡，另登 **#455**，本轮不修（接缝设计未定，见 §13.4） |

- **#451 的重复付账机制**（取证更正见下）：`reconciled entry price from fills` 全天 **95 条**，
  其中 **ETH-USDT 同一个值 1699.0667 占 93 条**、boot 窗 **49 条**、间隔 ≈110 s＝`_position_check_interval`
  的节拍——即「每 tick 重付一次 2 s 级同步 REST」。源头不是对账失败，而是 `:1132-1136` 的平仓分支：
  ETH-USDT 现货今日 **94 次 `take profit triggered`**，每次 `_close_position` 都 `del _active_positions`＋
  `discard(_reconciled_symbols)`，而委托终态是 `rejected`（`_executor.py:1912 P10 ghost position skip`），
  仓位没动 ⇒ 下一 tick 重新对账重新止盈＝**另登 #460**（死循环本体），本轮只把付账动作搬出循环。
- **取证更正（我自己的 r102 前口径）**：先前写「fills-history 今日 0 次成功对账、
  `no fills data for reconciliation` 全天 44 条／boot 窗 17 条、6 个 symbol」**全部为假**——
  实测 `no fills data for reconciliation` 全天 **0 条**、`reconcile` 只涉及 **ETH-USDT / XRP-USDT** 两个币。
  重复付账成立靠的是上面「同值 93 次」这一条，不是失败重试；判据换掉后结论方向不变、量级变小。
- **#456** 同 helper 的现货马丁孪生：`spot_martingale_strategy.py:473 async _load_active_positions
  → :523 _reconcile_position_from_fills → :421 _make_request`。今日 MainThread **0 命中**＝
  消掉同一颗雷，**不得记成「已验通」**。
- **#444** 同一个 `self._get_positions_checked()`：#140 只收了 `_ghost_cleanup.py:52`，
  漏网三处宿主全是 `async def`——`_order_tracking.py:809`（`async _track_active_orders` ＠94）、
  `_position_eviction.py:81`（`async _verify_position_exists` ＠73）、
  `_post_order_ops.py:157`（`async _retry_conditional_orders_background` ＠138）。
  `_position_eviction.py:167/195` **不动**＝它们在同步 `_get_dynamic_max_positions` 里，
  唯一 async 调用方已卸载。
- **#445** `_signal_pipeline.py:439/441` 两个同步持久化坐在 `async _algo_orders_maintenance_loop`（＠405）里。
- **#443** `kernel/apm_monitor.py:393`（嵌套 `async def monitor_loop` ＠391）每 `_monitor_interval=5` s
  同步调 `_update_resource_metrics`，其 `:365` 是 `psutil.cpu_percent(interval=0.1)`——语义就是「睡够 0.1 s 再返回」；
  `monitoring/metrics_collector.py:281` 的 `psutil.virtual_memory()` 同族（`:278` 的 cpu_percent 早已 `to_thread`）。

**#452 本轮撤回**（与 #447 同类＝我的取证口径错误，不是生产缺陷）：r99 收尾把 11:55:21 记成
`spot_grid_strategy.py:195 _get_effective_capital → spot_grid_capital.py:25 → get_account_info:2045`
的 MainThread 停摆，但按线程分栏重算后该链落在 **`asyncio_8` 工作线程**＝早已卸载；
MainThread 上的 `_trend_base.py:184` 25 份全在 boot 前的旧件，boot 窗 0 份。

**修法的边界（不许越界）**：只把调用点搬进 `asyncio.to_thread`，helper 本体一字不改、
**仍是同步函数**（同步调用方要照常工作）；不动任何阈值／护栏／下单参数；
#451 的「每 symbol 只对账一次」与 `:1042`／`:1136` 两处 `discard` 语义原样保留——
掐掉 #460 那条死循环（让止盈信号真正落地或让它别反复登记）是另一件事，须另签。
同批只取证不修的还有 **#459**：`_executor.py:1919` 调 `sqlite_storage.delete_open_record(symbol, pos_side)`，
而 `data/sqlite_storage.py` 里**根本没有这个方法**（真实 API 是 `:609 close_open_record(symbol, strategy_name, exit_reason)`，
位次也对不上）⇒ 今日 **98/98** 次 ghost 清理全部抛 `'SQLiteStorage' object has no attribute 'delete_open_record'`
并被 `except Exception` 降级成 DEBUG；`data/sqlite_storage.py:613-615` 的注释正是同一块的碑文。
"""
from __future__ import annotations

import ast
import asyncio
import threading
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]

# r102 批次必须常驻在 r97 那张站点表里（表若被删行，门禁就静默空跑）
R102_ROWS = [
    ("strategies/spot_grid_strategy.py", "_check_position_pnl", "_reconcile_entry_price", "#451"),
    ("strategies/spot_martingale_strategy.py", "_load_active_positions",
     "_reconcile_position_from_fills", "#456"),
    ("execution/order_executor/_order_tracking.py", "_track_active_orders",
     "_get_positions_checked", "#444"),
    ("execution/order_executor/_position_eviction.py", "_verify_position_exists",
     "_get_positions_checked", "#444"),
    ("execution/order_executor/_post_order_ops.py", "_retry_conditional_orders_background",
     "_get_positions_checked", "#444"),
    ("orchestration/scheduler/_signal_pipeline.py", "_algo_orders_maintenance_loop",
     "persist_monitor_state", "#445"),
    ("orchestration/scheduler/_signal_pipeline.py", "_algo_orders_maintenance_loop",
     "_persist_quality_monitor_state", "#445"),
    ("kernel/apm_monitor.py", "monitor_loop", "_update_resource_metrics", "#443"),
    ("monitoring/metrics_collector.py", "_collect_system_metrics", "virtual_memory", "#443"),
]


class _Probe(BaseException):
    """哨兵必须逃过生产代码里的 `except Exception`，才能停在被卸载的那一行。"""


def _main_ident():
    return threading.get_ident()


# --------------------------------------------------------------------------
# 常驻表的完整性：r102 九行必须在，且行里的宿主函数名／helper 名不得是杜撰
# --------------------------------------------------------------------------
def test_r102_rows_are_registered_in_the_standing_gate():
    src = (_REPO / "tests/unit/test_r97_blocking_reads_off_loop.py").read_text(encoding="utf-8-sig")
    assert "r102 追加" in src, "r102 的站点行没写进常驻表"
    for rel, fn, helper, item in R102_ROWS:
        assert f'"{fn}"' in src and f'"{helper}"' in src, f"{item} 缺行：{fn} / {helper}"
        assert item in src, f"{item} 未出现在常驻表注释里"


def _async_host(tree, name):
    return next((n for n in ast.walk(tree)
                 if isinstance(n, ast.AsyncFunctionDef) and n.name == name), None)


def _site_nodes(host, helper):
    """返回 (裸调用数, 已卸载引用数)。

    `to_thread(self.helper)` 里 helper 是 **Attribute 实参**而不是 Call——只按 Call 找会把
    刚卸载好的站点读成「表已过期」（#442 那一族假红的反向）。
    """
    off_ids = set()
    for node in ast.walk(host):
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Attribute)
                    and f.attr in ("to_thread", "run_in_executor", "critical_to_thread")) \
                    or (isinstance(f, ast.Name) and f.id == "critical_to_thread"):
                off_ids.update(id(s) for s in ast.walk(node))
    bare = off = 0
    for node in ast.walk(host):
        if isinstance(node, ast.Call):
            nm = node.func.attr if isinstance(node.func, ast.Attribute) else \
                (node.func.id if isinstance(node.func, ast.Name) else None)
            if nm == helper:
                bare += id(node) not in off_ids
                off += id(node) in off_ids
        elif isinstance(node, ast.Attribute) and node.attr == helper:
            parent_is_arg = any(
                isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                and c.func.attr in ("to_thread", "run_in_executor") and c.args
                and c.args[0] is node
                for c in ast.walk(host))
            off += 1 if (parent_is_arg or id(node) in off_ids) else 0
    return bare, off


def test_site_predicate_is_falsifiable():
    """谓词自身必须可证伪：裸调用记「在循环上」，to_thread 首参记「已卸载」，缺站点记 0。"""
    bare = ast.parse("class X:\n    async def run(self):\n"
                     "        v = self._reconcile_entry_price()\n        return v\n")
    off = ast.parse("class X:\n    async def run(self):\n"
                    "        v = await asyncio.to_thread(self._reconcile_entry_price)\n        return v\n")
    absent = ast.parse("class X:\n    async def run(self):\n        return 1\n")
    assert _site_nodes(_async_host(bare, "run"), "_reconcile_entry_price") == (1, 0), \
        "裸调用没被抓出来＝门禁恒真"
    assert _site_nodes(_async_host(off, "run"), "_reconcile_entry_price") == (0, 1), \
        "to_thread 写法被误判成未卸载"
    assert _site_nodes(_async_host(absent, "run"), "_reconcile_entry_price") == (0, 0)


def test_every_r102_site_exists_in_the_production_file():
    """表里的宿主 async 函数与 helper 站点都必须真的存在（防止钉一张不存在的表）。"""
    for rel, fn, helper, item in R102_ROWS:
        tree = ast.parse((_REPO / rel).read_text(encoding="utf-8-sig"))
        host = _async_host(tree, fn)
        assert host is not None, f"{item}：{rel} 没有 async def {fn}＝站点表写错了"
        bare, off = _site_nodes(host, helper)
        assert bare or off, f"{item}：{rel}:{fn}() 已不再出现 {helper}＝表已过期，须同步删行"


# --------------------------------------------------------------------------
# 运行时正证（判据＝线程 ident，不用耗时阈值——耗时法在快机器上会假绿，#140 的教训）
# --------------------------------------------------------------------------
def _spot_grid_host():
    from strategies.spot_grid_strategy import SpotGridStrategy

    host = SpotGridStrategy.__new__(SpotGridStrategy)
    host._active_positions = {}
    host._reconciled_symbols = set()
    host._entry_price_cache = {}

    async def _holdings(symbol):
        return 1.5  # 高于 minSz，才会走到 :1053 的对账分支

    class _Client:
        async def get_instrument_info_async(self, symbol):
            return {"minSz": "0.001", "lotSz": "0.001"}

        async def get_ticker_async(self, symbol):
            return {"last": "60000.0"}

    host.okx_client = _Client()
    host._get_current_holdings = _holdings
    return host


def test_spot_grid_entry_price_reconcile_runs_off_loop():
    """#451：boot 窗 8/10 份 MainThread dump 的现场——fills-history 同步 REST 必须离开循环。"""
    host = _spot_grid_host()
    seen = {}

    def _probe(symbol, holdings, price):
        seen["ident"] = threading.get_ident()
        seen["args"] = (symbol, holdings, price)
        raise _Probe("stop inside the fills reconciliation")

    host._reconcile_entry_price = _probe
    with pytest.raises(_Probe):
        asyncio.run(host._check_position_pnl("BTC-USDT"))
    assert seen.get("ident") is not None, "对账没被调用＝探针失去判别力"
    assert seen["args"] == ("BTC-USDT", 1.5, 60000.0), f"卸载改变了入参：{seen['args']}"
    assert seen["ident"] != _main_ident(), "#451：_reconcile_entry_price 仍跑在事件循环线程上"


def test_spot_grid_reconcile_result_identical_on_and_off_loop():
    """只搬线程：同一个假客户端，同步直调与 `to_thread` 的返回值必须逐字段相同。"""
    host = _spot_grid_host()
    host._reconciled_symbols = set()

    class _Client:
        def _make_request(self, method, path, **kw):
            return {"code": "0", "data": [{"side": "buy", "fillSz": "1.0", "fillPx": "100.0"}]}

    host.okx_client = _Client()
    sync_res = host._reconcile_entry_price("SOL-USDT", 1.0, 150.0)

    host2 = _spot_grid_host()
    host2._reconciled_symbols = set()
    host2.okx_client = _Client()

    async def _go():
        return await asyncio.to_thread(host2._reconcile_entry_price, "SOL-USDT", 1.0, 150.0)

    off_res = asyncio.run(_go())
    assert off_res == sync_res, f"#451 卸载改变了入场价：{sync_res} → {off_res}"


def test_martingale_fills_reconcile_site_is_the_async_one():
    """#456：钉住「唯一的对账站点坐在 async 宿主里」这一事实，卸载后 helper 仍同步。"""
    from strategies.spot_martingale_strategy import SpotMartingaleStrategy

    assert not asyncio.iscoroutinefunction(SpotMartingaleStrategy._reconcile_position_from_fills), \
        "#456：helper 被改成 async＝越界，同步调用方会全炸"
    tree = ast.parse((_REPO / "strategies/spot_martingale_strategy.py").read_text(encoding="utf-8-sig"))
    host = _async_host(tree, "_load_active_positions")
    bare, off = _site_nodes(host, "_reconcile_position_from_fills")
    assert not bare, f"#456：_load_active_positions 仍有 {bare} 处循环线程上的同步对账"
    assert off == 1, f"#456：卸载站点数={off}，应为 1（门禁不得静默空跑）"


@pytest.mark.parametrize("module_name,cls_name,meth", [
    ("strategies.spot_grid_strategy", "SpotGridStrategy", "_reconcile_entry_price"),
    ("strategies.spot_grid_strategy", "SpotGridStrategy", "_fetch_recent_fills_from_okx"),
    ("strategies.spot_martingale_strategy", "SpotMartingaleStrategy", "_reconcile_position_from_fills"),
    ("strategies.spot_martingale_strategy", "SpotMartingaleStrategy", "_fetch_recent_fills_from_okx"),
    ("execution.order_executor._capital_checks", "CapitalChecksMixin", "_get_positions_checked"),
    ("kernel.apm_monitor", "APMMonitor", "_update_resource_metrics"),
])
def test_helpers_stayed_sync(module_name, cls_name, meth):
    """卸载只发生在调用点：helper 本体不得变成 async。"""
    mod = __import__(module_name, fromlist=[cls_name])
    fn = getattr(getattr(mod, cls_name), meth)
    assert not asyncio.iscoroutinefunction(fn), f"{cls_name}.{meth} 被改成了 async，越界"


def test_apm_sampler_runs_off_loop():
    """#443：`psutil.cpu_percent(interval=0.1)` 的语义就是睡 0.1 s，采样器不得把它压在循环上。"""
    from kernel.apm_monitor import APMMonitor

    host = APMMonitor.__new__(APMMonitor)
    host._monitor_task = None
    host._monitor_interval = 0.01
    seen = {}

    def _probe():
        seen["ident"] = threading.get_ident()
        raise _Probe("stop inside the resource sampler")

    host._update_resource_metrics = _probe

    async def _go():
        await host.start_monitoring()
        await asyncio.sleep(0.05)
        task = host._monitor_task
        host._monitor_task = None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(_go())
    assert seen.get("ident") is not None, "采样循环没调用采样器＝探针失去判别力"
    assert seen["ident"] != _main_ident(), "#443：_update_resource_metrics 仍跑在事件循环线程上"


# --------------------------------------------------------------------------
# 语义不得改变：本轮只搬线程，源结构里的判据一字未动
# --------------------------------------------------------------------------
def test_position_eviction_sync_sites_untouched():
    """`_position_eviction.py:167/195` 属同步宿主，本轮刻意不动——若被顺手卸载即红。"""
    import ast
    tree = ast.parse((_REPO / "execution/order_executor/_position_eviction.py").read_text(encoding="utf-8-sig"))
    sync_hosts = [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    host = next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and any(
                    isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                    and c.func.attr == "_get_positions_checked" for c in ast.walk(n)))
    assert host.name in sync_hosts and host.name == "_get_dynamic_max_positions", \
        f"同步宿主的归属变了：{host.name}"


def test_maintenance_loop_persist_sites_both_offloaded():
    """#445：两个持久化必须同时离开循环，漏一个就是半个修复。"""
    tree = ast.parse((_REPO / "orchestration/scheduler/_signal_pipeline.py").read_text(encoding="utf-8-sig"))
    host = _async_host(tree, "_algo_orders_maintenance_loop")
    for helper in ("persist_monitor_state", "_persist_quality_monitor_state"):
        bare, off = _site_nodes(host, helper)
        assert off == 1, f"#445：{helper} 的卸载站点数={off}（0＝没修，>1＝表已过期）"
        assert not bare, f"#445：{helper} 仍有 {bare} 处未卸载的调用点"
