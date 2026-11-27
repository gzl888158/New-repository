"""#463（举证面，随 #446 的扇出）：判词只写「撤销 0 单」时，两腿枚举与单腿枚举无法区分。

装载后观察窗（13:44:32–14:41:53，r102 件 `c8a908b`）实测：`[DISCONNECT-CANCEL]` 扇出
**7 次**，全部打 `撤销普通挂单 0 单`。扇出代码确实两条腿都点名了（`core/okx_client.py`
#446 段，且 `test_r101_disconnect_cancel_covers_spot.py` 用构造用例钉住），但日志里
「SWAP 0／SPOT 0」与「根本没查 SPOT」长得一模一样 ⇒ #446 的实盘验收读不到（连续两轮
都只能记「无样本，不记通过」）。

本文件钉的是**改后**的判词：两条腿各自的挂单条数必须出现在同一行里，且腿名与数字不许
被裁掉。这是纯举证面改动——撤单范围、归属判据（`okxqt` 前缀）、不碰 algo 条件单三件事
一字未动，因此不需要红证；红证面在 `docs/ops/_r103_red_spot_ghost.txt`（#461／#459）。
"""
from __future__ import annotations

import re

from loguru import logger

from core.okx_client import OKXClient

SWAP_OWN = {"instId": "SUI-USDT-SWAP", "ordId": "1001", "clOrdId": "okxqtgridSUISWA1795tptp"}
SPOT_OWN = {"instId": "XRP-USDT", "ordId": "2001", "clOrdId": "okxqtspotXRP1795747886236spot"}
SPOT_FOREIGN = {"instId": "ETH-USDT", "ordId": "2002", "clOrdId": ""}


class _Stub:
    """只带扇出实际读到的属性；网络出口换成记账桩。"""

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


def _fanout_line(by_leg):
    """跑一次扇出，返回它打出的 `[DISCONNECT-CANCEL]` 判词原文。"""
    got = []
    sink_id = logger.add(got.append, level="WARNING", format="{message}", filter="core.okx_client")
    try:
        OKXClient._cancel_all_orders_after_disconnect(_Stub(by_leg))
    finally:
        logger.remove(sink_id)
    lines = [m for m in got if "[DISCONNECT-CANCEL]" in m]
    assert len(lines) == 1, f"扇出判词应当只有一行，实得 {got}"
    return lines[0]


def test_the_receipt_names_both_legs_even_when_nothing_is_cancelled():
    """今日 32/32 次扇出都是 0 单——正因如此判词必须自带两腿计数，否则验收永远读不到。"""
    msg = _fanout_line({"SWAP": [], "SPOT": []})
    m = re.search(r"撤销普通挂单 (\d+) 单（枚举挂单 SWAP (\d+)／SPOT (\d+)", msg)
    assert m, f"判词没有按腿点名：{msg}"
    assert (m.group(1), m.group(2), m.group(3)) == ("0", "0", "0")


def test_leg_counts_tell_the_two_legs_apart_when_only_spot_has_orders():
    """构造一个「只有现货腿有单」的现场：计数必须把这条腿暴露出来。"""
    msg = _fanout_line({"SWAP": [], "SPOT": [SPOT_OWN]})
    m = re.search(r"撤销普通挂单 (\d+) 单（枚举挂单 SWAP (\d+)／SPOT (\d+)", msg)
    assert m, f"判词没有按腿点名：{msg}"
    assert (m.group(1), m.group(2), m.group(3)) == ("1", "0", "1"), msg


def test_counts_reflect_enumeration_not_cancellation():
    """他方挂单计入枚举数、不计入撤单数（归属判据不许被判词改动带偏）。"""
    msg = _fanout_line({"SWAP": [SWAP_OWN], "SPOT": [SPOT_FOREIGN]})
    m = re.search(r"撤销普通挂单 (\d+) 单（枚举挂单 SWAP (\d+)／SPOT (\d+)", msg)
    assert m, f"判词没有按腿点名：{msg}"
    assert (m.group(1), m.group(2), m.group(3)) == ("1", "1", "1"), msg
    assert "跳过非本系统挂单 1 单" in msg


def test_each_leg_is_still_queried_exactly_once():
    """多打计数不得变成多打一次 REST。"""
    stub = _Stub({"SWAP": [SWAP_OWN], "SPOT": [SPOT_OWN]})
    OKXClient._cancel_all_orders_after_disconnect(stub)
    assert sorted(set(stub.legs_queried)) == ["SPOT", "SWAP"]
    assert len(stub.legs_queried) == 2, stub.legs_queried


def test_missing_leg_keys_do_not_raise_in_the_receipt():
    """扇出在枚举前就抛异常时 `legs` 仍是空 dict——判词不得因此二次抛错（取证面不许反噬撤单）。"""
    stub = _Stub({})
    stub.get_orders = lambda inst_type="SWAP": (_ for _ in ()).throw(RuntimeError("boom"))
    got = []
    sink_id = logger.add(got.append, level="WARNING", format="{message}", filter="core.okx_client")
    try:
        OKXClient._cancel_all_orders_after_disconnect(stub)
    finally:
        logger.remove(sink_id)
    msg = [m for m in got if "[DISCONNECT-CANCEL]" in m][0]
    assert "撤销普通挂单 0 单（枚举挂单 SWAP 0／SPOT 0" in msg, msg
    assert "撤销普通挂单异常: boom" in msg, msg
