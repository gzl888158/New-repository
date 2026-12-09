"""r142（B3-P2）阶梯 TP 对齐 MFE 分布：fixed-pct 档位 + 小资金单档近 TP + 审计 tp 口径。红证先行。

对 HEAD（r141 收口 44484b3）预期红：
- `ConditionalOrderManager.resolve_staged_tp_levels` 不存在，place_staged 仍硬编码 0.6/1.0/1.5×range；
- 引擎 `_staged_take_profit` 忽略 `pct` 固定距离；
- 小资金 2 张仍按 r121 [1,1,0] 分配（P2 要求全部给近档 → [2,0,0]，r121 语义被替代）；
- config.yaml staged_tp 无 pct 字段；审计脚本无 tp_summary/tp_verify_rc。

验收对照（r134 §4 P2）：near 固定 0.5–0.8%（取 0.6%）、mid 1.2–1.5%（取 1.35%）、far ≥2%（取 2.2%）仅尾仓；
保留 min_tp_cost_mult=3.0；TP 触发率 20.5%→≥35%；TP 族合计 ≥45%。
"""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]

from core.adaptive_tp_sl_engine import AdaptiveTpSlEngine
from core.conditional_order_manager import ConditionalOrderManager

# ------------------------------------------------------------------ 共享夹具

_PCT_LEVELS = [
    {"ratio": 0.6, "pct": 0.006, "close_ratio": 0.4},
    {"ratio": 1.0, "pct": 0.0135, "close_ratio": 0.5},
    {"ratio": 1.5, "pct": 0.022, "close_ratio": 0.1},
]

_RATIO_LEVELS = [
    {"ratio": 0.6, "close_ratio": 0.4},
    {"ratio": 1.0, "close_ratio": 0.5},
    {"ratio": 1.5, "close_ratio": 0.1},
]


class _StubClient:
    """最小 OKX 客户端桩：仅覆盖分档数量计算所需接口。"""

    def __init__(self, ct_val="0.01", lot_sz="0.01"):
        self._info = {"ctVal": ct_val, "lotSz": lot_sz, "minSz": lot_sz}

    def get_instrument_info(self, symbol):
        return dict(self._info)

    def coin_to_contracts(self, symbol, quantity):
        return float(quantity) / float(self._info["ctVal"])

    def round_quantity_to_lot(self, symbol, qty, round_up=False):
        lot = float(self._info["lotSz"])
        n = float(qty) / lot
        n = int(n + (0.999999 if round_up else 0.000001))
        return round(n * lot, 10)


def _mgr(levels=None):
    """构造带 config 的 ConditionalOrderManager（跳过 __init__ 的重依赖）。"""
    m = object.__new__(ConditionalOrderManager)
    m._okx_client = _StubClient()
    cfg = {
        "execution": {"taker_fee": 0.0005},
        "adaptive_tp_sl": {"min_tp_cost_mult": 3.0},
    }
    if levels is not None:
        cfg["adaptive_tp_sl"]["staged_tp"] = {"levels": levels}
    m.config = cfg
    return m


def _resolver(m):
    assert hasattr(m, "resolve_staged_tp_levels"), \
        "ConditionalOrderManager.resolve_staged_tp_levels 未实现（B3-P2 红证）"
    return m.resolve_staged_tp_levels


def _lots(coins, ct_val=0.01, lot_sz=0.01):
    return [round(float(c) / ct_val / lot_sz, 6) for c in coins]


def _engine(levels=None):
    cfg = {"adaptive_tp_sl": {}}
    if levels is not None:
        cfg["adaptive_tp_sl"]["staged_tp"] = {"levels": levels}
    return AdaptiveTpSlEngine(cfg)


# ------------------------------------------------------------------ §1 config.yaml 口径

def _cfg_yaml():
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))


def test_config_staged_tp_has_pct_levels():
    """staged_tp.levels 必须带 pct 固定距离：near 0.6% / mid 1.35% / far 2.2%。"""
    levels = _cfg_yaml()["adaptive_tp_sl"]["staged_tp"]["levels"]
    assert len(levels) == 3
    for lv in levels:
        assert "pct" in lv, f"level 缺 pct 字段：{lv}"
    assert [lv["pct"] for lv in levels] == [0.006, 0.0135, 0.022]
    assert [lv["close_ratio"] for lv in levels] == [0.4, 0.5, 0.1]


def test_config_pct_within_spec_band():
    """r134 §4：near 0.5–0.8%、mid 1.2–1.5%、far ≥2%。"""
    levels = _cfg_yaml()["adaptive_tp_sl"]["staged_tp"]["levels"]
    assert 0.005 <= levels[0]["pct"] <= 0.008
    assert 0.012 <= levels[1]["pct"] <= 0.015
    assert levels[2]["pct"] >= 0.02


def test_config_min_tp_cost_mult_kept():
    """保留 min_tp_cost_mult=3.0（r122 费用门槛语义不变）。"""
    assert _cfg_yaml()["adaptive_tp_sl"]["min_tp_cost_mult"] == 3.0


def test_config_grid_comment_not_stale():
    """grid 注释不得再声称「OKX 条件单硬编码 0.6」（r142 起为 pct 配置驱动）。"""
    src = (ROOT / "config.yaml").read_text(encoding="utf-8")
    assert "条件单硬编码 0.6" not in src


# ------------------------------------------------------------------ §2 引擎 pct 解析与出档

def test_engine_parses_pct_key():
    eng = _engine(_PCT_LEVELS)
    assert eng._staged_levels[0] == {"ratio": 0.6, "close_ratio": 0.4, "pct": 0.006}
    assert eng._staged_levels[2]["pct"] == 0.022


def test_engine_without_pct_keeps_legacy_shape():
    """无 pct 的旧配置保持字典原样（既有 dict 等值测试不受影响）。"""
    eng = _engine(_RATIO_LEVELS)
    assert eng._staged_levels == _RATIO_LEVELS


def test_engine_staged_long_uses_pct():
    eng = _engine(_PCT_LEVELS)
    levels = eng._staged_take_profit(100.0, "long", 0.05)
    assert [lv["price"] for lv in levels] == pytest.approx([100.6, 101.35, 102.2])
    assert [lv["distance_pct"] for lv in levels] == pytest.approx([0.006, 0.0135, 0.022])
    assert [lv["close_ratio"] for lv in levels] == [0.4, 0.5, 0.1]


def test_engine_staged_short_uses_pct():
    eng = _engine(_PCT_LEVELS)
    levels = eng._staged_take_profit(100.0, "short", 0.05)
    assert [lv["price"] for lv in levels] == pytest.approx([99.4, 98.65, 97.8])


def test_engine_staged_ratio_fallback_without_pct():
    """无 pct 时保持 ratio×tp_pct 老口径：0.6/1.0/1.5 × 5% = 3%/5%/7.5%。"""
    eng = _engine(_RATIO_LEVELS)
    levels = eng._staged_take_profit(100.0, "long", 0.05)
    assert [lv["price"] for lv in levels] == pytest.approx([103.0, 105.0, 107.5])


# ------------------------------------------------------------------ §3 管理器 resolver

def test_resolver_long_pct():
    m = _mgr(_PCT_LEVELS)
    stages = _resolver(m)(100.0, 105.0, "long")
    assert len(stages) == 3
    assert [round(p, 4) for p, _, _ in stages] == [100.6, 101.35, 102.2]
    assert [r for _, r, _ in stages] == [0.4, 0.5, 0.1]
    assert [s for _, _, s in stages] == ["near", "mid", "far"]


def test_resolver_short_pct():
    m = _mgr(_PCT_LEVELS)
    stages = _resolver(m)(100.0, 95.0, "short")
    assert [round(p, 4) for p, _, _ in stages] == [99.4, 98.65, 97.8]


def test_resolver_ratio_fallback():
    """无 staged_tp 配置（或 level 无 pct）：沿用 0.6/1.0/1.5 × range。"""
    m = _mgr(None)
    stages = _resolver(m)(100.0, 105.0, "long")
    assert [round(p, 4) for p, _, _ in stages] == [103.0, 105.0, 107.5]

    m2 = _mgr(_RATIO_LEVELS)
    stages2 = _resolver(m2)(100.0, 105.0, "long")
    assert [round(p, 4) for p, _, _ in stages2] == [103.0, 105.0, 107.5]


def test_resolver_two_levels_generic_names():
    levels = [{"ratio": 0.5, "close_ratio": 0.5}, {"ratio": 1.0, "close_ratio": 0.5}]
    m = _mgr(levels)
    stages = _resolver(m)(100.0, 110.0, "long")
    assert [s for _, _, s in stages] == ["stage_1", "stage_2"]


# ------------------------------------------------------------------ §4 费用门槛（r122 保留）

def test_edge_filter_blocks_sub_threshold():
    """min_tp_cost_mult=3.0 × 2 × taker 0.0005 = 0.3%：0.2% 档被拦，0.6% 档放行。"""
    m = _mgr(_PCT_LEVELS)
    assert m._min_tp_stage_edge_pct() == pytest.approx(0.003)
    assert m._tp_stage_edge_ok(100.0, 100.2) is False
    assert m._tp_stage_edge_ok(100.0, 100.6) is True


# ------------------------------------------------------------------ §5 小资金分配（r121 语义局部替代）

def test_allocate_one_lot_all_to_near():
    coins = _mgr().allocate_staged_quantities("BTC-USDT-SWAP", 0.0001, [0.40, 0.50, 0.10])
    assert _lots(coins) == [1, 0, 0]


def test_allocate_two_lots_all_to_near():
    """r142：2 张不足 3 档 → 全部给近档（单档近 TP），替代 r121 [1,1,0]。"""
    coins = _mgr().allocate_staged_quantities("BTC-USDT-SWAP", 0.0002, [0.40, 0.50, 0.10])
    assert _lots(coins) == [2, 0, 0], f"expect [2,0,0], got {_lots(coins)}"


def test_allocate_normal_sizes_unchanged():
    """3+ 张仍按 40/50/10（含末档剩余量）分配。"""
    m = _mgr()
    assert _lots(m.allocate_staged_quantities("BTC-USDT-SWAP", 0.0003, [0.40, 0.50, 0.10])) == [1, 1, 1]
    assert _lots(m.allocate_staged_quantities("BTC-USDT-SWAP", 0.0005, [0.40, 0.50, 0.10])) == [2, 2, 1]
    for lots, coins_total in ((1, 0.0001), (2, 0.0002), (3, 0.0003), (4, 0.0004), (7, 0.0007)):
        coins = m.allocate_staged_quantities("BTC-USDT-SWAP", coins_total, [0.40, 0.50, 0.10])
        assert sum(_lots(coins)) == lots, (lots, _lots(coins))


# ------------------------------------------------------------------ §6 管理器下单集成

def _recorder(m, sink):
    async def _rec(**kwargs):
        sink.append(kwargs)
        return f"oid-{len(sink)}"

    m.place_take_profit = _rec


def test_place_staged_long_pct_prices_and_quantities():
    """5 张：按 pct 档位价挂 3 单，数量 2/2/1 张（0.0002/0.0002/0.0001 币）。"""
    m = _mgr(_PCT_LEVELS)
    sink = []
    _recorder(m, sink)
    ids = asyncio.run(m.place_staged_take_profit(
        symbol="BTC-USDT-SWAP", side="long", total_quantity=0.0005,
        base_tp_price=105.0, entry_price=100.0, leverage=10))
    assert len(ids) == 3 and len(sink) == 3
    assert [round(c["trigger_price"], 4) for c in sink] == [100.6, 101.35, 102.2]
    assert [round(c["quantity"], 6) for c in sink] == pytest.approx([0.0002, 0.0002, 0.0001])


def test_place_staged_short_pct_prices():
    m = _mgr(_PCT_LEVELS)
    sink = []
    _recorder(m, sink)
    ids = asyncio.run(m.place_staged_take_profit(
        symbol="BTC-USDT-SWAP", side="short", total_quantity=0.0005,
        base_tp_price=95.0, entry_price=100.0, leverage=10))
    assert len(ids) == 3
    assert [round(c["trigger_price"], 4) for c in sink] == [99.4, 98.65, 97.8]


def test_place_staged_small_fund_single_near_order():
    """2 张小资金：只挂近档一笔、全量 0.0002 币（单档近 TP + 尾随兜底在外部系统）。"""
    m = _mgr(_PCT_LEVELS)
    sink = []
    _recorder(m, sink)
    ids = asyncio.run(m.place_staged_take_profit(
        symbol="BTC-USDT-SWAP", side="long", total_quantity=0.0002,
        base_tp_price=105.0, entry_price=100.0, leverage=10))
    assert len(ids) == 1 and len(sink) == 1
    assert round(sink[0]["trigger_price"], 4) == 100.6
    assert round(sink[0]["quantity"], 6) == pytest.approx(0.0002)


def test_place_staged_far_below_edge_skipped():
    """far 档 pct 0.2% < 0.3% 费用门槛 → 只挂 near/mid 两档。"""
    levels = [
        {"ratio": 0.6, "pct": 0.006, "close_ratio": 0.4},
        {"ratio": 1.0, "pct": 0.0135, "close_ratio": 0.5},
        {"ratio": 1.5, "pct": 0.002, "close_ratio": 0.1},
    ]
    m = _mgr(levels)
    sink = []
    _recorder(m, sink)
    ids = asyncio.run(m.place_staged_take_profit(
        symbol="BTC-USDT-SWAP", side="long", total_quantity=0.0005,
        base_tp_price=105.0, entry_price=100.0, leverage=10))
    assert len(ids) == 2
    assert [round(c["trigger_price"], 4) for c in sink] == [100.6, 101.35]


# ------------------------------------------------------------------ §7 审计脚本 tp 口径

def _audit_mod():
    path = ROOT / "scripts" / "ops" / "exit_arbiter_audit.py"
    assert path.exists(), "scripts/ops/exit_arbiter_audit.py 缺失"
    spec = importlib.util.spec_from_file_location("exit_arbiter_audit_r142", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _synthetic_rows():
    """r134 §2.1 的 30d 分布（n=117），tp_direct=24、TP 族=48。"""
    dist = {
        "dynamic_tp1_breakeven_stop": 26, "stop_loss": 20, "profit_lock_partial": 13,
        "take_profit": 11, "profit_lock_trailing": 11, "tp_tp1": 10,
        "grid_layer_exit": 9, "risk_reduce": 6, "profit_lock_breakeven": 4,
        "unknown": 3, "tp_tp2": 3, "dynamic_tp2_sl_uplift_stop": 1,
    }
    rows, n = [], 0
    for reason, cnt in dist.items():
        for _ in range(cnt):
            rows.append((f"SYM{n % 7}", "2026-11-15 00:00:00", reason))
            n += 1
    return rows


def test_audit_tp_summary_reproduces_live_baseline():
    mod = _audit_mod()
    assert hasattr(mod, "tp_summary"), "tp_summary 未实现（B3-P2 红证）"
    s = mod.tp_summary(_synthetic_rows())
    assert s["total"] == 117
    assert s["tp_trigger_share"] == pytest.approx(24 / 117, abs=1e-4)   # 20.5%
    assert s["tp_family_share"] == pytest.approx(48 / 117, abs=1e-4)    # 41.0%


def test_audit_tp_verify_rc_semantics():
    mod = _audit_mod()
    assert hasattr(mod, "tp_verify_rc"), "tp_verify_rc 未实现（B3-P2 红证）"
    good = {"total": 100, "tp_trigger_share": 0.36, "tp_family_share": 0.46}
    assert mod.tp_verify_rc(good) == 0
    # 恰好达标（== 目标）也算通过（≥ 语义）
    assert mod.tp_verify_rc({"total": 100, "tp_trigger_share": 0.35, "tp_family_share": 0.45}) == 0
    # 触发率不足
    assert mod.tp_verify_rc({"total": 100, "tp_trigger_share": 0.34, "tp_family_share": 0.46}) == 1
    # TP 族不足
    assert mod.tp_verify_rc({"total": 100, "tp_trigger_share": 0.36, "tp_family_share": 0.44}) == 1
    # 基线缺失 → fail-honest rc=2
    assert mod.tp_verify_rc(good, baseline=None) == 2


def test_audit_tp_baseline_schema():
    mod = _audit_mod()
    assert getattr(mod, "TP_BASELINE_SCHEMA", None) == "tp_ladder_baseline.v1"
