"""r135 账单归因（−218.98 窗口）纯聚合函数红证测试。

被测对象：scripts/ops/_r135_bill_attribution.py 的 summarize_bills / attribution_summary。
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_module():
    path = ROOT / "scripts" / "ops" / "_r135_bill_attribution.py"
    spec = importlib.util.spec_from_file_location("r135_bill_attribution", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["r135_bill_attribution"] = mod
    spec.loader.exec_module(mod)
    return mod


BILLS = [
    {"type": "2", "instId": "STRK-USDT-SWAP", "pnl": "-100.0", "fee": "-2.0", "ts": "1000"},
    {"type": "2", "instId": "STRK-USDT-SWAP", "pnl": "-50.0", "fee": "-1.0", "ts": "1001"},
    {"type": "2", "instId": "ETH-USDT-SWAP", "pnl": "-30.0", "fee": "-0.5", "ts": "1002"},
    {"type": "8", "instId": "", "pnl": "0.27", "fee": "0", "ts": "1003"},
]


def test_summarize_aggregates_by_type_and_symbol():
    mod = _load_module()
    s = mod.summarize_bills(BILLS)
    assert s["by_type"]["2"]["n"] == 3
    assert s["by_type"]["2"]["net"] == -183.5
    top = s["by_symbol"][0]
    assert top[0] == "STRK-USDT-SWAP" and top[1]["net"] == -153.0


def test_attribution_residual_math():
    mod = _load_module()
    s = mod.summarize_bills(BILLS)
    out = mod.attribution_summary(gap=-218.98, bills_summary=s, asset_net=0.0)
    assert out["explained"] == -183.23
    assert out["residual"] == -35.75


def test_empty_window_is_zero_safe():
    mod = _load_module()
    s = mod.summarize_bills([])
    out = mod.attribution_summary(gap=0.0, bills_summary=s, asset_net=0.0)
    assert out["explained"] == 0.0
    assert out["residual"] == 0.0


TRANSFERS = [
    {"type": "1", "subType": "1", "sz": "100.0", "pnl": "0", "fee": "0", "ts": "1000"},
    {"type": "1", "subType": "2", "sz": "40.0", "pnl": "0", "fee": "0", "ts": "1001"},
    {"type": "6", "subType": "2", "sz": "10.0", "pnl": "0", "fee": "0", "ts": "1002"},
]


def test_transfer_bills_signed_net_reported_but_excluded_from_explained():
    """type=1/6 划转 pnl=0、金额在 sz；本窗经 account_history 探针证实
    （21:51/01:58/09:05/11:57 权益无跳变）为统一账户内部零和转换，
    故只作报告（transfer_net），不进入 explained。"""
    mod = _load_module()
    s = mod.summarize_bills(TRANSFERS)
    assert s["transfer_net"] == 50.0
    out = mod.attribution_summary(gap=-218.98, bills_summary=s, asset_net=0.0)
    assert out["explained"] == 0.0
    assert out["residual"] == -218.98
