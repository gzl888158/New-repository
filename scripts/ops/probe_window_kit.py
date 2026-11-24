# -*- coding: utf-8 -*-
"""#289（第 71 轮）：ops 取证探针的共用「窗与判读」工具箱——把本轮我自己踩过的 6 个坑做成代码。

= 为什么需要这个模块 =
`scripts/ops/` 下有 5 份各自实现切窗的探针（`_probe_r50_post_boot_window.py`、
`_r52_window_levels.py`、`_verify_r5{0,1,2}_window.py` …），每一份都重新发明了一次「按时间取行」，
于是同一类错误反复重演。第 70 轮观察窗收口时登记的 6 项缺陷全部出在**我自己的探针**里
（不是生产码），逐条对应本模块的一个函数：

1. **锚点必须打谓词，不能打文本**（#279/#266）：`grep -c "第70轮"` 数到 13 行就当成
   「13 次错误」——真实错误谓词是 `RiskBudget refresh loop error`＝0 次。
2. **键缺失 ≠ 值为 0**（#263 同族）：分母不在盘上时读成 0，会得出「分母没落盘」的反向结论。
3. **分组要按 boot 边界，不按日历日**：`conflicts.jsonl` 里 11-24 一天跨两次装载，
   按日期分组会把改前/改后混成一个桶（本轮 #285 归因就卡在这里）。
4. **sink 搬家不等于事件消失**（#245/#266）：仲裁告警从裸 stderr 迁到 loguru 之后，
   只 grep stderr 的探针读出「告警全没了」，实为换了文件。
5. **psutil `create_time` 的单位是秒**：除 1000 之后所有进程都变成「1970 年启动」。
6. **采样窗必须 ≥ 被观测写周期**：60 s 采样遇上引擎 300 s 全量覆写 ⇒ #282 假干净。

另加一条本轮新增的硬规则：**不带时间戳的 sink 根本不可切窗**（裸 `print` 的
`[RegimeArbiter] conflict` 每小时一行都没有），只能整文件计数，且必须与可切窗的 sink 分开报。

本模块只读、只算，不碰 `data/`、不碰网络、不碰交易。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# psutil create_time / st_mtime 混用秒与毫秒的分界：2001-09-09 的秒级时间戳是 1e9，
# 毫秒级则是 1e12 量级，取 1e11 作安全分界（约公元 5138 年的秒值才会误判）。
_MILLIS_THRESHOLD = 1e11

_TS_FORMATS = (
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M",
)


def parse_ts(value: Any) -> Optional[datetime]:
    """把行内时间戳解析成本地 naive datetime；解不出＝None（绝不猜成 now/epoch）。

    接受 ISO（`T` 或空格分隔）、带/不带毫秒、epoch 秒与 epoch 毫秒。第 70 轮的探针只认
    `ISO T` 一种写法，于是把 `2026-11-24 08:10:55.123` 格式的日志行全判成「窗外」（假缺席）。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone() if value.tzinfo else value
    if isinstance(value, (int, float)):
        num = float(value)
        if num > _MILLIS_THRESHOLD:      # 毫秒：psutil/os 混用时先归一到秒（#289-5）
            num /= 1000.0
        try:
            return datetime.fromtimestamp(num)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1]
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(text[:26], fmt)
        except ValueError:
            continue
    for parser in (datetime.fromisoformat,):
        try:
            parsed = parser(text)
        except ValueError:
            continue
        return parsed.astimezone().replace(tzinfo=None) if parsed.tzinfo else parsed
    try:                                    # epoch 写成字符串（账本里见过）
        return parse_ts(float(text))
    except (TypeError, ValueError):
        return None


def age_seconds(now: Optional[datetime] = None, created: Any = None) -> Optional[float]:
    """年龄（秒）。单位自适应——`psutil.Process.create_time()` 是**秒**，不是毫秒。

    第 70 轮我把 create_time 当毫秒除了 1000，结果 6 个 boot 期 PID 全报「自 1970 年起存活」，
    据此差点判成「僵尸进程未清」。解不出返回 None，由调用方如实报「不可读」。
    """
    moment = now or datetime.now()
    created_dt = parse_ts(created)
    if created_dt is None:
        return None
    return (moment - created_dt).total_seconds()


def file_evidence(path: str) -> Dict[str, Any]:
    """把「文件到底存不存在、多大、多久没写」一次报全——`glob` 打空与「确实没有」必须可分。

    #245 的两种假干净（扫了不存在的文件名 / 只认一种时间格式）都源于没先把「候选文件」列出来。
    """
    out: Dict[str, Any] = {
        "path": os.path.abspath(os.path.expanduser(str(path))),
        "exists": False,
        "size_bytes": None,
        "mtime": None,
        "age_seconds": None,
        "error": None,
    }
    try:
        stat = os.stat(out["path"])
    except OSError as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    mtime = datetime.fromtimestamp(stat.st_mtime)
    out.update(
        exists=True,
        size_bytes=stat.st_size,
        mtime=mtime.isoformat(timespec="seconds"),
        age_seconds=(datetime.now() - mtime).total_seconds(),
    )
    return out


def window_lines(
    lines: Iterable[Any],
    *,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    ts_of: Callable[[Any], Any] = lambda row: row,
    windowable: bool = True,
) -> Dict[str, Any]:
    """按 [start, end) 切窗，并把**解不出时间戳的行单列一桶**，绝不当成「窗外」。

    返回值自带自证：`scanned` 必须 > 0、`windowable` 必须为真，否则 `conclusion_valid=False`，
    调用方不得据 0 命中宣布干净（#245/#289-4）。sink 不带时间戳时传 `windowable=False`，
    此时 in/out 计数无效，只有 `total` 可用。
    """
    in_window: List[Any] = []
    out_window: List[Any] = []
    untimestamped: List[Any] = []
    total = 0
    for raw in lines:
        total += 1
        moment = parse_ts(ts_of(raw))
        if moment is None:
            untimestamped.append(raw)
            continue
        if start is not None and moment < start:
            out_window.append(raw)
        elif end is not None and moment >= end:
            out_window.append(raw)
        else:
            in_window.append(raw)
    return {
        "total": total,
        "in_window": in_window,
        "out_window": out_window,
        "untimestamped": untimestamped,
        "in_count": len(in_window),
        "out_count": len(out_window),
        "untimestamped_count": len(untimestamped),
        "window": [start.isoformat(timespec="seconds") if start else None,
                   end.isoformat(timespec="seconds") if end else None],
        "windowable": windowable,
        # 自证门禁：扫到 0 行、或 sink 根本不可切窗 ⇒ 任何「窗内没有 X」的结论都不成立
        "conclusion_valid": windowable and total > 0 and not untimestamped,
        "invalid_reason": (
            None if (windowable and total > 0 and not untimestamped)
            else ("sink 无时间戳，不可按窗判读" if not windowable else
                  ("候选文件为空/未命中（先核对 glob 与轮转分片）" if total == 0 else
                   f"{len(untimestamped)} 行解不出时间戳，窗计数不含它们"))
        ),
    }


def count_where(rows: Sequence[Any], predicate: Callable[[Any], bool]) -> int:
    """按**谓词**计数。传字符串直接抛错——「锚点打文本」是 #279/#266 的原始成因。"""
    if not callable(predicate):
        raise TypeError(
            "#289 计数必须给谓词（如 lambda r: r.get('error') == 'timeout'），"
            f"不接受文本锚点 {predicate!r}：grep 关键词会把任务编号数成错误次数"
        )
    return sum(1 for row in rows if predicate(row))


def bucket_by(rows: Sequence[Dict[str, Any]], key: str) -> Dict[str, Any]:
    """按键分组，并区分「键不存在」（不可读）与「存在但全为 0」（真有值）。

    与 #263 同口径：`{"present": False, "count": None}` 而不是 `{...: 0}`——把读不到折叠成 0
    就是本轮 B2 那条假结论（「分母没落盘」）的来源。
    """
    present = [row for row in rows if isinstance(row, dict) and key in row]
    if not present:
        return {"present": False, "count": None, "values": {}, "rows": len(rows)}
    values: Dict[str, int] = {}
    for row in present:
        label = "null" if row.get(key) is None else str(row[key])
        values[label] = values.get(label, 0) + 1
    return {
        "present": True,
        "count": len(present),
        "values": values,
        "rows": len(rows),
        "missing_key_rows": len(rows) - len(present),
    }


def group_by_boot(rows: Sequence[Dict[str, Any]], boot_times: Sequence[Any]) -> Dict[str, List]:
    """按 **boot 边界**分段，而不是按日历日——一天内多次装载是常态（本轮 01:03 与 08:10）。"""
    marks = sorted(m for m in (parse_ts(b) for b in boot_times) if m is not None)
    if not marks:
        raise ValueError("#289 group_by_boot 需要至少一个可解析的 boot 时刻")
    groups: Dict[str, List] = {}
    for row in rows:
        moment = parse_ts(row.get("ts") if isinstance(row, dict) else row)
        if moment is None:
            groups.setdefault("untimestamped", []).append(row)
            continue
        idx = 0
        for i, mark in enumerate(marks):
            if moment >= mark:
                idx = i
        groups.setdefault(f"boot{idx}@{marks[idx].isoformat(timespec='seconds')}", []).append(row)
    return groups


def sample_window_is_adequate(window_seconds: float, write_period_seconds: Optional[float],
                              cycles: float = 1.0) -> Dict[str, Any]:
    """采样窗是否覆盖被观测写周期——60 s 采样遇上 300 s 全量覆写＝假干净（#282 实证）。"""
    if write_period_seconds is None:
        return {
            "adequate": None,
            "window_seconds": window_seconds,
            "write_period_seconds": None,
            "verdict": "写周期未知 ⇒ 不得把「窗内没抓到」当成「不发生」",
        }
    need = max(1.0, float(cycles)) * float(write_period_seconds)
    adequate = float(window_seconds) >= need
    return {
        "adequate": adequate,
        "window_seconds": window_seconds,
        "write_period_seconds": write_period_seconds,
        "required_seconds": need,
        "verdict": (
            "窗长覆盖写周期，计数可用"
            if adequate
            else f"窗长 {window_seconds:.0f}s < 需要 {need:.0f}s ⇒ 0 命中只是没赶上，不得据此下结论"
        ),
    }


def sink_attribution(role: str, pid: Optional[int], identity: Optional[str] = None) -> Dict[str, Any]:
    """写主归因：身份缺失就报缺失，绝不用 role 兜底成一个看起来可信的署名。"""
    claimed = bool(identity) and int(pid or 0) > 0
    return {
        "role": identity or "unknown",
        "pid": pid,
        "attributable": claimed,
        "note": (
            None if claimed
            else "#288：日志行 proc_role=unknown/pid=0 ⇒ 本 sink 的写入者无法按进程归因"
        ),
    }


def utcnow_naive() -> datetime:
    """探针内部统一用本地 naive 时间与账本 `ts` 对齐（账本写的是 `datetime.now().isoformat()`）。"""
    return datetime.now()


def utc_stamp() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
