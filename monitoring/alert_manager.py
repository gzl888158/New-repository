"""告警管理器：负责告警的生成、去重、分级与通知分发。"""
import asyncio
import os
import re
import time
import requests
import json
from collections import deque
from datetime import datetime
from typing import Dict, Any
from loguru import logger

from utils.helpers import resolve_data_dir

from .metrics_collector import get_metrics_collector

# ── #148 投递回执面（词表 / 回执账本 / CRITICAL 日志桥）────────────────────
# 实现落在 monitoring/alert_delivery.py：静默的同义词就是下一次空账本——10-27 起
# data/alerts_failed/ 再无文件、data/alerts_outbox.jsonl 停在 11-18 18:26，而日志里
# CRITICAL/ERROR 告警照常在打 ⇒「投了没有」此前只能靠读日志反推。这里只保留导入面，
# 使 monitoring.alert_manager 的既有调用点与单测（引用这些名字）零改动。
from .alert_delivery import (  # noqa: F401
    DELIVERY_VERDICT_PREFIXES,
    DeliveryReceiptWriter,
    assert_delivery_verdict as _assert_delivery_verdict,
    install_critical_log_bridge,
    uninstall_critical_log_bridge,
)


class AlertManager:
    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self._webhook_url = config["monitoring"].get("alert_webhook", "")
        self._enabled = config["notifications"]["enabled"]
        self._alert_level = config["notifications"]["level"]
        self._providers = config["notifications"].get("providers", ["webhook"])

        self._telegram_token = config.get("telegram", {}).get("bot_token", "")
        self._telegram_chat_id = config.get("telegram", {}).get("chat_id", "")

        self._alert_history = deque(maxlen=1000)
        self._no_provider_warned = False
        self._rate_limit: Dict[str, deque] = {}
        # 按严重级别配置速率限制窗口（秒）和每窗口最大条数
        notif = config.get("notifications", {})
        alert_limits = notif.get("alert_rate_limits", {})
        self._rate_limit_windows = {
            "DEBUG": alert_limits.get("DEBUG", 120),
            "INFO": alert_limits.get("INFO", 60),
            "WARNING": alert_limits.get("WARNING", 30),
            "ERROR": alert_limits.get("ERROR", 15),
            "CRITICAL": alert_limits.get("CRITICAL", 5),
            "EMERGENCY": alert_limits.get("EMERGENCY", 0),
        }
        self._rate_limit_max_per_window = alert_limits.get("max_per_window", 3)
        self._retry_max = notif.get("alert_retry_max", 2)
        self._retry_delay = notif.get("alert_retry_delay_seconds", 1.0)
        # 外部 webhook 最小严重级别（None/空 = 不过滤，保持原行为）。实盘把手机推送
        # 通道留给需要即时处置的告警：INFO/WARNING 洪流（实测千条/日）不推到外部。
        self._webhook_min_severity = str(notif.get("webhook_min_severity") or "").upper()
        # ── #148/#241 落盘目录 ─────────────────────────────────────────────
        # 运营者显式配置 alert_fallback_dir 时原样尊重（不做二次拼接）；缺省时走
        # resolve_data_dir（#147 的同一入口），这样测试传 system.data_dir 就能沙箱化。
        # 此前缺省值是裸相对量 "data/alerts_failed" ⇒ 每场回归把 TEST_CRITICAL/TEST_INFO
        # 写进实盘账本：11-19 起该目录里 86 行 100% 是伪造，真告警投递回执 0 条。
        self._data_dir = resolve_data_dir(config, component="AlertManager")
        if notif.get("alert_fallback_dir"):
            self._fallback_dir = notif["alert_fallback_dir"]
        else:
            self._fallback_dir = os.path.join(self._data_dir, "alerts_failed")
        self._metrics = get_metrics_collector()
        self._receipt = DeliveryReceiptWriter(self._data_dir, metrics=self._metrics)
        # 探针与单测按这个名字读账本路径，保留别名而不是让它们去猜内部结构
        self._receipt_file = self._receipt.path
        self._provider_circuit: Dict[str, Dict[str, Any]] = {
            p: {"failures": 0, "open": False, "opened_at": 0.0}
            for p in ("webhook", "telegram", "email", "dingtalk", "feishu")
        }
        self._circuit_threshold = notif.get("circuit_breaker_threshold", 5)
        self._circuit_cooldown = notif.get("circuit_breaker_cooldown", 60.0)

    async def send_alert(self, alert_type: str, message: str, severity: str = "INFO",
                         symbol: str = "", metadata: Dict[str, Any] = None):
        if not self._enabled:
            return

        if self._should_filter(severity):
            return

        # 去重 key = alert_type + symbol，确保不同品种的同类告警互不阻塞
        dedup_key = f"{alert_type}:{symbol}" if symbol else alert_type
        if self._is_rate_limited(dedup_key, severity=severity):
            logger.debug(f"Alert rate limited: {dedup_key}")
            self._metrics.record("alerts_rate_limited", 1.0)
            return

        # 相同内容去重：5分钟内相同 key+归一化内容 只发一次（#149：数字归一后 3100ms/3105ms 这类抖动命中同键，max_count=1 才是真去重）
        content_key = f"{dedup_key}:{re.sub(r'\d+', '#', message[:80])}"
        if self._is_rate_limited(content_key, severity=severity, window=300, max_count=1):
            logger.debug(f"Alert content dedup: {content_key}")
            self._metrics.record("alerts_deduped", 1.0)
            return

        alert_id = f"{alert_type}:{datetime.now().isoformat()}"

        alert_data = {
            "alert_id": alert_id,
            "alert_type": alert_type,
            "message": message,
            "severity": severity,
            "symbol": symbol,
            "timestamp": datetime.now().isoformat(),
            "metadata": metadata or {}
        }

        self._alert_history.append(alert_data)

        log_severity = "CRITICAL" if severity == "EMERGENCY" else severity
        logger.log(log_severity, f"Alert [{alert_type}]: {message}")

        dispatch_targets = self._collect_dispatch_targets(alert_data)
        attempted = [name for name, _ in dispatch_targets]

        if attempted:
            results = await asyncio.gather(*[task for _, task in dispatch_targets],
                                           return_exceptions=True)
            ok_channels = [name for (name, _), r in zip(dispatch_targets, results) if r is True]
            if ok_channels:
                self._metrics.record("alerts_sent_total", 1.0)
                delivery, error = "delivered:" + ",".join(ok_channels), ""
            else:
                self._metrics.record("alerts_failed_total", 1.0)
                self._fallback_to_file(alert_data)
                delivery, error = "failed_all_channels", ",".join(attempted)
                # #105：投递失败必须可检测——高危告警所有通道失败落 error 日志，避免静默丢失
                if severity in ("CRITICAL", "EMERGENCY"):
                    logger.critical(
                        f"[alert-delivery] {severity} 告警所有通道投递失败，已写 fallback: "
                        f"{alert_type}: {message[:120]}")
        else:
            if not self._no_provider_warned:
                self._no_provider_warned = True
                logger.warning("No alert providers configured with credentials")
            # #105：无投递通道时高危告警必须可检测
            if severity in ("CRITICAL", "EMERGENCY"):
                logger.critical(
                    f"[alert-delivery] {severity} 告警无投递通道（provider 未配置）: "
                    f"{alert_type}: {message[:120]}")
                # #148：无通道不是「无需投递」，高危告警必须落持久 fallback，
                # 否则 alerts_failed/ 再次停更，事后无法补发或审计。
                self._fallback_to_file(alert_data)
            delivery, error = "no_channel_configured", ""

        # #148：无论上面走了哪条分支，这条告警都必须留下一行可对账的投递回执。
        self._write_receipt(alert_data, delivery, attempted, error=error)

    def _unlisted_provider_enabled(self, provider: str) -> bool:
        """email/dingtalk/feishu 这类「不在顶层凭证里」的通道，看 notification.channels.<p>.enabled。"""
        return (self.config.get("notification", {}).get("channels", {})
                .get(provider) or {}).get("enabled", True)

    _SEVERITY_RANK = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3, "CRITICAL": 4, "EMERGENCY": 5}

    def _webhook_allows_severity(self, severity: str) -> bool:
        """webhook 是否投递该严重级别。

        未配置阈值 = 不过滤；未知级别按 CRITICAL(4) 放行（宁可多推不可漏推）。
        """
        if not self._webhook_min_severity:
            return True
        threshold = self._SEVERITY_RANK.get(self._webhook_min_severity)
        if threshold is None:
            return True
        rank = self._SEVERITY_RANK.get(str(severity).upper(), 4)
        return rank >= threshold

    def _collect_dispatch_targets(self, alert_data):
        """返回 [(通道名, 协程)]，顺序与 attempted 一一对应。

        通道名必须与协程绑在一起返回，否则回执说不清「投了哪些、哪些成了」——
        这正是实盘 alerts_failed/ 停更后没人能回答「告警去哪了」的原因。
        """
        targets = []
        for provider in self._providers:
            if provider == "webhook" and self._webhook_url:
                if not self._webhook_allows_severity(alert_data.get("severity", "INFO")):
                    continue
                name = "webhook"
            elif provider == "telegram" and self._telegram_token and self._telegram_chat_id:
                name = "telegram"
            elif provider in ("email", "dingtalk", "feishu") and self._unlisted_provider_enabled(provider):
                name = provider
            else:
                continue
            targets.append((name, self._send_with_retry(name, alert_data)))
        return targets

    def _write_receipt(self, alert_data: Dict[str, Any], delivery: str,
                       channels_attempted=None, error: str = "",
                       origin: str = "alert_manager", message: str = None) -> None:
        """一条被采纳的告警 ＝ 一行 append-only 回执（实现见 monitoring/alert_delivery.py）。

        词表封闭（DELIVERY_VERDICT_PREFIXES），词表外抛 ValueError——把「无事发生」写成
        结论，正是 #148 空账本能够隐身三周的前提。回执带 pid：引擎与看板是两个进程、
        写同一本账，无 pid 就不可归属（#210 同族）。
        """
        self._receipt.write(alert_data, delivery, channels_attempted, error=error,
                            origin=origin, message=message)

    def record_log_alert(self, level: str, message: str) -> None:
        """裸 logger.critical 的投递侧留痕：同步落一行，不起协程、不碰事件循环（#218/#221 族）。"""
        ts = datetime.now().isoformat()
        self._write_receipt(
            {"alert_id": f"LOG_{level}:{ts}", "alert_type": f"LOG_{level}",
             "severity": level, "symbol": "", "timestamp": ts},
            "logged_only", [], error="external_delivery_not_attempted",
            origin="log_bridge", message=message)

    def _should_filter(self, severity: str) -> bool:
        levels = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3, "CRITICAL": 4, "EMERGENCY": 5}
        alert_level_num = levels.get(self._alert_level, 1)
        # 兜底：未知/更高级别（如 EMERGENCY）默认按 CRITICAL 处理，宁可误报不可漏报
        severity_num = levels.get(severity, 4)

        return severity_num < alert_level_num

    def _is_rate_limited(self, alert_type: str, severity: str = "INFO",
                         window: int = None, max_count: int = None) -> bool:
        # EMERGENCY 告警永不限速
        if severity == "EMERGENCY":
            now = datetime.now().timestamp()
            self._rate_limit.setdefault(alert_type, deque(maxlen=100)).append(now)
            return False

        if window is not None:
            w = window
        else:
            w = self._rate_limit_windows.get(severity, 60)

        if w <= 0:
            return False

        max_per = max_count if max_count is not None else self._rate_limit_max_per_window
        now = datetime.now().timestamp()
        timestamps = self._rate_limit.setdefault(alert_type, deque(maxlen=100))
        while timestamps and now - timestamps[0] >= w:
            timestamps.popleft()
        if len(timestamps) >= max_per:
            return True
        timestamps.append(now)

        # 清理空条目，防止 _rate_limit 字典无限增长
        if not timestamps:
            del self._rate_limit[alert_type]

        return False

    def _circuit_allows(self, provider: str) -> bool:
        cb = self._provider_circuit.get(provider)
        if cb is None:
            return True
        if not cb["open"]:
            return True
        if time.monotonic() - cb["opened_at"] > self._circuit_cooldown:
            return True
        return False

    def _circuit_record(self, provider: str, success: bool) -> None:
        cb = self._provider_circuit.get(provider)
        if cb is None:
            return
        if success:
            cb["failures"] = 0
            cb["open"] = False
            self._metrics.record("circuit_breaker_state", 0.0, labels={"provider": provider})
        else:
            cb["failures"] += 1
            if cb["failures"] >= self._circuit_threshold and not cb["open"]:
                cb["open"] = True
                cb["opened_at"] = time.monotonic()
                self._metrics.record("circuit_breaker_state", 1.0, labels={"provider": provider})
                logger.warning(
                    f"{provider} circuit breaker OPEN after {cb['failures']} failures "
                    f"(cooldown {self._circuit_cooldown}s)"
                )

    async def _send_with_retry(self, channel: str, alert_data: Dict[str, Any]) -> bool:
        """带重试的告警投递；返回 True 表示成功。"""
        if not self._circuit_allows(channel):
            logger.debug(f"{channel} circuit breaker open, skipping")
            return False

        for attempt in range(1 + self._retry_max):
            ok = False
            if channel == "webhook":
                ok = await self._send_webhook(alert_data)
            elif channel == "telegram":
                ok = await self._send_telegram(alert_data)
            elif channel == "email":
                ok = await self._send_email(alert_data)
            elif channel == "dingtalk":
                ok = await self._send_dingtalk(alert_data)
            elif channel == "feishu":
                ok = await self._send_feishu(alert_data)
            else:
                return False
            if ok:
                self._circuit_record(channel, True)
                return True
            if attempt < self._retry_max:
                await asyncio.sleep(self._retry_delay * (attempt + 1))
        self._circuit_record(channel, False)
        logger.warning(f"Alert delivery exhausted retries: channel={channel} type={alert_data.get('alert_type')}")
        return False

    def _fallback_to_file(self, alert_data: Dict[str, Any]) -> None:
        """所有通道失败 → 写入本地 JSONL 文件，后续可手动补发或审计。

        #241：记录带 pid。该目录历史上被单测写实盘污染过（11-19 起 86 行全是
        TEST_CRITICAL/TEST_INFO，真告警回执 0 条），带写入方才谈得上按方归因门禁。
        """
        try:
            os.makedirs(self._fallback_dir, exist_ok=True)
            date_str = datetime.now().strftime("%Y-%m-%d")
            path = os.path.join(self._fallback_dir, f"alerts_{date_str}.jsonl")
            record = {"pid": os.getpid(), "written_by": "alert_manager"}
            record.update(alert_data)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            logger.warning(f"Alert fallback written: {path}")
        except Exception as e:
            logger.error(f"Alert fallback write failed: {e}")

    async def _send_webhook(self, alert_data: Dict[str, Any]) -> bool:
        if "webhook" not in self._providers or not self._webhook_url:
            return False

        try:
            start_time = time.monotonic()
            response = await asyncio.to_thread(lambda: requests.post(
                self._webhook_url,
                json=alert_data,
                headers={"Content-Type": "application/json"},
                timeout=5
            ))
            latency_ms = (time.monotonic() - start_time) * 1000
            self._metrics.record("provider_latency_ms", latency_ms, labels={"provider": "webhook"})

            if response.status_code == 200:
                logger.info(f"Webhook alert sent: {alert_data['alert_type']}")
                return True
            else:
                logger.error(f"Webhook alert failed: {response.status_code}")
                return False
        except Exception as e:
            logger.error(f"Error sending webhook alert: {e}")
            return False

    async def _send_telegram(self, alert_data: Dict[str, Any]) -> bool:
        if "telegram" not in self._providers or not self._telegram_token or not self._telegram_chat_id:
            return False

        try:
            severity_emoji = {
                "DEBUG": "🔵",
                "INFO": "ℹ️",
                "WARNING": "⚠️",
                "ERROR": "❌",
                "CRITICAL": "🚨",
                "EMERGENCY": "🚨"
            }

            message = alert_data.get("message", "")
            severity = alert_data.get("severity", "INFO")
            formatted_message = f"{severity_emoji.get(severity, '')} {message}"

            url = f"https://api.telegram.org/bot{self._telegram_token}/sendMessage"
            # Telegram 在大陆网络直连不可达（本机实测 000）；复用 okx.proxy 走出海通道。
            # webhook 多为国内端点，仍保持直连，不套用此代理。
            proxies = None
            proxy = (self.config.get("okx") or {}).get("proxy")
            if proxy:
                proxies = {"http": proxy, "https": proxy}
            start_time = time.monotonic()
            response = await asyncio.to_thread(lambda: requests.post(
                url,
                data={
                    "chat_id": self._telegram_chat_id,
                    "text": formatted_message,
                    "parse_mode": "HTML"
                },
                timeout=5,
                proxies=proxies
            ))
            latency_ms = (time.monotonic() - start_time) * 1000
            self._metrics.record("provider_latency_ms", latency_ms, labels={"provider": "telegram"})

            if response.status_code == 200:
                logger.info("Telegram alert sent successfully")
                return True
            else:
                logger.error(f"Telegram alert failed: {response.status_code}")
                return False
        except Exception as e:
            logger.error(f"Error sending Telegram alert: {e}")
            return False

    async def _send_email(self, alert_data: Dict[str, Any]) -> bool:
        if "email" not in self._providers:
            return False

        email_config = self.config.get("email", {})
        if not email_config.get("smtp_server") or not email_config.get("username"):
            return False

        try:
            import smtplib
            import ssl
            from email.mime.text import MIMEText
            from email.mime.multipart import MIMEMultipart

            msg = MIMEMultipart()
            msg['From'] = email_config["username"]
            recipients = email_config.get("recipients", [])
            msg['To'] = ", ".join(recipients)

            severity = alert_data.get("severity", "INFO")
            alert_type = alert_data.get("alert_type", "ALERT")
            msg['Subject'] = f"[{severity}] {alert_type}"

            body = f"[{severity}] {alert_type}\n\n{alert_data.get('message', '')}"
            msg.attach(MIMEText(body, 'plain'))

            def _send():
                context = ssl.create_default_context()
                with smtplib.SMTP(email_config["smtp_server"], email_config.get("smtp_port", 587)) as server:
                    server.starttls(context=context)
                    server.login(email_config["username"], email_config["password"])
                    server.sendmail(email_config["username"], recipients, msg.as_string())

            start_time = time.monotonic()
            await asyncio.to_thread(_send)
            latency_ms = (time.monotonic() - start_time) * 1000
            self._metrics.record("provider_latency_ms", latency_ms, labels={"provider": "email"})

            logger.info("Email alert sent successfully")
            return True
        except Exception as e:
            logger.error(f"Error sending email alert: {e}")
            return False

    async def _send_dingtalk(self, alert_data: Dict[str, Any]) -> bool:
        if "dingtalk" not in self._providers:
            return False

        dingtalk_config = self.config.get("dingtalk", {})
        webhook_url = dingtalk_config.get("webhook_url")
        if not webhook_url:
            return False

        try:
            severity = alert_data.get("severity", "INFO")
            alert_type = alert_data.get("alert_type", "ALERT")
            message = alert_data.get("message", "")

            body = {
                "msgtype": "markdown",
                "markdown": {
                    "title": alert_type,
                    "text": f"**【{severity}】{alert_type}**\n\n{message}"
                },
                "at": {
                    "isAtAll": severity == "CRITICAL"
                }
            }

            start_time = time.monotonic()
            response = await asyncio.to_thread(
                lambda: requests.post(webhook_url, json=body, timeout=5)
            )
            latency_ms = (time.monotonic() - start_time) * 1000
            self._metrics.record("provider_latency_ms", latency_ms, labels={"provider": "dingtalk"})

            response.raise_for_status()

            result = response.json()
            if result.get("errcode") == 0:
                logger.info("DingTalk alert sent successfully")
                return True
            else:
                logger.error(f"DingTalk API error: {result.get('errmsg', 'unknown')}")
                return False
        except Exception as e:
            logger.error(f"Error sending DingTalk alert: {e}")
            return False

    async def _send_feishu(self, alert_data: Dict[str, Any]) -> bool:
        if "feishu" not in self._providers:
            return False

        feishu_config = self.config.get("feishu", {})
        webhook_url = feishu_config.get("webhook_url")
        if not webhook_url:
            return False

        try:
            severity = alert_data.get("severity", "INFO")
            alert_type = alert_data.get("alert_type", "ALERT")
            message = alert_data.get("message", "")

            body = {
                "msg_type": "text",
                "content": {
                    "text": f"[{severity}] {alert_type}\n\n{message}"
                }
            }

            start_time = time.monotonic()
            response = await asyncio.to_thread(
                lambda: requests.post(webhook_url, json=body, timeout=5)
            )
            latency_ms = (time.monotonic() - start_time) * 1000
            self._metrics.record("provider_latency_ms", latency_ms, labels={"provider": "feishu"})

            response.raise_for_status()

            result = response.json()
            if result.get("code") == 0:
                logger.info("Feishu alert sent successfully")
                return True
            else:
                logger.error(f"Feishu API error: {result.get('msg', 'unknown')}")
                return False
        except Exception as e:
            logger.error(f"Error sending Feishu alert: {e}")
            return False

    async def send_trade_signal_alert(self, signal_data: Dict[str, Any]):
        direction = signal_data.get('direction', 'UNKNOWN')
        symbol = signal_data.get('symbol', 'UNKNOWN')
        price = signal_data.get('price', 0.0)
        quantity = signal_data.get('quantity', 0.0)
        leverage = signal_data.get('leverage', 1)
        strategy_name = signal_data.get('strategy_name', 'UNKNOWN')

        message = f"📊 **Trade Signal**\n" \
                  f"Direction: {direction.upper()}\n" \
                  f"Symbol: {symbol}\n" \
                  f"Price: ${price:.4f}\n" \
                  f"Quantity: {quantity}\n" \
                  f"Leverage: {leverage}x\n" \
                  f"Strategy: {strategy_name}"

        await self.send_alert(
            alert_type="TRADE_SIGNAL",
            message=message,
            severity="INFO",
            symbol=symbol,
            metadata=signal_data
        )

    async def send_risk_alert(self, risk_type: str, message: str, symbol: str = "",
                              metadata: Dict[str, Any] = None):
        await self.send_alert(
            alert_type=f"RISK_{risk_type.upper()}",
            message=message,
            severity="WARNING",
            symbol=symbol,
            metadata=metadata
        )

    async def send_system_alert(self, system_type: str, message: str,
                                metadata: Dict[str, Any] = None,
                                severity: str = "WARNING"):
        # #149: routine system alerts default to WARNING; real failures must pass severity="ERROR"
        await self.send_alert(
            alert_type=f"SYSTEM_{system_type.upper()}",
            message=message,
            severity=severity,
            metadata=metadata
        )

    async def send_critical_alert(self, message: str, symbol: str = "",
                                  metadata: Dict[str, Any] = None):
        await self.send_alert(
            alert_type="CRITICAL",
            message=message,
            severity="CRITICAL",
            symbol=symbol,
            metadata=metadata
        )

    async def send_daily_summary(self, summary_data: Dict[str, Any]):
        message = f"📈 **Daily Trading Summary**\n" \
                  f"Total Trades: {summary_data.get('total_trades', 0)}\n" \
                  f"Win Rate: {summary_data.get('win_rate', 0):.1%}\n" \
                  f"Total PnL: ${summary_data.get('total_pnl', 0):.2f}\n" \
                  f"Max Win: ${summary_data.get('max_win', 0):.2f}\n" \
                  f"Max Loss: ${summary_data.get('max_loss', 0):.2f}"

        await self.send_alert(
            alert_type="DAILY_SUMMARY",
            message=message,
            severity="INFO",
            metadata=summary_data
        )

    def get_alert_history(self, limit: int = 50) -> list:
        # deque 已是 append 顺序（最新在末尾），直接反转取最新 limit 条
        return list(reversed(self._alert_history))[:limit]
