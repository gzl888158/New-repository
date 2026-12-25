# -*- coding: utf-8 -*-
"""r256: 11 CRML fills+bills prove full manual round-trip; BTC/INIT are external."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ops/r256_recover_manual_external_quarantines.py"
EVIDENCE = ROOT / "docs/ops/_r256_authoritative_fills_bills.json"


def _load():
    spec = importlib.util.spec_from_file_location("r256_recovery", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_r256_crml_full_external_roundtrip_and_external_index():
    mod = _load()
    ev = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    truth = mod.derive_truth(ev)
    assert len(truth["entry_fills"]) == 8 and len(truth["exit_fills"]) == 3
    assert truth["entry_fee"] == 0.2999808
    assert truth["exit_fees"] == 0.3006336
    assert truth["total_fees"] == 0.6006144
    assert truth["exit_gross"] == 1.3056
    assert truth["net_pnl"] == 1.0049664
    assert truth["economic_net_after_all_fees"] == 0.7049856
    assert truth["exit_reason"] == "manual"
    idx = mod.external_index(ev)
    assert ("4216490469737869313", "3349785699") in idx  # id75 external BTC cross
    assert ("4216750360759087105", "107887201") in idx  # INIT false-positive gap
    assert all(not f["clOrdId"] for f in idx.values())


def test_r256_btc_exclusion_evidence_refuses_changed_slippage_fee():
    import pytest
    mod = _load()
    ev = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    ev["fills"]["BTC-USDT-SWAP"][0]["fee"] = "-0.427861"
    with pytest.raises(mod.RecoveryRefused):
        mod.btc_evidence(ev)
