"""#119 读数器契约测试：解析口径必须跟 `spot_funding_arb_plan.format_plan` 的真实输出对齐。

用 format_plan 现场渲染再喂给 parse_report，而不是手写字符串——渲染格式一旦改动，
这里会立刻红，避免「读数器静默读到 0 条样本」被当成「费率没过闸」。
"""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "ops" / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


plan_mod = _load("_fap_for_samples_test", "spot_funding_arb_plan.py")
reader = _load("_fcs_reader", "funding_carry_samples.py")


def _plan(with_items=False):
    items = []
    rejects = []
    if with_items:
        items.append({
            "symbol": "BTC-USDT-SWAP", "spot_notional": 60.0, "hedge_notional": 42.0,
            "hedge_ratio": 0.7, "avg_funding_rate": 0.0001, "annualized_yield": 0.1095,
            "positive_share": 0.8, "breakeven_days": 1.2,
            "expected_net_carry_usdt": 0.61, "reason": "net_carry_positive",
        })
    else:
        rejects.append({
            "symbol": "ETH-USDT-SWAP", "reason": "rate_below_exit",
            "avg_funding_rate": -0.000024, "annualized_yield": -0.026, "samples": 30,
        })
    return {
        "generated_at": "2026-11-17T09:00:01.500000",
        "config_enabled": False,
        "horizon_days": 7.0,
        "items": items,
        "rejects": rejects,
        "summary": {"symbols_considered": 1, "symbols_to_hedge": len(items),
                    "hedge_notional": 42.0 if items else 0,
                    "expected_net_carry_usdt": 0.61 if items else 0.0,
                    "rejected_by_reason": {} if items else {"rate_below_exit": 1}},
    }


def _report(text):
    return ("# OKX 量化交易系统 每日检查报告\n\n"
            "## 5. 现货长持资金费率套保观测（只读，不计入健康判定）\n"
            + text + "\n\n## 6. 结论\n✅ 全部检查项正常\n")


def test_reject_only_block_roundtrips():
    got = reader.parse_report(_report(plan_mod.format_plan(_plan(False))))
    assert got is not None
    assert got["config_enabled"] == "False" and got["considered"] == 1
    assert got["to_hedge"] == 0 and got["hedges"] == []
    r = got["rejects"][0]
    assert r["symbol"] == "ETH-USDT-SWAP" and r["reason"] == "rate_below_exit"
    assert r["samples"] == 30
    assert abs(r["annualized_pct"] + 2.6) < 0.05


def test_hedge_block_roundtrips():
    got = reader.parse_report(_report(plan_mod.format_plan(_plan(True))))
    assert got["to_hedge"] == 1
    h = got["hedges"][0]
    assert h["symbol"] == "BTC-USDT-SWAP"
    assert abs(h["annualized_pct"] - 10.95) < 0.05
    assert h["hedge_notional"] == 42.0 and h["hedge_ratio_pct"] == 70


def test_reports_without_block5_are_not_samples():
    old = "# 报告\n\n## 4. 策略信号\nxxx\n\n## 5. 结论\n⚠ 异常区块：引擎健康\n"
    assert reader.parse_report(old) is None


def test_streak_counts_backwards_from_latest_only():
    def s(day, hedge):
        return {"date": day, "to_hedge": hedge, "rejects": [], "hedges": [],
                "net_carry_usdt": 0.0, "config_enabled": "False", "generated_at": "",
                "considered": 0, "hedge_notional": 0.0, "horizon_days": 7.0}
    samples = [s("2026-11-15", 1), s("2026-11-16", 0), s("2026-11-17", 1)]
    g = reader.gate_view(samples)
    assert g["days_observed"] == 3 and g["days_with_hedge"] == 2
    assert g["hedge_streak_from_latest"] == 1
    assert g["first_date"] == "2026-11-15" and g["last_date"] == "2026-11-17"


def test_empty_dir_is_not_reported_as_no_drift(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "REPORT_DIR", tmp_path)
    assert reader.collect() == []
    assert "未找到任何" in reader.render([])
    assert reader.gate_view([])["days_observed"] == 0


def test_real_reports_with_block5_are_found():
    """仓库真报表里有第 5 区块时，读数器必须拿到样本（防止把读不到当成费率没过闸）。"""
    hits = [fp for fp in (ROOT / "data" / "reports").glob("daily_check_*.md")
            if "## 5. 现货长持资金费率套保观测" in fp.read_text(encoding="utf-8", errors="ignore")]
    got = reader.collect()
    assert len(got) == len(hits)
    for sample in got:
        assert sample["considered"] >= 1 and sample["generated_at"]
