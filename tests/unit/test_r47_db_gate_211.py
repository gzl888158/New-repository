"""第47轮：#211 测试进程不再有能力打开实盘 SQLite 账本（conftest 能力门禁）。

#209 关掉的是"测试写实盘日志"的能力，同一形状的空洞在 `data/*.db` 上一直开着：state-guard 只
快照 `data/*.json`（见 #147/#135 同族），SQLite 文件全盲。已有实证——`data/test_dashboard_v3.db`
（26 处硬编码）实盘 mtime 每场回归都在前进，而 `scripts/ops/backup_state.py` 的 `DEFAULT_DBS`
只含 `trading.db`/`orders.db` ⇒ 测试写进实盘目录的东西既不可还原、也不在备份口径内。

门禁形状（与 #209 一致：按能力，不按建议）：
1. 解析到仓库 `data/` 的连接，名字里带 test 的测试专用库改指会话 tmp 并一次性告警；
2. 其余（trading.db / orders.db 等实盘账本）fail-closed 拒绝打开，肇事用例自己变红、自己署名；
3. 内存库与 tmp_path 一律放行——门禁不得把正常隔离也一起打死。
"""
import os
import sqlite3
import tempfile

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_DATA = os.path.join(_REPO, "data")


def _live_path(name):
    return os.path.join(_DATA, name)


# ═══════════════════════════════════════════════════════════════
# A. 实盘账本：拒绝打开
# ═══════════════════════════════════════════════════════════════

def test_a1_relative_live_ledger_refused():
    with pytest.raises(RuntimeError) as exc:
        sqlite3.connect("data/trading.db")
    assert "#211" in str(exc.value), str(exc.value)


def test_a2_absolute_live_ledger_refused():
    with pytest.raises(RuntimeError) as exc:
        sqlite3.connect(_live_path("orders.db"))
    assert "#211" in str(exc.value), str(exc.value)


def test_a3_uri_read_only_still_refused():
    """只读 URI 也要拦：判据若只认裸路径首参，`file:...?mode=ro` 照样能读到实盘账本。"""
    with pytest.raises(RuntimeError) as exc:
        sqlite3.connect("file:data/trading.db?mode=ro", uri=True)
    assert "#211" in str(exc.value), str(exc.value)


# ═══════════════════════════════════════════════════════════════
# B. 隔离路径：必须照常可用（反向锚点）
# ═══════════════════════════════════════════════════════════════

def test_b4_memory_db_still_works():
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE t (x INTEGER)")
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        conn.close()


def test_b5_tmp_path_db_still_works(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "orders.db"))
    try:
        conn.execute("CREATE TABLE orders (trace_id TEXT)")
        conn.commit()
    finally:
        conn.close()
    assert (tmp_path / "orders.db").exists()


# ═══════════════════════════════════════════════════════════════
# C. 测试专用库（*test*）：改指会话 tmp，实盘目录不留痕
# ═══════════════════════════════════════════════════════════════

def test_c6_test_named_db_is_redirected():
    name = "zz_r47_gate_probe_test.db"
    live = _live_path(name)
    fresh = os.path.join(tempfile.gettempdir(), f"okq_test_dbs_{os.getpid()}", name)
    # r92 实证：Windows 复用 pid（18:21 场回归 pid=71532 = 14:26 场的），上一场留下的
    # 同名探测库让 CREATE TABLE 撞表。探测库是本用例自有产物，连接前先清掉。
    if os.path.exists(fresh):
        os.remove(fresh)
    assert not os.path.exists(live)
    with pytest.warns(RuntimeWarning) as rec:
        conn = sqlite3.connect(live)
    try:
        conn.execute("CREATE TABLE probe (x INTEGER)")
        conn.execute("INSERT INTO probe VALUES (1)")
        conn.commit()
        assert conn.execute("SELECT x FROM probe").fetchone()[0] == 1
    finally:
        conn.close()
    assert "#211" in str(rec.list[0].message), str(rec.list[0].message)
    assert not os.path.exists(live), f"门禁失效：实盘 data/ 里出现了 {live}"
    assert os.path.exists(fresh), f"改指后写入应落在会话 tmp：{fresh}"
