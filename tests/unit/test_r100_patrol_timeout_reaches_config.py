"""#450＋#431：`config.yaml` 里的巡检超时预算必须真的到达 `OrderPatrolService`。

根因（#450）：`orchestration/scheduler/_config_builder.py:362` 递给巡检对象的是
`self.config["order_persistence"]` **子字典**，而 `execution/order_persistence.py:999-1000`
按**根** config 取 `config["execution"][...]` ⇒ 两处恒落默认值 10.0，`config.yaml:66` 的
#62 旋钮从未生效。实盘逐条可见：今日关闸 227 次／锁死 4,647 s（占 11.1%），打印值
**全部 `timeout=10.0s`** 而 config 写的是 15。

夹具形状教训（#442／#450 同一个坑）：旧 `test_patrol_timeout_scope.py` 用**根形**
`{"execution": {...}}` 造 config 去断言 15.0 ⇒ 与生产形状不符＝门禁恒绿的假绿。本文件
一律先复现生产的取数形状（走 `_config_builder` 里那个装配函数），再断言端到端。

改前必红：装配函数 `build_order_persistence_config` 不存在，且调用点仍把裸子字典
递给 `OrderPatrolService`／`OrderStartupSynchronizer`。
"""
import ast
import io
from pathlib import Path

import yaml

import execution.order_persistence as op
from execution.order_persistence import OrderPatrolService, OrderStartupSynchronizer
from orchestration.scheduler._config_builder import build_order_persistence_config

ROOT = Path(__file__).resolve().parents[2]
BUILDER = ROOT / "orchestration" / "scheduler" / "_config_builder.py"


class _Store:
    def __init__(self):
        self.get_open_orders = lambda: []


def _real_root_config():
    return yaml.safe_load(io.open(ROOT / "config.yaml", encoding="utf-8"))


def _make_patrol(config):
    return OrderPatrolService(_Store(), op.TradingGate(), object(), config=config)


# ── 1. 端到端：实盘 config.yaml 的数值确实落到巡检实例上 ──────────────────

def test_config_yaml_patrol_timeout_reaches_the_patrol_service():
    root = _real_root_config()
    declared = float(root["execution"]["patrol_api_timeout"])
    service = _make_patrol(build_order_persistence_config(root))
    assert service._patrol_api_timeout == declared, (
        f"config.yaml 写 {declared}s，实盘却用 {service._patrol_api_timeout}s＝#450 复发"
    )


def test_one_level_patrol_keys_survive_the_assembly():
    """装配函数只是补 `execution` 段，不许动 `order_persistence` 段里原有的一层键。"""
    root = _real_root_config()
    cfg = build_order_persistence_config(root)
    service = _make_patrol(cfg)
    op_cfg = root["order_persistence"]
    assert service._interval == float(op_cfg["patrol_interval"])
    assert service._reopen_successes == max(
        1, int(op_cfg.get("patrol_reopen_successes", 2))
    )


def test_startup_synchronizer_sees_the_same_execution_section():
    root = _real_root_config()
    sync = OrderStartupSynchronizer(_Store(), op.TradingGate(), object(),
                                    config=build_order_persistence_config(root))
    assert sync._exchange_api_timeout == float(
        root["execution"].get("exchange_api_timeout", 10.0)
    )


def test_assembly_is_idempotent_and_does_not_mutate_the_root():
    root = _real_root_config()
    snapshot = ast.dump(ast.parse(repr(sorted(root["order_persistence"].keys()))))
    cfg = build_order_persistence_config(root)
    cfg2 = build_order_persistence_config(root)
    assert cfg["execution"] == cfg2["execution"] == root["execution"]
    assert ast.dump(ast.parse(repr(sorted(root["order_persistence"].keys())))) == snapshot
    assert cfg is not root["order_persistence"]


# ── 2. 契约钉：为什么必须在调用方补 `execution` 段 ────────────────────────

def test_bare_sub_dict_is_the_dead_shape_and_stays_dead():
    """类按 `config["execution"][...]` 取超时＝契约。裸子字典（改前的生产形状）必然落默认。

    这条在用例修复前后都应为绿：它钉的是「缺段即失明」这个根因形状，
    防止下一次有人只改 config.yaml 的数值、以为旋钮活着。
    """
    bare = {"patrol_interval": 4.0, "patrol_reopen_successes": 2}
    service = _make_patrol(bare)
    assert service._interval == 4.0  # 一层取数活着
    assert service._patrol_api_timeout == 10.0  # 两层取数拿不到东西＝#450


# ── 3. 门禁：调用点不许退回裸子字典 ──────────────────────────────────────

def _call_kwargs(tree, func_name):
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
            if name == func_name:
                out.append({kw.arg: kw.value for kw in node.keywords})
    return out


def _assigned_from(tree, target):
    """返回 `target = <call>` 右侧被调用的函数名列表。"""
    calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == target:
                    for sub in ast.walk(node.value):
                        if isinstance(sub, ast.Call):
                            f = sub.func
                            calls.append(f.id if isinstance(f, ast.Name) else getattr(f, "attr", None))
    return calls


def test_builder_assembles_the_patrol_config_through_the_helper():
    tree = ast.parse(io.open(BUILDER, encoding="utf-8").read())
    assert "build_order_persistence_config" in _assigned_from(tree, "order_persistence_cfg"), (
        "`order_persistence_cfg` 又变回裸子字典了＝#450 会静默复发"
    )


def test_both_patrol_objects_receive_the_assembled_config():
    tree = ast.parse(io.open(BUILDER, encoding="utf-8").read())
    for cls in ("OrderPatrolService", "OrderStartupSynchronizer"):
        calls = _call_kwargs(tree, cls)
        assert calls, f"{cls} 的构造点不见了"
        for kw in calls:
            cfg = kw.get("config")
            assert isinstance(cfg, ast.Name) and cfg.id == "order_persistence_cfg", (
                f"{cls} 的 config 实参不再是装配结果"
            )


def test_config_declares_a_patrol_budget_wider_than_the_default():
    """#431：旋钮值本身受门禁保护——掉回 10.0（＝与默认同值）等于把修复关掉。"""
    root = _real_root_config()
    declared = float(root["execution"]["patrol_api_timeout"])
    assert declared > 10.0, "patrol_api_timeout 被改回默认值＝#450 的修法失去意义"
    assert declared <= 30.0, "超时预算不得超过 stop_inflight_census 的 32.4s 实测上界量级"
