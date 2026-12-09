"""r147 影子信号镜 Step 1：risk_gate 之前的信号→意图落账（含将被拒的单，零交易所委托）。

背景：r133 影子镜像挂在 `_submit_and_finalize`（全部门禁之后），暂停期间没有订单能走到
那里——账本 0 样本，Stage 1 无法开窗。本模块把取证面前移到 `_run_risk_check` 入口：

- 每条到达风控边界的信号先落一行 `intent`（event=intent，phase=pre_risk_gate），
  随后落一行 `verdict`（passed / blocked + 拒绝词；异常时为 exception）；
- 被暂停拦下的信号因此**也有样本**（verdict=blocked，reason=trading_paused:…），
  这正是“若恢复交易会发生什么”的纸面输入（Step 2 虚拟撮合消费）；
- 纯观测：无网络、无交易所写、不触达执行器；任何失败静默降级，不阻断信号链路。

开关与 r133 一致：`execution.shadow_mirror.mode` 或环境变量 `OKXQT_SHADOW_MIRROR`
（off 默认；shadow/mirror 均启用）。账本默认 `data/shadow_intents.jsonl`（append-only JSONL），
可用 `execution.shadow_mirror.intent_path` 覆盖。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from typing import Any, Dict, Optional

DEFAULT_PATH = "data/shadow_intents.jsonl"
_MODES = ("off", "shadow", "mirror")


def _num(value: Any) -> Optional[float]:
    """宽松数值化：坏值/NaN/Inf → None（JSON 可序列化）。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


class ShadowIntentRecorder:
    def __init__(self, path: str = DEFAULT_PATH, mode: str = "off"):
        mode = str(mode or "off").strip().lower()
        if mode in ("1", "true", "on"):
            mode = "shadow"
        self._path = str(path or DEFAULT_PATH)
        self._mode = mode if mode in _MODES else "off"
        self._lock = threading.Lock()
        self._seq = 0

    @property
    def mode(self) -> str:
        return self._mode

    def is_enabled(self) -> bool:
        return self._mode in ("shadow", "mirror")

    def record_intent(self, signal_dict: Dict[str, Any],
                      is_close_sig: bool = False) -> Optional[str]:
        """risk_gate 之前调用：落一行意图。返回 intent_id；off/失败返回 None（不抛）。"""
        if not self.is_enabled():
            return None
        try:
            with self._lock:
                self._seq += 1
                intent_id = f"SI{self._seq:08d}"
                row = {
                    "ts": datetime.now().isoformat(),
                    "event": "intent",
                    "seq": self._seq,
                    "intent_id": intent_id,
                    "mode": self._mode,
                    "phase": "pre_risk_gate",
                    "trace_id": str(signal_dict.get("trace_id") or ""),
                    "signal_id": str(signal_dict.get("signal_id") or ""),
                    "symbol": str(signal_dict.get("symbol") or ""),
                    "strategy": str(signal_dict.get(
                        "strategy_name", signal_dict.get("strategy", "")) or ""),
                    "signal_type": str(signal_dict.get("signal_type") or ""),
                    "direction": str(signal_dict.get("direction") or ""),
                    "order_type": str(signal_dict.get("order_type") or ""),
                    "price": _num(signal_dict.get("price")),
                    "quantity": _num(signal_dict.get("quantity")),
                    "leverage": _num(signal_dict.get("leverage")),
                    "confidence": _num(signal_dict.get("confidence")),
                    "is_close": bool(is_close_sig),
                }
                self._append_locked(row)
                return intent_id
        except Exception:
            return None

    def record_verdict(self, intent_id: Optional[str], verdict: str, reason: str = "") -> None:
        """risk_gate 判定后调用：落一行结论（passed/blocked/exception + 原因）。不抛。"""
        if not self.is_enabled() or not intent_id:
            return
        try:
            row = {
                "ts": datetime.now().isoformat(),
                "event": "verdict",
                "intent_id": str(intent_id),
                "mode": self._mode,
                "verdict": str(verdict or ""),
                "reason": str(reason or "")[:300],
            }
            with self._lock:
                self._append_locked(row)
        except Exception:
            pass

    def _append_locked(self, row: Dict[str, Any]) -> None:
        parent = os.path.dirname(self._path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self._path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_shadow_intent(config: Optional[Dict[str, Any]]) -> ShadowIntentRecorder:
    """从 config.execution.shadow_mirror 构建；环境变量优先（与 r133 load_shadow_mirror 同口径）。"""
    cfg = ((config or {}).get("execution") or {}).get("shadow_mirror") or {}
    mode = cfg.get("mode", "off")
    if cfg.get("enabled") is True and str(mode).lower() in ("off", ""):
        mode = "shadow"
    env = os.environ.get("OKXQT_SHADOW_MIRROR")
    if env:
        mode = env
    return ShadowIntentRecorder(
        path=str(cfg.get("intent_path") or DEFAULT_PATH), mode=str(mode))
