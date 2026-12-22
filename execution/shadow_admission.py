"""r219：被拒候选信号的只读影子记录器（不报价、不下单、不改风控）。

只记录开仓信号被门控拒绝时的公开决策字段，供离线反事实评估使用。
任何序列化/IO/配置异常都静默降级，绝不影响实盘信号链路。
"""
from __future__ import annotations

import json
import math
import os
import threading
from datetime import datetime
from typing import Any, Dict, Optional

DEFAULT_PATH = "data/shadow_admission.jsonl"


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def load_shadow_admission(config: Optional[Dict[str, Any]]):
    """默认off；config.execution.shadow_admission.enabled=true 才启用。"""
    cfg = ((config or {}).get("execution") or {}).get("shadow_admission") or {}
    enabled = cfg.get("enabled") is True
    return ShadowAdmissionRecorder(str(cfg.get("path") or DEFAULT_PATH), enabled=enabled)


class ShadowAdmissionRecorder:
    def __init__(self, path: str = DEFAULT_PATH, enabled: bool = False):
        self._path = str(path or DEFAULT_PATH)
        self._enabled = bool(enabled)
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self._enabled

    def record(self, signal: Dict[str, Any], reject_reason: str) -> bool:
        """仅记录开仓拒绝；方向/价格缺失或平仓信号跳过。返回是否成功写入。"""
        if not self._enabled:
            return False
        try:
            signal_type = str(signal.get("signal_type") or "")
            lowered = signal_type.lower()
            if any(token in lowered for token in ("close", "exit", "stop", "liquidat")):
                return False
            direction = str(signal.get("direction") or "").lower()
            price = _finite(signal.get("price"))
            symbol = str(signal.get("symbol") or "")
            strategy = str(signal.get("strategy_name", signal.get("strategy", "")) or "")
            if direction not in ("long", "short") or not price or price <= 0 or not symbol or not strategy:
                return False
            row = {
                "schema": "shadow_admission.v1",
                "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                "trace_id": str(signal.get("trace_id") or ""),
                "signal_id": str(signal.get("signal_id") or ""),
                "symbol": symbol, "strategy": strategy, "direction": direction,
                "price": price, "confidence": _finite(signal.get("confidence")),
                "quantity": _finite(signal.get("quantity")),
                "leverage": _finite(signal.get("leverage")),
                "signal_type": signal_type,
                "reject_reason": str(reject_reason or "")[:300],
            }
            parent = os.path.dirname(self._path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with self._lock:
                with open(self._path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            return True
        except Exception:
            return False
