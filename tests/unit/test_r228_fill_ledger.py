from data.fill_ledger import AuthoritativeFillLedger, okx_fill_key, okx_bill_key


def test_okx_fill_and_bill_keys_are_stable():
    f = {"ordId": "o1", "tradeId": "t1", "fillPx": "1"}
    assert okx_fill_key(f) == "okx_fill:o1:t1"
    assert okx_bill_key({"billId": "b1"}) == "okx_bill_id:b1"
    assert okx_bill_key({"instId": "SUI", "ts": "1", "pnl": "-1", "fee": "-.1", "sz": "2"}) == \
        "okx_bill:SUI:1:-1:-.1:2:"


def test_duplicate_algo_fill_can_only_be_claimed_once(tmp_path):
    ledger = AuthoritativeFillLedger(str(tmp_path / "ledger.db"))
    assert ledger.claim("k1", symbol="ARB-USDT-SWAP", source="algo", gross=-.0954, fee=.0015408, size=30) is True
    assert ledger.claim("k1", symbol="ARB-USDT-SWAP", source="ghost_bill", gross=-.0954, fee=.0015408, size=30) is False
    row = ledger.get("k1")
    assert row["status"] == "pending" and row["source"] == "algo"
    ledger.mark_applied("k1", "4209680791607422977")
    assert ledger.get("k1")["status"] == "applied"
    assert ledger.get("k1")["applied_trade_id"] == "4209680791607422977"


def test_concurrent_duplicate_claims_only_one_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    ledger = AuthoritativeFillLedger(str(tmp_path / "ledger.db"))
    def one(_):
        return ledger.claim("race", symbol="SUI-USDT-SWAP", source="algo", gross=-.069, fee=.0016986, size=6)
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(one, range(16)))
    assert results.count(True) == 1
    assert results.count(False) == 15
