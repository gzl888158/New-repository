# -*- coding: utf-8 -*-
"""第74轮 #311 正证（只读、临时目录）：路由省略 `now=` 时，写死日历锚点的夹具会把
「新鲜」读成「过期」。

对照三面（同一份夹具内容，只差时间锚点）：
  A. `_state(age=5)` + `collect_adaptive_audit(now=锚点)` —— test_258 直调用例的现行口径；
  B. 同一文件 + 经路由（`dashboard/adaptive_audit_routes.py:121` 不传 `now=`）；
  C. 把锚点改成挂钟后重跑 B。
判据 `stale = age_seconds > 180`（`core/adaptive_audit.py:315`），年龄来自 mtime（:163）。
探针自身不碰 data/，全部写 %TEMP%。
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("OKQUANT_DATA_DIR", tempfile.mkdtemp(prefix="r74_clock_"))

from core.adaptive_audit import UTILIZATION_STALE_AFTER_SECONDS, collect_adaptive_audit  # noqa: E402

FIXED = datetime(2026, 11, 23, 21, 30, 0)   # test_258:41 现在的写法


def _state(tmp, anchor, age_seconds=5):
    p = os.path.join(tmp, "capital_utilization_state.json")
    payload = {
        "utilization_rate": 0.1,
        "status": "low",
        "timestamp": (anchor - timedelta(seconds=age_seconds)).isoformat(timespec="seconds"),
    }
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.utime(p, (anchor.timestamp(), anchor.timestamp() - age_seconds))
    return p


def _route(path):
    from flask import Flask

    import dashboard.adaptive_audit_routes as routes

    app = Flask(__name__)
    routes.register_routes(app)
    absent = os.path.join(os.path.dirname(path), "absent.json")
    routes._audit_paths = lambda: (absent, path, absent, absent, absent)
    routes._in_process_tuning_status = lambda: None
    body = app.test_client().get("/api/adaptive_tuning/audit").get_json()
    return body["utilization_loop"], body["verdict"]


def main():
    tmp = tempfile.mkdtemp(prefix="r74_state_")
    print("[CONST] UTILIZATION_STALE_AFTER_SECONDS=%s" % UTILIZATION_STALE_AFTER_SECONDS)
    print("[NOW  ] 探针挂钟=%s（写死锚点 %s 距此 %.0f 秒）"
          % (datetime.now().isoformat(timespec="seconds"), FIXED.isoformat(timespec="seconds"),
             (datetime.now() - FIXED).total_seconds()))

    p_fixed = _state(tmp, FIXED)
    a = collect_adaptive_audit(ledger_path=os.path.join(tmp, "absent.json"),
                               state_path=p_fixed, now=FIXED)
    print("[A 直调·写死锚点] age=%s stale=%s loop_stale=%s"
          % (a["utilization_loop"]["age_seconds"], a["utilization_loop"]["stale"],
             a["verdict"]["loop_stale"]))

    loop, verdict = _route(p_fixed)
    print("[B 经路由·写死锚点] age=%s stale=%s loop_stale=%s  ← 夹具想表达「5 秒前刚写」"
          % (loop["age_seconds"], loop["stale"], verdict["loop_stale"]))
    print("[B 翻转证明] 与 A 同一份磁盘文件，判据结论=%s"
          % ("已翻转（新鲜→过期）" if loop["stale"] is True and a["utilization_loop"]["stale"] is False
             else "未翻转（谓词或机制假设需要更正）"))

    p_live = _state(tmp, datetime.now().replace(microsecond=0))
    loop2, verdict2 = _route(p_live)
    print("[C 经路由·挂钟锚点] age=%s stale=%s loop_stale=%s  ← 修复后的写法"
          % (loop2["age_seconds"], loop2["stale"], verdict2["loop_stale"]))
    print("[结论] 路由用例的时间锚点必须跟着挂钟走；写死日历时间＝把「新鲜」读成「过期」（#311）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
