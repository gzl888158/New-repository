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

from .metrics_collector import get_metrics_collector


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
        self._fallback_dir = notif.get("alert_fallback_dir", "data/alerts_failed")
        self._provider_circuit: Dict[str, Dict[str, Any]] = {
            p: {"failures": 0, "open": False, "opened_at": 0.0}
            for p in ("webhook", "telegram", "email", "dingtalk", "feishu")
        }
        self._circuit_threshold = notif.get("circuit_breaker_threshold", 5)
        self._circuit_cooldown = notif.get("circuit_breaker_cooldown", 60.0)

        self._metrics = get_metrics_collector()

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

        dispatch_tasks = []
        for provider in self._providers:
            if provider == "webhook" and self._webhook_url:
                dispatch_tasks.append(self._send_with_retry("webhook", alert_data))
            elif provider == "telegram" and self._telegram_token and self._telegram_chat_id:
                dispatch_tasks.append(self._send_with_retry("telegram", alert_data))
            elif provider in ("email", "dingtalk", "feishu") and (self.config.get("notification", {}).get("channels", {}).get(provider) or {}).get("enabled", True):
                dispatch_tasks.append(self._send_with_retry(provider, alert_data))

        if dispatch_tasks:
            results = await asyncio.gather(*dispatch_tasks, return_exceptions=True)
            if all(r is not True for r in results):
                self._metrics.record("alerts_failed_total", 1.0)
                self._fallback_to_file(alert_data)
                # #105：投递失败必须可检测——高危告警所有通道失败落 error 日志，避免静默丢失
                if severity in ("CRITICAL", "EMERGENCY"):
                    logger.critical(
                        f"[alert-delivery] {severity} 告警所有通道投递失败，已写 fallback: "
                        f"{alert_type}: {message[:120]}")
            else:
                self._metrics.record("alerts_sent_total", 1.0)
        else:
            if not self._no_provider_warned:
                self._no_provider_warned = True
                logger.warning("No alert providers configured with credentials")
            # #105：无投递通道时高危告警必须可检测
            if severity in ("CRITICAL", "EMERGENCY"):
                logger.critical(
                    f"[alert-delivery] {severity} 告警无投递通道（provider 未配置）: "
                    f"{alert_type}: {message[:120]}")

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
        """所有通道失败 → 写入本地 JSONL 文件，后续可手动补发或审计。"""
        try:
            os.makedirs(self._fallback_dir, exist_ok=True)
            date_str = datetime.now().strftime("%Y-%m-%d")
            path = os.path.join(self._fallback_dir, f"alerts_{date_str}.jsonl")
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(alert_data, ensure_ascii=False, default=str) + "\n")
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
            start_time = time.monotonic()
            response = await asyncio.to_thread(lambda: requests.post(
                url,
                data={
                    "chat_id": self._telegram_chat_id,
                    "text": formatted_message,
                    "parse_mode": "HTML"
                },
                timeout=5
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