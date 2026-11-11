"""P0-3：孤儿止损去重覆盖 conditional + trigger，51068 视为已存在。"""
import asyncio

from risk.adaptive_controller import AdaptiveController


class _FakeClient:
    def __init__(self, payloads):
        self.payloads = payloads
        self.ord_types = []

    def get_algo_orders(self, symbol, ord_type="conditional"):
        self.ord_types.append(ord_type)
        return self.payloads.get(ord_type)


class _Pos:
    symbol = "SUI-USDT-SWAP"


def _make_controller(payloads):
    ac = object.__new__(AdaptiveController)
    ac.okx_client = _FakeClient(payloads)
    ac._alerts = []
    ac._alert_cooldown = {}
    return ac


def test_dedup_query_merges_conditional_and_trigger():
    ac = _make_controller({
        "conditional": [],
        "trigger": [{"algoClOrdId": "ORPHANabc", "posSide": "short", "slTriggerPx": "2.5"}],
    })
    existing = asyncio.run(ac._get_conditional_orders_fail_closed(_Pos(), "short"))
    assert existing == [{"algoClOrdId": "ORPHANabc", "posSide": "short", "slTriggerPx": "2.5"}]
    assert ac.okx_client.ord_types == ["conditional", "trigger"]


def test_dedup_fail_closed_when_any_ord_type_fails():
    ac = _make_controller({"conditional": [], "trigger": None})
    assert asyncio.run(ac._get_conditional_orders_fail_closed(_Pos(), "short")) is None


def test_already_exists_detection():
    assert AdaptiveController._is_already_exists({"sCode": "51068"}) is True
    assert AdaptiveController._is_already_exists({"sMsg": "algoClOrdId already exists"}) is True
    assert AdaptiveController._is_already_exists("Order already exists") is True
    assert AdaptiveController._is_already_exists({"sCode": "51008"}) is False


def test_active_stop_matches_net_mode_and_client_id():
    """posSide 为 net/空 且 algoClOrdId 命中时，视为已有保护，不再重复提交。"""
    orders = [{"algoClOrdId": "ORPHANabc", "posSide": "", "slTriggerPx": "0"}]
    side = "short"
    client_id = "ORPHANabc"
    has_stop = any(
        str(o.get("posSide", "") or "").lower() in (side, "", "net")
        and (
            str(o.get("algoClOrdId", "") or "") == client_id
            or (o.get("slTriggerPx", "") or "0") not in ("", "0")
        )
        for o in orders
    )
    assert has_stop is True
