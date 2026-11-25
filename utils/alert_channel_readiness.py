# -*- coding: utf-8 -*-
"""#340 告警通道就绪性：把「配了没有、采纳了没有、今天真投出去没有」读成一行结论。

= 为什么存在 =
第 78/79 轮两次实测：窗内 112 条与今日 279 条 **CRITICAL 告警，外部送达 0**，因为
`.env` 的 `ALERT_WEBHOOK`/`TELEGRAM_*` 全部 present-but-empty、`config.yaml`
`notification.channels.*.enabled` 全 false ⇒ `AlertManager._collect_dispatch_targets()`
一条通道都不采纳 ⇒ 走 `alert_manager.py:147` 的 `no_channel_configured`。这条形状与
「系统没事」在账面上同形，运营者没有任何只读出口能一眼看到。

本模块**只复述投递侧已有的谓词**（不自建第二把尺）：`adopted` 的判定逐条对齐
`monitoring/alert_manager.py:157-174 _collect_dispatch_targets`，凭证只看「有没有」，
URL 只保留 scheme+host（webhook 路径里通常带 token，绝不整条打印）。

= 边界 =
纯读：不投递、不写文件、不起协程（#338 族）。取不到配置/账本一律返回 gap 而不是猜。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

__all__ = ["VERDICT_ADOPTED", "VERDICT_NONE", "CHANNEL_NAMES",
           "channel_readiness", "redact_url", "delivery_tally", "readiness_gaps"]

#: 与 `AlertManager._providers` 循环体一致的通道名封闭集。
CHANNEL_NAMES: Tuple[str, ...] = ("webhook", "telegram", "email", "dingtalk", "feishu")
VERDICT_ADOPTED = "adopted"
VERDICT_NONE = "no_channel_configured"

_URL_RE = re.compile(r"^(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*)://(?P<host>[^/?#]+)")


def redact_url(url: Optional[str]) -> str:
    """只留 scheme://host[:port]；路径与 query 里可能嵌着 token，一律不落进任何出口。"""
    if not url:
        return ""
    m = _URL_RE.match(str(url))
    return f"{m.group('scheme')}://{m.group('host')}" if m else "<非 URL 形态>"


def _credential_present(name: str, config: Dict[str, Any], environ: Dict[str, str]) -> bool:
    """凭证只看布尔：True/False，永不把值带出去。"""
    if name == "webhook":
        return bool((config.get("monitoring") or {}).get("alert_webhook")
                    or environ.get("ALERT_WEBHOOK"))
    if name == "telegram":
        tg = config.get("telegram") or {}
        return bool((tg.get("bot_token") or environ.get("TELEGRAM_BOT_TOKEN"))
                    and (tg.get("chat_id") or environ.get("TELEGRAM_CHAT_ID")))
    # email/dingtalk/feishu 不在顶层凭证表里，看各自配置块是否存在且非空
    block = (config.get("notification", {}) or {}).get("channels", {}) or {}
    return bool(block.get(name))


def _enabled_flag(name: str, config: Dict[str, Any]) -> bool:
    """镜像 `_unlisted_provider_enabled`：未列出的通道默认 True（缺省开）。"""
    channels = ((config.get("notification") or {}).get("channels") or {})
    entry = channels.get(name) or {}
    return bool(entry.get("enabled", True))


def channel_readiness(config: Optional[Dict[str, Any]],
                      environ: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """返回一份可对账的通道就绪性快照（纯读，值全部脱敏）。"""
    env = os.environ if environ is None else environ
    out: Dict[str, Any] = {
        "ts": datetime.now().isoformat(),
        "config_available": isinstance(config, dict),
        "notifications_enabled": None,
        "providers_listed": [],
        "channels": {},
        "adopted": [],
        "verdict": VERDICT_NONE,
        "gaps": [],
    }
    if not isinstance(config, dict):
        out["gaps"].append("config_unreadable")
        return out
    notif = config.get("notifications") or {}
    out["notifications_enabled"] = notif.get("enabled")
    providers = notif.get("providers", ["webhook"])
    out["providers_listed"] = [p for p in providers if p in CHANNEL_NAMES]
    unlisted = [p for p in providers if p not in CHANNEL_NAMES]
    if unlisted:
        # 实盘 `config.yaml notifications.providers` 里就有 `console`：它不在
        # `_collect_dispatch_targets` 的五个分支里 ⇒ 永远不会被采纳，只落日志。
        out["gaps"].append(f"providers_not_dispatchable={unlisted}"
                           "（不在 AlertManager 的通道分支里，永远不会投递）")

    for name in CHANNEL_NAMES:
        listed = name in out["providers_listed"]
        cred = _credential_present(name, config, env)
        flag = _enabled_flag(name, config)
        # 采纳谓词与 _collect_dispatch_targets 逐条对齐：webhook/telegram 看凭证，
        # 其余三条看 channels.<p>.enabled（默认 True）。
        if name in ("webhook", "telegram"):
            adopted = bool(listed and cred)
        else:
            adopted = bool(listed and flag)
        out["channels"][name] = {
            "listed_in_providers": listed,
            "credential_present": cred,
            "enabled_flag": flag,
            "adopted": adopted,
        }
    out["adopted"] = sorted(n for n, v in out["channels"].items() if v["adopted"])
    if out["adopted"]:
        out["verdict"] = VERDICT_ADOPTED
    elif out["notifications_enabled"] is False:
        out["gaps"].append("notifications_enabled_false")
    return out


def readiness_gaps(report: Dict[str, Any]) -> List[str]:
    """运营者一句话：要填哪个键。只说键名，绝不代填、绝不回显值。

    不与 `report["gaps"]` 重叠：`main()` 负责把三类 gap 串起来，这里若再复述一遍，
    一条 `providers_out_of_closed_set` 会在出口印两遍——读的人会当成两个缺陷。
    """
    gaps: List[str] = []
    if report.get("verdict") == VERDICT_NONE:
        ch = report.get("channels") or {}
        if not ch.get("webhook", {}).get("credential_present"):
            gaps.append("ALERT_WEBHOOK 为空 ⇒ 在 .env 填 webhook URL（本工具只读其 host）")
        if not ch.get("telegram", {}).get("credential_present"):
            gaps.append("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 缺一 ⇒ 填两条才采纳 telegram")
        if not report.get("providers_listed"):
            gaps.append("notifications.providers 未列任何已知通道")
        if ch.get("webhook", {}).get("enabled_flag") is False:
            # 实测形状：config.yaml 里 channels.webhook.enabled=false，但 AlertManager 对
            # webhook/telegram 只看凭证（`_collect_dispatch_targets:161-166`）——这条关不掉投递，
            # 也解释不了「为什么填了 URL 就真会发」。
            gaps.append("注意：channels.webhook.enabled=false 对 webhook 采纳**无效**"
                        "（引擎只看凭证），别把它当开关用")
    return gaps


def delivery_tally(receipt_path: str, window_h: float = 24.0) -> Dict[str, Any]:
    """投递回执账本按 verdict/severity 计数（真数，不是全表存量）。"""
    out: Dict[str, Any] = {"path": receipt_path, "exists": os.path.exists(receipt_path),
                           "rows": 0, "by_verdict": {}, "by_severity": {},
                           "critical_rows": 0, "critical_delivered": 0,
                           "window_h": window_h, "last_ts": None}
    if not out["exists"]:
        out["gaps"] = ["receipt_ledger_absent"]
        return out
    cutoff = datetime.now() - timedelta(hours=window_h)
    by_verdict: Dict[str, int] = {}
    by_sev: Dict[str, int] = {}
    rows = 0
    last_ts = None
    try:
        with open(receipt_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    ts = datetime.fromisoformat(str(rec.get("ts")))
                except (ValueError, TypeError, json.JSONDecodeError, AttributeError):
                    # 非 dict 行（半行、字符串、列表）在这条上一起归入 parse_error：
                    # 只读工具不许因为账本里有一行脏数据就抛异常——那是把「问不到」升级成「崩」。
                    by_verdict["parse_error"] = by_verdict.get("parse_error", 0) + 1
                    continue
                if ts < cutoff:
                    continue
                rows += 1
                last_ts = ts.isoformat() if (last_ts is None or ts.isoformat() > last_ts) else last_ts
                verdict = str(rec.get("delivery", "missing_field"))
                by_verdict[verdict] = by_verdict.get(verdict, 0) + 1
                sev = str(rec.get("severity", "missing_field"))
                by_sev[sev] = by_sev.get(sev, 0) + 1
                if sev in ("CRITICAL", "EMERGENCY"):
                    out["critical_rows"] += 1
                    if verdict.startswith("delivered:"):
                        out["critical_delivered"] += 1
    except OSError as exc:
        out["gaps"] = [f"receipt_ledger_unreadable:{type(exc).__name__}"]
        return out
    out["rows"] = rows
    out["by_verdict"] = by_verdict
    out["by_severity"] = by_sev
    out["last_ts"] = last_ts
    return out
