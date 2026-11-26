# -*- coding: utf-8 -*-
"""台账#395（第 87 轮）：停栈落在「在途瞬间」＝自伤 ≈9 分钟不出单。

本轮实盘（11-26）：`stop.py` 正好落在 10:37:24 那笔 ETH-USDT 提交的一瞬间，
`orders.db` 留下一条 `status=init / exchange_order_id=NULL` 的残留。新栈启动同步按
fail-closed 判脏（这是对的），于是

    10:38:36 trading gate CLOSED: dirty_orders
    10:47:28 init residue -> rejected        ← INIT_RESIDUE_GRACE_SECONDS = 600 s
    10:47:32 trading gate OPENED             ← patrol_reopen_successes = 2 × 4 s

**从停栈到闸门重开＝8 分 56 秒零出单**，而这段时间在 `[FUNNEL]` 上表现为
42 条「pnl_projection 否决」（见 #394），完全看不出是我自己停出来的。

`stop.py` 原本对这件事零可见性：它只看进程与端口，不看账本。本轮补一条最便宜的证据：
**停栈前数一遍在途单，打 CRITICAL 并落一个可跨重启读取的标记文件**——
不改停栈语义（照停），不碰安全阈值，只让下一次归因有一行可读的原文。
"""
import json
import os
import sqlite3
import time

import pytest

import stop as stop_mod
import utils.stop_inflight_census as census


def _make_db(path, rows):
    conn = sqlite3.connect(str(path))
    conn.execute("create table orders (trace_id text primary key, symbol text, status text,"
                 " create_time real, exchange_order_id text, cl_ord_id text)")
    conn.executemany("insert into orders values (?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def test_01_inflight_statuses_are_a_closed_vocabulary():
    got = census.INFLIGHT_STATUSES
    assert isinstance(got, frozenset) and got
    assert {"init", "pending", "partial_filled"} <= got
    assert not ({"filled", "cancelled", "rejected"} & got), "终态不得算在途"


def test_02_detects_fresh_init_residue_and_ignores_terminals(tmp_path):
    db = tmp_path / "orders.db"
    now = time.time()
    _make_db(db, [
        ("evt-a", "ETH-USDT", "init", now - 3.0, None, None),            # 在途（停栈自伤形态）
        ("evt-b", "SUI-USDT-SWAP", "executing", now - 2.0, None, None),  # 在途
        ("evt-c", "XRP-USDT", "rejected", now - 1.0, None, None),        # 终态
        ("evt-d", "BTC-USDT", "filled", now - 1.0, "7001", "okxqt1"),    # 终态
        ("evt-e", "ARB-USDT-SWAP", "pending", now - 1.0, "7002", "okxqt2"),  # 交易所已受理
    ])
    out = census.find_inflight_orders(str(db), now=now)
    assert {r["trace_id"] for r in out} == {"evt-a", "evt-b", "evt-e"}
    by = {r["trace_id"]: r for r in out}
    assert by["evt-a"]["exchange_order_id"] in (None, "") and by["evt-a"]["age_s"] < 5
    assert by["evt-e"]["cl_ord_id"] == "okxqt2", "已受理的在途单也要报出来（归属边界另论）"


def test_03_missing_db_is_structured_not_crash(tmp_path):
    out = census.find_inflight_orders(str(tmp_path / "nope.db"), now=time.time())
    assert out == [] or (isinstance(out, list) and not out)


def test_04_stop_records_a_readable_marker_for_the_next_boot(tmp_path):
    """标记文件是给下一次归因读的：装载后 8 分钟不出单，先看这里，而不是猜。"""
    db = tmp_path / "orders.db"
    now = time.time()
    _make_db(db, [("evt-a", "ETH-USDT", "init", now - 2.0, None, None)])
    marker = tmp_path / "stop_inflight.json"
    info = census.note_inflight_before_stop(str(db), str(marker), now=now)
    assert info["inflight_count"] == 1
    assert info["worst_trace_id"] == "evt-a"
    assert info["expected_selfheal_s"] >= 600, "宽限期必须原样带出来，不能拍脑袋"
    written = json.loads(marker.read_text(encoding="utf-8"))
    assert written["inflight_count"] == 1 and written["pid"] == os.getpid()


def test_05_clean_stop_writes_zero_count_marker(tmp_path):
    db = tmp_path / "orders.db"
    _make_db(db, [("evt-z", "XRP-USDT", "cancelled", time.time() - 5.0, "9", "okxqt9")])
    marker = tmp_path / "stop_inflight.json"
    info = census.note_inflight_before_stop(str(db), str(marker), now=time.time())
    assert info["inflight_count"] == 0
    assert json.loads(marker.read_text(encoding="utf-8"))["inflight_count"] == 0


def test_06_main_wires_the_census_before_killing_anything():
    """门禁：普查必须排在停栈动作之前，否则标记文件永远比停栈晚。

    判据本体在 `utils/stop_inflight_census.py`（#236 存量文件冻结：`stop.py` 只准接线），
    所以这里验的是「接线位置」而不是实现。
    """
    src = open(stop_mod.__file__, encoding="utf-8").read()
    assert "from utils.stop_inflight_census import" in src, "普查判据不得写回 stop.py"
    body = src[src.index("def main("):]
    assert "note_inflight_before_stop(" in body
    assert body.index("note_inflight_before_stop(") < body.index("kill"), \
        "在途普查必须发生在 kill 之前"


def test_07_boot_read_side_surfaces_the_same_marker(tmp_path):
    """写侧与读侧必须对得上：停栈写了、启动却不读，这条证据就只是磁盘垃圾。"""

    db = tmp_path / "orders.db"
    now = time.time()
    _make_db(db, [("evt-a", "ETH-USDT", "init", now - 2.0, None, None)])
    marker = tmp_path / census.NAME
    census.note_inflight_before_stop(str(db), str(marker), now=now)

    lines = []
    note = census.read_stop_inflight_note(log=lines.append, path=str(marker))
    assert note and note["inflight_count"] == 1
    assert len(lines) == 1 and "在途 1 笔" in lines[0] and "dirty_orders" in lines[0]


def test_08_ancient_marker_is_not_reported(tmp_path):
    """两小时前的标记不是本次停栈留下的——报了就是新的误导。"""

    db = tmp_path / "orders.db"
    old = time.time() - 3 * 3600
    _make_db(db, [("evt-old", "BTC-USDT", "init", old, None, None)])
    marker = tmp_path / census.NAME
    census.note_inflight_before_stop(str(db), str(marker), now=old)
    lines = []
    assert census.read_stop_inflight_note(log=lines.append, path=str(marker)) is None
    assert lines == []


def test_09_clean_stop_writes_zero_and_boot_stays_silent(tmp_path):
    """干净停栈也要留「0 笔」的正面证据，且启动侧必须因此保持沉默。"""

    db = tmp_path / "orders.db"
    _make_db(db, [("evt-z", "XRP-USDT", "cancelled", time.time() - 5.0, "9", "okxqt9")])
    marker = tmp_path / census.NAME
    census.note_inflight_before_stop(str(db), str(marker))
    lines = []
    assert census.read_stop_inflight_note(log=lines.append, path=str(marker)) is None
    assert lines == []


def test_10_fingerprint_carries_the_census(monkeypatch, tmp_path):
    """启动链不再手写调用——证据必须自己长在装载指纹里，否则 watchdog 直接拉栈就漏。"""
    from utils import boot_fingerprint as bf

    db = tmp_path / "orders.db"
    now = time.time()
    _make_db(db, [("evt-a", "ETH-USDT", "init", now - 2.0, None, None)])
    marker = tmp_path / census.NAME
    census.note_inflight_before_stop(str(db), str(marker), now=now)
    monkeypatch.setattr("utils.status_file.default_data_path",
                        lambda name: str(marker) if name == census.NAME
                        else str(tmp_path / name))
    fp = tmp_path / "boot_fingerprint.json"
    assert bf.write_boot_fingerprint("deadbeef", path=str(fp), role="engine") is True
    written = json.loads(fp.read_text(encoding="utf-8"))
    assert written["stop_inflight_count"] == 1
    assert written["stop_inflight_worst_trace"] == "evt-a"
    assert written["stop_inflight_expected_selfheal_s"] >= 600


def test_11_boot_paths_actually_write_the_fingerprint():
    """门禁：证据长在装载指纹里，所以两条启动路径都必须写指纹，否则读侧永远沉默。"""
    root = os.path.dirname(stop_mod.__file__)
    src = open(os.path.join(root, "main.py"), encoding="utf-8").read()
    launcher = open(os.path.join(root, "start.py"), encoding="utf-8").read()
    assert "write_boot_fingerprint(" in src, "引擎启动必须写指纹（#395 的载体）"
    assert "write_boot_fingerprint(" in launcher, "启动器也必须写指纹"
    assert "utils.stop_inflight_census" in open(os.path.join(root, "stop.py"),
                                                encoding="utf-8").read()


def test_13_injected_grace_reaches_the_estimate(tmp_path):
    """注入的宽限期必须真的进到估算里：证明 `expected_selfheal_s` 不是写死的数字。"""
    db = tmp_path / "orders.db"
    now = time.time()
    _make_db(db, [("evt-a", "ETH-USDT", "init", now - 1.0, None, None)])
    info = census.note_inflight_before_stop(str(db), str(tmp_path / "m.json"),
                                            now=now, grace_s=1234.0)
    assert info["expected_selfheal_s"] == pytest.approx(1234.0 + 8.0)
def test_12_grace_period_is_injected_not_imported():
    """架构纪律：`utils` 不许 import `execution`（[A] 防包级成环），宽限期必须靠注入。

    兜底常量与真值一旦漂移，`expected_selfheal_s` 就变成拍脑袋的数字——所以这里同时
    钉住两侧：普查模块不得出现 `from execution`，停栈侧必须把真值传进来。
    """
    census_src = open(census.__file__, encoding="utf-8").read()
    assert "from execution" not in census_src, "utils→execution 会新增包级依赖环（架构门禁 [A]）"
    stop_src = open(stop_mod.__file__, encoding="utf-8").read()
    assert "INIT_RESIDUE_GRACE_SECONDS" in stop_src
    assert "note_inflight_before_stop(grace_s=INIT_RESIDUE_GRACE_SECONDS)" in stop_src
