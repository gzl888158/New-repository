"""#129 手动豁免表时效审计的覆盖：灰尘不算持仓、问不到不算干净、结构变了不静默。"""
import importlib.util
import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load(name, filename):
    s = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "ops" / filename)
    mod = importlib.util.module_from_spec(s)
    sys.modules[name] = mod
    s.loader.exec_module(mod)
    return mod


aud = _load("_mos_auditor", "manual_override_staleness.py")


class FakeOkx:
    def __init__(self, payloads):
        self.payloads = payloads

    def get(self, path, auth=True, timeout=20.0):
        for key, val in self.payloads.items():
            if path.startswith(key):
                if isinstance(val, Exception):
                    raise val
                return {"data": val}
        raise AssertionError(f"unexpected path {path}")


def _drift(payloads):
    return types.SimpleNamespace(
        Okx=lambda st=None: FakeOkx(payloads),
        _load_settings=lambda: {})


def _wl(tmp_path, mapping):
    p = tmp_path / "manual_override_positions.json"
    p.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
    return p


def test_load_entries_handles_dict_keyed_structure(tmp_path):
    p = _wl(tmp_path, {"ETH-USDT-SWAP:short": {"symbol": "ETH-USDT-SWAP", "side": "short",
                                               "qty": 0.41, "registered_at": "2026-09-14"}})
    got = aud.load_entries(p)
    assert len(got) == 1 and got[0]["_key"] == "ETH-USDT-SWAP:short"
    assert got[0]["qty"] == 0.41


def test_load_entries_returns_empty_on_unknown_shape(tmp_path):
    p = tmp_path / "manual_override_positions.json"
    p.write_text(json.dumps(["just-a-string"]), encoding="utf-8")
    assert aud.load_entries(p) == []


def test_dust_spot_is_not_a_position():
    view = aud.exchange_view(FakeOkx({
        "/api/v5/account/positions": [{"instId": "XRP-USDT-SWAP", "pos": "0"}],
        "/api/v5/account/balance": [{"totalEq": "121.5", "details": [
            {"ccy": "USDT", "eq": "121", "eqUsd": "121"},
            {"ccy": "XRP", "eq": "0.0000000018896663", "eqUsd": "0.0000000018"},
            {"ccy": "PUMP", "eq": "4", "eqUsd": "0.66"},
        ]}],
    }))
    assert view["swap"] == {}
    assert view["spot"] == {}
    assert view["dust_ccy"] == 2


def test_classify_splits_live_from_stale():
    view = {"swap": {"ETH-USDT-SWAP": 0.08}, "spot": {"BTC": 12.0}, "usdt_eq": 121.0,
            "dust_ccy": 0}
    entries = [{"_key": "ETH-USDT-SWAP:short", "symbol": "ETH-USDT-SWAP", "side": "short",
                "qty": 0.41},
               {"_key": "BTC-USDT-SWAP:long", "symbol": "BTC-USDT-SWAP", "side": "long",
                "qty": 1.0},
               {"_key": "XRP-USDT-SWAP:long", "symbol": "XRP-USDT-SWAP", "side": "long",
                "qty": 0.63}]
    live, stale = aud.classify(entries, view)
    assert {e["_key"] for e, _, _ in live} == {"ETH-USDT-SWAP:short", "BTC-USDT-SWAP:long"}
    assert [e["_key"] for e, _ in stale] == ["XRP-USDT-SWAP:long"]


def test_exemption_on_own_swap_position_is_flagged(tmp_path):
    p = _wl(tmp_path, {"ETH-USDT-SWAP:short": {"symbol": "ETH-USDT-SWAP", "side": "short",
                                               "qty": 0.41, "registered_at": "2026-09-14",
                                               "note": "x"}})
    r = aud.check(p, lambda: _drift({
        "/api/v5/account/positions": [{"instId": "ETH-USDT-SWAP", "pos": "-0.08"}],
        "/api/v5/account/balance": [{"totalEq": "121.5", "details": []}]}))
    assert r["blinding_entries"] == ["ETH-USDT-SWAP:short"]
    assert "EXEMPTION_ACTS_ON_LIVE_POSITION" in r["flags"]
    assert r["stale"] == []


def test_cannot_ask_never_becomes_clean(tmp_path):
    """交易所问不到 ⇒ 不出 live/stale 结论，渲染文字也不得说「干净」。"""
    p = _wl(tmp_path, {"ETH-USDT-SWAP:short": {"symbol": "ETH-USDT-SWAP", "side": "short",
                                               "qty": 0.41}})
    boom = RuntimeError("50111 余额不足/网络超时")
    r = aud.check(p, lambda: _drift({"/api/v5/account/positions": boom}))
    assert "CANNOT_ASK" in r["flags"]
    assert "live" not in r and "stale" not in r
    txt = aud.render(r)
    assert "未能判定" in txt
    assert "仍指向真实持仓" not in txt and "清理候选" not in txt


def test_missing_whitelist_file_is_cannot_ask(tmp_path):
    r = aud.check(tmp_path / "nope.json", lambda: _drift({}))
    assert "CANNOT_ASK" in r["flags"] and "exchange" not in r


def test_empty_shape_is_cannot_ask_not_zero_stale(tmp_path):
    p = tmp_path / "manual_override_positions.json"
    p.write_text(json.dumps({"weird": "not-a-dict-of-entries"}), encoding="utf-8")
    r = aud.check(p, lambda: _drift({}))
    assert "CANNOT_ASK" in r["flags"]
    assert r.get("entries") is None
