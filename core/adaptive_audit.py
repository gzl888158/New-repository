# -*- coding: utf-8 -*-
"""#258：把 #251/#252 的调参回执聚合成一份**只读**证据面。

= 为什么需要这个模块 =
第 67 轮交付了「写一次记一行」的账本闭合（#251），第 68 轮交付了「到底改到了谁」的
下发回执与阈值放松决策快照（#252）。11-23 21:44 的改前取证
（`scripts/ops/_r69_audit_pre_change_probe.py` → `docs/ops/_r69_probe_preboot.txt`）证明
它们**没有任何生产消费方**：

* `get_tuning_status()` 在 444 个生产 `.py` 文件里真实调用处 = **0**（只有定义那一行）；
* 看板 `GET /api/adaptive_tuning/audit` → **404**，`/api/capital_utilization` 的 30 个键里
  没有 `closure` / `ledger` / `signal_threshold_adaptation` / `..._stats`；
* 于是每一轮的「闭合率／回执覆盖率」只能靠扫 50 万行日志考古（`_r67_*`、`_r68_*` 探针）。

本模块把三份既有产物（`adaptive_tuning_ledger.json`、`capital_utilization_state.json`、
可选的进程内 `get_tuning_status()`）读成一次可查询的体检。**零新写点、零阈值改动、
零闸门变化、零资金动作**：方向＝纯可见性（接线而不是删码）。

= 诚实口径（#245/#238 那一课：结论必须自带证据面）=
* 文件缺失 ≠ 计数为 0：`status` 区分 `ok / missing / parse_error`，两份证据都缺时
  `verdict.evidence_empty=True`，避免 0/0 被读成「一切正常」。
* 「没评估过」≠「被抹掉」≠「写入方没装载」：`never_evaluated / evaluated_but_snapshot_empty /
  writer_not_loaded / file_missing` 各归各的；改前磁盘形状（state 文件在写、无 stats 字段）
  必须是 `writer_not_loaded`，不能被算成 `evaluated=0`。
* 账本年龄**不是**存活证据（只在调参事件时重写 ⇒ `stale=None`）；利用率状态文件每 30 s
  必然重写 ⇒ 它的年龄**才是**存活证据。
* 回执字面量只有 `applied/already_in_sync/unchanged` 三种代表「值真进了运行实例」，
  其余（含 `apply_failed:<Exc>`、`mismatch_after:<repr>`）一律计入 `not_reached`——
  未知前缀按没到达处理（fail-visible），绝不默认乐观。
* **键缺失 ≠ 值为 0**（#263）：旧 schema 的账本没有 `dropped_rows`，读成 0 就是
  「retention 从没丢行」的假结论；必须报 `None` 并把它列成缺口。
* **证据路径必须绝对**（#264）：看板由 `config.sqlite.db_path` 推目录，实盘配置是
  `data/trading.db` ⇒ 相对量 `data/xxx.json` 依赖进程 CWD，读者无法复核读的是哪个文件。
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime
from typing import Any, Dict, Optional

# ── 写入者周期：risk/_adaptive_capital_utilization.py 的 `_utilization_check_interval` ──
UTILIZATION_CYCLE_SECONDS = 30
UTILIZATION_STALE_AFTER_SECONDS = 180

# ── #252 下发回执字面量（契约由 risk/_adaptive_signal_relaxation.py 的类属性定义）──
# 漂移由 tests/unit/test_258_adaptive_audit.py::test_dispatch_vocabulary_must_stay_in_sync
# 当场变红；ops 探针（_r68_dispatch_probe.py）按同一批字面量分组，三者必须同轨。
REACHED_OUTCOMES = frozenset({"applied", "already_in_sync", "unchanged"})
NOT_REACHED_OUTCOMES_PREFIXES = frozenset(
    {
        "no_instance",
        "no_hot_update_api",
        "key_ignored",
        "apply_failed",      # 实际值形如 apply_failed:RuntimeError
        "mismatch_after",    # 实际值形如 mismatch_after:0.4
    }
)

# 阈值快照里的决策条目判据：策略名 → dict 值。写入者（#252
# `_signal_threshold_adaptation_snapshot`）在「没评估过」时返回的是自证元数据
# （`_state`/`pid`/`note`），把它们数成决策＝把自证读成证据（第 68 轮探针 C1 留下的坑：
# `len(snapshot)` 恒 1 会被读成「有一条决策」）。
_SNAPSHOT_META_PREFIX = "_"


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any) -> Optional[float]:
    """能转成有限 float 就转，否则 None——判据面不把"读不出"折叠成 0（#263 同一课）。"""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _abs_path(value: Optional[str]) -> Optional[str]:
    """#264：证据路径一律绝对化。

    看板侧 `_audit_paths()` 由 `config.sqlite.db_path` 推目录，而实盘 `config.yaml:359`
    写的是 `data/trading.db` ⇒ 只能推出 `data/xxx.json`。相对量随进程 CWD 变，读者无法
    复核「读的是哪个文件」（#242 同族：相对路径绕过 data_dir 口径）。
    """
    if not value:
        return None
    try:
        return os.path.abspath(os.path.expanduser(str(value)))
    except (OSError, ValueError):
        return str(value)


def _dropped_rows(payload: Dict[str, Any]) -> Optional[int]:
    """#263：`dropped_rows` 键缺失＝「丢弃量不可读」，绝不能折叠成 0。

    写入者 `risk/_adaptive_tuning_closed_loop.py:507` 从 #251 起才落这个键，更早的账本
    没有它；`_as_int(None)→0` 会把 334 MB 时代的历史读成「retention 从未丢行」，
    与 #262「把代码搬出口径」同一族——证据缺失必须显式可见，否则结论是反的。
    """
    raw = payload.get("dropped_rows")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _bucket(rows: list, key: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        # 旧 schema 的行没有 direction 字段 ⇒ 归入 unspecified，而不是伪装成某个值
        label = "unspecified" if row.get(key) is None else str(row[key])
        out[label] = out.get(label, 0) + 1
    return out


def _classify_outcome(outcome: str) -> str:
    """回执字面量 → `reached` / `not_reached`；未知值按 not_reached（不默认乐观）。"""
    if outcome in REACHED_OUTCOMES:
        return "reached"
    for prefix in NOT_REACHED_OUTCOMES_PREFIXES:
        if outcome == prefix or outcome.startswith(prefix + ":"):
            return "not_reached"
    return "not_reached"


def _read_json_file(path: Optional[str], now: datetime) -> Dict[str, Any]:
    """读一份 JSON 快照，并把「读到什么」如实写进 meta，不做任何兜底美化。

    #264：`meta["path"]` 落的是绝对化后的路径（也是实际 open 的目标），证据面与缺口文案
    同源，调用方无需知道看板 CWD 就能复核。
    """
    resolved = _abs_path(path)
    meta: Dict[str, Any] = {
        "path": resolved,
        "status": "missing",
        "size_bytes": 0,
        "mtime": None,
        "age_seconds": None,
        "error": None,
        "payload": None,
    }
    if not resolved:
        meta["error"] = "ValueError: 未提供路径（非文件库部署时属正常）"
        return meta
    try:
        if not os.path.exists(resolved):
            return meta
        stat = os.stat(resolved)
        mtime = datetime.fromtimestamp(stat.st_mtime)
        meta.update(
            size_bytes=stat.st_size,
            mtime=mtime.isoformat(timespec="seconds"),
            age_seconds=round((now - mtime).total_seconds(), 1),
        )
        with open(resolved, encoding="utf-8") as fh:
            payload = json.load(fh)
        if not isinstance(payload, dict):
            meta["status"] = "parse_error"
            meta["error"] = f"TypeError: 顶层不是 dict，而是 {type(payload).__name__}"
            return meta
        meta["status"] = "ok"
        meta["payload"] = payload
        return meta
    except Exception as exc:  # noqa: BLE001 - 诊断口必须把异常类型如实报出（#63/#157 同一课）
        meta["status"] = "parse_error"
        meta["error"] = f"{type(exc).__name__}: {exc}"
        return meta


def _summarize_ledger(meta: Dict[str, Any], tail: int) -> Dict[str, Any]:
    summary: Dict[str, Any] = {
        "path": meta.get("path"),
        "status": meta["status"],
        "error": meta.get("error"),
        "size_bytes": meta.get("size_bytes", 0),
        "mtime": meta.get("mtime"),
        "age_seconds": meta.get("age_seconds"),
        # 账本只在调参事件时重写 ⇒ 年龄不是存活判据，显式 None 防止误读
        "stale": None,
        "written_at": None,
        "retention": None,
        # #263：没读到键＝不可读，不是「没丢行」（缺文件时同样不可读）
        "dropped_rows": None,
        "rows": 0,
        "chain_gap_rows": 0,
        "clean": 0,
        "by_source": {},
        "by_direction": {},
        "by_param": {},
        "by_status": {},
        "runtime": {
            "with_receipt": 0,
            "without_receipt": 0,
            "coverage_pct": None,
            "reached": 0,
            "not_reached": 0,
            "outcomes": {},
        },
        "last_rows": [],
    }
    if meta["status"] != "ok":
        return summary

    payload = meta["payload"]
    rows = [r for r in (payload.get("ledger") or []) if isinstance(r, dict)]
    outcomes: Dict[str, int] = {}
    with_receipt = reached = not_reached = 0
    for row in rows:
        receipt = row.get("runtime")
        if isinstance(receipt, dict) and receipt.get("outcome") is not None:
            with_receipt += 1
            outcome = str(receipt["outcome"])
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
            if _classify_outcome(outcome) == "reached":
                reached += 1
            else:
                not_reached += 1
    summary.update(
        written_at=payload.get("written_at"),
        retention=payload.get("retention"),
        dropped_rows=_dropped_rows(payload),
        rows=len(rows),
        chain_gap_rows=sum(1 for row in rows if row.get("chain_gap")),
        clean=sum(1 for row in rows if not row.get("chain_gap")),
        by_source=_bucket(rows, "source"),
        by_direction=_bucket(rows, "direction"),
        by_param=_bucket(rows, "param"),
        by_status=_bucket(rows, "status"),
        runtime={
            "with_receipt": with_receipt,
            "without_receipt": len(rows) - with_receipt,
            "coverage_pct": round(100.0 * with_receipt / len(rows), 1) if rows else None,
            "reached": reached,
            "not_reached": not_reached,
            "outcomes": outcomes,
        },
        last_rows=rows[-tail:],
    )
    return summary


def _decision_entries(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """快照里真正的「决策条目」＝非下划线标记键 → dict 值；标量自证一律不算。

    两条守卫各有其害：只滤 `_*` 前缀会把 `pid`/`note` 这类标量自证数进来（若哪天有人按
    标量记账），只滤非 dict 会把 `_audit` 这类标记字典当成决策。缺一条＝证据面虚高。
    """
    return {
        key: value
        for key, value in snapshot.items()
        if not str(key).startswith(_SNAPSHOT_META_PREFIX) and isinstance(value, dict)
    }


def _summarize_threshold(meta: Dict[str, Any]) -> Dict[str, Any]:
    """阈值放松决策快照：四种磁盘形态必须彼此可区分（否则症状会伪装成健康）。"""
    out: Dict[str, Any] = {
        "status": "file_missing",
        "path": meta.get("path"),
        "error": meta.get("error"),
        "snapshot": {},
        "decisions": {},
        "stats": {},
        "snapshot_nonempty": False,
    }
    if meta["status"] == "missing":
        return out
    if meta["status"] != "ok":
        out["status"] = "parse_error"
        return out

    payload = meta["payload"]
    snapshot = payload.get("signal_threshold_adaptation")
    stats = payload.get("signal_threshold_adaptation_stats")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    decisions = _decision_entries(snapshot)

    out["snapshot"] = snapshot
    out["decisions"] = decisions
    out["snapshot_nonempty"] = bool(decisions)

    if not isinstance(stats, dict):
        # 改前实盘形状：文件在写、字段根本没有 ⇒ 写入方没装载 r68，而不是「评估了 0 次」
        out["status"] = "writer_not_loaded"
        out["stats"] = {}
        return out

    out["stats"] = stats
    if snapshot.get("_state") == "never_evaluated" or _as_int(stats.get("evaluated")) == 0:
        out["status"] = "never_evaluated"
    elif not decisions:
        out["status"] = "evaluated_but_snapshot_empty"
    else:
        out["status"] = "evaluated"
    return out


def _summarize_utilization_loop(meta: Dict[str, Any]) -> Dict[str, Any]:
    """利用率状态文件的年龄＝自适应循环的存活证据（每 30 s 必然重写一次）。"""
    age = meta.get("age_seconds")
    stale: Optional[bool]
    if not isinstance(age, (int, float)):
        stale = None
    else:
        stale = age > UTILIZATION_STALE_AFTER_SECONDS
    return {
        "status": meta["status"],
        "path": meta.get("path"),
        "age_seconds": age,
        "cycle_seconds_expected": UTILIZATION_CYCLE_SECONDS,
        "stale": stale,
    }


def _summarize_in_process(
    in_process_status: Optional[Dict[str, Any]], disk_rows: int
) -> Dict[str, Any]:
    """消费 #251 的 `get_tuning_status()`，并与磁盘账本逐行数对账。"""
    if not isinstance(in_process_status, dict):
        return {
            "available": False,
            "note": "无进程内 scheduler（生产＝引擎写盘、看板独立进程读盘，属常态）",
            "closure": {},
            "rows_delta": None,
            "match": None,
        }
    closure = in_process_status.get("closure") or {}
    closure = closure if isinstance(closure, dict) else {}
    rows_delta = _as_int(closure.get("rows")) - disk_rows
    return {
        "available": True,
        "closure": closure,
        "cooldown_keys": sorted((in_process_status.get("cooldown") or {}).keys()),
        "ledger_tail_rows": len(in_process_status.get("ledger") or []),
        "rows_delta": rows_delta,
        "match": rows_delta == 0,
        "note": "内存态与磁盘账本按行数比对（delta≠0 ⇒ 有写入未落盘或落盘失败）",
    }


def _threshold_reconcile(threshold: Dict[str, Any]) -> Optional[bool]:
    stats = threshold.get("stats") or {}
    if threshold["status"] in ("file_missing", "parse_error", "writer_not_loaded"):
        return None
    return _as_int(stats.get("evaluated")) == (
        _as_int(stats.get("allowed")) + _as_int(stats.get("blocked"))
    )


def _ledger_gaps(ledger: Dict[str, Any],
              threshold: Optional[Dict[str, Any]] = None) -> list:
    """账本侧缺口。

    `threshold` 是同一页的阈值放松快照：written_at/覆盖率只能证明"有没有新写入"，
    有没有装载必须由 stats（evaluated、pid）说话，否则就会把已装载读成未生效（#290）。
    """
    threshold = threshold or {}
    gaps = []
    if ledger["status"] == "missing":
        return [f"调参账本文件不存在: {ledger['path']}（无写入方或被删除）"]
    if ledger["status"] == "parse_error":
        return [f"调参账本读取失败: {ledger['error']}"]

    runtime = ledger["runtime"]
    if ledger["chain_gap_rows"]:
        gaps.append(
            f"账本 {ledger['rows']} 行中 {ledger['chain_gap_rows']} 行带 chain_gap（链条断裂）"
            f"⇒ 存在未记账的写主，见 #257/#259"
        )
    if ledger["rows"] and runtime["coverage_pct"] == 0:
        # #290 同形：账本里 0 覆盖率的行绝大多数是 #252 装载之前的历史行，
        # "覆盖率 0%" 只能说"没有新写入的行"，不能说"码没生效"。
        gaps.append(
            f"#252 runtime 回执覆盖率 0.0%（0/{ledger['rows']} 行）"
            f"⇒ 本次读数里没有带回执的新行；装载与否须看 stats/进程内指纹，"
            f"账本 mtime={ledger['mtime']}（历史行无回执属常态）"
        )
    elif ledger["rows"] and (runtime["coverage_pct"] or 0) < 100:
        gaps.append(
            f"runtime 回执覆盖率 {runtime['coverage_pct']}%"
            f"（{runtime['without_receipt']}/{ledger['rows']} 行缺回执）"
        )
    if runtime["not_reached"]:
        gaps.append(
            f"下发未到达运行实例 {runtime['not_reached']} 行：{runtime['outcomes']}"
            f"（no_hot_update_api/key_ignored 属运营者决策，见日报 §八十八）"
        )
    if ledger["dropped_rows"] is None:
        # #263：旧 schema（或读不到）必须显式说「不可读」，否则 0 会被当成「retention 没丢过行」
        gaps.append(
            f"账本无 dropped_rows 字段（旧 schema）⇒ retention 丢弃量不可读，"
            f"磁盘上无法证明「0 丢行」（保留 {ledger['retention']} 行，#263）"
        )
    elif ledger["dropped_rows"]:
        gaps.append(
            f"retention 滚动丢弃 dropped_rows={ledger['dropped_rows']}"
            f"（保留 {ledger['retention']} 行）⇒ 行数少不等于写入少"
        )
    if ledger["rows"] and ledger["written_at"] is None:
        # #290：`written_at` 只有阈值**写入**时才会刷新，全被不可放松门拦住时它必然为空。
        # 旧结论只看"缺字段"就宣判「落盘方早于 #251」，把已装载读成了没生效——
        # 装载证据在 threshold.stats（evaluated>0 + pid），写入证据才在 written_at，两者不能互推。
        stats = threshold.get("stats") or {} if isinstance(threshold, dict) else {}
        evaluated = _as_int(stats.get("evaluated"))
        allowed = _as_int(stats.get("allowed"))
        if allowed > 0:
            gaps.append(
                f"账本缺少 written_at 字段，但同页 stats.allowed={allowed} ⇒ "
                "确有阈值写入却没落痕，落盘方可能早于 #251（改的码还没生效）"
            )
        elif evaluated > 0:
            gaps.append(
                f"账本 {ledger['rows']} 行是历史遗留，written_at 为空＝本次启动以来"
                f" evaluated={evaluated}/allowed=0，一次阈值写入都没发生，"
                "不能据此判定 #251 未装载（装载看 stats.pid/first_evaluated_at，#290）"
            )
        else:
            gaps.append(
                "账本缺少 written_at 字段且 stats 不可读 ⇒ 写入面与装载面都无证据（#290）"
            )
    return gaps


def _threshold_gaps(threshold: Dict[str, Any]) -> list:
    if threshold["status"] == "file_missing":
        return [f"资金利用率状态文件不存在: {threshold['path']}"]
    if threshold["status"] == "parse_error":
        return [f"资金利用率状态读取失败: {threshold['error']}"]
    if threshold["status"] == "writer_not_loaded":
        return ["state 文件无 signal_threshold_adaptation_stats 字段 ⇒ 写入方未装载 #252"]

    gaps = []
    stats = threshold["stats"]
    evaluated = _as_int(stats.get("evaluated"))
    allowed = _as_int(stats.get("allowed"))
    blocked = _as_int(stats.get("blocked"))
    if evaluated != allowed + blocked:
        gaps.append(
            f"阈值放松计数不闭合：evaluated={evaluated} ≠ allowed+blocked={allowed + blocked}"
        )
    if evaluated and not threshold["snapshot_nonempty"]:
        gaps.append(
            f"evaluated={evaluated} 但决策快照为空 ⇒ 决策被 30 s 周期重建抹掉"
            f"（#252 的原始症状复发）"
        )
    return gaps


def _verdict(
    ledger: Dict[str, Any],
    threshold: Dict[str, Any],
    loop: Dict[str, Any],
    in_process: Dict[str, Any],
    pause: Optional[Dict[str, Any]] = None,
    sizing: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    gaps = (
        _ledger_gaps(ledger, threshold)
        + _threshold_gaps(threshold)
        + list((pause or {}).get("gaps") or [])
        + list((sizing or {}).get("gaps") or [])
    )

    if loop["stale"] is True:
        gaps.append(
            f"利用率状态文件 {loop['age_seconds']}s 未更新（周期 {loop['cycle_seconds_expected']}s）"
            f"⇒ 自适应循环停摆或引擎未运行"
        )
    if in_process["available"] and in_process["match"] is False:
        gaps.append(
            f"内存账本与磁盘差 {in_process['rows_delta']} 行"
            f"（delta={in_process['rows_delta']}）⇒ 有写入尚未落盘或落盘失败"
        )

    evidence_empty = (
        ledger["status"] == "missing" and threshold["status"] == "file_missing"
    )
    return {
        "evidence_empty": evidence_empty,
        "ledger_present": ledger["status"] == "ok",
        "threshold_snapshot_visible": threshold["status"] in ("evaluated", "never_evaluated"),
        "dispatch_receipt_coverage_pct": ledger["runtime"]["coverage_pct"],
        "threshold_counts_reconcile": _threshold_reconcile(threshold),
        "loop_stale": loop["stale"],
        "gaps": gaps,
        "headline": (
            "无证据（两份快照都读不到）"
            if evidence_empty
            else f"缺口 {len(gaps)} 项；账本 {ledger['rows']} 行/断裂 {ledger['chain_gap_rows']} 行；"
                 f"阈值放松 {threshold['status']}"
        ),
    }


def _read_json_any(path: Optional[str], now: datetime, tail_rows: int = 3) -> Dict[str, Any]:
    """读一份 JSON，dict/list 都接受（list 只留尾部 `tail_rows` 行）。

    `intervention_history.json` 顶层是 list，`_read_json_file` 会把它判成 parse_error，
    这里单独支持，避免把"格式不同"读成"读不到"（#245 假缺席同一课）。
    """
    resolved = _abs_path(path)
    meta: Dict[str, Any] = {
        "path": resolved, "status": "missing", "size_bytes": 0, "mtime": None,
        "age_seconds": None, "error": None, "payload": None, "rows_total": None,
    }
    if not resolved:
        meta["error"] = "ValueError: 未提供路径（非文件库部署时属正常）"
        return meta
    try:
        if not os.path.exists(resolved):
            return meta
        stat = os.stat(resolved)
        mtime = datetime.fromtimestamp(stat.st_mtime)
        meta.update(
            size_bytes=stat.st_size,
            mtime=mtime.isoformat(timespec="seconds"),
            age_seconds=round((now - mtime).total_seconds(), 1),
        )
        with open(resolved, encoding="utf-8") as fh:
            payload = json.load(fh)
        if isinstance(payload, list):
            meta["rows_total"] = len(payload)
            meta["payload"] = payload[-max(1, _as_int(tail_rows, 3)):]
        else:
            meta["payload"] = payload
        meta["status"] = "ok"
        return meta
    except Exception as exc:  # noqa: BLE001 - 诊断口必须把异常类型如实报出
        meta["status"] = "parse_error"
        meta["error"] = f"{type(exc).__name__}: {exc}"
        return meta


def _history_tail(payload: Any, tail: int) -> list:
    """末 N 条 global_pause 下发记录，只留判据面要的键。

    原始行带整段 reason 文本；诊断口把 100 行全量回传会变成负载而不是证据（#245 同族）。
    """
    rows = [r for r in (payload or []) if isinstance(r, dict)]
    out = []
    for row in rows[-max(1, _as_int(tail, 10)):]:
        crit = row.get("criterion") if isinstance(row.get("criterion"), dict) else {}
        out.append({
            "timestamp": row.get("timestamp"),
            "action": row.get("action"),
            "criterion_present": bool(row.get("criterion")),
            "value": crit.get("value"),
            "numerator": crit.get("numerator"),
            "denominator": crit.get("denominator"),
            "risk_status_age_seconds": crit.get("risk_status_age_seconds"),
            "dispatched_by": crit.get("dispatched_by"),
        })
    return out


def _summarize_sizing_config(state_meta: Dict[str, Any]) -> Dict[str, Any]:
    """#284：把「regime 放大到底开没开」变成磁盘事实，而不是只能读代码的证明。

    第70轮 #267 把 `kelly_allow_regime_amplify` 默认改成 False，但 `get_config_summary()`
    在生产里 0 个消费方（#258 同形）⇒ 运营者无法复核。本函数只读引擎已经落盘的
    `capital_utilization_state.json#sizing_config`，并把「读不到」按形状分列：

    * `state_unreadable` —— 快照本身 missing/parse_error（先修那个）
    * `field_absent`     —— 快照在、块不在 ⇒ #284 的落盘方未装载（不能推断放大状态）
    * `shape:*`          —— 引擎侧三种诚实形状原样透出（sizer_not_wired/summary_error/…）
    * `ok`               —— 读到了实例上的生效值
    """
    section: Dict[str, Any] = {
        "path": state_meta.get("path"),
        "state_status": state_meta.get("status"),
        "status": "state_unreadable",
        "field_present": False,
        "regime_amplify_allowed": None,
        "writer": None,
        "collected_at": None,
        "kelly": {},
        "risk_fraction": {},
        "gaps": [],
    }
    if state_meta.get("status") != "ok":
        section["gaps"].append(
            f"仓位生效口径不可读：capital_utilization_state.json {state_meta.get('status')}"
            f"（{state_meta.get('error') or section['path']}）"
        )
        return section

    block = (state_meta.get("payload") or {}).get("sizing_config")
    if not isinstance(block, dict):
        section["gaps"].append(
            "capital_utilization_state.json 无 sizing_config 块 ⇒ #284 落盘方未装载，"
            "「kelly_allow_regime_amplify=False」在看板/审计口上仍然读不到（#258 同形）"
        )
        return section

    section["field_present"] = True
    shape = str(block.get("shape"))
    section["status"] = shape
    section["writer"] = block.get("writer")
    section["collected_at"] = block.get("collected_at")
    section["kelly"] = block.get("kelly") or {}
    section["risk_fraction"] = block.get("risk_fraction") or {}
    amplify = block.get("regime_amplify_allowed")
    section["regime_amplify_allowed"] = amplify
    if shape != "ok":
        section["gaps"].append(
            f"sizing_config.shape={shape}（{block.get('error') or '见块内字段'}）"
            "⇒ 仓位生效口径读不到，放大开关状态不可判"
        )
    elif amplify is None:
        section["gaps"].append(
            "sizing_config.shape=ok 但 regime_amplify_allowed 为 None ⇒ #267 的键名"
            "（`kelly.regime_amplify_allowed`）与读取口径不一致，需核对 get_kelly_summary"
        )
    else:
        section["amplify_readable"] = True
        section["effective_semantics"] = (
            "禁用：regime 乘数被钳在 unknown 基线之下，Kelly 只可能缩小"
            if amplify is False
            else "允许：regime 乘数可把 Kelly 抬到 unknown 基线之上（进攻性放大）"
        )
    return section


_PAUSE_STATUS_KEYS = (
    "effective_peak", "peak_equity", "initial_capital", "current_equity",
    "current_drawdown", "is_paused", "pause_reason", "pause_time", "last_update",
)


def _criterion_absence_reading(writer_field_present):
    """#322：「暂停末行没有 criterion 块」这一事实能推出什么，按 writer 证据分三态。

    `criterion` 只由**引擎自暂停**路径产生（`eval/alert_evaluator.py:415-422` 组装、`:435` 落
    signal、`:456` 落 history）。运营者/手动 REST 出口（`dashboard/intervention_routes.py`）与
    装载前的历史行都天然不带它 ⇒ 缺席有两组成因与装载状态无关。与 #284/#252 的区别就在这儿：
    那两处的「块缺席」**就是**落盘方的证据，本处的缺席不是。
    """
    if writer_field_present is True:
        return "not_a_load_signal"
    if writer_field_present is False:
        return "load_signal_agrees"
    return "not_judgeable"


def _summarize_pause_criterion(
    status_meta: Dict[str, Any],
    signal_meta: Dict[str, Any],
    history_meta: Dict[str, Any],
    tail: int = 10,
    *,
    requested: bool = True,
) -> Dict[str, Any]:
    """#298：「这次暂停是谁、按哪个分子/分母、多新的数据算出来的」必须是磁盘上可读的事实。

    11-24 10:24:29 实盘：`drawdown_pct=0.7007` 触发 global_pause，而同一时刻
    `risk_status.json` 唯一可读的 `current_drawdown` 是 0.0015——差 450 倍。事后只能靠
    `(100.0−29.93)/100.0` 反推才知道分母被单测 fixture 顶掉了（#301）。本函数只做读与
    重算，不改任何值、不下发任何动作。
    """
    if not requested:
        # 调用方没给暂停证据路径＝没问这件事，不得把「没问」报成「判据不可读」（#263 同族：
        # 缺失与 0 是两回事，未请求与读不到也是两回事）。
        return {
            "requested": False, "gaps": [],
            "risk_status": {"path": None, "status": "not_requested", "fields": {}},
            "dispatch": {"signal": {"path": None}, "history": {"path": None, "last_rows": []},
                         "source": None, "criterion": None, "criterion_absence_reading": None,
                         "selected_row": None},
        }
    section: Dict[str, Any] = {
        "requested": True,
        "risk_status": {
            "path": status_meta.get("path"), "status": status_meta["status"],
            "error": status_meta.get("error"), "age_seconds": status_meta.get("age_seconds"),
            "fields": {}, "writer": None, "writer_field_present": None,
            "denominators": {}, "recomputed_drawdown": None,
        },
        "dispatch": {
            "signal": {"path": signal_meta.get("path"), "status": signal_meta["status"],
                       "error": signal_meta.get("error"), "payload": None},
            "history": {"path": history_meta.get("path"), "status": history_meta["status"],
                        "error": history_meta.get("error"), "rows_total": history_meta.get("rows_total"),
                        "last_rows": []},
            "source": None, "criterion": None, "criterion_field_present": None,
            "criterion_absence_reading": None, "selected_row": None,
        },
        "gaps": [],
    }
    gaps = section["gaps"]

    if status_meta["status"] != "ok":
        gaps.append(
            f"回撤判据不可读：risk_status.json {status_meta['status']}"
            f"（{status_meta.get('error') or status_meta.get('path')}）"
        )
    else:
        fields = status_meta["payload"] or {}
        snapshot = {k: fields.get(k) for k in _PAUSE_STATUS_KEYS}
        section["risk_status"]["fields"] = snapshot
        writer = fields.get("writer")
        section["risk_status"]["writer_field_present"] = isinstance(writer, dict)
        section["risk_status"]["writer"] = writer if isinstance(writer, dict) else None
        section["risk_status"]["denominators"] = {
            "effective_peak": fields.get("effective_peak"),
            "peak_equity": fields.get("peak_equity"),
            "initial_capital": fields.get("initial_capital"),
        }
        peak = _as_float(fields.get("effective_peak"))
        equity = _as_float(fields.get("current_equity"))
        if peak and peak > 0 and equity is not None:
            section["risk_status"]["recomputed_drawdown"] = round((peak - equity) / peak, 6)
        if not section["risk_status"]["writer_field_present"]:
            gaps.append(
                "risk_status.json 无 writer 块 ⇒ #298/#288 落盘方未装载，"
                "这份分母无法归主（引擎与看板互为写主时只能反推，见 #282）"
            )

    payload = section["dispatch"]
    if signal_meta["status"] == "ok" and isinstance(signal_meta.get("payload"), dict):
        payload["source"] = "intervention_signal.json（待引擎消费，消费即删）"
        row = signal_meta["payload"]
        payload["signal"]["payload"] = row
    elif history_meta["status"] == "ok" and isinstance(history_meta.get("payload"), list) \
            and history_meta["payload"]:
        payload["source"] = "intervention_history.json 末行（信号文件已被消费删除，属常态）"
        row = history_meta["payload"][-1] if isinstance(history_meta["payload"][-1], dict) else {}
        payload["history"]["last_rows"] = _history_tail(history_meta.get("payload"), tail)
    else:
        row = {}
        payload["source"] = (
            "never_dispatched"
            if history_meta["status"] == "missing"
            else "history_unreadable"
        )
    if history_meta["status"] == "ok":
        payload["history"]["last_rows"] = _history_tail(history_meta.get("payload"), tail)
    # #322：行取自哪个文件由 source 说，signal.payload 只放信号文件自己的读数——把 history 末行
    # 写进 signal 槽会让同一份证据里两个字段互相矛盾（r76 实盘 status="missing" 却带 payload）。
    payload["selected_row"] = row or None

    if row:
        criterion = row.get("criterion")
        payload["criterion_field_present"] = isinstance(criterion, dict)
        payload["criterion"] = criterion if isinstance(criterion, dict) else None
        if not payload["criterion_field_present"]:
            reading = _criterion_absence_reading(section["risk_status"]["writer_field_present"])
            payload["criterion_absence_reading"] = reading
            reason_text = row.get("reason")
            if reading == "not_a_load_signal":
                gaps.append(
                    f"暂停末行只带了 reason（{reason_text}），没有 criterion 块；同一次读数的 "
                    "risk_status.writer 在 ⇒ #298 已装载，本条不是装载判据——criterion 只由引擎"
                    "自暂停路径产生（eval/alert_evaluator.py:415-422），运营者/手动出口与装载前的"
                    "历史行天然不带它（#322）"
                )
            elif reading == "load_signal_agrees":
                gaps.append(
                    f"暂停末行只带了 reason（{reason_text}），没有 criterion 块，且 risk_status.json "
                    "无 writer 块 ⇒ 两个 #298/#288 装载信号同向缺席，据此推断未装载（仍是推断，"
                    "正证见路由存在性/落盘指纹，#322/#290）"
                )
            else:
                gaps.append(
                    f"暂停末行只带了 reason（{reason_text}），没有 criterion 块；而本次 "
                    f"risk_status.json 读不到（{status_meta['status']}）⇒ 装载与本行来源都未测，"
                    "两个问题都不能作答（#322/#284 同族：读不到≠判据）"
                )
        elif isinstance(criterion, dict):
            dispatch_value = _as_float(criterion.get("value"))
            recomputed = section["risk_status"]["recomputed_drawdown"]
            if dispatch_value is not None and recomputed is not None and recomputed > 0:
                ratio = round(dispatch_value / recomputed, 2)
                payload["criterion"]["dispatch_over_risk_status_ratio"] = ratio
                if ratio >= 10 or ratio <= 0.1:
                    gaps.append(
                        f"暂停判据跨进程不一致：下发 value={dispatch_value} 是磁盘重算值"
                        f"{recomputed} 的 {ratio}×（分子来自看板快照、分母来自风控文件，"
                        "两个进程各算各的 ⇒ 读任何一侧都会错，见 #298/#301）"
                    )
    return section


def _evidence_paths(ledger, threshold, pause) -> Dict[str, Any]:
    """只列「实际被读过」的证据路径——未请求的段不得占位成 None（#264 的绝对路径契约）。"""
    out = {"ledger": ledger["path"], "state": threshold["path"]}
    if pause.get("requested", True):
        out["risk_status"] = pause["risk_status"]["path"]
        out["intervention_signal"] = pause["dispatch"]["signal"]["path"]
        out["intervention_history"] = pause["dispatch"]["history"]["path"]
    return out


def collect_adaptive_audit(
    *,
    ledger_path: Optional[str],
    state_path: Optional[str],
    in_process_status: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    tail: int = 10,
    risk_status_path: Optional[str] = None,
    intervention_signal_path: Optional[str] = None,
    intervention_history_path: Optional[str] = None,
) -> Dict[str, Any]:
    """聚合一份调参闭环审计证据（**纯只读**：不写文件、不改配置、不动阈值）。"""
    moment = now or datetime.now()
    ledger = _summarize_ledger(_read_json_file(ledger_path, moment), max(1, _as_int(tail, 10)))
    # 同一份 state 文件只读一次：阈值快照与循环存活证据必须来自同一次磁盘读数
    state_meta = _read_json_file(state_path, moment)
    threshold = _summarize_threshold(state_meta)
    loop = _summarize_utilization_loop(state_meta)
    in_process = _summarize_in_process(in_process_status, ledger["rows"])
    sizing = _summarize_sizing_config(state_meta)
    pause_requested = bool(risk_status_path or intervention_signal_path
                           or intervention_history_path)
    pause = _summarize_pause_criterion(
        _read_json_file(risk_status_path, moment),
        _read_json_any(intervention_signal_path, moment),
        _read_json_any(intervention_history_path, moment),
        tail=tail,
        requested=pause_requested,
    )

    return {
        "generated_at": moment.isoformat(timespec="seconds"),
        "pid": os.getpid(),
        # #264：报的是「实际 open 的绝对路径」，而不是调用方传进来的相对量
        "evidence_paths": _evidence_paths(ledger, threshold, pause),
        "ledger": ledger,
        "threshold_adaptation": threshold,
        "utilization_loop": loop,
        "in_process": in_process,
        "pause_criterion": pause,
        "sizing_config": sizing,
        "verdict": _verdict(ledger, threshold, loop, in_process, pause, sizing),
    }
