"""#446：断连恢复的撤单扇出只看 SWAP 腿，现货等位挂单在盲区里等成交。

现场（`core/okx_client.py:551`）：`pending = self.get_orders()`，而
`get_orders(self, inst_type: str = "SWAP")`（:2673）→ `get_orders_checked`（:2659）把 instType
直接拼进 `/api/v5/trade/orders-pending?instType=SWAP`。⇒ `/api/v5/trade/orders-pending`
的 SPOT 腿从未被枚举（全仓无任何生产代码按 SPOT 查挂单，只有 `fills-history?instType=SPOT`）。

规模（2026-11-27 实测，只读）：
  `data/orders.db:orders` 今日 231 笔中 clOrdId 含 `spot` 的 82 笔（76 rejected / 4 filled / 2 cancelled）；
  交易所 `orders-history?instType=SPOT` 11 笔，前缀 `okxqtspot…` ⇒ 确属本系统所下；
  真实存活的现货限价挂单存活 26.5–322.2 s（6 笔，合计 958 s ≈ 全天 2.1%）；
  `[DISCONNECT-CANCEL]` 今日 31 次、`[NETWORK-RECOVERED]` 35 次 ⇒ 每次恢复撞到存活 SPOT 挂单的先验 ≈2%。
  12:31 只读探针：pending SWAP=0、pending SPOT=0 ⇒ **今日 0 命中，不得记「已通过」**，
  按 r96 教训只能记「窗内密度 vs 背景密度」——这里两侧都是 0，故本轮结论全部来自构造用例。

修法是纯收紧的扇面：只多扫一条腿，撤单判据（`is_own_order` 认 `okxqt` 前缀）与
「不撤 algo 条件单」的边界一字不动。#441 已把整段扇出搬进 `asyncio.to_thread`
（:1098/:1128/:1135），多出来的一次 `get_orders` 落在执行器线程里，按 #397 实测中位 2.08 s 计，
不占事件循环。
"""
from __future__ import annotations

import inspect

import pytest

from core.okx_client import OKXClient

SWAP_OWN = {"instId": "SUI-USDT-SWAP", "ordId": "1001", "clOrdId": "okxqtgridSUISWA1795tptp"}
SPOT_OWN = {"instId": "XRP-USDT", "ordId": "2001", "clOrdId": "okxqtspotXRP1795747886236spot"}
SPOT_FOREIGN = {"instId": "ETH-USDT", "ordId": "2002", "clOrdId": ""}
SWAP_FOREIGN = {"instId": "BTC-USDT-SWAP", "ordId": "1002", "clOrdId": "O91760000000000000001"}


class _Stub:
    """只带 `_cancel_all_orders_after_disconnect` 实际读到的属性，网络出口全换成记账桩。"""

    _cl_ord_id_prefix = "okxqt"

    def __init__(self, by_leg):
        self._by_leg = by_leg
        self._disconnect_cancel_in_progress = False
        self.legs_queried = []
        self.cancels = []

    def get_orders(self, inst_type="SWAP"):
        self.legs_queried.append(inst_type)
        return [dict(o) for o in self._by_leg.get(inst_type, [])]

    def cancel_order(self, inst_id, ord_id):
        self.cancels.append((inst_id, ord_id))
        return {"ordId": ord_id}


def _run(by_leg):
    stub = _Stub(by_leg)
    OKXClient._cancel_all_orders_after_disconnect(stub)
    return stub


def test_pending_endpoint_defaults_to_one_leg_only():
    """成因桩：不传 inst_type 就只会拿到 SWAP——这是 #446 的根，钉住它不被顺手改回。"""
    stub = _Stub({"SWAP": [SWAP_OWN], "SPOT": [SPOT_OWN]})
    assert [o["ordId"] for o in stub.get_orders()] == ["1001"]
    assert stub.get_orders("SPOT")[0]["ordId"] == "2001"


def test_disconnect_sweep_cancels_the_spot_leg_too():
    stub = _run({"SWAP": [SWAP_OWN], "SPOT": [SPOT_OWN]})
    assert {("SUI-USDT-SWAP", "1001"), ("XRP-USDT", "2001")} <= set(stub.cancels), (
        f"断连恢复只撤了 {stub.cancels}；现货等位挂单活过断连期即以不利价格成交风险仍在"
    )


def test_both_legs_are_queried_explicitly_and_at_most_once_each():
    stub = _run({"SWAP": [SWAP_OWN], "SPOT": [SPOT_OWN]})
    assert sorted(set(stub.legs_queried)) == ["SPOT", "SWAP"]
    assert len(stub.legs_queried) == len(set(stub.legs_queried)), "同一条腿被扫两次＝多付一次 REST"


def test_foreign_orders_are_still_never_touched_on_either_leg():
    """撤单范围可以变宽，归属判据不许变松（「不碰 bot 未下之单」是镜像原则）。"""
    stub = _run({"SWAP": [SWAP_FOREIGN], "SPOT": [SPOT_FOREIGN]})
    assert stub.cancels == []


def test_a_shared_ord_id_is_not_cancelled_twice():
    """两腿结果集拼接后必须按 ordId 去重：重复撤单会撞 51503 并把 errors 灌满。"""
    dup = {"instId": "XRP-USDT", "ordId": "7001", "clOrdId": "okxqtspotXRP1795dup0spot"}
    stub = _run({"SWAP": [dup], "SPOT": [dup]})
    assert [oid for _, oid in stub.cancels] == ["7001"]


def test_empty_spot_leg_does_not_abort_the_swap_leg():
    """现货腿返回 []/None 时合约腿照常处置（fail-open 方向必须是「继续撤单」）。"""
    stub = _run({"SWAP": [SWAP_OWN], "SPOT": []})
    assert stub.cancels == [("SUI-USDT-SWAP", "1001")]

    class _NoneLegStub(_Stub):
        def get_orders(self, inst_type="SWAP"):
            self.legs_queried.append(inst_type)
            return None if inst_type == "SPOT" else [dict(SWAP_OWN)]

    stub2 = _NoneLegStub({"SWAP": [SWAP_OWN]})
    OKXClient._cancel_all_orders_after_disconnect(stub2)
    assert stub2.cancels == [("SUI-USDT-SWAP", "1001")]


def test_sweep_still_leaves_algo_orders_alone():
    """扇出只读 orders-pending；algo 条件单是另一个端点，不能被顺手扫进撤单集。"""
    src = inspect.getsource(OKXClient._cancel_all_orders_after_disconnect)
    assert "get_algo_orders" not in src and "cancel_algo" not in src
    assert "algo-order" not in src and "orders-algo" not in src


def test_the_sweep_names_both_legs_in_source():
    """防止「修好一次又退回默认参数」：出口本体必须显式写出两条腿。"""
    src = inspect.getsource(OKXClient._cancel_all_orders_after_disconnect)
    assert "SPOT" in src and "SWAP" in src, "#446：断连扇出要按腿点名，不能吃 get_orders 的默认值"
    assert "self.get_orders()" not in src, "裸 `get_orders()` 只返回 SWAP 腿"
