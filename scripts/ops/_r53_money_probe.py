# -*- coding: utf-8 -*-
r"""第 53 轮实盘资金面只读复核（不写任何文件、不发任何外部请求、不碰任何交易所接口）。

= 为什么需要它 =
第 53 轮台账摘要行里「今日订单 0／成交 0／open 0」与「KillSwitch 保持 21:55:09 的解除态」
写于 11-22 凌晨；到 11-23 定稿时**必须重读**，不能用记忆里的旧数字定稿（谓词纪律 #7：
没从工具结果读到的数字不许写进判词）。本脚本把三件事固定成一次可复跑读数：

1. 当日订单：`orders.db` 里 `create_time >= 当日 00:00`（REAL epoch 秒）的笔数与状态分布。
2. 当日成交：`trading.db` 的 `trade_records`（`create_time` 是**带空格的 TEXT ISO**，
   与订单表量纲不同，故这里按字符串前缀比较，不做数值比较）。
3. 在管持仓／在管挂单：`position_state.json` 条目数 + `orders` 里仍在场的状态。

用法：./.venv/Scripts/python.exe -X utf8 scripts/ops/_r53_money_probe.py
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data")
OPEN_STATES = ("live", "partially_filled", "PENDING", "pending", "open")


def _force_utf8_streams() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")


def _rows(db: str, sql: str, args: tuple = ()) -> list[tuple]:
    path = os.path.join(DATA, db)
    if not os.path.exists(path):
        print(f"  {db}: 缺失")
        return []
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def main() -> int:
    _force_utf8_streams()
    now = datetime.now()
    day = now.strftime("%Y-%m-%d")
    start_epoch = datetime.strptime(day, "%Y-%m-%d").timestamp()
    print(f"== 资金面只读复核 @{now.strftime('%Y-%m-%d %H:%M:%S')}（当日 = {day}）==")

    r = _rows("orders.db",
              "SELECT COUNT(*) FROM orders WHERE create_time >= ?", (start_epoch,))
    print(f"  orders.db 当日订单数 = {r[0][0] if r else '读不到'}")
    r = _rows("orders.db",
              "SELECT status, COUNT(*) FROM orders WHERE create_time >= ? GROUP BY status",
              (start_epoch,))
    print(f"  当日按状态分布 = {r}")
    r = _rows("orders.db",
              "SELECT COUNT(*) FROM orders WHERE status IN (%s)"
              % ",".join("?" * len(OPEN_STATES)), OPEN_STATES)
    print(f"  在管挂单（状态∈{OPEN_STATES}）= {r[0][0] if r else '读不到'}")

    r = _rows("trading.db",
              "SELECT COUNT(*), COALESCE(SUM(COALESCE(pnl,0)),0) FROM trade_records "
              "WHERE substr(create_time,1,10) = ?", (day,))
    print(f"  trading.db 当日成交数 / pnl 合计 = {r[0] if r else '读不到'}")
    r = _rows("trading.db",
              "SELECT strategy_name, exit_reason, COUNT(*) FROM trade_records "
              "WHERE substr(create_time,1,10) = ? GROUP BY 1,2", (day,))
    print(f"  当日成交按策略/退出原因 = {r}")

    path = os.path.join(DATA, "position_state.json")
    try:
        with io.open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        items = state if isinstance(state, list) else (state.get("positions") or [])
        print(f"  position_state.json 条目数 = {len(items)}"
              f"（顶层键 = {list(state)[:6] if isinstance(state, dict) else 'list'}）")
    except Exception as exc:
        print(f"  position_state.json 读取失败: {type(exc).__name__}: {exc}")

    try:
        with io.open(os.path.join(DATA, "kill_switch_state.json"), encoding="utf-8") as fh:
            ks = json.load(fh)
        print(f"  KillSwitch enabled={ks.get('enabled')} by={ks.get('enabled_by')} "
              f"triggered_at={ks.get('triggered_at')} reason={ks.get('reason')}")
    except Exception as exc:
        print(f"  kill_switch_state.json 读取失败: {type(exc).__name__}: {exc}")
    try:
        with io.open(os.path.join(DATA, "heartbeat.json"), encoding="utf-8") as fh:
            hb = json.load(fh)
        print(f"  心跳 pid={hb.get('pid')} start={hb.get('start_time')} "
              f"last_update={hb.get('last_update')} uptime={hb.get('uptime_seconds')}s")
    except Exception as exc:
        print(f"  heartbeat.json 读取失败: {type(exc).__name__}: {exc}")
    print("\n只读复核：未写入任何文件、未发起任何外部请求、未调用交易所接口")
    return 0


if __name__ == "__main__":
    sys.exit(main())
