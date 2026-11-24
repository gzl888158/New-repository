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


def _ledger_gaps(ledger: Dict[str, Any]) -> list:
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
        gaps.append(
            f"#252 runtime 回执覆盖率 0.0%（0/{ledger['rows']} 行）"
            f"⇒ #252 未激活，或写点绕开了权威设值口"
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
        gaps.append("账本缺少 written_at 字段 ⇒ 落盘方早于 #251（改的码还没生效）")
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
) -> Dict[str, Any]:
    gaps = _ledger_gaps(ledger) + _threshold_gaps(threshold)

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


def collect_adaptive_audit(
    *,
    ledger_path: Optional[str],
    state_path: Optional[str],
    in_process_status: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    tail: int = 10,
) -> Dict[str, Any]:
    """聚合一份调参闭环审计证据（**纯只读**：不写文件、不改配置、不动阈值）。"""
    moment = now or datetime.now()
    ledger = _summarize_ledger(_read_json_file(ledger_path, moment), max(1, _as_int(tail, 10)))
    # 同一份 state 文件只读一次：阈值快照与循环存活证据必须来自同一次磁盘读数
    state_meta = _read_json_file(state_path, moment)
    threshold = _summarize_threshold(state_meta)
    loop = _summarize_utilization_loop(state_meta)
    in_process = _summarize_in_process(in_process_status, ledger["rows"])

    return {
        "generated_at": moment.isoformat(timespec="seconds"),
        "pid": os.getpid(),
        # #264：报的是「实际 open 的绝对路径」，而不是调用方传进来的相对量
        "evidence_paths": {"ledger": ledger["path"], "state": threshold["path"]},
        "ledger": ledger,
        "threshold_adaptation": threshold,
        "utilization_loop": loop,
        "in_process": in_process,
        "verdict": _verdict(ledger, threshold, loop, in_process),
    }
