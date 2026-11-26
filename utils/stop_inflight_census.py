"""停栈前在途单普查（台账#395）。

存在的原因是一条实盘自伤：`stop.py` 落在 10:37:24 那笔提交的瞬间，`orders.db` 留下一条
`status=init / exchange_order_id=NULL` 的残留，新栈启动同步按 fail-closed 判脏
（`gate.close("dirty_orders")`），于是从停栈到闸门重开 **8 分 56 秒零出单**——而这九分钟
在 `[FUNNEL]` 上表现为「pnl_projection 否决」（#394），日志里一个字都没提是停栈停出来的。

本模块只补**可见性**，不改停栈语义（照停、不拦、不碰任何安全阈值）：停栈前数一遍在途单，
打一行 CRITICAL，并落一个能被下一次启动读到的标记文件 `data/stop_inflight.json`。
`stop.py` 通过它把「装载后 X 分钟不出单」变成可对数的既有事实，而不是事后重新推断。
"""
import json
import os
import sqlite3
import time
from datetime import datetime

from loguru import logger
from typing import Any, Dict, Optional

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 在途词表取自两个状态枚举的非终态并集：`kernel.order_state_machine.OrderStatus` 是引擎内
#: 生命周期（queued/validation/executing/...），账本侧的 `init`、`partial_filled` 拼写只在
#: `PersistedOrderStatus` 出现——`init` 正是停栈自伤留下的那个形态，必须并进来。
#: 普查是证据不是闸门，所以词表退化也只退回内置集合，绝不因为导入失败而停不下来。
NAME = "stop_inflight.json"
__all__ = ["NAME", "INFLIGHT_STATUSES", "find_inflight_orders",
           "note_inflight_before_stop", "read_stop_inflight_note"]

#: 无人注入时的兜底宽限期，取值等于 `execution/order_selfheal.py:23` 的
#: `INIT_RESIDUE_GRACE_SECONDS`；停栈侧必须传真值（test_12 是这条纪律的源码门禁）。
DEFAULT_INIT_RESIDUE_GRACE_S = 600.0
_PATROL_REOPEN_LAG_S = 4.0 * 2  # config.yaml:365 patrol_interval=4.0 × patrol_reopen_successes=2

_ORDER_DB_PATH = os.path.join(_REPO_ROOT, "data", "orders.db")
_INFLIGHT_FALLBACK = frozenset({"init", "queued", "validation", "executing", "pending",
                                "partially_filled", "partial_filled"})
try:
    from kernel.order_state_machine import OrderStateMachine, OrderStatus as _LifecycleStatus

    INFLIGHT_STATUSES = (_INFLIGHT_FALLBACK | frozenset(
        s.value for s in _LifecycleStatus if s not in OrderStateMachine.TERMINAL_STATES
    )) - frozenset({"filled", "cancelled", "rejected", "failed", "timeout"})
except Exception as _exc:  # pragma: no cover - 停栈可用性优先
    INFLIGHT_STATUSES = _INFLIGHT_FALLBACK
    print(f"[WARN] 在途词表未能从状态机推导，退回内置集合: {_exc}")


def find_inflight_orders(db_path=_ORDER_DB_PATH, now=None):
    """列出账本里仍在途的订单；读不到就返回空表（普查不能拖住停栈）。"""
    if not os.path.exists(db_path):
        return []
    now = time.time() if now is None else now
    statuses = tuple(sorted(INFLIGHT_STATUSES))
    try:
        conn = sqlite3.connect(db_path, timeout=2.0)
        try:
            conn.execute("pragma query_only=on")  # 停栈脚本对活账本只读，写一律拒绝
            rows = conn.execute(
                "select trace_id, symbol, status, create_time, exchange_order_id, cl_ord_id "
                f"from orders where status in ({','.join('?' * len(statuses))}) "
                "order by create_time desc",
                statuses,
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        print(f"      [WARN] 在途单普查不可读（不影响停栈）: {type(exc).__name__}: {exc}")
        return []
    out = []
    for trace_id, symbol, status, create_time, exchange_order_id, cl_ord_id in rows:
        try:
            age_s = now - float(create_time or 0)
        except (TypeError, ValueError):
            age_s = -1.0
        out.append({
            "trace_id": trace_id,
            "symbol": symbol,
            "status": status,
            "age_s": round(age_s, 1),
            "exchange_order_id": exchange_order_id or "",
            "cl_ord_id": cl_ord_id or "",
        })
    return out


def _marker_path(marker_path=None):
    """标记文件路径；pytest 会话里 `default_data_path` 返回 None ⇒ 不写实盘 `data/`（#338）。"""
    from utils.status_file import default_data_path

    return os.path.abspath(marker_path) if marker_path else default_data_path(NAME)


def note_inflight_before_stop(db_path=_ORDER_DB_PATH, marker_path=None, now=None,
                              grace_s=None):
    """停栈前把在途单写进 `data/stop_inflight.json`，并回一份同一份数据的摘要。

    `expected_selfheal_s` = 调用方注入的 INIT 宽限期（停栈侧从
    `execution.order_selfheal.INIT_RESIDUE_GRACE_SECONDS` 传真值进来，本模块**不 import
    execution**——架构门禁 [A] 禁止 utils↔execution 成环）+ 巡检重开开销
    （`config.yaml:365` 的 `patrol_interval=4.0` × `patrol_reopen_successes=2`），
    让下一次「装载后 X 分钟不出单」能直接对数，而不是重新推断。
    """
    now = time.time() if now is None else now
    rows = find_inflight_orders(db_path, now=now)
    residue = [r for r in rows if not r["exchange_order_id"]]
    # 「最可能成为残留」＝拿到回执概率最低的那笔：无 exchange_order_id 优先，其次最老
    worst = sorted(residue or rows, key=lambda r: -r["age_s"])[0] if rows else {}
    _grace = DEFAULT_INIT_RESIDUE_GRACE_S if grace_s is None else float(grace_s)
    info = {
        "at": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
        "written_at_epoch": now,
        "pid": os.getpid(),
        "db_path": db_path,
        "inflight_count": len(rows),
        "residue_count": len(residue),
        "worst_trace_id": worst.get("trace_id", ""),
        "worst_status": worst.get("status", ""),
        "worst_age_s": worst.get("age_s"),
        "expected_selfheal_s": round(_grace + _PATROL_REOPEN_LAG_S, 1),
        "inflight": rows[:10],
    }
    resolved_marker = _marker_path(marker_path)
    try:
        if not resolved_marker:
            raise RuntimeError("默认 data/ 路径在当前会话不可用（pytest 只读探针）")
        os.makedirs(os.path.dirname(resolved_marker) or ".", exist_ok=True)
        tmp = resolved_marker + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(info, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, resolved_marker)
    except Exception as exc:
        print(f"      [WARN] 在途标记写入失败: {type(exc).__name__}: {exc}")
    if info["inflight_count"]:
        print(f"      [CRITICAL] 停栈时账本有 {info['inflight_count']} 笔在途"
              f"（无回执 {info['residue_count']}），最可能成为残留: {info['worst_trace_id']} "
              f"status={info['worst_status']} age={info['worst_age_s']}s")
        print(f"                 新栈启动同步会 fail-closed 关闸，预计 {info['expected_selfheal_s']:.0f}s "
              f"后才重开 → 期间不出单属预期，标记见 {resolved_marker or '<未落盘>'}")
    else:
        print("      停栈前在途单普查：0 笔（干净）")
    return info


def read_stop_inflight_note(log=None, max_age_s: float = 7200.0,
                            path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """启动侧回读本模块写下的标记；有在途残留就出声并回那份笔记（无/过老/读不到 ⇒ None）。

    `max_age_s=7200`：两小时前的标记显然不是本次停栈留下的，报出来只会制造新的误导。
    任何失败都不抛——它是取证面，不是交易面（#288 同一纪律）。
    """
    try:
        resolved = _marker_path(path)
        if not resolved or not os.path.exists(resolved):
            return None
        with open(resolved, encoding="utf-8") as fh:
            note = json.load(fh)
        if not note.get("inflight_count"):
            return None
        age = time.time() - float(note.get("written_at_epoch") or 0)
        if age > max_age_s:      # 过老的标记说明不是本次停栈留下的，别拿来误导归因
            return None
        line = (f"[stop-inflight] 停栈时在途 {note['inflight_count']} 笔"
                f"（无回执 {note.get('residue_count')}，残留候选 "
                f"{note.get('worst_trace_id')} status={note.get('worst_status')}），"
                f"启动同步可能关闸 dirty_orders，预计 ≤{note.get('expected_selfheal_s')}s 自愈"
                f"（停栈于 {note.get('at')} pid={note.get('pid')}）")
        if log:
            log(f"  [WARN] {line}")
        else:
            logger.warning(line)
        return note
    except Exception as exc:
        logger.warning(f"[stop-inflight] 停栈在途标记读取失败（不影响启动）: "
                       f"{type(exc).__name__}: {exc}")
        return None
