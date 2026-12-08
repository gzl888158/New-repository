"""r133 纸面镜像 MVP：干跑（shadow）/ 并行镜像（mirror）单实现。

三种模式（由 config.execution.shadow_mirror.mode 或环境变量 OKXQT_SHADOW_MIRROR 控制）：
- off（默认）：完全不介入，零开销零副作用；
- mirror：记录每笔已通过全部门禁的最终委托（价格/数量/类型/杠杆/盘口参考）后，
  实盘照常提交——影子记录用于与真实成交价对照（执行质量、纸面 PnL）；
- shadow：只记录、不提交。订单以 REJECTED(shadow_mode) 落 orders.db，交易所零委托。

影子账本 data/shadow_mirror.jsonl 每行一条 JSON；追加失败 fail-open（不阻断交易）。
纯观测：无网络、无交易所写操作、不改任何交易判定。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from typing import Any, Dict, Optional

DEFAULT_PATH = "data/shadow_mirror.jsonl"
_MODES = ("off", "shadow", "mirror")


class ShadowMirror:
    def __init__(self, path: str = DEFAULT_PATH, mode: str = "off"):
        mode = str(mode or "off").strip().lower()
        if mode in ("1", "true", "on"):
            mode = "shadow"
        self._path = path
        self._mode = mode if mode in _MODES else "off"
        self._lock = threading.Lock()
        self._seq = 0

    @property
    def mode(self) -> str:
        return self._mode

    def is_enabled(self) -> bool:
        return self._mode in ("shadow", "mirror")

    def is_shadow(self) -> bool:
        return self._mode == "shadow"

    def record(self, order_data: Dict[str, Any], ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """记录一条影子委托；返回写入行（失败返回 None，不抛异常）。"""
        if not self.is_enabled():
            return None
        ticker = ctx.get("prefetched_ticker") or {}
        with self._lock:
            self._seq += 1
            row = {
                "ts": datetime.now().isoformat(),
                "seq": self._seq,
                "mode": self._mode,
                "trace_id": order_data.get("trace_id", ""),
                "order_id": ctx.get("order_id", ""),
                "cl_ord_id": ctx.get("clordid", ""),
                "symbol": ctx.get("symbol", ""),
                "direction": ctx.get("direction", ""),
                "pos_side": ctx.get("pos_side", ""),
                "side": ctx.get("side", ""),
                "order_type": ctx.get("order_type", ""),
                "signal_type": ctx.get("signal_type", ""),
                "strategy": ctx.get("strategy_name", ""),
                "quantity": ctx.get("quantity", 0),
                "price": ctx.get("price", 0),
                "leverage": ctx.get("leverage", 1),
                "reduce_only": bool(ctx.get("is_close_signal", False)),
                "quote": {
                    "last": ticker.get("last"),
                    "bid": ticker.get("bidPx"),
                    "ask": ticker.get("askPx"),
                },
            }
            try:
                parent = os.path.dirname(self._path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(self._path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
            except Exception:
                return None
            return row


def load_shadow_mirror(config: Optional[Dict[str, Any]]) -> ShadowMirror:
    """从 config.execution.shadow_mirror 构建；环境变量优先（仅进程启动时读取一次）。"""
    cfg = ((config or {}).get("execution") or {}).get("shadow_mirror") or {}
    mode = cfg.get("mode", "off")
    if cfg.get("enabled") is True and str(mode).lower() in ("off", ""):
        mode = "shadow"
    env = os.environ.get("OKXQT_SHADOW_MIRROR")
    if env:
        mode = env
    return ShadowMirror(path=str(cfg.get("path") or DEFAULT_PATH), mode=str(mode))
