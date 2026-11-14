"""往返成本模型与防收割开仓门禁的单测（core/roundtrip_cost + grid._check_cost_viability）。

用临时 sqlite 构造已知成本/期望的账本，断言：
- 成本率按全名义（不除杠杆）、取中位数（尘埃单不绑架统计）；
- 样本不足 → 退回先验成本率（不能"零历史 = 免检"）；
- 库不可用 → estimate 返回 None、entry_verdict 放行（保护性优先，不静默）；
- 净期望锁：样本足够且净期望为负 → 否决开仓；样本不足/无数据 → 放行；
- 门禁只作用于开仓。
"""
import math
import sqlite3
import time

import pytest

from core.roundtrip_cost import (
    ALL_STRATEGIES,
    CostSample,
    RoundtripCostModel,
    expectancy_verdict,
    spacing_verdict,
)

DDL = """
CREATE TABLE trade_records (
    id TEXT PRIMARY KEY,
    symbol TEXT, strategy_name TEXT, side TEXT,
    quantity REAL, price REAL, leverage INTEGER,
    pnl REAL, fees REAL, slippage_cost REAL, spread_cost REAL, funding_cost REAL,
    status TEXT, create_time TEXT, close_time TEXT
)
"""


def _make_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute(DDL)
    conn.executemany(
        "INSERT INTO trade_records (id, symbol, strategy_name, side, quantity, price, leverage,"
        " pnl, fees, slippage_cost, spread_cost, funding_cost, status, create_time, close_time)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        # id 由入库顺序重排：多组 _rows 拼接时自带的 id0.. 会撞主键
        [tuple([f"row{i}"] + list(r[1:])) for i, r in enumerate(rows)],
    )
    conn.commit()
    conn.close()


def _ts(days_ago: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - days_ago * 86400))


def _rows(symbol="ETH-USDT-SWAP", strategy="grid", n=10, notional=100.0,
          fee=0.05, slip=0.05, pnl=0.0, days_ago=1.0):
    """n 笔已平仓往返：名义 notional、成本 fee+slip、毛利 pnl。"""
    out = []
    for i in range(n):
        out.append((f"id{i}", symbol, strategy, "long", notional / 2000, 2000.0, 5,
                    pnl, fee, slip, 0.0, 0.0, "closed", _ts(days_ago + 0.01), _ts(days_ago)))
    return out


def _model(tmp_path, **kw):
    cfg = {"sqlite": {"db_path": str(tmp_path / "t.db")}, "trading": {"taker_fee_rate": 0.0005}}
    cfg.update(kw.get("config_overrides", {}))
    return RoundtripCostModel(config=cfg, db_path=str(tmp_path / "t.db"),
                              **{k: v for k, v in kw.items() if k != "config_overrides"})


def test_cost_rate_uses_full_notional_and_median(tmp_path):
    # 10 笔正常（成本 0.10/100 = 100bp）+ 1 笔尘埃单（0.01 名义、成本 0.01 → 1000%）
    rows = _rows(n=10, notional=100.0, fee=0.05, slip=0.05) + \
        _rows(n=1, notional=0.01, fee=0.005, slip=0.005)
    _make_db(str(tmp_path / "t.db"), rows)
    sample = _model(tmp_path, min_samples=5).estimate("ETH-USDT-SWAP", "grid")
    assert sample.samples == 11
    assert abs(sample.cost_rate - 0.001) < 1e-9          # 中位数 10bp，不被尘埃单绑架
    assert sample.cost_rate_p75 >= sample.cost_rate      # 尾部更悲观
    assert sample.detail["source"] == "realized"
    # 均值被尘埃单抬高 → 说明统计量确实选中位数而不是均值
    assert sample.detail["mean_cost_rate"] > sample.cost_rate


def test_leverage_does_not_shrink_notional(tmp_path):
    # 同一笔成交：名义 100、杠杆 5 → 成本率必须仍是 10bp（旧实现除以杠杆会得 50bp）
    _make_db(str(tmp_path / "t.db"), _rows(n=8, notional=100.0, fee=0.05, slip=0.05))
    sample = _model(tmp_path, min_samples=5).estimate("ETH-USDT-SWAP", "grid")
    assert math.isclose(sample.cost_rate, 0.001, rel_tol=1e-9)


def test_strategy_filter_keeps_scalping_dust_out_of_grid(tmp_path):
    grid_rows = _rows(n=8, strategy="grid", notional=100.0, fee=0.05, slip=0.05)
    scalp_rows = _rows(n=8, strategy="scalping", notional=0.02, fee=0.001, slip=0.001)
    _make_db(str(tmp_path / "t.db"), grid_rows + scalp_rows)
    model = _model(tmp_path, min_samples=5)
    grid = model.estimate("ETH-USDT-SWAP", "grid")
    both = model.estimate("ETH-USDT-SWAP", ALL_STRATEGIES)
    assert grid.samples == 8 and math.isclose(grid.cost_rate, 0.001, rel_tol=1e-9)
    assert both.samples == 16 and both.cost_rate > grid.cost_rate


def test_insufficient_samples_falls_back_to_prior(tmp_path):
    _make_db(str(tmp_path / "t.db"), _rows(symbol="SOL-USDT-SWAP", n=2))
    model = _model(tmp_path, min_samples=5)
    sample = model.estimate("SOL-USDT-SWAP", "grid")
    assert sample.samples == 2
    assert sample.detail["source"] == "prior"
    assert math.isclose(sample.cost_rate, model.prior_cost_rate, rel_tol=1e-9)
    assert not sample.realized


def test_missing_db_returns_none_and_entry_allows(tmp_path):
    model = _model(tmp_path)
    model.db_path = str(tmp_path / "does_not_exist.db")
    assert model.estimate("BTC-USDT-SWAP", "grid") is None
    assert model.last_error
    verdict = model.entry_verdict("BTC-USDT-SWAP", "grid", 0.009)
    assert verdict.allow is True            # 读不到统计不能锁死交易
    assert verdict.samples == 0


def test_round_trips_counts_and_errors(tmp_path):
    _make_db(str(tmp_path / "t.db"), _rows(n=6, strategy="grid") + _rows(n=4, strategy="scalping"))
    model = _model(tmp_path)
    assert model.round_trips(symbol="ETH-USDT-SWAP", strategy_name="grid", hours=24 * 30) == 6
    assert model.round_trips(strategy_name="grid", hours=24 * 30) == 6
    assert model.round_trips(hours=24 * 30) == 10
    model.db_path = str(tmp_path / "nope.db")
    assert model.round_trips(symbol="X", hours=1) == -1      # 计数失败不能当成"零换手"


def test_entry_verdict_blocks_when_cost_exceeds_spacing(tmp_path):
    _make_db(str(tmp_path / "t.db"), _rows(n=8, notional=100.0, fee=0.20, slip=0.20))
    model = _model(tmp_path, min_samples=5)
    verdict = model.entry_verdict("ETH-USDT-SWAP", "grid", 0.001,
                                  max_cost_share=0.35, check_expectancy=False)
    assert verdict.allow is False
    assert verdict.reason == "cost_exceeds_spacing"
    assert math.isclose(verdict.required_spacing_bps, 40 / 0.35, rel_tol=1e-6)


def test_entry_verdict_blocks_negative_net_expectancy(tmp_path):
    # 成本 10bp、毛利 0 → 净期望 -10bp，样本 25 → 锁开仓
    _make_db(str(tmp_path / "t.db"), _rows(n=25, notional=100.0, fee=0.05, slip=0.05, pnl=0.0))
    model = _model(tmp_path, min_samples=5)
    verdict = model.entry_verdict("ETH-USDT-SWAP", "grid", 0.009,
                                  min_expectancy_samples=20, expectancy_tolerance_bps=2.0)
    assert verdict.allow is False and verdict.reason == "negative_net_expectancy"
    assert verdict.expectancy_bps < -2.0


def test_entry_verdict_allows_positive_expectancy(tmp_path):
    # 名义 100、成本 0.1、毛利 0.5 → 净期望 +40bp
    _make_db(str(tmp_path / "t.db"), _rows(n=25, notional=100.0, fee=0.05, slip=0.05, pnl=0.5))
    model = _model(tmp_path, min_samples=5)
    verdict = model.entry_verdict("ETH-USDT-SWAP", "grid", 0.009)
    assert verdict.allow is True and verdict.reason == "ok"
    assert verdict.expectancy_bps > 0


def test_spacing_verdict_requires_spacing(tmp_path):
    sample = CostSample("X", 10, 0.001, 0.0012, 0.0)
    ok = spacing_verdict(0.009, sample, 0.0014, 0.35)
    assert ok.is_valid and ok.reason == "ok"
    tight = spacing_verdict(0.001, sample, 0.0014, 0.35)
    assert not tight.is_valid and tight.reason == "cost_exceeds_spacing"
    none = spacing_verdict(0.0, sample, 0.0014, 0.35)
    assert not none.is_valid and none.reason == "spacing_unavailable"
    prior = spacing_verdict(0.001, None, 0.0014, 0.35)     # 无样本用先验，不免检
    assert not prior.is_valid and math.isclose(prior.cost_rate, 0.0014, rel_tol=1e-12)


def test_expectancy_verdict_guards():
    assert expectancy_verdict(None).is_viable
    assert expectancy_verdict(CostSample("X", 3, 0.001, 0.001, -0.001,
                                         detail={"source": "realized"}), 20).reason == "insufficient_samples"
    prior_only = CostSample("X", 40, 0.001, 0.001, -0.001, detail={"source": "prior"})
    assert expectancy_verdict(prior_only, 20).reason == "no_data"      # 先验值不构成期望结论
    neg = CostSample("X", 40, 0.001, 0.001, -0.0005, detail={"source": "realized"})
    assert not expectancy_verdict(neg, 20, 2.0).is_viable
    flat = CostSample("X", 40, 0.001, 0.001, -0.0001, detail={"source": "realized"})
    assert expectancy_verdict(flat, 20, 2.0).is_viable                 # 容忍带内不锁


def test_estimate_cache_respects_window(tmp_path):
    _make_db(str(tmp_path / "t.db"),
             _rows(n=6, days_ago=3.0) + _rows(n=6, days_ago=40.0, fee=0.4, slip=0.4))
    model = _model(tmp_path, min_samples=5, ttl_sec=300)
    near = model.estimate("ETH-USDT-SWAP", "grid", window_days=14)
    wide = model.estimate("ETH-USDT-SWAP", "grid", window_days=60)
    assert near.samples == 6 and wide.samples == 12
    assert wide.cost_rate > near.cost_rate
    # 第二次同 key 命中缓存（from_cache），不再查库
    again = model.estimate("ETH-USDT-SWAP", "grid", window_days=14)
    assert again.from_cache is True
