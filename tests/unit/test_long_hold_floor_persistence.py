"""#55：底仓下限跨重启持久化。

改前必红：`get_long_hold_guard` 是进程级单例，`_core_floor` 只在内存里，
`collect_state/restore_state` 已实现但全仓无人调用 ⇒ 每次重启下限按当前规模重设，
等于「每次重启可以多释放一次底仓」。本文件用 tmp_path 里的 SQLite 模拟重启，
不碰 data/trading.db、不碰交易所。
"""
import sqlite3
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from orchestration.scheduler._profit_lock_guard import prune_core_floors  # noqa: E402
from services import long_hold_floor_store as store                       # noqa: E402
from services.long_hold_guard import (                                    # noqa: E402
    SCOPE_PROFIT_LOCK, get_long_hold_guard, reset_long_hold_guards,
)
from services.spot_trend_hold import HoldMode                             # noqa: E402

UP = {"direction": 1.0, "adx_strength": 0.8, "adx": 30.0}
SYM = "SUI-USDT-SWAP"
KEY = f"{SYM}:long"


def _cfg(tmp_path, **long_hold):
    block = {"enabled": True, "core_ratio": 0.5, "confirm_cycles": 1}
    block.update(long_hold)
    return {"anti_harvest": {"enabled": True, "long_hold": block},
            "sqlite": {"db_path": str(tmp_path / "trading.db")}}


def _hold(guard, size=100.0, **kw):
    params = dict(trend_detail=UP, pnl_pct=0.004, requested_ratio=1.0,
                  scope=SCOPE_PROFIT_LOCK, position_side="long", position_size=size)
    params.update(kw)
    return guard.verdict(SYM, **params)


@pytest.fixture(autouse=True)
def _clean():
    store.reset_dedupe()
    reset_long_hold_guards()
    yield
    store.reset_dedupe()
    reset_long_hold_guards()


# ───────────────────────────── A) 改前必红：重启丢下限
def test_core_floor_survives_restart(tmp_path):
    cfg = _cfg(tmp_path)
    store.init_table(store.db_path_of(cfg))
    guard = get_long_hold_guard(cfg)
    _hold(guard, size=100.0)
    assert guard.core_floor_of(SYM) == pytest.approx(50.0)

    prune_core_floors(cfg, {KEY})          # 调度器每轮调用＝落库时机
    reset_long_hold_guards()               # 模拟进程重启
    revived = get_long_hold_guard(cfg)
    assert revived.core_floor_of(SYM) == pytest.approx(50.0), (
        "重启后底仓下限丢失＝可以多释放一次核心仓（#55 本体）")


def test_restart_without_persistence_still_loses_floor(tmp_path):
    """反证：不落库时重启确实丢——证明上一条的绿来自持久化，不是来自单例缓存。"""
    cfg = _cfg(tmp_path)
    guard = get_long_hold_guard(cfg)
    _hold(guard, size=100.0)
    assert guard.core_floor_of(SYM) == pytest.approx(50.0)
    reset_long_hold_guards()
    assert get_long_hold_guard(cfg).core_floor_of(SYM) == 0.0


def test_restored_floor_actually_suppresses_the_extra_release(tmp_path):
    """不只是读数恢复：恢复后的下限必须真的挡住那一笔多出来的释放。"""
    cfg = _cfg(tmp_path)
    store.init_table(store.db_path_of(cfg))
    guard = get_long_hold_guard(cfg)
    _hold(guard, size=100.0)
    prune_core_floors(cfg, {KEY})
    reset_long_hold_guards()
    revived = get_long_hold_guard(cfg)
    verdict = _hold(revived, size=50.0)    # 释放一次后剩 50＝正好等于下限
    assert verdict.suppress is True
    assert verdict.allowed_ratio == 0.0


# ───────────────────────────── B) 幽灵状态与 TTL
def test_pruned_position_is_deleted_from_db(tmp_path):
    cfg = _cfg(tmp_path)
    db = store.db_path_of(cfg)
    store.init_table(db)
    guard = get_long_hold_guard(cfg)
    _hold(guard, size=100.0)
    prune_core_floors(cfg, {KEY})
    assert store.load_floors(db)["core_floor"][KEY] == pytest.approx(50.0)
    prune_core_floors(cfg, set())          # 仓位消失
    assert store.load_floors(db) is None
    reset_long_hold_guards()
    assert get_long_hold_guard(cfg).core_floor_of(SYM) == 0.0


def test_stale_floor_expires_after_ttl(tmp_path):
    cfg = _cfg(tmp_path, core_floor_ttl_sec=10.0)
    db = store.db_path_of(cfg)
    store.init_table(db)
    guard = get_long_hold_guard(cfg)
    _hold(guard, size=100.0)
    prune_core_floors(cfg, {KEY})
    conn = sqlite3.connect(db)
    conn.execute("UPDATE long_hold_core_floor SET floor_ts = ?", (time.time() - 3600,))
    conn.commit()
    conn.close()
    reset_long_hold_guards()
    revived = get_long_hold_guard(cfg)
    assert revived.core_floor_of(SYM) == pytest.approx(50.0)   # 恢复时不判过期
    verdict = _hold(revived, size=100.0)                       # 读时才按 TTL 过期
    assert verdict.allowed_ratio == pytest.approx(0.5)         # 过期后按当前规模重设


# ───────────────────────────── C) store 本体
def test_db_path_requires_explicit_config_never_defaults_to_live_ledger(tmp_path):
    """没配 sqlite.db_path 就不持久化——绝不回退到 ./data/trading.db。

    本轮实证的反证：带默认回退时，既有 test_long_hold_guard 用无 sqlite 块的 config
    调 get_long_hold_guard，直接在实盘 data/trading.db 建出了 long_hold_core_floor。
    """
    assert store.db_path_of(None) is None
    assert store.db_path_of({}) is None
    assert store.db_path_of({"anti_harvest": {"enabled": True}}) is None
    assert store.db_path_of({"sqlite": {}}) is None
    assert store.db_path_of({"sqlite": {"db_path": "  "}}) is None
    assert store.db_path_of({"sqlite": {"db_path": str(tmp_path / "x.db")}}) == str(tmp_path / "x.db")


def test_unconfigured_guard_creates_no_table_anywhere(tmp_path, monkeypatch):
    """无 sqlite 配置时，工厂与 prune 都不得打开任何数据库。"""
    opened = []
    real_connect = sqlite3.connect

    def _spy(path, *a, **k):
        opened.append(str(path))
        return real_connect(path, *a, **k)

    monkeypatch.setattr(store.sqlite3, "connect", _spy)
    cfg = {"anti_harvest": {"enabled": True,
                            "long_hold": {"enabled": True, "core_ratio": 0.5, "confirm_cycles": 1}}}
    guard = get_long_hold_guard(cfg)
    _hold(guard, size=100.0)
    prune_core_floors(cfg, {KEY})
    assert opened == [], f"未配置 sqlite.db_path 却打开了数据库: {opened}"
    assert guard.core_floor_of(SYM) == pytest.approx(50.0)   # 内存判定照常工作


def test_sync_dedupes_unchanged_payload(tmp_path):
    db = str(tmp_path / "t.db")
    store.init_table(db)
    assert store.sync_floors(db, {KEY: 50.0}, {KEY: 1.0}, {KEY}) == 1
    before = (tmp_path / "t.db").read_bytes()
    assert store.sync_floors(db, {KEY: 50.0}, {KEY: 1.0}, {KEY}) == 0
    assert (tmp_path / "t.db").read_bytes() == before, "内容未变不得写库（事件循环零周期 I/O）"
    assert store.sync_floors(db, {KEY: 60.0}, {KEY: 2.0}, {KEY}) == 1


def test_sync_filters_invalid_and_inactive_keys(tmp_path):
    db = str(tmp_path / "t.db")
    store.init_table(db)
    n = store.sync_floors(db, {KEY: 50.0, "bad-key": 10.0, "ETH-USDT-SWAP:long": 0.0,
                               "BTC-USDT-SWAP:short": 7.0},
                          {KEY: 1.0}, {KEY})
    assert n == 1
    assert set(store.load_floors(db)["core_floor"]) == {KEY}


def test_load_missing_or_corrupt_db_is_none_not_raise(tmp_path):
    assert store.load_floors(str(tmp_path / "nope.db")) is None
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not sqlite")
    assert store.load_floors(str(bad)) is None
    assert store.sync_floors(str(bad), {KEY: 1.0}, {KEY: 1.0}, {KEY}) == 0


def test_load_skips_rows_without_positive_floor(tmp_path):
    db = str(tmp_path / "t.db")
    store.init_table(db)
    conn = sqlite3.connect(db)
    conn.executemany("INSERT INTO long_hold_core_floor VALUES (?,?,?,?)",
                     [(KEY, 50.0, 1.0, "now"), ("X-USDT-SWAP:long", 0.0, 1.0, "now"),
                      ("nokey", 9.0, 1.0, "now")])
    conn.commit()
    conn.close()
    assert set(store.load_floors(db)["core_floor"]) == {KEY}


def test_init_table_is_additive_and_idempotent(tmp_path):
    db = str(tmp_path / "t.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE trade_records (id TEXT)")
    conn.execute("INSERT INTO trade_records VALUES ('keep')")
    conn.commit()
    conn.close()
    assert store.init_table(db) is True
    assert store.init_table(db) is True
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT id FROM trade_records").fetchall() == [("keep",)]
    conn.close()


def test_restore_does_not_touch_the_trend_mode_machine(tmp_path):
    """范围边界：只持久化底仓数量，不持久化趋势模式机。

    restore_state 收到 floors-only 字典时，policy 的 modes/updated_at 都取不到 ⇒ 原样不动。
    这条守住「#55 只修下限丢失」，不顺手把 confirm_cycles 的累积也跨重启续上（那是另一个
    活体行为变更，会改变保护生效的快慢）。
    """
    cfg = _cfg(tmp_path)
    store.init_table(store.db_path_of(cfg))
    guard = get_long_hold_guard(cfg)
    _hold(guard, size=100.0)
    assert guard.mode_of(SYM) is HoldMode.PERSISTENT
    prune_core_floors(cfg, {KEY})
    reset_long_hold_guards()
    revived = get_long_hold_guard(cfg)
    assert revived.core_floor_of(SYM) == pytest.approx(50.0)
    assert revived.mode_of(SYM) is not HoldMode.PERSISTENT, "模式机不得被跨重启恢复"
    assert store.load_floors(store.db_path_of(cfg)).keys() == {"core_floor", "core_floor_ts"}


def test_guard_class_itself_never_touches_db(tmp_path, monkeypatch):
    """LongHoldGuard 的自我约束是纯判定层；DB I/O 只许出现在工厂/桥接层。"""
    def _boom(*a, **k):
        raise AssertionError("LongHoldGuard 构造不得触碰数据库")
    monkeypatch.setattr(store.sqlite3, "connect", _boom)
    from services.long_hold_guard import LongHoldGuard
    guard = LongHoldGuard(_cfg(tmp_path))
    _hold(guard, size=100.0)
    assert guard.core_floor_of(SYM) == pytest.approx(50.0)