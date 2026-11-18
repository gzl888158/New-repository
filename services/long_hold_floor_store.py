"""#55：长线底仓下限 `_core_floor` 的跨重启持久化（LongHoldGuard 是进程级单例）。

为什么独立成模块：
1. `LongHoldGuard` 的自我约束是「纯判定层，不触碰交易所与数据库」，DB I/O 不能塞进类里。
2. `strategies/state_persistence.py` 的 collect/restore 通道是**按策略实例**的，而
   `get_long_hold_guard(config)` 是**按 config 对象共享**的进程级单例（调度器利润锁与
   网格时间退出看同一批 symbol）。把单例状态塞进某个策略的通道，会让两边视图分叉。
3. `services/long_hold_guard.py` 与 `orchestration/scheduler/_profit_lock_guard.py`
   都在行数冻结基线上，承接模块必须新建。

口径与 `profit_lock_state` 一致（`_risk_monitor._sync_profit_lock_state`）：
- 只落活跃持仓的 key，DB 中不再活跃的 key 一并删除，避免重启后恢复幽灵下限。
- 任何异常一律 fail-safe 回到「无持久化」＝今天的行为，绝不把异常抛进落袋/止损路径。
- 内容去重：下限没变就不写库。调度器每轮都调 prune，但下限只在守仓/过期/清仓时变化，
  因此稳态下零写入，不给事件循环增加周期性 I/O（#56/#57/#65 的教训）。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from typing import Any, Dict, Optional, Set

from loguru import logger

_TABLE = "long_hold_core_floor"

_last_payload: Optional[str] = None
_lock = threading.Lock()


def db_path_of(config: Any) -> Optional[str]:
    """只认显式配置的 `sqlite.db_path`；没配就返回 None＝不持久化。

    **绝不回退到 ./data/trading.db**：任何不带 sqlite 块的调用方（单测、脚本、Dashboard）
    都会因此把表建到实盘账本里。本轮实证：接线后既有 test_long_hold_guard 用无 sqlite 的
    config 调 get_long_hold_guard，直接在 data/trading.db 建出了 long_hold_core_floor。
    生产 config.yaml 显式配了 sqlite.db_path，所以去掉回退不影响实盘。
    """
    if isinstance(config, dict):
        sqlite_block = config.get("sqlite")
        if isinstance(sqlite_block, dict):
            path = sqlite_block.get("db_path")
            if isinstance(path, str) and path.strip():
                return path
    return None


def init_table(db_path: str) -> bool:
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {_TABLE} (
                floor_key VARCHAR(80) PRIMARY KEY,
                floor REAL NOT NULL,
                floor_ts REAL NOT NULL,
                updated_at DATETIME
            )
        """)
        conn.commit()
        return True
    except Exception as exc:
        logger.warning(f"[LONG_HOLD] core floor table init failed: {exc}")
        return False
    finally:
        if conn:
            conn.close()


def load_floors(db_path: str) -> Optional[Dict[str, Any]]:
    """返回可直接喂给 `LongHoldGuard.restore_state` 的字典；读不到返回 None（＝不恢复）。"""
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(f"SELECT floor_key, floor, floor_ts FROM {_TABLE}").fetchall()
    except Exception as exc:
        logger.debug(f"[LONG_HOLD] no persisted core floor: {exc}")
        return None
    finally:
        if conn:
            conn.close()
    floors: Dict[str, float] = {}
    stamps: Dict[str, float] = {}
    for row in rows:
        key = str(row["floor_key"] or "")
        try:
            amount = float(row["floor"])
        except (TypeError, ValueError):
            continue
        if ":" not in key or amount <= 0:
            continue
        floors[key] = amount
        try:
            stamps[key] = float(row["floor_ts"])
        except (TypeError, ValueError):
            stamps[key] = 0.0
    if not floors:
        return None
    return {"core_floor": floors, "core_floor_ts": stamps}


def sync_floors(db_path: str, floors: Dict[str, float], stamps: Dict[str, float],
                active_keys: Optional[Set[str]] = None) -> int:
    """upsert 活跃下限 + 删除已消失持仓的残留；返回写入条数（内容未变则 0，不碰库）。"""
    global _last_payload
    items = []
    for key, amount in sorted((floors or {}).items()):
        try:
            value = float(amount)
        except (TypeError, ValueError):
            continue
        if ":" not in str(key) or value <= 0:
            continue
        if active_keys is not None and key not in active_keys:
            continue
        items.append((str(key), value, float((stamps or {}).get(key, 0.0) or 0.0)))
    payload = repr(items)
    with _lock:
        if payload == _last_payload:
            return 0
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        now = datetime.now().isoformat()
        for key, value, ts in items:
            conn.execute(
                f"INSERT OR REPLACE INTO {_TABLE} "
                "(floor_key, floor, floor_ts, updated_at) VALUES (?, ?, ?, ?)",
                (key, value, ts, now))
        kept = {key for key, _, _ in items}
        for (key,) in conn.execute(f"SELECT floor_key FROM {_TABLE}").fetchall():
            if key not in kept:
                conn.execute(f"DELETE FROM {_TABLE} WHERE floor_key = ?", (key,))
        conn.commit()
    except Exception as exc:
        logger.warning(f"[LONG_HOLD] core floor sync failed: {exc}")
        return 0
    finally:
        if conn:
            conn.close()
    with _lock:
        _last_payload = payload
    return len(items)


def reset_dedupe() -> None:
    """测试与配置重载演练用：清掉内容去重记忆。"""
    global _last_payload
    with _lock:
        _last_payload = None