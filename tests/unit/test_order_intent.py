"""订单意图幂等键测试：确定性/窗口判重/参数区分 + Guard 内存判重/SQLite 持久化/故障降级。"""
import sqlite3
import time

from execution.order_intent import OrderIntentGuard, build_intent_key


class TestBuildIntentKey:
    def test_deterministic(self):
        k1 = build_intent_key("s1", "BTC-USDT", "buy", "open", "0.0100", 1000.0)
        k2 = build_intent_key("s1", "BTC-USDT", "buy", "open", "0.0100", 1000.0)
        assert k1 == k2 == "s1:BTC-USDT:buy:open:0.0100:16"  # 1000 // 60 = 16

    def test_same_window_same_key(self):
        a = build_intent_key("s", "X", "buy", "open", "1", 1200.0, bucket_sec=60)
        b = build_intent_key("s", "X", "buy", "open", "1", 1259.9, bucket_sec=60)
        c = build_intent_key("s", "X", "buy", "open", "1", 1260.0, bucket_sec=60)
        assert a == b
        assert a != c

    def test_custom_bucket_sec(self):
        a = build_intent_key("s", "X", "buy", "open", "1", 100.0, bucket_sec=300)
        assert a.endswith(":0")  # 100 // 300 = 0
        b = build_intent_key("s", "X", "buy", "open", "1", 300.0, bucket_sec=300)
        assert a != b

    def test_different_params_different_key(self):
        base = build_intent_key("s", "X", "buy", "open", "1", 100.0)
        assert base != build_intent_key("s2", "X", "buy", "open", "1", 100.0)
        assert base != build_intent_key("s", "Y", "buy", "open", "1", 100.0)
        assert base != build_intent_key("s", "X", "sell", "open", "1", 100.0)
        assert base != build_intent_key("s", "X", "buy", "close", "1", 100.0)
        assert base != build_intent_key("s", "X", "buy", "open", "2", 100.0)


class TestOrderIntentGuard:
    def test_memory_dedup(self):
        g = OrderIntentGuard()
        k = build_intent_key("s", "X", "buy", "open", "1", 100.0)
        assert not g.is_duplicate(k)
        g.mark(k)
        assert g.is_duplicate(k)
        assert not g.is_duplicate(k + ":other")

    def test_sqlite_persistence(self, tmp_path):
        db = str(tmp_path / "intents.db")
        g1 = OrderIntentGuard(db)
        k = build_intent_key("s", "BTC-USDT", "buy", "open", "0.5000", time.time())
        g1.mark(k)
        with sqlite3.connect(db) as conn:
            rows = conn.execute("SELECT key, created_at FROM order_intents").fetchall()
        assert [r[0] for r in rows] == [k]
        assert isinstance(rows[0][1], float)
        g2 = OrderIntentGuard(db)  # 模拟重启：从 DB 预加载
        assert g2.is_duplicate(k)
        assert not g2.is_duplicate(k + ":other")

    def test_purge(self, tmp_path):
        db = str(tmp_path / "intents.db")
        g1 = OrderIntentGuard(db)
        k = build_intent_key("s", "X", "buy", "open", "1", time.time())
        g1.mark(k)
        g1.purge(0)  # ttl=0 → 清空过期记录
        g2 = OrderIntentGuard(db)
        assert not g2.is_duplicate(k)

    def test_db_init_failure_degrades_to_memory(self, tmp_path):
        g = OrderIntentGuard(str(tmp_path))  # 目录路径 → sqlite 打开失败
        assert g._db is None
        k = build_intent_key("s", "X", "buy", "open", "1", 1.0)
        assert not g.is_duplicate(k)
        g.mark(k)  # 不抛异常，仅内存生效
        assert g.is_duplicate(k)
        g.purge(60)  # 无 DB 静默返回

    def test_db_write_failure_still_dedups_in_memory(self, tmp_path):
        g = OrderIntentGuard(str(tmp_path / "i.db"))
        g._db.close()  # 破坏连接 → 写路径异常
        k = build_intent_key("s", "X", "buy", "open", "1", 1.0)
        g.mark(k)  # 写失败不传播，内存仍判重（fail-closed 于判重）
        assert g.is_duplicate(k)
