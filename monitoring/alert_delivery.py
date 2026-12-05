# -*- coding: utf-8 -*-
"""#148 投递回执面：词表、append-only 回执账本、CRITICAL 日志桥。

= 为什么单独成模块 =
「告警去哪了」此前没有任何一份账本能回答。第 52 轮窗读数给出一个不可能的组合：
日志里 198 行 CRITICAL，而 `data/risk_events.jsonl` / `data/notification_log.jsonl` 都是 0 字节、
`data/alerts_failed/` 自 10-27 起再无文件、`data/alerts_outbox.jsonl` 停在 11-18 18:26。
根因两条：

1. **无通道 = 无痕**：`.env` 的 ALERT_WEBHOOK / TELEGRAM_* 全部 present-but-empty，
   `config.yaml notification.channels.{telegram,webhook,email}.enabled` 全为 false ⇒
   AlertManager 一条通道都不采纳 ⇒ 走 else 分支，只打一次 WARNING（CRITICAL 级另加一行
   `[alert-delivery]`），**零持久化**。日志滚动即消失，账面上与「系统没事」完全同形。
2. **裸 logger.critical 根本不进投递面**：窗内 198 行里 171 行是
   `EMERGENCY REGIME DETECTED …`（#232）、27 行是 `#129 正解A 豁免发布`，都由业务代码直接
   `logger.critical` 打出 ⇒ 即使配好通道也不会投递。

本模块把这两条收敛成一份可对账的账本；`monitoring/alert_manager.py` 只做组装与调用。
复杂度门禁 B（存量文件行数冻结）也要求这类新逻辑落到新模块，而不是继续往
alert_manager 里堆（#186 同族纪律）。

= 边界 =
纯观测：不投递、不起协程、不碰事件循环（#218/#221 族）、不下单。写失败只打 ERROR，
绝不影响告警本身。回执只给**被采纳**的告警写行——被过滤/限速/去重丢弃的不写（#232 的教训：
把噪声搬进新账本等于再造一个不可读的通道）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from loguru import logger

RECEIPT_FILE_NAME = "alert_delivery.jsonl"

# ── 投递结论词表（封闭）───────────────────────────────────────────────────
# 静默的同义词就是下一次空账本的前提：每个结论都必须来自这张表，词表外即缺陷。
DELIVERY_VERDICT_PREFIXES: Tuple[str, ...] = (
    "delivered:",             # 至少一条通道返回 True，后接成功通道名
    "failed_all_channels",    # 尝试过通道但全部失败（同时落 alerts_failed/ fallback）
    "no_channel_configured",  # 一条通道都没被采纳（凭证为空 / channels.*.enabled=false）
    "logged_only",            # 裸 logger.critical 经日志桥进入投递面，未尝试外部投递
)


def assert_delivery_verdict(verdict: str) -> str:
    """把「无事发生」写成结论是不允许的：词表外直接抛，绝不自创第四个口径。"""
    if not isinstance(verdict, str) or not verdict.startswith(DELIVERY_VERDICT_PREFIXES):
        raise ValueError(f"未知投递结论 {verdict!r}；词表={DELIVERY_VERDICT_PREFIXES}")
    return verdict


def has_external_delivery_channel(config: Dict[str, Any]) -> bool:
    """是否存在可用的外部告警通道（webhook 或 telegram）。

    与 AlertManager._collect_dispatch_targets 的判定保持同一口径：
    - notifications.enabled=false ⇒ 无外部投递；
    - providers 必须显式包含 webhook/telegram（默认 webhook）；
    - 凭证为空或仍是 ``${ENV}`` 占位符 ⇒ 视为未配置。

    该函数供实盘预检使用：没有外部通道时，实盘必须 fail-closed（除非运营者
    显式设置 notifications.allow_live_without_delivery=true）。
    """
    notif = config.get("notifications") or {}
    if not bool(notif.get("enabled", True)):
        return False
    providers = notif.get("providers")
    if providers is None:
        providers = ["webhook"]
    providers = {str(p).strip().lower() for p in providers}

    def _valid(value: Any) -> bool:
        if not isinstance(value, str):
            return False
        v = value.strip()
        return bool(v) and not (v.startswith("${") and v.endswith("}"))

    if "webhook" in providers:
        webhook = (config.get("monitoring") or {}).get("alert_webhook", "")
        if _valid(webhook):
            return True
    if "telegram" in providers:
        telegram = config.get("telegram") or {}
        if _valid(telegram.get("bot_token")) and _valid(telegram.get("chat_id")):
            return True
    return False


class DeliveryReceiptWriter:
    """一条被采纳的告警 ＝ 一行 append-only 回执（`data/alert_delivery.jsonl`）。

    带 pid：引擎与看板是两个进程、写同一本账，无 pid 就不可归属（#210 同族），
    而且测试伪造与生产留痕从此可以机器区分——第 53 轮的实测教训是：改前
    `data/alert_delivery.jsonl` 18 行全部来自 pytest 进程，生产 0 行。
    """

    def __init__(self, data_dir: str, metrics=None) -> None:
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, RECEIPT_FILE_NAME)
        self._lock = threading.Lock()
        self._metrics = metrics

    def write(self, alert_data: Dict[str, Any], delivery: str,
              channels_attempted=None, error: str = "",
              origin: str = "alert_manager", message: Optional[str] = None) -> Dict[str, Any]:
        verdict = assert_delivery_verdict(delivery)
        record = {
            "ts": datetime.now().isoformat(),
            "pid": os.getpid(),
            "origin": origin,
            "alert_id": alert_data.get("alert_id", ""),
            "alert_type": alert_data.get("alert_type", ""),
            "severity": alert_data.get("severity", ""),
            "symbol": alert_data.get("symbol", ""),
            "message": (message if message is not None else alert_data.get("message", ""))[:300],
            "delivery": verdict,
            "channels": list(channels_attempted or []),
            "error": error,
        }
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with self._lock:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            if self._metrics is not None:
                self._metrics.record("alert_receipts_total", 1.0)
        except Exception as exc:
            # 观测面失败绝不影响告警本身，但必须可看见
            logger.error(f"[alert-receipt] 投递回执写入失败: {type(exc).__name__}: {exc} "
                         f"file={self.path}")
        return record


# ═══════════════════════════════════════════════════════════════
# CRITICAL 日志桥：把裸 logger.critical 转成一行 logged_only 回执
# ───────────────────────────────────────────────────────────────
# 只留痕、不投递、不起协程（同步文件追加）；按骨架 300s 去重，
# 避免把 #232 的 ≈3080 行/日原样搬进新账本。
# 安装点只放在生产组装处（orchestration/scheduler/_config_builder），
# 测试进程不安装 ⇒ 不会有测试伪造的 log_bridge 回执。
# ═══════════════════════════════════════════════════════════════

BRIDGE_DEDUP_SEC = 300.0
BRIDGE_MAX_KEYS = 2000
_BRIDGE_STATE: Dict[str, Any] = {"sid": None, "seen": {}, "lock": threading.Lock()}
# 本投递面自己打的行不能再吃进去，否则一条事件自我放大成多条回执
_BRIDGE_OWN_MODULES = ("alert_manager", "alert_delivery")
_BRIDGE_OWN_MARKERS = ("[alert-delivery]", "[alert-receipt]")


def _bridge_skeleton(message: str) -> str:
    """数字归一后的骨架（与 #149 内容去重同一谓词）：同一件事的抖动算一条。"""
    return re.sub(r"\d+", "#", (message or "")[:120])


def _bridge_seen_recently(key: str, window_sec: float) -> bool:
    now = time.monotonic()
    with _BRIDGE_STATE["lock"]:
        seen = _BRIDGE_STATE["seen"]
        last = seen.get(key)
        if last is not None and now - last < window_sec:
            return True
        if len(seen) > BRIDGE_MAX_KEYS:
            seen.clear()          # 有界：长跑进程不能靠无限字典去重
        seen[key] = now
        return False


def _bridge_should_skip(record) -> bool:
    """防再入：投递面自身的 `[alert-delivery]` / `[alert-receipt]` 行不再入账。"""
    text = record["message"]
    if record["module"] in _BRIDGE_OWN_MODULES:
        return True
    return any(marker in text for marker in _BRIDGE_OWN_MARKERS)


def install_critical_log_bridge(manager, dedup_window_sec: float = BRIDGE_DEDUP_SEC) -> bool:
    """安装 CRITICAL 日志桥；已安装则退避并返回 False（重复安装＝一条事件多份回执）。"""

    def _sink(message):
        try:
            record = message.record
            if _bridge_should_skip(record):
                return
            if _bridge_seen_recently(_bridge_skeleton(record["message"]), dedup_window_sec):
                return
            manager.record_log_alert(record["level"].name, record["message"])
        except Exception:
            # 观测面绝不打断被观测的业务；桥坏了由启动指纹与回执计数暴露，不靠异常冒泡
            pass

    if _BRIDGE_STATE["sid"] is not None:
        return False
    _BRIDGE_STATE["sid"] = logger.add(_sink, level="CRITICAL")
    logger.info(
        f"[alert-receipt] CRITICAL 日志桥已安装: sink={_BRIDGE_STATE['sid']} "
        f"dedup={dedup_window_sec:.0f}s file={getattr(manager, '_receipt_file', '?')}"
    )
    return True


def uninstall_critical_log_bridge() -> bool:
    sid = _BRIDGE_STATE["sid"]
    if sid is None:
        return False
    logger.remove(sid)
    _BRIDGE_STATE["sid"] = None
    with _BRIDGE_STATE["lock"]:
        _BRIDGE_STATE["seen"].clear()
    return True


def enable_critical_log_bridge_for(alert_manager, config: Dict[str, Any]) -> str:
    """生产装配点的安装入口，返回结论字符串供启动日志指纹化。

    为什么装在生产装配处（orchestration/scheduler/_config_builder）而不是
    AlertManager.__init__：单测直接构造 AlertManager，若构造即装桥，测试面的裸
    logger.critical 会被记成投递回执——那正是 #241 的成因（改前 `data/alert_delivery.jsonl`
    18 行全部来自 pytest 进程、生产 0 行）。
    关掉它：`notifications.critical_log_bridge: false`。安装失败只降级为「没有桥」，
    绝不影响启动，也绝不冒泡到业务面。
    """
    if not (config.get("notifications") or {}).get("critical_log_bridge", True):
        return "disabled_by_config"
    try:
        return "installed" if install_critical_log_bridge(alert_manager) else "already_installed"
    except Exception as exc:      # 观测面缺陷绝不能阻断启动
        logger.error(f"[alert-receipt] CRITICAL 日志桥安装失败: {type(exc).__name__}: {exc}")
        return f"error:{type(exc).__name__}"
