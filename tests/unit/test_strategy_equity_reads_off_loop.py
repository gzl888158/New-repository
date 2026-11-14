"""在管策略的权益读取必须离开事件循环——规则 D 看不见的跨 mixin 传递型阻塞。

生产证据（kernel.loop_lag_monitor 全线程栈快照，2026-11-14）：
    17:45:43 lag=2.20s  MainThread: strategies/scalping/_signals.py:33 _scan_for_signals
        → _risk.py:273 _check_daily_loss_limit → _config.py:385 _get_effective_capital
        → core/okx_client.py:1879 get_account_info → requests → urllib3
    12:0x / 13:5x     lag≥2s  MainThread: strategies/_trend_base.py:184 _get_effective_capital
        → get_account_info → requests → http.client.getresponse
    11:48:41          ema_trend 账户权益查询失败日志，确认该路径每天被真实走到

scripts/blocking_rest_transitive.py（规则 D）抓不到它们：async 调用方与真正做 REST 的
同步 helper 分属同一条继承链上的不同 mixin 文件（_signals.py 调 _risk.py 的 helper，
helper 再调 _config.py 的 helper），而规则 D 只在单个类体内展开。调用点已改为
await asyncio.to_thread(...)，与 grid/spot_grid/spot_martingale 既有的卸载写法一致。

不在本钉范围内：strategies/arbitrage/*（同样形态，但 arbitrage 未注册运行，改动无从验证）
与只做同步调用的 helper（_trend_base._calculate_quantity、trend._calculate_kelly_position）——
后者挪不动 await，挪它们要改签名，属单独一件事。
"""
import ast
import asyncio
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_SYNC_EQUITY_HELPERS = {"_get_effective_capital", "_check_daily_loss_limit"}
_LIVE_SOURCES = (
    "strategies/scalping",
    "strategies/trend",
    "strategies/_trend_base.py",
)


def _async_function_defs(tree: ast.AST):
    return [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)]


def _call_names(node: ast.AST):
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
            yield sub


def _off_loop_subtrees(fn: ast.AsyncFunctionDef):
    """被 await asyncio.to_thread(...) 包住的子树（含被卸载的 helper 调用本身）。"""
    offloaded = set()
    for node in _call_names(fn):
        if node.func.attr == "to_thread":
            offloaded.update(id(sub) for sub in ast.walk(node))
    return offloaded


def _live_source_files():
    for rel in _LIVE_SOURCES:
        path = _REPO / rel
        if path.is_dir():
            yield from sorted(p for p in path.glob("*.py") if not p.name.startswith("__"))
        elif path.is_file():
            yield path


def test_live_strategy_async_paths_do_not_call_sync_equity_helpers():
    bad = []
    for path in _live_source_files():
        rel = path.relative_to(_REPO).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in _async_function_defs(tree):
            offloaded = _off_loop_subtrees(fn)
            for call in _call_names(fn):
                if call.func.attr in _SYNC_EQUITY_HELPERS and id(call) not in offloaded:
                    bad.append(f"{rel}:{call.lineno} {fn.name}() 直接调用 {call.func.attr}()")
    assert not bad, "同步权益 REST 又回到事件循环线程上：" + "; ".join(bad)


def test_equity_helpers_are_offloaded_via_to_thread_not_retyped():
    """卸载发生在调用点：helper 本身仍是同步函数，同步调用方（含非 asyncio 路径）不受影响。"""
    from strategies._trend_base import TrendStrategyBase
    from strategies.scalping._config import ScalpingConfigMixin
    from strategies.scalping._risk import ScalpingRiskMixin

    hosts = ((TrendStrategyBase, "_get_effective_capital"),
             (ScalpingConfigMixin, "_get_effective_capital"),
             (ScalpingRiskMixin, "_check_daily_loss_limit"))
    for host, name in hosts:
        fn = getattr(host, name)
        assert not asyncio.iscoroutinefunction(fn), f"{host.__name__}.{name} 不应被改成 async"
