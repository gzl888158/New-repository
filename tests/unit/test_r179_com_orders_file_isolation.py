# -*- coding: utf-8 -*-
"""r179 批外：ConditionalOrderManager 单测不得改写实盘 data/conditional_orders.json。

实盘取证（2026-12-15，r179 #219 开发轮与全量回归期间）：
    13:13:45  data/conditional_orders.json 出现 test-order-id（1 条）
    13:23:06  data/conditional_orders.json 出现 order_2 / order_3（2 条）
两次均由运行中引擎的周期落盘覆盖自愈，但若发生在引擎停机期间，下一次启动会把
测试订单当作真实条件单回载（ConditionalOrderManager 构造器直接读该文件）。

根因：`tests/unit/test_conditional_order_manager.py::_make_com` 只 patch 了
`_load_active_orders`，未隔离 `_orders_file`。`ConditionalOrderManager._orders_file`
默认值是 CWD 相对的 `"data/conditional_orders.json"`（pytest 在仓库根跑即实盘文件），
而 `cancel_conditional_order` / `cancel_all_conditional_orders` / `_queue_failed_order`
等都会触发 `_save_active_orders()`（tmp + os.replace 原子写盘）。

本文件四道钉：
  1) `_make_com()` 产出的 manager：`_orders_file` 不在仓库 `data/` 下，指向临时目录；
  2) `test_conditional_read_paths_off_loop._make_manager()` 同样隔离（防未来写路径落盘）；
  3) 真跑一次 cancel 路径：落盘只发生在隔离文件、内容为撤单后的状态
     （红跑在触盘前即 fail，零实盘写入）；
  4) 静态扫描 tests/：凡构造 `ConditionalOrderManager(...)` 的测试文件必须带
     `_orders_file` 或 `_save_active_orders` 隔离标记，新增用例忘隔离直接变红。
"""
import ast
import glob
import json
import os
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_UNIT = Path(__file__).resolve().parent
_LIVE_FILE = _REPO / "data" / "conditional_orders.json"
_LIVE_DATA_DIR = os.path.abspath(str(_REPO / "data")) + os.sep


def _isolated_live_check(mgr):
    """断言 manager 的落盘路径既不是实盘文件，也不在仓库 data/ 目录下。"""
    got = os.path.abspath(mgr._orders_file)
    live = os.path.abspath(str(_LIVE_FILE))
    assert got != live, "_orders_file 指向实盘文件（%s）：测试工厂未隔离 _orders_file" % live
    assert not got.startswith(_LIVE_DATA_DIR), "_orders_file 落在仓库 data/ 下: %s" % got
    return got


def test_make_com_orders_file_not_live_data_file():
    """钉 1：_make_com() 的 _orders_file 必须隔离到临时路径。"""
    if str(_UNIT) not in sys.path:
        sys.path.insert(0, str(_UNIT))
    from test_conditional_order_manager import _make_com
    _isolated_live_check(_make_com())


def test_make_manager_offloop_orders_file_not_live_data_file():
    """钉 2：test_conditional_read_paths_off_loop._make_manager() 同样隔离。"""
    if str(_UNIT) not in sys.path:
        sys.path.insert(0, str(_UNIT))
    from test_conditional_read_paths_off_loop import _make_manager
    _isolated_live_check(_make_manager())


def test_cancel_conditional_order_writes_only_isolated_file():
    """钉 3：cancel 触发的 _save_active_orders 只写隔离文件（红跑在此中止，零实盘写）。"""
    if str(_UNIT) not in sys.path:
        sys.path.insert(0, str(_UNIT))
    from test_conditional_order_manager import _make_com
    com = _make_com()
    path = _isolated_live_check(com)  # 红跑：未隔离时这里先 fail，不执行 cancel
    oid = "iso_order_1"
    com._active_orders[oid] = {"symbol": "BTC-USDT", "order_type": "stop_loss"}
    com._active_orders["iso_keep"] = {"symbol": "ETH-USDT", "order_type": "stop_loss"}
    com._last_save_time = 0.0
    com._save_dirty = False
    assert com.cancel_conditional_order("BTC-USDT", oid) is True
    assert oid not in com._active_orders
    assert os.path.isfile(path), "cancel 后未在隔离文件落盘（_save_active_orders 契约变化需同步本用例）"
    with open(path, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["version"] == 2
    assert oid not in saved["active_orders"]
    assert "iso_keep" in saved["active_orders"]


def _constructs_com(src):
    """AST 判定源码中是否存在 ConditionalOrderManager(...) 构造调用。"""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return True  # 解析不了不放行
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name == "ConditionalOrderManager":
                return True
    return False


def test_all_com_constructing_test_files_carry_isolation_marker():
    """钉 4：凡构造 ConditionalOrderManager 的测试文件必须带隔离标记。"""
    tests_root = str(_REPO / "tests")
    offenders = []
    for path in glob.glob(os.path.join(tests_root, "**", "*.py"), recursive=True):
        try:
            src = open(path, encoding="utf-8-sig").read()
        except OSError:
            continue
        if not _constructs_com(src):
            continue
        if "_orders_file" not in src and "_save_active_orders" not in src:
            offenders.append(os.path.relpath(path, str(_REPO)))
    assert not offenders, (
        "以下测试构造 ConditionalOrderManager 但无 _orders_file/_save_active_orders 隔离标记，"
        "cancel/queue 等路径会写实盘 data/conditional_orders.json：\n" + "\n".join(offenders)
    )
