"""台账#342/#172/#344/#345/#346/#347/#350/#351/#352/#353：账户数据对齐的只读判据——
「本地说法」与「交易所最后真读数」并排。

存在的理由只有一个：**一把尺**。这些形状原先散在 `scripts/ops/account_align.py` 里，
如果 dashboard 出口再各写一份 `SELECT`，就会出现「同一个缺口在命令行说 7.31、在网页说 0」
（承 #308/#326 的同族病）。因此判据住在这一层，CLI 与 `/api/system/account_alignment`
都只是它的两个渲染器。

四条约束：

1. **只读**：sqlite 一律 `mode=ro` URI（引擎活着时普通路径打开会撞写锁），JSON 走
   `utils.status_file.read_json_status()` 的四态，不发任何网络请求（#326 常驻规则——
   可达性由运维工具写状态文件，这里只读它）。
2. **不折叠缺测**：列缺失、文件缺失、时间戳解析失败都进 `gaps`，绝不折算成 0 或 `exchange`
   （#263/#265 同族病）。
3. **不打印凭证**：OKX 的 50110 文案自带 key 名，这里再经 `redact()` 一道（不指望对方礼貌）。
4. **不判因果**：判据只描述形状（「本金没进基准」「文件被另一种 schema 覆盖」），
   动机（谁划走的、为什么跳）由 #341 落盘的出口证据 + 操作者核对得出，缺证据就留 `gaps`。

实盘形状（11-25 采样）：`equity_curve` 末行 `avail=29.3925` 而最后一次交易所实测
`avail=22.1180`，缺口 7.27 USDT 被本地派生值一路冒充实测（#342）；`account_history` 同一秒
两行、`margin_rate` 一行 1.0 一行 0.0（#172）；`risk_status=true / global_state=false /
kill_switch=true` 三张暂停面互不相同（#344/#298）。

**账户对齐的主线（#350/#351/#346）**：`pnl_reconciliation` 记着 11-22 22:28
`external_flow=-121.7269`（权益 122.26 → 0.53），而基准 `initial_capital` 继续写 163.5233
连续 13 行 ⇒ 同一批行的 `okx_total_pnl` 是 **−162.99**，比账户里出现过的任何权益都大，
其中 −121.7 是被划走的本金、只有约 −41 是交易结果。同期订单为 0（`orders.db` 最后一笔
11-21 10:56:08），所以这不是亏损形状而是资金划转形状。基准此后又换了 4 次值
（0.5291 → 29.986 → 0.5288 → 30.0284）。要判「划转还是清算」需要交易所账单，
而 `/api/v5/account/balance` 现在被 `code 50110`（API key IP 白名单）拒（#341）——
**这一项在操作者处理白名单之前无法端到端闭环**。

**此刻账户口径的真实状态（#352/#353）**：pid=78012 自 11:23:24 装载起 96 次账户读取失败、
0 次成功，`risk_status.json` 因此把 `current_equity=0.0 / peak_equity=0 / daily_pnl=0.0`
当「值」打印（只有 `drawdown=None / available_balance=None` 承认了未知）——
**现在盘上没有任何一个活着的交易所权益读数**，`account_history` 末行是 04:33:49 的快照
（#347 量到滞后 27908s）。而 `risk_budget_state.json` 同一小时被两种 schema 交替覆盖
（#353），读侧下一分钟读到哪一种取决于谁最后写。
"""
from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from utils.exchange_reachability import VERDICT_IP_NOT_WHITELISTED, redact
from utils.status_file import STATE_OK, read_json_status

__all__ = ["open_readonly_db", "equity_curve_alignment", "account_history_writer_dedup",
           "pause_surfaces", "risk_budget_basis", "capital_peak_reanchor", "writer_lag",
           "fund_flow_alignment", "flow_absorbable", "alignment_gaps", "db_path",
           "status_paths", "FROZEN_LAG_S", "SINGLE_FLOW_CAP_FLOOR_USDT",
           "SINGLE_FLOW_CAP_RATIO", "EQUITY_WINDOW_H", "equity_baseline_state",
           "EQUITY_SELF_PAUSE_REASON",
           "alignment_report", "exchange_equity_baseline", "configured_total_capital"]

#: 引擎自按下暂停时写死的理由串前缀（引擎写侧用 `utils.pause_ownership` 的完整串）。
#: r80 起这条串不再是「自动解除的钥匙」——`risk/global_risk.py` 的 `start()`/重试分支已按
#: 运营者下令改成**须显式 global_resume**（台账#354 的修复面）。判据继续报告所有权，
#: 因为「这份暂停是引擎按的、不是运营者按的」本身仍是需要一眼看得见的事实。
#: 前缀与完整串、以及所有权四值，唯一源在 `utils/pause_ownership.py`，此处只复用不复制语义。
from utils.pause_ownership import (  # noqa: E402
    EQUITY_SELF_PAUSE_PREFIX,
    classify_resume,
    pause_owner as _shared_pause_owner,
)

EQUITY_SELF_PAUSE_REASON = EQUITY_SELF_PAUSE_PREFIX

#: #347 的「冻结」门槛：`equity_curve` 每分钟追加一行，`account_history` 落后超过 5 分钟
#: 就说明写它的那条路已经不活了。这不是精度偏好，是给「另一张表还在动」留的余量。
FROZEN_LAG_S = 300.0

#: #350 的对账基准：`risk/pnl_reconciler.py:502-503` 判定「单次出入金是否可信」的上限
#: `max(okx_equity * 0.5, 100.0)`。这里镜像同一把尺用于**复述**它拒绝过什么，不参与写入。
#: 由 `tests/unit/test_350_fund_flow_ruler.py` 以源码锚点保证两处不分叉
#: （`utils` 反向 import `risk` 会把 #321 的依赖边数加一条，故不 import）。
SINGLE_FLOW_CAP_FLOOR_USDT = 100.0
SINGLE_FLOW_CAP_RATIO = 0.5

#: #346 的权益对照窗：必须声明窗口，因为「峰值是否可能」只在窗口内有意义。
#: 上一版用「整表 MAX(total_equity)」做判据，被实盘自证伪（整表最大 542.49 来自
#: 9 月的更大资金周期），140.0089 那个峰值当时是合法的——窗口口径因此写进常量。
EQUITY_WINDOW_H = 72


def flow_absorbable(external_flow: float, okx_equity: float) -> Dict[str, Any]:
    """复述对账器的上限：这笔流出它吸收得了吗？（读侧谓词，不改任何状态）"""
    cap = max(abs(float(okx_equity)) * SINGLE_FLOW_CAP_RATIO, SINGLE_FLOW_CAP_FLOOR_USDT)
    magnitude = abs(float(external_flow))
    return {"cap_usdt": round(cap, 6), "magnitude_usdt": round(magnitude, 6),
            "absorbable": magnitude <= cap,
            "cap_basis": "post_event_equity" if abs(float(okx_equity)) * SINGLE_FLOW_CAP_RATIO
                         < SINGLE_FLOW_CAP_FLOOR_USDT else "equity_ratio"}


def repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def db_path() -> str:
    return os.path.join(repo_root(), "data", "trading.db")


def status_paths() -> Dict[str, str]:
    return {
        "risk_status": os.path.join(repo_root(), "data", "risk_status.json"),
        "global_state": os.path.join(repo_root(), "data", "global_state.json"),
        "kill_switch": os.path.join(repo_root(), "data", "kill_switch_state.json"),
    }


def open_readonly_db(path: Optional[str] = None):
    """只读连接；库不存在时返回 None（缺库是一次「不知道」，不是零值读数）。"""
    target = path or db_path()
    if not os.path.exists(target):
        return None
    try:
        return sqlite3.connect(f"file:{target.replace(os.sep, '/')}?mode=ro",
                               uri=True, timeout=5)
    except sqlite3.Error:
        return None


def _columns(conn, table: str):
    try:
        return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    except sqlite3.Error:
        return []


def _rows(conn, sql: str, params=()):
    try:
        cur = conn.execute(sql, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    except sqlite3.Error as e:
        return [{"_error": f"{type(e).__name__}:{e}"}]


def _iso(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value).replace(" ", "T"))
    except (TypeError, ValueError):
        return None


def _dt(now: Optional[float] = None) -> datetime:
    """epoch 秒 → 本地朴素时间；库里存的就是本地朴素串，两者同一把尺。"""
    return datetime.now() if now is None else datetime.fromtimestamp(float(now))


def equity_curve_alignment(conn) -> Dict[str, Any]:
    """#342：曲线末行是交易所实测还是本地派生？与最后一次实测差多少？"""
    out: Dict[str, Any] = {"checks": "equity_curve", "gaps": []}
    if conn is None:
        out["gaps"].append("db_missing")
        return out
    if not _columns(conn, "equity_curve"):
        out["gaps"].append("table_absent:equity_curve")
        return out
    has_source = "data_source" in _columns(conn, "equity_curve")
    out["data_source_column_present"] = has_source
    cols = "timestamp, total_equity, available_balance, used_margin"
    if has_source:
        cols += ", data_source"
    last = _rows(conn, f"SELECT {cols} FROM equity_curve ORDER BY timestamp DESC LIMIT 1")
    out["last_row"] = last[0] if last and "_error" not in last[0] else None
    if not has_source:
        # 旧库还没跑过 _initialize_tables 的幂等 ALTER：末行照印，但「来源」结论必须缺席，
        # 既不能把 NULL 当成 'exchange'，也不能因此把末行数字一起藏掉。
        out["gaps"].append("data_source_column_absent:实盘旧库未迁移，来源不可判")
        return out
    last_exchange = _rows(conn, "SELECT timestamp, available_balance FROM equity_curve "
                                "WHERE data_source='exchange' ORDER BY timestamp DESC LIMIT 1")
    out["last_exchange_row"] = (last_exchange[0] if last_exchange
                                and "_error" not in last_exchange[0] else None)
    out["source_counts_last_60min"] = _rows(
        conn, "SELECT data_source, COUNT(*) AS n FROM equity_curve "
              "WHERE timestamp >= datetime('now','localtime','-60 minutes') "
              "GROUP BY data_source")
    last_row, exchange_row = out.get("last_row"), out.get("last_exchange_row")
    if last_row and exchange_row:
        gap = (float(last_row.get("available_balance") or 0)
               - float(exchange_row.get("available_balance") or 0))
        out["avail_gap_usdt"] = round(gap, 6)
        last_ts, ex_ts = _iso(last_row.get("timestamp")), _iso(exchange_row.get("timestamp"))
        if last_ts and ex_ts:
            out["seconds_since_exchange_read"] = round(
                (last_ts - ex_ts).total_seconds(), 1)
        else:
            out["gaps"].append("timestamp_parse_failed:来源差值无法换算成时间")
    return out


def account_history_writer_dedup(conn) -> Dict[str, Any]:
    """#172：同一时刻被两个写主各写一行、且 margin_rate 口径相反？"""
    out: Dict[str, Any] = {"checks": "account_history", "gaps": []}
    if conn is None or not _columns(conn, "account_history"):
        out["gaps"].append("table_or_db_absent:account_history")
        return out
    dup = _rows(conn, "SELECT timestamp, COUNT(*) AS n, "
                      "MIN(margin_rate) AS min_rate, MAX(margin_rate) AS max_rate "
                      "FROM account_history GROUP BY timestamp HAVING COUNT(*) > 1 "
                      "ORDER BY timestamp DESC LIMIT 10")
    if dup and "_error" in dup[0]:
        out["gaps"].append(f"query_failed:{dup[0]['_error']}")
        return out
    out["duplicate_timestamp_rows_last"] = dup
    out["divergent_rate_groups"] = sum(
        1 for d in dup
        if abs(float(d.get("min_rate") or 0) - float(d.get("max_rate") or 0)) > 1e-9)
    out["last_rows"] = _rows(conn, "SELECT id, timestamp, total_equity, available_balance, "
                                   "used_margin, margin_rate FROM account_history "
                                   "ORDER BY timestamp DESC LIMIT 5")
    return out


def pause_surfaces(now: Optional[float] = None,
                   paths: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """#344/#298：三张暂停面各说了什么、各自多旧、有几张真的说得出话。

    `paths` 是给测试的：判据读数不能依赖宿主机上恰好躺着哪份实盘文件（常驻规则
    「判读环境态的测试必须自己拥有该态或还原它」）。
    """
    now = now if now is not None else time.time()
    paths = paths or status_paths()
    out: Dict[str, Any] = {"checks": "pause_surfaces", "gaps": []}
    risk_state, risk, gap = read_json_status(paths["risk_status"], now=now)
    out["risk_status"] = {"state": risk_state, "is_paused": risk.get("is_paused"),
                          "pause_reason": risk.get("pause_reason"),
                          "age_s": risk.get("_age_s"), "gap": gap}
    gs_state, gs, gap = read_json_status(paths["global_state"], now=now)
    paused = (gs.get("state") or {}).get("trading.paused") if gs_state == STATE_OK else None
    out["global_state"] = {"state": gs_state, "trading_paused": paused,
                           "file_timestamp": gs.get("timestamp"),
                           "age_s": gs.get("_age_s"),
                           "pause_authority": (gs.get("provenance") or {}).get("pause_authority"),
                           "gap": gap}
    ks_state, ks, gap = read_json_status(paths["kill_switch"], now=now)
    out["kill_switch"] = {"state": ks_state, "enabled": ks.get("enabled"),
                          "reason": redact(ks.get("reason")),
                          "enabled_by": ks.get("enabled_by"),
                          "age_s": ks.get("_age_s"), "gap": gap}
    # 「文件 timestamp 在动 ≠ state 块在动」（#325/#337）：global_state 每 30s 自我重写，
    # 所以必须同时看落盘年龄和暂停位有没有来源。
    if gs_state == STATE_OK and paused is None:
        out["gaps"].append("global_state_trading_paused_absent:写该值的进程没有权威源")
    elif gs_state == STATE_OK and "provenance" not in gs:
        # #344 之前的构建写出的文件没有来源块：里面的 trading.paused 无从判源，
        # 读者不能把它当成「引擎刚刚确认过的闸门态」。
        out["gaps"].append("global_state_provenance_absent:该文件由 #344 之前的构建写出，"
                           "trading.paused 来源不可判")
    # 只有「暂停」这一命题参与一致性判定：KillSwitch 武装是另一道闸门（L0 冻结新开仓），
    # 把它算进同一把尺就是把两个东西当成一个东西说成一致。
    authority_registered = (gs.get("provenance") or {}).get("pause_authority") == "registered"
    pause_faces = {"risk_status": out["risk_status"]["is_paused"],
                   # 来源不可判的 paused 不算「知道」——否则化石值会参与一致性判定
                   "global_state": paused if authority_registered else None}
    known = {key: bool(val) for key, val in pause_faces.items() if val is not None}
    out["pause_faces_known"] = len(known)
    out["pause_faces_denominator"] = len(pause_faces)
    out["surfaces_agree"] = (len(set(known.values())) <= 1) if len(known) >= 2 else None
    out["kill_switch_enabled"] = (out["kill_switch"]["enabled"]
                                  if ks_state == STATE_OK else None)
    return out


def _read_total_equity(data: Dict[str, Any]) -> Dict[str, Any]:
    """#353：一个文件两种 schema——先认形状，再取数，绝不假设「顶层一定有 total_equity」。

    实测（11-25 12:19→12:21，同一小时）：`data/risk_budget_state.json` 先被
    `risk/risk_budget_engine.py:1586-1589` 写成 `{last_updated, snapshots[...]}`，
    几分钟后被 `risk/_adaptive_risk_budget.py:347-355` 覆盖成
    `{enabled, total_equity, daily_total_budget, max_per_trade_risk, last_update}`。
    后写覆盖前写、无原子性协调、无写主标记——同 #172/#342 一族。
    """
    out = {"shape": None, "total_equity": None, "daily_total_budget": None,
           "max_per_trade_risk": None, "snapshot_count": None, "record_timestamp": None,
           "gaps": []}
    if "total_equity" in data:
        out["shape"] = "adaptive_risk_budget"
        out["total_equity"] = data.get("total_equity")
        out["daily_total_budget"] = data.get("daily_total_budget")
        out["max_per_trade_risk"] = data.get("max_per_trade_risk")
        out["record_timestamp"] = data.get("last_update") or data.get("recorded_at")
        return out
    snaps = data.get("snapshots")
    if isinstance(snaps, list) and snaps:
        out["shape"] = "risk_budget_engine_snapshots"
        last = snaps[-1] if isinstance(snaps[-1], dict) else {}
        out["snapshot_count"] = len(snaps)
        out["total_equity"] = last.get("total_equity")
        out["daily_total_budget"] = last.get("total_budget")
        out["max_per_trade_risk"] = last.get("max_per_trade_risk")
        out["record_timestamp"] = last.get("timestamp") or data.get("last_updated")
        return out
    out["gaps"].append("unknown_shape:两种已知写主 schema 都不匹配，预算值取不到")
    return out


def equity_baseline_state(now: Optional[float] = None,
                          paths: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """#352：引擎从没读到账户时，`risk_status.json` 仍然打印 0.0/0 作为「值」。

    实盘 11-25（`logs/trading_2026-11-25.log`，pid=78012 自 11:23:24 装载起）：
    `Cannot initialize global risk: exchange account info is unavailable` **96 次**
    （11:23:33.083 → 12:20:09.183），`Initial equity:` 成功行 **0 次**；
    `risk_status.json` = `current_equity=0.0 / peak_equity=0 / effective_peak=0 /
    available_balance=None / drawdown=None / daily_pnl=0.0 /
    pause_reason="Equity baseline unavailable; trading remains paused"`。

    方向是安全的——`risk/global_risk.py::_check_account_risk` fail-closed 强制暂停，所以现在的
    暂停是**引擎自己按的**，不只是操作者按的。但读侧分不出「权益真的是 0」与「从没读到过」：
    前者是灾难、后者是未知，而 `daily_pnl=0.0` 会被任何下游当成「今天没亏」。
    本批只让它可见（承 #263/#336 的「不折叠缺测」规则）。
    """
    now = now if now is not None else time.time()
    paths = paths or status_paths()
    out: Dict[str, Any] = {"checks": "equity_baseline", "gaps": [], "evidence": []}
    state, data, gap = read_json_status(paths["risk_status"], now=now)
    out["state"] = state
    out["age_s"] = data.get("_age_s")
    if state != STATE_OK:
        out["gaps"].append(gap or "risk_status_unreadable")
        out["baseline_established"] = None
        return out
    equity = data.get("current_equity")
    peak = data.get("peak_equity")
    effective = data.get("effective_peak")
    avail = data.get("available_balance")
    out["current_equity"] = equity
    out["peak_equity"] = peak
    out["effective_peak"] = effective
    out["available_balance"] = avail
    out["drawdown"] = data.get("drawdown")
    out["daily_pnl"] = data.get("daily_pnl")
    out["pause_reason"] = data.get("pause_reason")
    out["is_paused"] = data.get("is_paused")
    zero_equity = equity in (0, 0.0)
    zero_peak = peak in (0, 0.0) and effective in (0, 0.0)
    engine_says_unavailable = str(data.get("pause_reason") or "").startswith(
        EQUITY_SELF_PAUSE_REASON)
    out["pause_owner"] = _shared_pause_owner(
        data.get("pause_reason"), data.get("is_paused") is not False)
    if zero_equity and (zero_peak or avail is None or engine_says_unavailable):
        # 三件同时成立才判「从未建立」：单看 current_equity=0 可能是真爆仓
        out["baseline_established"] = False
        out["evidence"].append(f"current_equity={equity!r}")
        if zero_peak:
            out["evidence"].append("peak_equity=effective_peak=0")
        if avail is None:
            out["evidence"].append("available_balance=None")
        if engine_says_unavailable:
            out["evidence"].append(f"pause_reason={data.get('pause_reason')!r}")
        out["gaps"].append("equity_baseline_never_established:账户数字全是占位 0，不是读数")
    else:
        out["baseline_established"] = True
    # 解除资格优先复述引擎自己的导出（同一把尺）；装载版本（r67–r78）不导出这条时，
    # 由读侧用**同一个谓词**现算，并标明来源——不静默留 None，也不另起一把尺（#263/#354）。
    engine_receipt = data.get("resume_receipt_if_requested")
    out["resume_receipt_if_requested"] = engine_receipt or classify_resume(
        data.get("pause_reason"), data.get("is_paused") is not False,
        out["baseline_established"] is True)
    out["resume_receipt_source"] = "engine_exported" if engine_receipt else "read_side_same_ruler"
    return out


def risk_budget_basis(now: Optional[float] = None, paths: Optional[Dict[str, str]] = None,
                      exchange_equity: Optional[float] = None,
                      configured_capital: Optional[float] = None,
                      current_equity: Optional[float] = None) -> Dict[str, Any]:
    """#345：风险预算的分母是谁——账户实测值，还是 config 里的常量 52.0？

    机制：`risk/_adaptive_capital_utilization.py:128-130` 在读不到账户时把
    `_capital_utilization["total_equity"]=0.0`（status="unavailable"），而
    `risk/_adaptive_risk_budget.py:303-308` 见 ≤0 就回退 `config trading.total_capital`，
    随后 `:315/:328-331` 的 `daily_limit`、`daily_total_budget`、`max_per_trade_risk`
    全按这个常量算。实盘 11-25 12:20：`risk_budget_state.json` 里
    `total_equity=52.0`、`max_per_trade_risk=1.04`、`daily_total_budget=1.56`，
    而引擎侧权益基准此刻是**占位 0**（#352：`current_equity=0.0` 且自 11:23:24 装载起
    96 次账户读取失败、0 次成功），最后一次真读数留在 `account_history` 04:33:49
    ＝`total_equity 29.4297 / avail 22.1180` ⇒ 比值 1.7669（对可用余额 2.3513），
    日预算 1.56 实为真测权益的 5.30%。方向和「数据未知时收紧」正好相反；
    现在兜住它的只有暂停闸门（且是引擎自按的），不是这道预算。本批只让它可见——
    回退值是风险参数，动它需要操作者签字（#312 同形）。

    另：本文件被两个写主按两种 schema 交替覆盖（#353，见 `_read_total_equity`），
    所以顶层取不到 `total_equity` 时判据会去读 `snapshots[-1]`，并把用的是哪一种形状报出来。
    """
    now = now if now is not None else time.time()
    paths = paths or status_paths()
    out: Dict[str, Any] = {"checks": "risk_budget_basis", "gaps": []}
    state, data, gap = read_json_status(os.path.join(
        os.path.dirname(paths["risk_status"]), "risk_budget_state.json"), now=now)
    out["state"] = state
    out["gap"] = gap
    if state != STATE_OK:
        out["gaps"].append(gap or "risk_budget_state_unreadable")
        return out
    shape = _read_total_equity(data)
    out["gaps"].extend(shape["gaps"])
    out["file_shape"] = shape["shape"]
    out["snapshot_count"] = shape["snapshot_count"]
    out["record_timestamp"] = shape["record_timestamp"]
    out["total_equity"] = shape["total_equity"]
    out["daily_total_budget"] = shape["daily_total_budget"]
    out["max_per_trade_risk"] = shape["max_per_trade_risk"]
    out["age_s"] = data.get("_age_s")
    out["current_equity"] = current_equity
    basis = out["total_equity"]
    if configured_capital is not None and basis is not None:
        # 分母没注入时**不写这个键**：写 False 会被读成「不等于常量」，而那是一次断言，
        # 真实状态是「本轮没拿到常量，不可判」——缺测与结论不能同形（#263/#265 同族）。
        out["matches_configured_capital"] = abs(float(basis) - float(configured_capital)) < 1e-9
    if basis is None:
        out["gaps"].append("risk_budget_total_equity_absent")
        return out
    baseline = current_equity if current_equity else exchange_equity
    out["exchange_equity_baseline"] = baseline
    if not baseline:
        # 量不了就说量不了：拿 config 常量自己给自己当尺，等于把 #345 判成「对齐」。
        out["gaps"].append("no_account_equity_baseline:没有账户权益基准，分母偏差量不出来")
        return out
    out["basis_ratio"] = round(float(basis) / float(baseline), 4)
    out["basis_matches_account"] = abs(out["basis_ratio"] - 1.0) <= 0.01
    if exchange_equity and current_equity:
        out["baseline_gap_vs_exchange_avail"] = round(float(current_equity)
                                                      - float(exchange_equity), 6)
    return out


def _max_observed_equity(db: Optional[str] = None,
                         window_h: float = EQUITY_WINDOW_H,
                         now: Optional[float] = None) -> Dict[str, Any]:
    """声明窗口内的最大 total_equity 与它的行数分母。

    窗口起点由调用方给（`now` 缺省才读墙钟），判据本身不吃环境态。
    窗口在 Python 侧按解析后的时间过滤，不用 SQL 字符串比较：`equity_curve.timestamp`
    实际渲染成 `2026-11-25T12:11:44.262248`（带 T），而 `pnl_reconciliation.timestamp`
    是空格分隔——拿 `'2026-11-24 00:00'` 去比前者会因为 `'T' > ' '` 静默漏掉整段
    （#337 的窗口谓词同族病，本轮实测踩到）。
    """
    out: Dict[str, Any] = {"max_equity": None, "rows_scanned": 0, "window_h": window_h,
                           "gaps": []}
    conn = open_readonly_db(db)
    if conn is None:
        out["gaps"].append("db_missing")
        return out
    try:
        if "total_equity" not in _columns(conn, "equity_curve"):
            out["gaps"].append("column_absent:equity_curve.total_equity")
            return out
        cutoff = _dt(now) - timedelta(hours=float(window_h))
        best = None
        for row in _rows(conn, "SELECT timestamp, total_equity FROM equity_curve"):
            ts = _iso(row.get("timestamp"))
            if ts is None or ts < cutoff:
                continue
            out["rows_scanned"] += 1
            try:
                value = float(row.get("total_equity") or 0)
            except (TypeError, ValueError):
                out["gaps"].append(f"equity_unparseable:{row.get('timestamp')}")
                continue
            if best is None or value > best:
                best = value
        out["max_equity"] = best
        if best is None:
            out["gaps"].append(f"no_rows_in_window:{window_h}h:窗口内没有权益行")
        return out
    except (sqlite3.Error, TypeError, ValueError) as e:
        out["gaps"].append(f"query_failed:{type(e).__name__}:{e}")
        return out
    finally:
        conn.close()


def fund_flow_alignment(conn, now: Optional[float] = None,
                        window_h: float = EQUITY_WINDOW_H) -> Dict[str, Any]:
    """#350：外部资金流被记下来了，却没被基准吸收——于是「盈亏」里含着本金。

    实盘形状（11-25 12:1x 只读采样，`pnl_reconciliation`）：

    · 11-22 22:28 `external_flow=-121.7269`、`okx_equity=0.5289`、`initial_capital` 仍是
      163.5233（连续 13 行不动），`okx_total_pnl` 因此被写成 **−162.99**——比账户权益大
      两个数量级的「亏损」，其中 −121.7 是被划走的本金，只有约 −41 是交易结果。
    · 11-23 11:27 基准跳到 0.5291、11-24 00:13 跳到 29.986（+29.4569 入金被吸收了）、
      11-24 01:14 又跳回 0.5288、11-24 08:16 起为 30.0284。40 小时内锚点换了 5 次值。

    机制在 `risk/pnl_reconciler.py:502-503`：上限 `max(okx_equity*0.5, 100.0)` 用的是
    **事件之后**的权益，于是「划走 121.7」这种恰好把账户清空的流出永远超过 100 的地板，
    被判定为「疑似 db 失真」只告警、不调整；小额入金（29.46）反而能吸收。
    **流出越大越吸收不了**——这不是精度偏好，是尺子的方向装反了。
    本批只让它可见：动这个上限是风险参数，需操作者签字（#312 同形）。
    """
    out: Dict[str, Any] = {"checks": "fund_flow", "gaps": [], "events": [],
                           "baseline_jumps": [], "rows_scanned": 0, "flow_total_usdt": 0.0,
                           "unabsorbed_total_usdt": 0.0, "absorbed_total_usdt": 0.0,
                           "stale_baseline_rows_max": 0, "first_ts": None, "last_ts": None,
                           "unabsorbed_outflow_usdt": 0.0, "unabsorbed_inflow_usdt": 0.0,
                           "events_in_window": 0, "window_h": window_h}
    if conn is None:
        out["gaps"].append("db_missing")
        return out
    cols = _columns(conn, "pnl_reconciliation")
    if not cols:
        out["gaps"].append("table_absent:pnl_reconciliation")
        return out
    if "external_flow" not in cols:
        out["gaps"].append("column_absent:external_flow:旧库无该列，资金流不可判")
        return out
    rows = _rows(conn, "SELECT timestamp, initial_capital, okx_equity, okx_total_pnl, "
                       "db_realized_pnl, external_flow, gap_alert FROM pnl_reconciliation "
                       "ORDER BY timestamp ASC")
    if rows and "_error" in rows[0]:
        out["gaps"].append(f"query_failed:{rows[0]['_error']}")
        return out
    out["rows_scanned"] = len(rows)
    if not rows:
        out["gaps"].append("no_rows:pnl_reconciliation 是空表，资金流无从判断")
        return out
    out["first_ts"], out["last_ts"] = rows[0].get("timestamp"), rows[-1].get("timestamp")
    cutoff = _dt(now) - timedelta(hours=float(window_h))

    # 阈值沿用对账器自己的「超过 1 USDT 且占权益 0.5% 才算出入金」（:474）
    for idx, row in enumerate(rows):
        flow = row.get("external_flow")
        if flow is None:
            out["gaps"].append(f"external_flow_null:{row.get('timestamp')}")
            continue
        try:
            flow = float(flow)
        except (TypeError, ValueError):
            out["gaps"].append(f"external_flow_unparseable:{row.get('timestamp')}")
            continue
        equity = float(row.get("okx_equity") or 0)
        if abs(flow) <= max(1.0, abs(equity) * 0.005):
            continue
        verdict = flow_absorbable(flow, equity)
        baseline_after = row.get("initial_capital")
        baseline_before = rows[idx - 1].get("initial_capital") if idx else None
        if baseline_before is None or baseline_after is None:
            # 只有这一行时无从判断基准动没动——「不知道」不能塌成「没吸收」（#263 同族病）
            baseline_moved = None
            out["gaps"].append(f"baseline_move_unknown:{row.get('timestamp')}:没有前一行可比")
        else:
            baseline_moved = abs(float(baseline_after) - float(baseline_before)) > 1e-9
        out["events"].append({"timestamp": row.get("timestamp"),
                              "row_index": idx,
                              "external_flow_usdt": round(flow, 6),
                              "okx_equity": round(equity, 6),
                              "cap_usdt": verdict["cap_usdt"],
                              "cap_basis": verdict["cap_basis"],
                              "absorbable": verdict["absorbable"],
                              "baseline_before": baseline_before,
                              "baseline_after": baseline_after,
                              "baseline_moved": baseline_moved,
                              "okx_total_pnl_at_row": row.get("okx_total_pnl")})
        out["flow_total_usdt"] = round(out["flow_total_usdt"] + flow, 6)
        if baseline_moved is True:
            out["absorbed_total_usdt"] = round(out["absorbed_total_usdt"] + flow, 6)
        elif baseline_moved is False and not verdict["absorbable"]:
            out["unabsorbed_total_usdt"] = round(out["unabsorbed_total_usdt"] + flow, 6)
            key = "unabsorbed_outflow_usdt" if flow < 0 else "unabsorbed_inflow_usdt"
            out[key] = round(out[key] + flow, 6)
        row_ts = _iso(row.get("timestamp"))
        if row_ts and row_ts >= cutoff:
            out["events_in_window"] += 1

    # 基准自身换了值（含被吸收、被重置、无法解释三类），只搬运不判断动机
    for idx in range(1, len(rows)):
        prev_cap, cur_cap = rows[idx - 1].get("initial_capital"), rows[idx].get("initial_capital")
        if prev_cap is None or cur_cap is None:
            continue
        try:
            delta = float(cur_cap) - float(prev_cap)
        except (TypeError, ValueError):
            out["gaps"].append(f"initial_capital_unparseable:{rows[idx].get('timestamp')}")
            continue
        if abs(delta) <= 1e-9:
            continue
        flow = rows[idx].get("external_flow")
        explained = flow is not None and abs(float(flow) - delta) <= 0.01
        out["baseline_jumps"].append({"timestamp": rows[idx].get("timestamp"),
                                      "from": prev_cap, "to": cur_cap,
                                      "delta": round(delta, 6),
                                      "explained_by_flow": explained})
    out["baseline_jump_count"] = len(out["baseline_jumps"])
    out["unexplained_baseline_jumps"] = [j for j in out["baseline_jumps"]
                                        if not j["explained_by_flow"]]

    # 从事件行开始、基准原地不动的连续行数＝「本金被当成亏损挂在盈亏口径上」的持续时长。
    # 含事件行本身：那一行的 `okx_total_pnl` 已经带着未吸收的本金了。
    for ev in out["events"]:
        if ev["baseline_moved"] is not False or ev["baseline_after"] is None:
            continue
        run = 0
        for row in rows[ev["row_index"]:]:
            cap_val = row.get("initial_capital")
            if cap_val is None or abs(float(cap_val) - float(ev["baseline_after"])) > 1e-9:
                break
            run += 1
        ev["stale_baseline_rows"] = run
        out["stale_baseline_rows_max"] = max(out["stale_baseline_rows_max"], run)
    return out


def capital_peak_reanchor(paths: Optional[Dict[str, str]] = None,
                          now: Optional[float] = None,
                          db: Optional[str] = None,
                          window_h: float = EQUITY_WINDOW_H) -> Dict[str, Any]:
    """#346（改写）：峰值锚点不认外部资金流 ⇒ 划走的钱被印成回撤，还能武装 L0。

    上一版的前提是我自己猜错的：我写「peak 140.0089 超过全部实测权益、不可能」。整表实测
    MAX(total_equity)=542.49，140 在 11 月上旬是合法峰值，前提被自己的测量证伪（台账#338
    自捕同族）。真正的缺陷在另一处——`risk/global_risk.py:365-373` 只在 `effective_peak <= 0`
    时锚定、此后只升不降，且**从不因外部资金流下调**：11-22 22:03 有 121.7 USDT 被划出账户
    （`pnl_reconciliation.external_flow=-121.7269`，11-21 10:56 之后 0 笔新单），权益从 122 掉到
    0.53，峰值仍留在划转前，于是回撤读数 `1 - 29.4157/140.0089 = 78.99%` 把「本金被划走」
    和「交易亏损」混在同一个数里——而 r78 的 L0 KillSwitch 自武装（04:38:59）吃的正是这类
    回撤/保证金读数。方向是保护性的，但**触发它的命题不成立**。
    本批只让它可见：重锚阈值是保护性参数，动它需操作者签字（#312 同形）。
    """
    now = now if now is not None else time.time()
    paths = paths or status_paths()
    out: Dict[str, Any] = {"checks": "capital_peak_reanchor", "gaps": [], "window_h": window_h}
    state, data, gap = read_json_status(paths["risk_status"], now=now)
    out["state"] = state
    if state != STATE_OK:
        out["gaps"].append(gap or "risk_status_unreadable")
        return out
    peak = data.get("peak_equity") or 0
    out["peak_equity"] = peak
    out["effective_peak"] = data.get("effective_peak")
    out["current_equity"] = data.get("current_equity")
    out["age_s"] = data.get("_age_s")
    window = _max_observed_equity(db, window_h, now=now)
    out["gaps"].extend(window["gaps"])
    out["observed_max_equity"] = window["max_equity"]
    out["observed_max_rows_scanned"] = window["rows_scanned"]
    observed = window["max_equity"]
    if observed is not None:
        out["peak_exceeds_window_max"] = bool(peak) and float(peak) > float(observed) * 1.01
        out["peak_over_window_max"] = (round(float(peak) / float(observed), 4)
                                       if observed else None)
    conn_flow = open_readonly_db(db) if db else None
    try:
        flows = fund_flow_alignment(conn_flow, now=now) if conn_flow is not None else None
    finally:
        if conn_flow is not None:
            conn_flow.close()
    if flows is not None:
        out["gaps"].extend([f"fund_flow:{g}" for g in flows.get("gaps", [])])
        out["unabsorbed_flow_usdt"] = flows.get("unabsorbed_total_usdt")
        out["unabsorbed_outflow_usdt"] = flows.get("unabsorbed_outflow_usdt")
        out["fund_flow_events"] = len(flows.get("events") or [])
        out["fund_flow_events_in_window"] = flows.get("events_in_window")
        out["stale_baseline_rows"] = flows.get("stale_baseline_rows_max")

    if not peak:
        # 实盘 11-25 12:1x 采样即为此形状：peak=effective_peak=current_equity=0——
        # 读不到账户时锚点归零，回撤不可判，这正是「无峰值锚」而不是「0% 回撤」。
        # 但窗口实测与资金流**照量**：它们与锚点无关，是操作者判断「锚点该恢复成多少」
        # 的唯一依据；先前先 return 把它们一起丢了，等于把两个已知事实降级成 None。
        out["gaps"].append("peak_equity_zero:锚点未建立，回撤不可判")
        return out
    equity_now = out.get("current_equity")
    if not equity_now:
        out["gaps"].append("current_equity_zero:分子未建立，回撤不可判")
        return out
    out["implied_drawdown_pct"] = round(1 - float(equity_now) / float(peak), 6)
    return out


def writer_lag(account_history_out: Dict[str, Any],
               equity_curve_out: Dict[str, Any]) -> Dict[str, Any]:
    """#347：两张账户时序表一张冻结一张照常追加 ⇒ 冻结那张的滞后要被量出来。

    11-25 实盘：`account_history` 停在 04:33:49（引擎读不到账户就不再追加），而
    `equity_curve` 每分钟继续写派生行。下游排行/回撤若拿 `account_history` 末行当活数读，
    拿到的是一小时前的快照——文件时间在动的是另一张表（承 #325/#337）。
    """
    out: Dict[str, Any] = {"checks": "account_history_lag", "gaps": []}
    ah_rows = account_history_out.get("last_rows") or []
    ah_ts = _iso(ah_rows[0].get("timestamp")) if ah_rows else None
    eq_ts = _iso((equity_curve_out.get("last_row") or {}).get("timestamp"))
    out["account_history_last"] = ah_rows[0].get("timestamp") if ah_rows else None
    out["equity_curve_last"] = (equity_curve_out.get("last_row") or {}).get("timestamp")
    if ah_ts is None:
        out["gaps"].append("account_history_has_no_rows")
        out["frozen"] = None
        return out
    if eq_ts is None:
        out["gaps"].append("equity_curve_has_no_rows:无从比较滞后")
        out["frozen"] = None
        return out
    lag = (eq_ts - ah_ts).total_seconds()
    out["seconds_behind_equity_curve"] = round(lag, 1)
    out["frozen"] = lag > FROZEN_LAG_S
    return out


def _risk_status_data(paths: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """读 risk_status.json 全文（#344/#345/#352 的 current_equity / peak 都在这里）。"""
    target = (paths or status_paths())["risk_status"]
    state, data, _gap = read_json_status(target)
    return data if state == STATE_OK and isinstance(data, dict) else {}


def exchange_equity_baseline(report: Dict[str, Any],
                             risk_status: Optional[Dict[str, Any]] = None) -> tuple:
    """#345 的比较分母，按可信度退档，并且**把用的是哪一档一起返回**。

    1) `risk_status.current_equity`（风控实际使用的基准）；
    2) `equity_curve` 最后一次交易所实测行（#342 装载后可用）；
    3) `account_history` 末行——引擎最后一次成功读到账户时的快照，不是实时值（#347）。
    一档都拿不到就说 `none`，不拿 config 常量冒充基准（那等于用被检对象给自己当尺）。
    """
    equity = (risk_status or {}).get("current_equity")
    if equity:
        return float(equity), "risk_status:current_equity"
    row = (report.get("equity_curve") or {}).get("last_exchange_row") or {}
    if row.get("total_equity"):
        return float(row["total_equity"]), "equity_curve:data_source=exchange"
    rows = (report.get("account_history") or {}).get("last_rows") or []
    if rows and rows[0].get("total_equity"):
        return float(rows[0]["total_equity"]), f"account_history:{rows[0].get('timestamp')}"
    return None, "none"


def configured_total_capital(config_path: Optional[str] = None) -> tuple:
    """配置里的 `trading.total_capital`（#345 的回退分母），只读盘、不启引擎。

    路径由调用方给：`utils` 这一层的既定依赖只有 `kernel`（架构门禁按 fan-out 记账），
    而「配置文件在哪」是渲染器（CLI/看板）各自已经会解析的环境知识——判据住在这里，
    环境知识留在外面，两边就不必为了共用一行 `open()` 而新增一条包依赖。
    没给路径就是「不知道」，不去猜 CWD 下的 `config.yaml`（#264 同族病）。
    """
    if not config_path:
        return None, "config_path_not_supplied:分母未注入，#345 的「＝常量」判断本轮不可判"
    try:
        import yaml

        with open(config_path, encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}
        return float((cfg.get("trading") or {}).get("total_capital")), None
    except Exception as e:
        return None, f"configured_capital_unreadable:{type(e).__name__}"


def alignment_report(conn=None, now: Optional[float] = None,
                     paths: Optional[Dict[str, str]] = None,
                     db: Optional[str] = None,
                     config_path: Optional[str] = None) -> Dict[str, Any]:
    """全部只读判据的汇总（不含可达性探测）。

    `scripts/ops/account_align.py` 与 `GET /api/system/account_alignment` 共用这一份
    （承 #308/#326/#344「同一把尺」：两个出口各写一份 SELECT，迟早一个说 7.31、另一个说 0）。
    `conn` 由调用方拥有并负责关闭；为 None 时本函数自开自闭。
    """
    now = time.time() if now is None else now
    paths = paths or status_paths()
    db = db or db_path()
    own_conn = conn is None
    conn = open_readonly_db(db) if own_conn else conn
    try:
        report = {
            "db_path": db,
            "db_readable": conn is not None,
            "equity_curve": equity_curve_alignment(conn),
            "account_history": account_history_writer_dedup(conn),
            "fund_flow": fund_flow_alignment(conn, now=now),
            "pause_surfaces": pause_surfaces(now, paths=paths),
            "equity_baseline": equity_baseline_state(now, paths=paths),
        }
    finally:
        if own_conn and conn is not None:
            conn.close()
    report["account_history_lag"] = writer_lag(report["account_history"],
                                               report["equity_curve"])
    risk_status = _risk_status_data(paths)
    baseline, baseline_source = exchange_equity_baseline(report, risk_status)
    configured_capital, capital_gap = configured_total_capital(config_path)
    report["risk_budget_basis"] = risk_budget_basis(
        now=now, paths=paths, exchange_equity=baseline,
        configured_capital=configured_capital,
        current_equity=risk_status.get("current_equity"))
    if capital_gap:
        report["risk_budget_basis"].setdefault("gaps", []).append(capital_gap)
    report["risk_budget_basis"]["baseline_source"] = baseline_source
    report["capital_peak"] = capital_peak_reanchor(paths=paths, now=now, db=db)
    return report


def alignment_gaps(report: Dict[str, Any]) -> Dict[str, Any]:
    """把三块判据汇成分歧清单（不新增判据，只搬运）。"""
    divergences = []
    eq = report.get("equity_curve") or {}
    if eq.get("avail_gap_usdt") not in (None, 0.0):
        divergences.append(f"#342 可用余额与最后交易所实测差 {eq['avail_gap_usdt']} USDT")
    ah = report.get("account_history") or {}
    if ah.get("divergent_rate_groups"):
        divergences.append(f"#172 同刻双写且 rate 口径不同：{ah['divergent_rate_groups']} 组")
    ps = report.get("pause_surfaces") or {}
    if ps.get("surfaces_agree") is False:
        divergences.append("#344/#298 两张暂停面互相矛盾："
                           f"risk_status={ps['risk_status']['is_paused']} "
                           f"global_state={ps['global_state']['trading_paused']}")
    elif ps.get("surfaces_agree") is None and (
            ps.get("global_state") or ps.get("risk_status")):
        gs_val = (ps.get("global_state") or {}).get("trading_paused")
        risk_val = (ps.get("risk_status") or {}).get("is_paused")
        if gs_val is not None and risk_val is not None and bool(gs_val) != bool(risk_val):
            divergences.append(
                "#344/#298 一致性不可判：global_state 落盘值与 risk_status 相反且无权威源"
                f"（global_state={gs_val} risk_status={risk_val}）")
    rc = report.get("reachability") or {}
    if rc.get("verdict") == VERDICT_IP_NOT_WHITELISTED:
        divergences.append("#341 出口可达但 API key IP 白名单拒绝：只有操作者能在控制台解")
    rb = report.get("risk_budget_basis") or {}
    if rb.get("basis_matches_account") is False:
        divergences.append(
            f"#345 风险预算分母与账户不符：state total_equity={rb.get('total_equity')} "
            f"实测={rb.get('exchange_equity_baseline')}（比值 {rb.get('basis_ratio')}），"
            f"单笔上限={rb.get('max_per_trade_risk')} USDT")
    ff = report.get("fund_flow") or {}
    if ff.get("unabsorbed_outflow_usdt") or ff.get("unabsorbed_inflow_usdt"):
        divergences.append(
            f"#350 外部资金流未被对账基准吸收：未吸收流出 "
            f"{ff.get('unabsorbed_outflow_usdt')} / 流入 {ff.get('unabsorbed_inflow_usdt')} USDT"
            f"（事件 {len(ff.get('events') or [])} 次，其中 {ff.get('events_in_window')} 次在 "
            f"{ff.get('window_h')}h 窗内；基准原地不动最长 {ff.get('stale_baseline_rows_max')} 行），"
            f"这段时间的 okx_total_pnl 里含着本金")
    # 基准随资金流上移是设计行为，不算分歧；说不清为什么跳才算（#351）
    unexplained = ff.get("unexplained_baseline_jumps") or []
    if unexplained:
        divergences.append(
            f"#351 对账基准 initial_capital 在 {ff.get('rows_scanned')} 行里换了 "
            f"{ff.get('baseline_jump_count')} 次值，其中 {len(unexplained)} 次资金流解释不了"
            f"（最近一次 {unexplained[-1].get('timestamp')}："
            f"{unexplained[-1].get('from')} → {unexplained[-1].get('to')}）")
    cp = report.get("capital_peak") or {}
    if not cp.get("peak_equity") and cp.get("observed_max_equity"):
        # 锚点=0 而窗口内有成堆实测：这不是「账户空了」的形状，是「引擎没把锚点建立起来」
        # 的形状（#352）。两者的处置不同，所以必须分开印，不能只留 #352 一条。
        divergences.append(
            f"#346 峰值锚点=0 而 {cp.get('window_h')}h 窗内有 {cp.get('observed_max_rows_scanned')} "
            f"行交易所实测（最大 {cp.get('observed_max_equity')}）：回撤阶梯此刻是瞎的，"
            f"同窗未吸收流出 {cp.get('unabsorbed_outflow_usdt')} USDT、"
            f"基准原地不动 {cp.get('stale_baseline_rows')} 行")
    elif cp.get("implied_drawdown_pct") and cp.get("unabsorbed_flow_usdt"):
        divergences.append(
            f"#346 回撤读数含外部划转：peak={cp.get('peak_equity')} → 回撤 "
            f"{cp.get('implied_drawdown_pct')}，同窗未吸收资金流 "
            f"{cp.get('unabsorbed_flow_usdt')} USDT，峰值从不因划转下调")
    elif cp.get("implied_drawdown_pct") is not None and cp.get("peak_exceeds_window_max"):
        divergences.append(
            f"#346 峰值锚点在 {cp.get('window_h')}h 窗内没有实测支持："
            f"peak={cp.get('peak_equity')} 而窗内最大 {cp.get('observed_max_equity')}"
            f"（{cp.get('peak_over_window_max')}×），回撤 {cp.get('implied_drawdown_pct')}")
    eb = report.get("equity_baseline") or {}
    if eb.get("pause_owner") == "engine:equity_baseline" and eb.get("is_paused") is not False:
        # 台账#354：现在生效的这份暂停是引擎自己按的（权益基准读不通的 fail-closed）。
        # r80 起它不再因为基准可用而自动解除，解除只认运营者的显式 global_resume；
        # 但所有权仍在引擎手里，所以这条分歧继续报——它回答的是「谁在替我守着暂停」。
        divergences.append(
            "#354 暂停所有权在引擎而不在操作者：pause_reason 是权益基准缺失的自锁串"
            f"（若此刻下令解除，回执={eb.get('resume_receipt_if_requested')}"
            f"，来源={eb.get('resume_receipt_source') or 'no_field'}）"
            "⇒ 保持暂停靠这条串撑着，须运营者 global_pause 接管或显式 global_resume 解除")
    if eb.get("baseline_established") is False:
        divergences.append(
            "#352 引擎从未建立权益基准，盘上账户数字是占位 0 而非读数："
            f"current_equity={eb.get('current_equity')} peak={eb.get('peak_equity')} "
            f"daily_pnl={eb.get('daily_pnl')}（文件 {eb.get('age_s')}s 前）")
    if rb.get("file_shape") == "risk_budget_engine_snapshots":
        # 此刻盘上是另一个写主的形状：`_restore_risk_budget_state()` 读不到
        # streak_lock_active/consecutive_losses 就按默认值 False/0 恢复 ⇒ 连续亏损熔断锁可被
        # 一次无关的覆盖静默清零（`risk/_adaptive_risk_budget.py:368-372`）。
        divergences.append(
            f"#353 risk_budget_state.json 当前是 `{rb.get('file_shape')}` 形状"
            f"（snapshots={rb.get('snapshot_count')}）：自适应写主的 streak_lock 键不在盘上，"
            "此刻重启恢复会把连续亏损熔断锁读成 False/0")
    wl = report.get("account_history_lag") or {}
    if wl.get("frozen") is True:
        divergences.append(
            f"#347 account_history 已冻结：末行比 equity_curve 落后 "
            f"{wl.get('seconds_behind_equity_curve')}s（门槛 {FROZEN_LAG_S}s）")
    gaps = {"equity_curve": eq.get("gaps", []), "account_history": ah.get("gaps", []),
            "pause_surfaces": ps.get("gaps", []), "risk_budget_basis": rb.get("gaps", []),
            "capital_peak": cp.get("gaps", []), "account_history_lag": wl.get("gaps", []),
            "fund_flow": ff.get("gaps", []), "equity_baseline": eb.get("gaps", [])}
    return {"divergences": divergences, "gaps": gaps}
