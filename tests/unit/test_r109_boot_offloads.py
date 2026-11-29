"""r109 #482/#483/#480：boot 同步活儿搬离事件循环，停栈注释求真。

现场：
- #482：`_init_smart_decision_engines`（同步 __init__ 链，跑在事件循环线程上）里
  `load_audit_chain()` 读盘并逐条构造审计链（盘上 5,485,221 B／3,687 条，构造 ≈147 ms）；
- #483：`_init_analysis_components` 里 `prefetch_fee()` 同步走
  `get_account_trade_fee → _make_request → proxy`（r486-load 窗 12:09:39 停摆 dump 的栈叶）；
  该方法 docstring 本就写「启动阶段预取账户费率（在事件循环外调用）」——调用点背叛了注释；
- #480：stop.py [1/4] 注释称 Stop-Process「相当于发送关闭信号」，但 Windows Stop-Process 走
  TerminateProcess＝硬终止、不投递任何信号；main.py 的优雅链（SIGINT/SIGTERM/SIGBREAK → shutdown）
  跨 console 不可达，两日日志 0 条 `Received termination signal` 标记。

修法边界：只把两个调用点搬进 `TradingScheduler.start()` 首步的 `asyncio.to_thread`；
helper 本体一字不改、保持同步（test_r97 的两条 helper 钉子管形态）。不动任何阈值/节拍/资金参数。
"""
from __future__ import annotations

import ast
import asyncio
import threading
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]


class _Probe(BaseException):
    """哨兵必须逃过生产代码里的 `except Exception`，才能停在被卸载的那一行。"""


def _main_ident():
    return threading.get_ident()


def _sync_fn(rel: str, name: str) -> ast.FunctionDef:
    tree = ast.parse((_REPO / rel).read_text(encoding="utf-8-sig"))
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == name), None)
    assert fn is not None, f"{rel} 里找不到 def {name} ⇒ 用例已过期"
    return fn


def _method_calls(fn: ast.AST, meth: str):
    return [c for c in ast.walk(fn) if isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute) and c.func.attr == meth]


# --------------------------------------------------------------------------
# #482：审计链读盘不得留在同步 __init__ 链
# --------------------------------------------------------------------------
def test_482_sync_constructor_no_longer_loads_audit_chain():
    fn = _sync_fn("orchestration/scheduler/_config_builder.py", "_init_smart_decision_engines")
    calls = _method_calls(fn, "load_audit_chain")
    assert not calls, (
        f"#482：__init__ 同步链仍在读审计链（行 {[c.lineno for c in calls]}）——"
        "5.2 MB×3,687 条在事件循环线程上构造，boot 期按住循环 ~0.15 s")
    assert _method_calls(fn, "set_audit_persist_path"), \
        "set_audit_persist_path 不得一起搬走（start() 的 load 依赖它）"


def test_482_boot_audit_chain_load_runs_off_loop():
    from orchestration.scheduler._scheduler import TradingScheduler

    seen = {}

    def _load_probe(*args, **kwargs):
        seen["ident"] = threading.get_ident()
        raise _Probe("stop inside the audit chain load")

    class _Eng:
        load_audit_chain = staticmethod(_load_probe)

    host = TradingScheduler.__new__(TradingScheduler)
    host.intelligent_decision_engine = _Eng()

    async def _health_probe():
        raise _Probe("stop before the chain was loaded")

    host._health_check = _health_probe
    with pytest.raises(_Probe):
        asyncio.run(host.start())
    assert seen.get("ident") is not None, (
        "#482：start() 首步没有加载审计链（探针未被触发）——5.2 MB 读盘+3,687 条构造会按住事件循环")
    assert seen["ident"] != _main_ident(), "#482：审计链读盘仍跑在事件循环线程上"


# --------------------------------------------------------------------------
# #483：费率预取不得留在同步 __init__ 链
# --------------------------------------------------------------------------
def test_483_sync_constructor_no_longer_prefetches_fee():
    fn = _sync_fn("orchestration/scheduler/_config_builder.py", "_init_analysis_components")
    calls = _method_calls(fn, "prefetch_fee")
    assert not calls, (
        f"#483：__init__ 同步链仍在预取费率（行 {[c.lineno for c in calls]}）——"
        "REST 链 prefetch_fee→get_account_trade_fee→_make_request→proxy 在循环线程上")
    assert _method_calls(fn, "set_okx_client"), \
        "set_okx_client 不得一起搬走（start() 的 prefetch 依赖它）"


def test_483_boot_fee_prefetch_runs_off_loop():
    from orchestration.scheduler._scheduler import TradingScheduler

    seen = {}

    def _chain_noop(*args, **kwargs):
        seen["chain"] = threading.get_ident()

    def _fee_probe(*args, **kwargs):
        seen["ident"] = threading.get_ident()
        raise _Probe("stop inside the fee prefetch")

    class _Eng:
        load_audit_chain = staticmethod(_chain_noop)

    class _Fee:
        prefetch_fee = staticmethod(_fee_probe)

    host = TradingScheduler.__new__(TradingScheduler)
    host.intelligent_decision_engine = _Eng()
    host.trade_cost_analyzer = _Fee()

    async def _health_probe():
        raise _Probe("stop before the fee prefetch ran")

    host._health_check = _health_probe
    with pytest.raises(_Probe):
        asyncio.run(host.start())
    assert seen.get("ident") is not None, (
        "#483：start() 没有预取费率（探针未被触发）——同步 REST 会按住事件循环")
    assert seen["ident"] != _main_ident(), "#483：prefetch_fee 仍跑在事件循环线程上"
    assert "chain" in seen, "顺序被改：费率预取先于审计链加载（start() 首步顺序应为 chain→fee）"


# --------------------------------------------------------------------------
# #480：stop.py 的 Windows 停栈语义不得再自称「发信号/优雅」
# --------------------------------------------------------------------------
def test_480_stop_script_no_longer_claims_graceful_signal():
    src = (_REPO / "stop.py").read_text(encoding="utf-8-sig")
    assert "相当于发送关闭信号" not in src, (
        "#480：stop.py 仍把 Stop-Process 说成投递关闭信号——Windows 上它是 TerminateProcess 硬杀，"
        "main.py 的优雅链跨 console 不可达（日志 0 条标记）")
    assert "通知进程自行退出" not in src, "#480：'[1/4] 优雅关闭（通知进程自行退出）' 的旧说法仍在"
    assert "#480" in src, "stop.py 未标注 #480 的真实语义（硬终止＋真实保护面）"
