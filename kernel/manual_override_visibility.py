"""手动开单豁免表的**启动期可见性**判据（#117）。

**Why**：豁免表（``data/manual_override_positions.json``）是「非自己下的单不撤不改不碰」这条
规则的唯一数据源。它一旦在启动时没被正确读进来，系统不会报错，只会安静地把每一只用户手动
持仓当成框架外孤儿处置——这正是 #115/#116 的前置条件。历史上出现过三类静默失效：

1. **路径算错**：曾在 ``OrderExecutor.__init__`` 里被算成两级 dirname，落到
   ``execution/data/manual_override_positions.json``，那里躺着一份旧副本 ⇒ 实盘读到的是空表
   或陈旧表，而日志一切正常。
2. **键格式退化**：``:net`` 旧键与实查键永不相交（#81），归一化后条目数归零。
3. **读取异常**：JSON 损坏时只 ``logger.warning`` 一句然后把表清空，之后再无人提起。

本模块把这些情形统一成一组可单测的判据：输入是「路径 + 原始内容 + 归一化条目 + 异常文本」，
输出是带级别的发现列表。它**只观测，不拦截、不改状态**——豁免表读不到时该轮的行为维持原样，
但操作者必须在启动日志里看见「本次启动豁免表为空」。

级别口径：CRITICAL = 手动仓此刻不受保护，须立即处理；WARNING = 结果可用但存在风险来源；
INFO = 正常留痕。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, List, Mapping, NamedTuple

from loguru import logger

from kernel.manual_override_scope import manual_override_whitelist_path
from kernel.position_scope import position_key

_WHITELIST_FILENAME = "manual_override_positions.json"
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 备份/归档目录里躺着一堆同名历史副本，把它们当「第二份表」只会制造噪声。
_SCAN_SKIP_PARTS = {"backup", "backups", "archive", "archives", ".git", ".venv",
                    "__pycache__", "node_modules", "logs"}
_REPORTED: set = set()

_LEVELS = {"CRITICAL": logger.critical,
           "WARNING": logger.warning,
           "INFO": logger.info}


class Finding(NamedTuple):
    """一条可见性发现：`level` 取 CRITICAL/WARNING/INFO，`code` 是稳定机器可读标识。"""

    level: str
    code: str
    message: str


def audit_load(*, path: str, entries: Any, raw: Any = None, error: str = "") -> List[Finding]:
    """审计一次豁免表加载，返回发现列表（不抛异常、不改动任何状态）。

    `raw` 是文件里的原始 JSON（读不到/不存在时为 ``None``），`entries` 是归一化后真正生效的
    表，`error` 是加载异常文本（无异常传空串）。三者足以区分「没有文件」「文件坏掉」
    「读到了但键全丢」这三种以前都表现为同一句安静日志的失效。
    """
    findings: List[Finding] = []
    count = len(entries) if isinstance(entries, Mapping) else 0

    authoritative = manual_override_whitelist_path()
    if _normalized(path) != _normalized(authoritative):
        findings.append(Finding(
            "CRITICAL", "non_authoritative_path",
            f"豁免表读取路径不是权威路径: 实读={path} 权威={authoritative}"
            f"（读到的表可能与操作者编辑的那份不是同一个文件）"))

    if error:
        findings.append(Finding(
            "CRITICAL", "load_failed",
            f"豁免表加载异常: {error}；本次启动豁免表={'非空' if count else '为空'}"
            f"，为空时自动风险处置会把用户手动开单仓当框架外孤儿处理"))
        return findings

    if raw is None:
        findings.append(Finding(
            "WARNING", "whitelist_absent",
            f"豁免表文件不存在: {path}；本次启动豁免表为空，用户手动开单仓不受本规则保护"))
    elif not isinstance(raw, Mapping):
        findings.append(Finding(
            "CRITICAL", "whitelist_not_mapping",
            f"豁免表顶层结构不是对象（实际 {type(raw).__name__}），已忽略其内容"))
    elif raw and not count:
        findings.append(Finding(
            "CRITICAL", "keys_normalized_to_zero",
            f"豁免表原始条目 {len(raw)} 条，归一化后 0 条生效（键格式退化，#81 同族）："
            f"名单形同清空"))
    elif raw and count < len(raw):
        groups = _collisions(raw)
        findings.append(Finding(
            "CRITICAL", "keys_collapsed",
            f"豁免表 {len(raw)} 条原始条目归一化后只剩 {count} 条：有 {len(groups)} 组键互相覆盖，"
            f"每组只有最后写入的一条生效，其余豁免静默丢失: {groups}"
            f"（例：`:net` 旧键与真实方向键归一到同一个键）"))
    else:
        findings.append(Finding(
            "INFO", "whitelist_loaded",
            f"豁免表已加载: {count} 条生效，路径={path}"))

    findings.extend(audit_copies(path, entries))
    findings.extend(audit_stale_entries(entries))
    return findings


def audit_copies(path: str, entries: Any) -> List[Finding]:
    """在仓库一级子目录里找同名豁免表副本，检出「操作者编辑了另一份文件」的风险。

    只扫一层目录（跳过备份/归档），因为历史事故正是 ``execution/data/`` 下那份陈旧副本。
    副本里出现权威表没有的 symbol 时升级为 CRITICAL：那意味着有个手动持仓在真实表里没有豁免。
    """
    findings: List[Finding] = []
    live = _normalized(path)
    live_symbols = _symbols_of(entries)
    for candidate in _iter_sibling_whitelists():
        if _normalized(candidate) == live or not os.path.isfile(candidate):
            continue
        symbols = _symbols_of(_read_json(candidate))
        extra = sorted(symbols - live_symbols)
        if extra:
            findings.append(Finding(
                "CRITICAL", "duplicate_whitelist_conflict",
                f"检测到第二份豁免表 {candidate}，其中 {len(extra)} 个 symbol 不在生效表里: "
                f"{extra}（操作者可能编辑了错误的那份）"))
        else:
            findings.append(Finding(
                "WARNING", "duplicate_whitelist_copy",
                f"检测到第二份豁免表 {candidate}（内容不含额外 symbol，仍建议删除以免误编辑）"))
    return findings


_STALE_ENTRY_DAYS = 30


def audit_stale_entries(entries: Any) -> List[Finding]:
    """#129：豁免表无时效——过期登记会永久让该 symbol 的自动风险处置失明。

    只告警、不自动删（删除＝放开该 symbol 保护，方向更危险）；供操作者核实持仓身份后
    清理或续期。真正按持仓身份的时效判据在 `kernel/manual_override_liveness.py`
    （#129 正解A，第38轮），那里**永远不看年龄**。
    """
    findings: List[Finding] = []
    if not isinstance(entries, Mapping):
        return findings
    now = datetime.now(timezone.utc)
    stale: List[str] = []
    for key, entry in entries.items():
        if not isinstance(entry, Mapping):
            continue
        registered = entry.get("registered_at")
        if not registered:
            continue
        try:
            ts = datetime.fromisoformat(str(registered))
            # #178：写入方（_reconciliation.py:360 / :355-362）用的是 naive **本地**
            # datetime.now()，原先按 UTC 解释 ⇒ 年龄系统性少算一个时区差（UTC+8 ⇒ 8 小时，
            # 30 天线实际要 30.33 天才报）。naive 一律按本地时钟还原，带 tz 的照原样换算。
            ts = ts.astimezone() if ts.tzinfo is None else ts.astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        if (now - ts).days >= _STALE_ENTRY_DAYS:
            stale.append(str(key))
    if stale:
        findings.append(Finding(
            "WARNING", "stale_entries",
            f"{len(stale)} 条豁免登记已超 {_STALE_ENTRY_DAYS} 天、仍使该 symbol 的自动风险处置失明: "
            f"{stale}（#129 无时效；不自动删，建议核实持仓身份后清理或续期）"))
    return findings


def report_findings(findings: List[Finding], *, dedupe_key: str = "") -> List[str]:
    """按级别落日志，返回已报告的 code 列表；同一 `dedupe_key` 只报一次，避免重载刷屏。

    日志文本同时带 `[code]`：出问题时操作者要能按机器可读标识检索，而不是猜中文文案。
    """
    codes = []
    for finding in findings:
        if dedupe_key and dedupe_key in _REPORTED:
            continue
        _LEVELS.get(finding.level, logger.warning)(
            f"[manual-override-visibility][{finding.code}] {finding.message}")
        _REPORTED.add(dedupe_key or finding.code)
        codes.append(finding.code)
    return codes


def _iter_sibling_whitelists():
    """枚举仓库一级子目录（含其 ``data/`` 子目录）下的同名豁免表。"""
    try:
        children = sorted(os.scandir(_REPO_ROOT), key=lambda entry: entry.name)
    except OSError:
        return
    for child in children:
        if not child.is_dir() or child.name in _SCAN_SKIP_PARTS or child.name.startswith("."):
            continue
        yield os.path.join(child.path, _WHITELIST_FILENAME)
        yield os.path.join(child.path, "data", _WHITELIST_FILENAME)


def _read_json(candidate: str) -> Any:
    """尽力读取候选副本；读不到就返回 None，可见性检查绝不因磁盘/编码问题抛出异常。"""
    try:
        with open(candidate, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return None


def _symbols_of(data: Any) -> set:
    if not isinstance(data, Mapping):
        return set()
    symbols = set()
    for key, value in data.items():
        symbol = value.get("symbol") if isinstance(value, Mapping) else None
        symbols.add(str(symbol) if symbol else str(key).split(":")[0])
    return {symbol for symbol in symbols if symbol}


def _collisions(raw: Mapping) -> List[List[str]]:
    """按载入侧同一套键归一规则分桶，返回落到同一个键上的多组原始键（即互相覆盖的那些）。

    这里必须复刻 `OrderExecutor._normalize_override_keys` 的取键口径（symbol/side/qty 三级回退），
    否则判据与真实行为各算一套，碰撞恰恰会在最需要看见的时候漏掉。
    """
    buckets: dict = {}
    for key, value in raw.items():
        entry = value if isinstance(value, Mapping) else {}
        text = str(key or "")
        try:
            normalized = position_key(
                entry.get("symbol") or text.split(":")[0],
                entry.get("side") or text.rsplit(":", 1)[-1],
                entry.get("qty", 0),
            )
        except Exception:
            continue
        buckets.setdefault(str(normalized), []).append(text)
    return [keys for keys in buckets.values() if len(keys) > 1]


def _normalized(path: str) -> str:
    try:
        return os.path.normcase(os.path.realpath(path))
    except Exception:
        return str(path)
