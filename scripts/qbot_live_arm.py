"""Qbot 实盘签字件 CLI（生成 / 撤销 / 查看）。

用法（生成，令牌只经环境变量，不入文件）：
    export QBOT_LIVE_ARM_TOKEN=$(python -c "import secrets;print(secrets.token_hex(24))")
    .venv/Scripts/python.exe scripts/qbot_live_arm.py arm --actor "你的名字" \
        --request-id live-exec-20261204-01 --days 2 --max-order-usdt 20

用法（撤销）：
    .venv/Scripts/python.exe scripts/qbot_live_arm.py revoke --actor "你的名字"

写入后立即用与运行器相同的 load_arm 自检（令牌配对 + 窗口 + 硬上限），
自检不通过则不落盘。回执打印 token_sha256 前 12 位，绝不打印令牌本身。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from qbot.live_arm import HARD_CAPS, load_arm, token_sha256  # noqa: E402
from qbot.state import atomic_write_json  # noqa: E402

DEFAULT_ARM = ROOT / "runtime" / "qbot" / "live_arm.json"


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _check(name: str, value: float, cap: float) -> None:
    if not 0 < value <= cap:
        raise SystemExit(f"[arm] 拒绝：{name}={value} 超出代码硬上限 {cap}")


def cmd_arm(args) -> int:
    token = os.environ.get("QBOT_LIVE_ARM_TOKEN") or ""
    if len(token) < 16:
        raise SystemExit("[arm] 拒绝：先设置 QBOT_LIVE_ARM_TOKEN（>=16 字符）")
    if not args.actor.strip():
        raise SystemExit("[arm] 拒绝：--actor 必填（签字人）")
    if not 0 < args.days <= 7:
        raise SystemExit("[arm] 拒绝：--days 必须在 (0, 7]（强制周期复审）")
    _check("max-order-usdt", args.max_order_usdt, HARD_CAPS.max_order_usdt)
    _check("max-orders-per-min", args.max_orders_per_min,
           HARD_CAPS.max_orders_per_min)
    _check("max-orders-per-day", args.max_orders_per_day,
           HARD_CAPS.max_orders_per_day)
    _check("max-daily-loss-pct", args.max_daily_loss_pct,
           HARD_CAPS.max_daily_loss_pct)
    _check("lever", args.lever, HARD_CAPS.lever)
    if args.min_equity_usdt < HARD_CAPS.min_equity_usdt:
        raise SystemExit(f"[arm] 拒绝：min-equity-usdt 不得低于 {HARD_CAPS.min_equity_usdt}")
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    bad = [s for s in symbols if s not in HARD_CAPS.symbols]
    if bad:
        raise SystemExit(f"[arm] 拒绝：symbols 不在硬允许集 {HARD_CAPS.symbols}: {bad}")
    if args.td_mode not in ("cross", "isolated"):
        raise SystemExit("[arm] 拒绝：--td-mode 仅 cross/isolated")

    now = datetime.now(timezone.utc)
    payload = {
        "enabled": True,
        "actor": args.actor.strip(),
        "request_id": args.request_id,
        "at": _iso(now),
        "armed_until": _iso(now + timedelta(days=args.days)),
        "token_sha256": token_sha256(token),
        "limits": {
            "max_order_usdt": args.max_order_usdt,
            "max_orders_per_min": args.max_orders_per_min,
            "max_orders_per_day": args.max_orders_per_day,
            "max_daily_loss_pct": args.max_daily_loss_pct,
            "symbols": symbols,
            "td_mode": args.td_mode,
            "lever": args.lever,
            "min_equity_usdt": args.min_equity_usdt,
        },
    }
    out = Path(args.out) if args.out else DEFAULT_ARM
    atomic_write_json(out, payload)
    # 自检：与运行时同一套校验（含令牌配对），不通过则撤回文件
    try:
        arm = load_arm(out, os.environ, now.timestamp())
    except Exception as exc:
        out.unlink(missing_ok=True)
        raise SystemExit(f"[arm] 自检失败，已撤回: {exc}")
    print(json.dumps({
        "status": "ARMED",
        "path": str(out),
        "actor": arm.actor,
        "request_id": arm.request_id,
        "armed_until": _iso(datetime.fromtimestamp(arm.armed_until_ts, timezone.utc)),
        "limits": payload["limits"],
        "token_sha256_12": payload["token_sha256"][:12],
    }, ensure_ascii=False))
    return 0


def cmd_revoke(args) -> int:
    out = Path(args.out) if args.out else DEFAULT_ARM
    atomic_write_json(out, {
        "enabled": False,
        "revoked_at": _iso(datetime.now(timezone.utc)),
        "actor": args.actor.strip() or "unknown",
        "note": "revoked by qbot_live_arm.py; load_arm 一律拒绝 not_enabled",
    })
    print(json.dumps({"status": "REVOKED", "path": str(out)}, ensure_ascii=False))
    return 0


def cmd_show(args) -> int:
    out = Path(args.out) if args.out else DEFAULT_ARM
    if not out.exists():
        print(json.dumps({"status": "ABSENT", "path": str(out)}))
        return 0
    payload = json.loads(out.read_text(encoding="utf-8-sig"))
    if isinstance(payload, dict) and payload.get("token_sha256"):
        payload = dict(payload)
        payload["token_sha256"] = str(payload["token_sha256"])[:12] + "…"
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Qbot live arm artifact CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_arm = sub.add_parser("arm", help="生成签字件")
    p_arm.add_argument("--actor", default="")
    p_arm.add_argument("--request-id", default="")
    p_arm.add_argument("--days", type=float, default=2.0)
    p_arm.add_argument("--max-order-usdt", type=float, default=20.0)
    p_arm.add_argument("--max-orders-per-min", type=int, default=10)
    p_arm.add_argument("--max-orders-per-day", type=int, default=100)
    p_arm.add_argument("--max-daily-loss-pct", type=float, default=0.015)
    p_arm.add_argument("--symbols", default="BTC-USDT-SWAP,ETH-USDT-SWAP")
    p_arm.add_argument("--td-mode", default="cross")
    p_arm.add_argument("--lever", type=float, default=2.0)
    p_arm.add_argument("--min-equity-usdt", type=float, default=200.0)
    p_arm.add_argument("--out", default=None)

    p_rev = sub.add_parser("revoke", help="撤销签字件")
    p_rev.add_argument("--actor", default="")
    p_rev.add_argument("--out", default=None)

    p_show = sub.add_parser("show", help="查看签字件（脱敏）")
    p_show.add_argument("--out", default=None)

    args = parser.parse_args()
    if args.cmd == "arm":
        if not args.request_id or len(args.request_id) < 8:
            raise SystemExit("[arm] 拒绝：--request-id 必填且 >=8 字符（如 live-exec-20261204-01）")
        return cmd_arm(args)
    if args.cmd == "revoke":
        return cmd_revoke(args)
    return cmd_show(args)


if __name__ == "__main__":
    raise SystemExit(main())
