"""订单意图幂等键（借鉴 QuantDinger order_intents）：同时间窗内同参数订单判重防重，内存 + 可选 SQLite 持久化。"""
import sqlite3
import threading
import time

from loguru import logger


def build_intent_key(strategy: str, symbol: str, side: str, signal_type: str,
                     qty_bucket: str, ts: float, bucket_sec: int = 60) -> str:
    return f"{strategy}:{symbol}:{side}:{signal_type}:{qty_bucket}:{int(ts // bucket_sec)}"


class OrderIntentGuard:
    def __init__(self, db_path: str = None):
        self._lock = threading.Lock()
        self._seen = set()
        self._db = None
        if db_path and db_path != ":memory:":
            try:
                self._db = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
                self._db.execute("CREATE TABLE IF NOT EXISTS order_intents (key TEXT PRIMARY KEY, created_at REAL)")
                self._seen = {r[0] for r in self._db.execute("SELECT key FROM order_intents")}
            except Exception as e:
                logger.error(f"OrderIntentGuard DB init failed, memory-only: {e}")
                self._db = None

    def is_duplicate(self, key: str) -> bool:
        with self._lock:
            return key in self._seen

    def mark(self, key: str) -> None:
        with self._lock:
            self._seen.add(key)
            if self._db is not None:
                try:
                    self._db.execute("INSERT OR IGNORE INTO order_intents VALUES (?,?)", (key, time.time()))
                    self._db.commit()
                except Exception as e:
                    logger.error(f"OrderIntentGuard persist failed (memory marked): {e}")

    def purge(self, ttl_sec: float) -> None:
        if self._db is None:
            return
        try:
            self._db.execute("DELETE FROM order_intents WHERE created_at<=?", (time.time() - ttl_sec,))
            self._db.commit()
        except Exception as e:
            logger.error(f"OrderIntentGuard purge failed: {e}")
