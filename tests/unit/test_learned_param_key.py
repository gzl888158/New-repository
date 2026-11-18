"""#54：学参键名按首个下划线切分，多词策略名永远应用不上——修法反查。

根因：`orchestration/scheduler/_decision_loops.py` 里 `param_key.partition("_")` 只按
**首个**下划线切分，`spot_grid_min_confidence_threshold` 被拆成 `spot` + `grid_min_confidence_threshold`，
多词策略（spot_grid/ema_trend/spot_martingale/donchian_breakout）的学参永远应用不上。

修法：新增纯函数 `split_learned_param_key(param_key, strategy_names)`，按已知策略名做
**最长前缀反查**（长名优先，`spot_grid` 优先于 `spot`）；未知策略回退旧 partition 行为。
"""
import importlib.util
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _load():
    spec = importlib.util.spec_from_file_location(
        "_decision_loops_under_test",
        _ROOT / "orchestration" / "scheduler" / "_decision_loops.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dl = _load()


def test_multiword_strategy_name_resolved_by_longest_prefix():
    names = {"spot_grid", "spot_martingale", "spot", "grid", "trend"}
    assert dl.split_learned_param_key(
        "spot_grid_min_confidence_threshold", names
    ) == ("spot_grid", "min_confidence_threshold")
    assert dl.split_learned_param_key(
        "ema_trend_min_signal_quality", {"ema_trend", "ema", "trend"}
    ) == ("ema_trend", "min_signal_quality")


def test_longest_prefix_wins_over_shared_prefix():
    # spot_grid 与 spot_martingale 共享前缀 spot_，长名优先不能串
    names = {"spot_grid", "spot_martingale"}
    assert dl.split_learned_param_key("spot_grid_x", names) == ("spot_grid", "x")
    assert dl.split_learned_param_key("spot_martingale_y", names) == ("spot_martingale", "y")


def test_singleword_fallback_matches_old_behavior():
    names = {"grid", "trend"}
    assert dl.split_learned_param_key("grid_min_confidence_threshold", names) == (
        "grid", "min_confidence_threshold")


def test_unknown_strategy_falls_back_to_partition():
    # 未命中任何已知策略名 → 保持旧 partition("_") 行为（首下划线切分）
    assert dl.split_learned_param_key("whatever_x", {"grid"}) == ("whatever", "x")


def test_empty_names_falls_back_to_partition():
    assert dl.split_learned_param_key("spot_grid_x", set()) == ("spot", "grid_x")
