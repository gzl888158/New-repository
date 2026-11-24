# -*- coding: utf-8 -*-
"""仲裁融合面只读审计（#272）——把「regime 冲突到底多频繁、谁被折叠了」变成磁盘事实。

= 为什么本轮动这块 =
第70轮取证：`services/regime_arbiter.py::get_conflict_stats/get_arbiter_history` 在生产里
**0 个消费方**（#272），于是「六因子融合 vs 主流引擎谁赢了」这类问题只能靠扫 335 MB 的
`conflicts.jsonl` 考古。更糟的是重启会清零进程内计数，11-24 观察窗里冲突率只能从行里的
分母（#270）现算。本模块把这套现算固化成一个可单测的只读函数。

= 生产拓扑决定实现形状 =
引擎写盘、看板独立进程读盘（#282/#301 反复实证）。所以**磁盘是主证据**，进程内 stats
只是内嵌部署时的补充；两者都读不到时必须说「无证据」，不得把「读不到」折成 0 冲突
（#245/#263 假缺席同一课）。

= 只读契约 =
零 `atomic_write_json` / 零 `open(..., "w")` / 零 `os.replace` / 零动单：审计口一旦写盘
就成了新的未记账写入者（#251/#259 的教训）。轮转后的 `.1..N` 也会被扫（#238：只扫明文
窗谓词会静默漏读整段），但只扫尾部字节，不把 335 MB 读进内存。
"""
from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_TAIL_BYTES = 4_000_000
DEFAULT_WINDOW_SECONDS = 3600
# arbiter 的 `repeat_suppress_seconds` 默认值（#271）；行里没带这个字段时按它判，
# 并在 suppress_source 里如实标 "default"——不得把"未知"折成"没有抑制窗"。
DEFAULT_SUPPRESS_SECONDS = 60.0


def authoritative_conflict_log(cfg: Optional[Dict[str, Any]]) -> Optional[str]:
    """用调用方给的 config 现算权威冲突账本路径（#269/#272）。

    放在 core 而不是 dashboard：架构门禁的包级口径里 `core→services` 是既有边，
    `dashboard→services` 不是——为一条路径解析给看板新开一条依赖方向，等于把
    #293 登记过的耦合再扩一次。`services` 侧走惰性导入，本模块被非看板进程导入时
    不因此拉起仲裁器。
    """
    try:
        from services.regime_arbiter import RegimeArbiter

        return _abs_path(RegimeArbiter._resolve_conflict_log(dict(cfg or {})))
    except Exception:  # noqa: BLE001 - 解析器不可用＝退回磁盘推断，不是诊断口的失败
        return None


def _abs_path(path: Optional[str]) -> Optional[str]:
    """证据路径一律绝对化（#264）——相对量换 CWD 就读到另一份文件。"""
    if not path:
        return None
    try:
        return os.path.abspath(str(path))
    except Exception:  # noqa: BLE001 - 路径推导失败只是无法自证，不得抛给调用方
        return str(path)


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out > 0 else default


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _tail_lines(path: str, max_bytes: int) -> Tuple[List[str], int, bool]:
    """只读文件尾部（倒序行），返回 (行, 读到的字节数, 是否被截断)。

    轮转后的 `.1` 才是"今天早些时候"（#269 首写即整份后移），所以这里读的是**当前明文**，
    并在 meta 里如实标 `truncated`——窗谓词覆盖不到的部分不得被读成"没有冲突"。
    """
    size = os.path.getsize(path)
    want = min(size, max(1024, _int(max_bytes, DEFAULT_TAIL_BYTES)))
    with open(path, "rb") as fh:
        fh.seek(size - want)
        chunk = fh.read(want)
    first_newline = chunk.find(b"\n")
    if first_newline >= 0 and size - want > 0:
        chunk = chunk[first_newline + 1:]  # 丢掉被切断的首行
    lines = [ln for ln in chunk.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    lines.reverse()
    return lines, want, size - want > 0


def _scan_rows(lines: List[str]) -> Tuple[List[Dict[str, Any]], int]:
    rows: List[Dict[str, Any]] = []
    unparseable = 0
    for raw in lines:
        try:
            row = json.loads(raw)
        except ValueError:
            unparseable += 1
            continue
        if isinstance(row, dict):
            rows.append(row)
        else:
            unparseable += 1
    return rows, unparseable


def _fold_key(row: Dict[str, Any]) -> Tuple:
    """与 arbiter 的折叠键同构（symbol×main×detector×strategy×resolved）——#287 的判据。"""
    return (
        row.get("symbol"), row.get("main_regime"), row.get("detector_regime"),
        row.get("strategy"), row.get("resolved"),
    )


def collect_arbiter_audit(
    *,
    conflict_log_path: Optional[str],
    now: Optional[datetime] = None,
    window_seconds: int = DEFAULT_WINDOW_SECONDS,
    tail_bytes: int = DEFAULT_TAIL_BYTES,
    in_process_stats: Optional[Dict[str, Any]] = None,
    in_process_history: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """聚合一份仲裁融合证据（**纯只读**）：窗内分布 + 自启动分母 + 折叠可证伪性。"""
    moment = now or datetime.now()
    resolved_path = _abs_path(conflict_log_path)
    log: Dict[str, Any] = {
        "path": resolved_path, "status": "missing", "size_bytes": 0, "mtime": None,
        "age_seconds": None, "rows_scanned": 0, "rows_unparseable": 0,
        "tail_bytes_read": 0, "tail_truncated": False, "error": None,
    }
    rows: List[Dict[str, Any]] = []
    if not resolved_path:
        log["error"] = "ValueError: 未提供 conflict log 路径"
    elif not os.path.exists(resolved_path):
        log["error"] = "文件不存在 ⇒ 本 boot 无冲突落盘，或 #269 的权威路径未装载"
    else:
        try:
            stat = os.stat(resolved_path)
            log.update(
                size_bytes=stat.st_size,
                mtime=datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
                age_seconds=round((moment - datetime.fromtimestamp(stat.st_mtime)).total_seconds(), 1),
            )
            lines, read_bytes, truncated = _tail_lines(resolved_path, tail_bytes)
            rows, unparseable = _scan_rows(lines)
            log.update(
                status="ok", rows_scanned=len(rows), rows_unparseable=unparseable,
                tail_bytes_read=read_bytes, tail_truncated=truncated,
            )
        except Exception as exc:  # noqa: BLE001 - 诊断口必须把异常类型如实报出（#63/#157）
            log["status"] = "parse_error"
            log["error"] = f"{type(exc).__name__}: {exc}"

    rotated = _sibling_rotations(resolved_path)
    seconds = _int(window_seconds, DEFAULT_WINDOW_SECONDS)
    in_window = _filter_window(rows, moment, seconds)
    window = _summarize_window(rows, in_window, seconds)
    boot = _summarize_boot(rows)
    denominator = _summarize_denominators(rows)
    in_process = _summarize_in_process(in_process_stats, boot)
    # 抑制窗以 arbiter 自己上报的 `repeat_suppress_seconds` 为准；行里没带（装载 #287 之前
    # 根本没有这个字段）才退回默认值，并在 suppress_source 里如实标出来。
    fold = _summarize_fold(rows, in_window, in_process.get("stats"))
    history = _summarize_history(
        in_process_history, seconds, moment, stats=in_process.get("stats")
    )

    gaps: List[str] = []
    if log["status"] != "ok":
        gaps.append(f"conflicts.jsonl {log['status']}（{log['error'] or log['path']}）")
    elif not rows:
        gaps.append(f"conflicts.jsonl 存在但尾部 {log['tail_bytes_read']} B 内无行 ⇒ 无窗内证据")
    else:
        if denominator["coverage_pct"] == 0:
            gaps.append(
                f"{log['rows_scanned']} 行全部缺少 arbitrations_total/conflicts_total"
                " ⇒ 落盘方早于 #270，冲突率的分母不在磁盘上"
            )
        elif denominator["coverage_pct"] < 100:
            gaps.append(
                f"分母覆盖率 {denominator['coverage_pct']}%（{denominator['rows_with']}/"
                f"{log['rows_scanned']} 行）⇒ 窗内混有 #270 之前的旧行，按行算率会偏"
            )
        if log["tail_truncated"]:
            gaps.append(
                f"只读了尾部 {log['tail_bytes_read']} B（文件 {log['size_bytes']} B）"
                "⇒ 窗外冲突不在本读数内，行数不是当日全量（#238）"
            )
        if window["symbol_none_pct"] is not None and window["symbol_none_pct"] >= 10.0:
            gaps.append(
                f"窗内 {window['symbol_none_pct']}% 的冲突行 symbol=None"
                " ⇒ 冲突无法归到具体标的，减仓/门控归因会落空（#269 归因面）"
            )
        if fold["max_repeat_in_suppress_window"] > 1:
            gaps.append(
                f"同一折叠键在 {fold['suppress_window_seconds']} s 抑制窗内落盘 "
                f"{fold['max_repeat_in_suppress_window']} 次（{fold['worst_repeat_key']}）"
                " ⇒ 同状态重复未被抑制，「每键每窗一条」未兑现（#271/#287）"
            )
        if fold["verdict"] == "single_slot_fold":
            gaps.append(
                f"窗内出现 {fold['distinct_keys_in_window']} 个不同折叠键，但最后一行只报 "
                f"fold_keys={fold['reported_fold_keys']} ⇒ 折叠表仍是单槽（#287）"
            )
        if fold["reported_fold_keys"] is None:
            gaps.append(
                "最新冲突行缺少 fold_keys ⇒ 落盘方早于 #287，折叠表规模不可读；"
                "本判定只依据行时间戳（按 key×ts 滑窗）"
            )
    if history["covers_window"] and history["ring_conflict_rate"] is not None:
        boot_rate = boot.get("conflict_rate_since_boot")
        if boot_rate is not None and abs(boot_rate - history["ring_conflict_rate"]) > 0.25:
            gaps.append(
                f"进程内环形冲突率 {history['ring_conflict_rate']}（含非冲突仲裁）与磁盘"
                f"自启动冲突率 {boot_rate} 相差 >0.25 ⇒ 两者不同源"
                "（另一 boot 的残留、或环形缓冲跨过了重启）"
            )
    if in_process["available"] and in_process["agreement"] is False:
        if (in_process["delta_conflicts"] or 0) < 0:
            gaps.append(
                f"磁盘 conflicts_total={boot['conflicts_total']} 大于进程内"
                f"{in_process['stats'].get('conflicts_total')} ⇒ 磁盘读的是另一个 boot 的残留"
            )
        else:
            gaps.append(
                f"进程内 conflicts_total={in_process['stats'].get('conflicts_total')} 比磁盘"
                f"{boot['conflicts_total']} 多 {in_process['delta_conflicts']}，其中待结转 "
                f"{in_process['pending_unemitted']} ⇒ 超出折叠待落盘部分的 "
                f"{in_process['excess_conflicts']} 条冲突没有落盘证据"
            )

    return {
        "generated_at": moment.isoformat(timespec="seconds"),
        "pid": os.getpid(),
        "source": _source(log, in_process),
        "evidence_paths": {"conflict_log": resolved_path, "rotated": rotated},
        "log": log,
        "window": window,
        "boot_since_disk": boot,
        "denominators": denominator,
        "fold": fold,
        "in_process_history": history,
        "in_process": in_process,
        "verdict": {
            "gaps": gaps,
            # 「无证据」＝既没读到行、也没有内存态；不等于「零冲突」（#245/#263 假缺席同一课）。
            "evidence_empty": not rows and not in_process["available"],
            "headline": (
                f"窗 {window['seconds']} s 内 {window['rows']} 行冲突；"
                f"自启动冲突率（磁盘）{boot['conflict_rate_since_boot']}"
            ),
        },
    }


def _sibling_rotations(path: Optional[str]) -> List[Dict[str, Any]]:
    """列出 `.1..N` 轮转副本的大小与 mtime——#269 首写即整份后移，不列出来就会被读成数据丢失。"""
    if not path:
        return []
    out = []
    for idx in range(1, 10):
        candidate = f"{path}.{idx}"
        if not os.path.exists(candidate):
            break
        try:
            stat = os.stat(candidate)
            out.append({
                "path": candidate, "size_bytes": stat.st_size,
                "mtime": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
            })
        except OSError:
            break
    return out


def _filter_window(rows: List[Dict[str, Any]], now: datetime, seconds: int) -> List[Dict[str, Any]]:
    out = []
    for row in rows:
        ts = _parse_ts(row.get("ts"))
        if ts is not None and (now - ts).total_seconds() <= seconds:
            out.append(row)
    return out


def _summarize_window(
    rows: List[Dict[str, Any]], in_window: List[Dict[str, Any]], seconds: int
) -> Dict[str, Any]:
    symbols = Counter(str(r.get("symbol")) for r in in_window)
    strategies = Counter(str(r.get("strategy")) for r in in_window)
    resolved = Counter(str(r.get("resolved")) for r in in_window)
    pairs = Counter(
        f"{r.get('main_regime')}→{r.get('detector_regime')}" for r in in_window
    )
    none_rows = sum(1 for r in in_window if r.get("symbol") in (None, "", "None"))
    return {
        "seconds": seconds,
        "rows": len(in_window),
        "rows_no_ts": sum(1 for r in rows if _parse_ts(r.get("ts")) is None),
        "symbols_distinct": len([s for s in symbols if s not in ("None", "")]),
        "symbol_none_rows": none_rows,
        "symbol_none_pct": round(none_rows * 100.0 / len(in_window), 1) if in_window else None,
        "top_symbols": symbols.most_common(8),
        "strategy_distribution": strategies.most_common(),
        "resolved_distribution": resolved.most_common(),
        "regime_pairs": pairs.most_common(8),
        "rows_outside_window": len(rows) - len(in_window) - sum(
            1 for r in rows if _parse_ts(r.get("ts")) is None
        ),
    }


def _summarize_boot(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """自启动累计分母随**最后一条冲突行**上报（#270）——磁盘上唯一能读的冲突率口径。"""
    carriers = [r for r in rows if "arbitrations_total" in r or "conflicts_total" in r]
    newest = carriers[0] if carriers else None
    arbitrations = _int((newest or {}).get("arbitrations_total"))
    conflicts = _int((newest or {}).get("conflicts_total"))
    return {
        "from_row": newest is not None,
        "row_ts": (newest or {}).get("ts"),
        "arbitrations_total": arbitrations or None,
        "conflicts_total": conflicts or None,
        "conflicts_logged": _int((newest or {}).get("conflicts_logged")) or None,
        "conflict_rate_since_boot": (
            round(conflicts / arbitrations, 4) if arbitrations and conflicts is not None else None
        ),
        "suppressed_repeats_last_row": (newest or {}).get("suppressed_repeats"),
    }


def _summarize_denominators(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    rows_with = sum(
        1 for r in rows if "arbitrations_total" in r and "conflicts_total" in r
    )
    return {
        "rows_total": len(rows),
        "rows_with": rows_with,
        "coverage_pct": round(rows_with * 100.0 / len(rows), 1) if rows else None,
    }


def _summarize_fold(
    rows: List[Dict[str, Any]],
    in_window: List[Dict[str, Any]],
    stats: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """折叠是否真在抑制同状态重复——判据**只依赖行时间戳**，不依赖 `fold_keys` 字段。

    `fold_keys`（#287 随行上报的折叠表规模）是佐证而非前提：装载 #287 之前磁盘上根本没有
    这个字段，若把判据绑在它上面，「抑制窗没命中」这条最该看见的事实就会读成"无证据"。
    """
    counts = Counter(_fold_key(r) for r in in_window)
    reported = None
    for row in rows:  # rows 是倒序，第一条带 fold_keys 的即最新
        if "fold_keys" in row:
            reported = _int(row.get("fold_keys"))
            break
    suppress = next(
        (r.get("repeat_suppress_seconds") for r in rows if r.get("repeat_suppress_seconds")),
        None,
    )
    if suppress is None:
        suppress = (stats or {}).get("repeat_suppress_seconds")
    suppress_seconds = _float(suppress, DEFAULT_SUPPRESS_SECONDS)
    repeat_key, repeat_count, repeat_span = _worst_key_repeat(in_window, suppress_seconds)
    distinct = len(counts)
    verdict = "no_rows"
    if in_window:
        if repeat_count > 1:
            verdict = "repeat_inside_suppress_window"
        elif reported is None:
            verdict = "fold_keys_field_absent"
        elif distinct > 1 and reported <= 1:
            verdict = "single_slot_fold"
        else:
            verdict = "per_key_fold_observed"
    return {
        "verdict": verdict,
        "distinct_keys_in_window": distinct,
        "max_repeat_in_window": counts.most_common(1)[0][1] if counts else 0,
        "max_repeat_in_suppress_window": repeat_count,
        "suppress_window_seconds": suppress_seconds,
        "suppress_source": (
            "row_field"
            if any(r.get("repeat_suppress_seconds") for r in rows)
            else ("in_process_stats" if (stats or {}).get("repeat_suppress_seconds") else "default")
        ),
        "worst_repeat_key": (
            None if repeat_key is None else _key_label(repeat_key, repeat_span)
        ),
        "reported_fold_keys": reported,
    }


def _key_label(key: Tuple, span: Optional[float]) -> str:
    symbol, main_regime, det_regime, strategy, resolved = key
    return (
        f"symbol={symbol} {main_regime}/{strategy}→det={det_regime}/"
        f"resolved={resolved} 跨度 {None if span is None else round(span, 1)} s"
    )


def _worst_key_repeat(
    in_window: List[Dict[str, Any]], suppress_seconds: float
) -> Tuple[Optional[Tuple], int, Optional[float]]:
    """滑窗求「同一折叠键在抑制窗内最多落盘几次」；返回 (键, 次数, 该段实际跨度)。"""
    stamps: Dict[Tuple, List[datetime]] = {}
    for row in in_window:
        ts = _parse_ts(row.get("ts"))
        if ts is not None:
            stamps.setdefault(_fold_key(row), []).append(ts)
    worst_key: Optional[Tuple] = None
    worst_count = 0
    worst_span: Optional[float] = None
    for key, moments in stamps.items():
        moments.sort()
        left = 0
        best = 1
        best_span = 0.0
        for right in range(len(moments)):
            while (moments[right] - moments[left]).total_seconds() > suppress_seconds:
                left += 1
            if right - left + 1 > best:
                best = right - left + 1
                best_span = (moments[right] - moments[left]).total_seconds()
        if best > worst_count:
            worst_key, worst_count, worst_span = key, best, best_span
    return worst_key, worst_count, worst_span


def _summarize_in_process(stats: Optional[Dict[str, Any]], boot: Dict[str, Any]) -> Dict[str, Any]:
    available = isinstance(stats, dict) and bool(stats)
    out: Dict[str, Any] = {
        "available": bool(available),
        "stats": stats if available else None,
        "note": None,
        "agreement": None,
        "delta_conflicts": None,
        "pending_unemitted": None,
        "excess_conflicts": None,
    }
    if not available:
        out["note"] = (
            "进程内 arbiter 不可用＝生产常态（引擎写盘、看板独立进程读盘），"
            "磁盘口径仍是完备答案"
        )
        return out
    live = _int(stats.get("conflicts_total"))
    disk = boot.get("conflicts_total")
    if disk is None:
        return out
    out["delta_conflicts"] = live - int(disk)
    # 磁盘的 conflicts_total 只在**发射时**随行结转（`_record`），所以同 boot 内
    # 「进程内比磁盘多」的正常滞后恰等于上次发射后折叠掉、还没随行的重复数
    # （`suppressed_repeats`，发射后清零）。把它当成 0 差会把每个抑制窗都报成丢数
    # ——#245/#266 同一课：判据里的「应为 0」必须真的是 0。
    if "suppressed_repeats" not in stats:
        out["agreement"] = None
        out["note"] = (
            "进程内 stats 缺少 suppressed_repeats ⇒ 无法把「磁盘计数落后」折算成待结转，"
            "本轮不下丢数结论（落盘方早于 #271）"
        )
        return out
    pending = _int(stats.get("suppressed_repeats"))
    out["pending_unemitted"] = pending
    out["excess_conflicts"] = out["delta_conflicts"] - pending
    out["agreement"] = out["excess_conflicts"] == 0
    if out["delta_conflicts"] < 0:
        out["note"] = (
            f"磁盘 conflicts_total={disk} 大于进程内 {live} ⇒ 磁盘读的是另一个 boot 的残留"
        )
    return out


def _summarize_history(
    history: Optional[List[Dict[str, Any]]],
    window_seconds: int,
    moment: datetime,
    *,
    stats: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """`get_arbiter_history()` 的环形缓冲（deque maxlen，默认 200）——唯一含**非冲突**仲裁的分母。

    磁盘上只有冲突行（#270 之后非冲突仲裁仍写 0 行），所以「conflict=False 恒 0」不能读成
    「没冲突」；环形口径才是同进程的分母。生产实态（看板独立进程）拿不到它，属常态。
    """
    rows = [r for r in (history or []) if isinstance(r, dict)]
    available = bool(rows)
    stamps = [ts for ts in (_parse_ts(r.get("ts")) for r in rows) if ts is not None]
    span = None
    if len(stamps) >= 2:
        stamps.sort()
        span = round((stamps[-1] - stamps[0]).total_seconds(), 1)
    ring_in_window = len(_filter_window(rows, moment, window_seconds)) if rows else None
    conflicts = sum(1 for r in rows if r.get("conflict"))
    stats = stats or {}
    return {
        "available": available,
        "rows": len(rows),
        "conflict_rows": conflicts,
        "non_conflict_rows": len(rows) - conflicts,
        "ring_conflict_rate": round(conflicts / len(rows), 4) if rows else None,
        "span_seconds": span,
        "ring_capacity": _int(stats.get("total_arbitrations")) if stats else None,
        "rows_in_window": ring_in_window,
        "window_seconds": window_seconds,
        "ring_reach_seconds": (
            round((moment - stamps[0]).total_seconds(), 1) if stamps else None
        ),
        # deque(maxlen=200) 在 ~1 次/秒的仲裁节拍下只能回看几十分钟，够不着 1 h 窗。
        # 环够不着 ≠「环里没有冲突」，也不拿它去否证磁盘计数（#270 同一课）。
        "covers_window": bool(stamps)
        and (moment - stamps[0]).total_seconds() >= window_seconds,
    }


def _source(log: Dict[str, Any], in_process: Dict[str, Any]) -> str:
    if log["status"] == "ok" and in_process["available"]:
        return "disk_and_in_process"
    if log["status"] == "ok":
        return "disk_tail"
    if in_process["available"]:
        return "in_process_only"
    return "unavailable"
