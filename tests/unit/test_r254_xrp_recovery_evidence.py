# -*- coding: utf-8 -*-
"""r254: independent OKX fills+bills corroborate exact XRP reversal recovery truth."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ops/r254_recover_xrp_4216134835305689089.py"
EVIDENCE = ROOT / "docs/ops/_r254_xrp_authoritative_fills.json"


def _load():
    spec = importlib.util.spec_from_file_location("r254_recovery", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_r254_xrp_reversal_truth_from_six_okx_fills_and_bills():
    mod = _load()
    evidence = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    truth = mod.derive_truth(evidence)
    assert len(evidence["fills"]) == 6 and len(evidence["bills"]) == 6
    assert truth["record_id"] == "4216134835305689089"
    assert truth["direction"] == "short"
    assert truth["closed_quantity"] == 7.0
    assert truth["entry_price"] == 0.8103
    assert truth["entry_fee"] == 0.00283605
    assert truth["exit_gross"] == 0.0018
    assert truth["exit_fees"] == 0.00283515
    assert truth["total_fees"] == 0.0056712
    assert truth["net_pnl"] == -0.00103515
    assert truth["exit_price"] == 0.8099
    assert truth["exit_reason"] == "stop_loss"
    assert [f["ord_id"] for f in truth["exit_fills"]] == [
        "4216135350768873473", "4216143411214528513"]
    # The pre-snapshot BUY is a real prior-LONG entry, never a SHORT closing fill.
    assert truth["prior_long_entry"]["ord_id"] == "4216128985291796481"
    assert truth["prior_long_entry"]["side"] == "buy"
    assert truth["prior_long_entry"]["ts_ms"] < 1798153017000
    assert truth["exit_fills"][0]["ts_ms"] > 1798153017000


def test_r254_recovery_refuses_changed_evidence_totals():
    import pytest
    mod = _load()
    evidence = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    changed = json.loads(json.dumps(evidence))
    one = next(f for f in changed["fills"] if f["ordId"] == "4216143411214528513")
    one["fillPnl"] = "0.02"
    one_bill = next(b for b in changed["bills"] if b["ordId"] == one["ordId"])
    one_bill["pnl"] = "0.02"
    with pytest.raises(mod.RecoveryRefused):
        mod.derive_truth(changed)
