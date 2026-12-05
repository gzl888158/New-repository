"""Qbot 实盘执行签字件：默认 OFF，所有资金参数只能由签字件收窄，不能放宽。

设计（与仓内 L0 签字文化一致）：
- 签字件 runtime/qbot/live_arm.json 由操作员用 `scripts/qbot_live_arm.py` 生成；
- 令牌不入文件：文件只存 `token_sha256`，运行时与环境变量 QBOT_LIVE_ARM_TOKEN 比对；
- 有效期 ≤ 7 天（强制周期复审）；过期 / 撤销 / 令牌不符 → 拒绝（fail-closed）；
- 限额只能 ≤ HARD_CAPS（代码硬上限），越界直接拒绝而不是夹取——语义不含糊。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Mapping, Tuple


class ArmError(RuntimeError):
    """签字件无效（消息含稳定原因码，供日志与测试断言）。"""


@dataclass(frozen=True)
class ArmLimits:
    actor: str
    request_id: str
    armed_until_ts: float
    max_order_usdt: float
    max_orders_per_min: int
    max_orders_per_day: int
    max_daily_loss_pct: float
    symbols: Tuple[str, ...]
    td_mode: str
    lever: float
    min_equity_usdt: float


HARD_CAPS = ArmLimits(
    actor="hard-caps",
    request_id="hard-caps",
    armed_until_ts=0.0,
    max_order_usdt=30.0,
    max_orders_per_min=30,
    max_orders_per_day=2000,
    max_daily_loss_pct=0.015,
    symbols=("BTC-USDT-SWAP", "ETH-USDT-SWAP"),
    td_mode="cross",
    lever=3.0,
    min_equity_usdt=50.0,    # 权益地板可以上调（更严），但签字不得低于此值
)

_MAX_WINDOW_S = 7 * 86400
_MIN_TOKEN_LEN = 16
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _parse_ts(value: object, field: str) -> float:
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise ArmError(f"timestamp_invalid:{field}:{value!r}") from exc
    if dt.tzinfo is None:
        raise ArmError(f"timestamp_naive:{field}")
    return dt.timestamp()


def _num(raw: dict, key: str) -> float:
    if key not in raw:
        raise ArmError(f"limits_missing:{key}")
    try:
        return float(raw[key])
    except (TypeError, ValueError) as exc:
        raise ArmError(f"limits_not_numeric:{key}") from exc


def load_arm(path: Path, env: Mapping[str, str], now: float) -> ArmLimits:
    """加载并校验签字件；任何一项不满足即 ArmError。"""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ArmError(f"arm_missing:{path}") from exc
    except ValueError as exc:
        raise ArmError(f"arm_unparsable:{path}") from exc
    if not isinstance(payload, dict):
        raise ArmError("arm_not_object")
    if payload.get("enabled") is not True:
        raise ArmError("not_enabled")

    actor = str(payload.get("actor") or "")
    if len(actor) < 3:
        raise ArmError("actor_missing")
    request_id = str(payload.get("request_id") or "")
    if not _REQUEST_ID_RE.match(request_id):
        raise ArmError("request_id_invalid")

    at_ts = _parse_ts(payload.get("at"), "at")
    until_ts = _parse_ts(payload.get("armed_until"), "armed_until")
    if until_ts <= now:
        raise ArmError(f"expired:{datetime.fromtimestamp(until_ts).isoformat()}")
    window = until_ts - at_ts
    if window <= 0 or window > _MAX_WINDOW_S:
        raise ArmError(f"window_too_long:{window / 86400:.1f}d")
    if at_ts > now + 300:
        raise ArmError("at_in_future")
    if until_ts - now > _MAX_WINDOW_S:
        raise ArmError(f"window_too_long:{window / 86400:.1f}d")

    token = str(env.get("QBOT_LIVE_ARM_TOKEN") or "")
    if len(token) < _MIN_TOKEN_LEN:
        raise ArmError("token_missing:QBOT_LIVE_ARM_TOKEN")
    expected = str(payload.get("token_sha256") or "").lower()
    if not hmac.compare_digest(token_sha256(token), expected):
        raise ArmError("token_mismatch")

    limits = payload.get("limits")
    if not isinstance(limits, dict):
        raise ArmError("limits_missing:section")

    max_order_usdt = _num(limits, "max_order_usdt")
    if not 0 < max_order_usdt <= HARD_CAPS.max_order_usdt:
        raise ArmError(f"limit_exceeds_hard_cap:max_order_usdt:{max_order_usdt}")
    per_min = int(_num(limits, "max_orders_per_min"))
    if not 1 <= per_min <= HARD_CAPS.max_orders_per_min:
        raise ArmError(f"limit_exceeds_hard_cap:max_orders_per_min:{per_min}")
    per_day = int(_num(limits, "max_orders_per_day"))
    if not 1 <= per_day <= HARD_CAPS.max_orders_per_day:
        raise ArmError(f"limit_exceeds_hard_cap:max_orders_per_day:{per_day}")
    daily_loss_pct = _num(limits, "max_daily_loss_pct")
    if not 0 < daily_loss_pct <= HARD_CAPS.max_daily_loss_pct:
        raise ArmError(f"limit_exceeds_hard_cap:max_daily_loss_pct:{daily_loss_pct}")
    symbols_raw = limits.get("symbols")
    if not isinstance(symbols_raw, list) or not symbols_raw:
        raise ArmError("limits_missing:symbols")
    symbols = tuple(str(s) for s in symbols_raw)
    for sym in symbols:
        if sym not in HARD_CAPS.symbols:
            raise ArmError(f"limit_exceeds_hard_cap:symbol:{sym}")
    td_mode = str(limits.get("td_mode") or "cross")
    if td_mode not in ("cross", "isolated"):
        raise ArmError(f"limit_exceeds_hard_cap:td_mode:{td_mode}")
    lever = _num(limits, "lever")
    if not 1.0 <= lever <= HARD_CAPS.lever:
        raise ArmError(f"limit_exceeds_hard_cap:lever:{lever}")
    min_equity = _num(limits, "min_equity_usdt")
    if min_equity < HARD_CAPS.min_equity_usdt:
        raise ArmError(f"limit_below_floor:min_equity_usdt:{min_equity}")

    return ArmLimits(actor=actor, request_id=request_id, armed_until_ts=until_ts,
                     max_order_usdt=max_order_usdt, max_orders_per_min=per_min,
                     max_orders_per_day=per_day,
                     max_daily_loss_pct=daily_loss_pct, symbols=symbols,
                     td_mode=td_mode, lever=lever, min_equity_usdt=min_equity)
