# -*- coding: utf-8 -*-
"""r82 取证探针：把 87c814d(r81) 在 get_focused_strategy 里新增的放行站点逐个跑出来。

只读：不写 data/、不动 config.yaml、不 import 引擎单例，只按单测同形状构造内存对象。
判定口径：显式聚焦(focus_strategy=spot_grid) 与 自动聚焦(auto) 在同一份被否决的
provider 快照下返回值是否不同 —— 不同即该站点由 r81 改成了 fail-open。
"""
import os
import re
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from core.capital_adaptive_allocator import CapitalAdaptiveAllocator

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.chdir(REPO)
SRC = os.path.join(REPO, "core", "capital_adaptive_allocator.py")


def make(focus_strategy):
    cfg = {
        "focused_allocation": {
            "enabled": True,
            "nano_equity_threshold": 500.0,
            "focus_strategy": focus_strategy,
            "focus_symbol": "auto",
            "symbol_priority": ["ARB", "SOL", "DOGE"],
            "focus_cache_ttl_sec": 60.0,
        },
        "currencies": {"tier1_symbols": ["ARB", "SOL", "DOGE"]},
        "strategies": {"spot_grid": {"enabled": True}, "ema_trend": {"enabled": True}},
    }
    return CapitalAdaptiveAllocator(cfg, account_manager=None)


def boom():
    raise RuntimeError("provider unavailable")


def ragged():
    return "not-a-dict"


def strat_snap(**over):
    base = {"spot_grid": {"target_weight": 0.0, "is_frozen": False},
            "ema_trend": {"target_weight": 0.0, "is_frozen": False}}
    for k, v in over.items():
        base[k] = v
    return base


def budget(**over):
    base = {"enabled": True, "strategy_status": {
        "spot_grid": {"budget_ratio": 0.0, "remaining_usdt": 0.0, "healthy": False},
        "ema_trend": {"budget_ratio": 0.0, "remaining_usdt": 0.0, "healthy": False}}}
    base.update(over)
    return base


CASES = [
    ("alloc provider raises", "sa_boom", lambda a: a.set_strategy_allocation_provider(boom)),
    ("alloc provider non-dict", "sa_ragged", lambda a: a.set_strategy_allocation_provider(ragged)),
    ("alloc weight<=0 且未冻结", "sa_zero",
     lambda a: a.set_strategy_allocation_provider(lambda: strat_snap())),
    ("alloc 全部 is_frozen", "sa_frozen",
     lambda a: a.set_strategy_allocation_provider(
         lambda: strat_snap(spot_grid={"target_weight": 0.0, "is_frozen": True},
                            ema_trend={"target_weight": 0.0, "is_frozen": True}))),
    ("budget provider raises", "rb_boom", lambda a: a.set_strategy_risk_budget_provider(boom)),
    ("budget provider non-dict", "rb_ragged", lambda a: a.set_strategy_risk_budget_provider(ragged)),
    ("budget 全部 unhealthy/零预算", "rb_dead",
     lambda a: a.set_strategy_risk_budget_provider(lambda: budget())),
    ("budget streak_lock_active", "rb_streak",
     lambda a: a.set_strategy_risk_budget_provider(lambda: budget(streak_lock_active=True))),
]


def run(focus_strategy, setup):
    alloc = make(focus_strategy)
    setup(alloc)
    return alloc.get_focused_strategy()


def line_of(pattern):
    txt = open(SRC, encoding="utf-8").read().split("\n")
    hits = [i + 1 for i, l in enumerate(txt) if re.search(pattern, l)]
    return hits


def main():
    print("=== 行为面：同一否决，两种配置的返回值 ===")
    opened, closed = [], []
    for name, key, setup in CASES:
        focused = run("spot_grid", setup)
        auto = run("auto", setup)
        verdict = "FAIL-OPEN(放行)" if focused == "spot_grid" and auto == "" else (
            "fail-closed(保持)" if focused == "" else f"other focused={focused!r} auto={auto!r}")
        (opened if focused == "spot_grid" and auto == "" else closed).append(name)
        print(f"  {name:34s} focus=spot_grid -> {focused!r:12s} focus=auto -> {auto!r:6s} {verdict}")
    print(f"\n放行站点(显式聚焦推翻否决) {len(opened)} / 分母 {len(CASES)}；保持否决 {len(closed)}")
    print("=== 源码面：新增放行语句的行号（从磁盘 HEAD 现场重取） ===")
    for pat, label in [
        (r"^\s*return self\._focus_strategy$", "return self._focus_strategy"),
        (r"^\s*eligible = \[self\._focus_strategy\]$", "eligible = [focus] 覆盖空集"),
        (r"weight <= 0 and not \(explicitly_focused", "weight<=0 否决旁路"),
    ]:
        print(f"  {label}: {line_of(pat)}")
    print(f"  streak_lock_active 站点: {line_of(r'risk_status\.get\(\"streak_lock_active\"\)')}")
    print(f"  is_frozen 站点: {line_of(r'state\.get\(\"is_frozen\"\)')}")


if __name__ == "__main__":
    sys.exit(main())
