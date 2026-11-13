"""外部告警推送：优先 Telegram，其次 Webhook；未配置或失败时落本地 outbox，保证告警不丢。

用法：python scripts/ops/alert_push.py [级别] [标题] [现象] [已执行动作]
环境变量：TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID 或 ALERT_WEBHOOK
"""
import json
import os
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTBOX = ROOT / "data" / "alerts_outbox.jsonl"

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except Exception:  # dotenv 不可用时仅依赖进程环境变量
    pass


def _post(url: str, payload: dict, timeout: float = 8.0) -> bool:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status < 300


def push_alert(level: str, title: str, detail: str = "", action: str = "", source: str = "ops") -> dict:
    """发送一条告警；无论是否送达都写入 outbox（含送达状态与失败原因）。"""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    webhook = os.getenv("ALERT_WEBHOOK", "").strip()
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    text = f"[{level}] {title}\n时间: {ts}\n现象: {detail or '无'}\n已执行: {action or '无'}\n来源: {source}"

    delivered, channel, err = False, "outbox", ""
    try:
        if token and chat:
            channel = "telegram"
            delivered = _post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                {"chat_id": chat, "text": text, "disable_web_page_preview": True},
            )
        elif webhook:
            channel = "webhook"
            delivered = _post(webhook, {"text": text, "level": level, "title": title, "source": source})
        else:
            err = "no_channel_configured"
    except Exception as exc:  # 网络/HTTP 异常都要留证，不向上抛
        err = f"{type(exc).__name__}: {exc}"

    record = {
        "ts": ts,
        "level": level,
        "title": title,
        "detail": detail,
        "action": action,
        "source": source,
        "channel": channel,
        "delivered": delivered,
        "error": err,
    }
    try:
        OUTBOX.parent.mkdir(parents=True, exist_ok=True)
        with OUTBOX.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return record


if __name__ == "__main__":
    import sys

    lvl = sys.argv[1] if len(sys.argv) > 1 else "INFO"
    title = sys.argv[2] if len(sys.argv) > 2 else "告警通道联调"
    detail = sys.argv[3] if len(sys.argv) > 3 else "验证 telegram/webhook 是否可达"
    todo = sys.argv[4] if len(sys.argv) > 4 else "无"
    print(json.dumps(push_alert(lvl, title, detail, todo, source="manual"), ensure_ascii=False))
