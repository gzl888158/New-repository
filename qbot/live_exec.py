"""Qbot 实盘执行器：签字限额内的下单/撤单/对账/全平（默认 dry-run 不出单）。

三条铁律：
1. 归属：clOrdId 一律 "qbot" 前缀（主系统是 "okxqt"）；撤单/清场只碰 qbot 前缀，
   外部单一律不撤（2026-11-16 事故教训）。
2. 排他：preflight 要求目标标的零外仓、零外挂单、零条件单，L0 未启用、风控未暂停、
   权益 >= 签字地板；任一项不满足直接拒绝启动。
3. 收窄：单笔名义/频率/日单量以签字件为上限（签字件本身受 HARD_CAPS 约束），
   越界即抛错；dry_run 下绝不调用下单接口。
"""
from __future__ import annotations

import re
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Deque, Dict, List, Optional

from .live_arm import ArmLimits, token_sha256  # noqa: F401 (token_sha256 供脚本复用)
from .state import iso_now, read_json_opt

CLORDID_PREFIX = "qbot"
_ALNUM = re.compile(r"[^A-Za-z0-9]")


class LiveExecError(RuntimeError):
    """实盘执行拒绝/失败（消息含稳定原因码）。"""


def build_clordid(stamp: str, seq: int) -> str:
    """qbot 前缀 + 日期戳 + 序号；去非字母数字，<=32 字符。"""
    core = _ALNUM.sub("", f"{stamp}{seq:04d}")
    return (CLORDID_PREFIX + core)[:32]


def is_qbot_order(cl_ord_id: object) -> bool:
    cid = str(cl_ord_id or "")
    return len(cid) > len(CLORDID_PREFIX) and cid.startswith(CLORDID_PREFIX)


def _fmt(value: float) -> str:
    text = ("%.10f" % float(value)).rstrip("0").rstrip(".")
    return text or "0"


class LiveExecutor:
    def __init__(self, client, instruments: Dict[str, object], caps: ArmLimits,
                 data_dir: Path, dry_run: bool = False, now_fn=time.time) -> None:
        self.client = client
        self.instruments = instruments
        self.caps = caps
        self.data_dir = Path(data_dir)
        self.dry_run = bool(dry_run)
        self._now = now_fn
        self._pos_mode = "net_mode"
        self._order_ts: Deque[float] = deque(maxlen=10000)
        self._day: Dict[str, int] = {}
        self._seq = 0
        self.dry_orders: List[dict] = []

    # ---- 预检（排他 + 磁盘门禁） -----------------------------------
    def preflight(self) -> dict:
        ks = read_json_opt(self.data_dir / "kill_switch_state.json")
        if not isinstance(ks, dict):
            raise LiveExecError(f"kill_switch_unreadable:{self.data_dir}")
        if bool(ks.get("enabled")):
            raise LiveExecError(f"kill_switch_enabled:{ks.get('reason')}")
        rs = read_json_opt(self.data_dir / "risk_status.json")
        if not isinstance(rs, dict):
            raise LiveExecError(f"risk_status_unreadable:{self.data_dir}")
        if bool(rs.get("is_paused")):
            raise LiveExecError("risk_paused")

        config = self.client.account_config()
        pos_mode = str(config.get("posMode") or "")
        if pos_mode not in ("net_mode", "long_short_mode"):
            raise LiveExecError(f"pos_mode_invalid:{pos_mode!r}")
        self._pos_mode = pos_mode

        positions = self.client.positions()
        for row in positions:
            sym = str(row.get("instId"))
            if sym in self.caps.symbols and abs(self._num(row.get("pos"))) > 0:
                raise LiveExecError(f"foreign_position:{sym}")
        pending = self.client.pending_orders()
        for row in pending:
            sym = str(row.get("instId"))
            if sym in self.caps.symbols:
                raise LiveExecError(f"foreign_pending:{sym}")
        algo = self.client.algo_pending_orders()
        for row in algo:
            sym = str(row.get("instId"))
            if sym in self.caps.symbols:
                raise LiveExecError(f"foreign_algo_pending:{sym}")

        eq = float(self.client.usdt_balance().get("eq") or 0.0)
        if eq < self.caps.min_equity_usdt:
            raise LiveExecError(
                f"insufficient_equity:{eq:.2f}<{self.caps.min_equity_usdt:.2f}")
        return {"pos_mode": pos_mode, "equity": eq, "foreign_positions": [],
                "account_pending_orders": len(pending), "checked_at": iso_now()}

    @staticmethod
    def _num(value: object, default: float = 0.0) -> float:
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    # ---- 下单 ------------------------------------------------------
    def _check_rate(self, now: float) -> None:
        per_min = sum(1 for ts in self._order_ts if ts >= now - 60.0)
        if per_min >= self.caps.max_orders_per_min:
            raise LiveExecError(
                f"order_rate_min:{per_min}>={self.caps.max_orders_per_min}")
        day = datetime.fromtimestamp(now).strftime("%Y%m%d")
        if self._day.get(day, 0) >= self.caps.max_orders_per_day:
            raise LiveExecError(
                f"order_rate_day:{self._day.get(day, 0)}>={self.caps.max_orders_per_day}")

    def _record_order(self, now: float) -> None:
        self._order_ts.append(now)
        day = datetime.fromtimestamp(now).strftime("%Y%m%d")
        self._day[day] = self._day.get(day, 0) + 1

    def place(self, symbol: str, side: str, ord_type: str, qty_base: float,
              px: Optional[float] = None, ref_px: float = 0.0, strategy: str = "",
              tag: str = "", ttl_ticks: int = 0, reduce_only: bool = False) -> dict:
        if symbol not in self.caps.symbols:
            raise LiveExecError(f"symbol_not_armed:{symbol}")
        instrument = self.instruments.get(symbol)
        if instrument is None:
            raise LiveExecError(f"instrument_unknown:{symbol}")
        if side not in ("buy", "sell"):
            raise LiveExecError(f"bad_side:{side}")
        if ord_type not in ("market", "limit"):
            raise LiveExecError(f"bad_ord_type:{ord_type}")
        now = self._now()
        self._check_rate(now)

        contracts = instrument.base_to_contracts(qty_base)  # type: ignore[attr-defined]
        lot = instrument.lot_sz  # type: ignore[attr-defined]
        contracts = round(contracts / lot) * lot if lot > 0 else contracts
        if contracts + 1e-12 < instrument.min_sz:  # type: ignore[attr-defined]
            raise LiveExecError(f"below_min_sz:{contracts}")
        if ord_type == "limit" and (px is None or float(px) <= 0):
            raise LiveExecError("px_required")
        if ref_px and ref_px > 0:
            notional = qty_base * ref_px
            if notional > self.caps.max_order_usdt + 1e-9:
                raise LiveExecError(
                    f"order_notional_cap:{notional:.2f}>{self.caps.max_order_usdt:.2f}")

        self._seq += 1
        cl_ord_id = build_clordid(datetime.fromtimestamp(now).strftime("%Y%m%d"),
                                  self._seq)
        body: Dict[str, str] = {
            "instId": symbol,
            "tdMode": self.caps.td_mode,
            "side": side,
            "ordType": ord_type,
            "sz": _fmt(contracts),
            "clOrdId": cl_ord_id,
        }
        if self.caps.td_mode == "isolated":
            body["lever"] = _fmt(self.caps.lever)
        if reduce_only:
            body["reduceOnly"] = "true"
        if self._pos_mode == "long_short_mode":
            if reduce_only:
                body["posSide"] = "long" if side == "sell" else "short"
            else:
                body["posSide"] = "long" if side == "buy" else "short"
        if ord_type == "limit":
            body["px"] = _fmt(float(px))  # type: ignore[arg-type]

        order = {
            "cl_ord_id": cl_ord_id, "inst_id": symbol, "side": side,
            "ord_type": ord_type, "sz_contracts": contracts,
            "px": float(px) if px is not None else None,
            "reduce_only": reduce_only, "strategy": strategy, "tag": tag,
            "ttl_ticks": ttl_ticks, "ts": now, "dry_run": self.dry_run,
        }
        if self.dry_run:
            self.dry_orders.append(dict(order))
            return order
        try:
            resp = self.client.place_order(body)
        except Exception as exc:
            raise LiveExecError(f"place_failed:{type(exc).__name__}:{exc}") from exc
        self._record_order(now)
        order["resp"] = resp
        return order

    def poll_order(self, inst_id: str, cl_ord_id: str) -> dict:
        try:
            return self.client.get_order(inst_id, cl_ord_id=cl_ord_id)
        except Exception as exc:
            raise LiveExecError(f"poll_failed:{type(exc).__name__}:{exc}") from exc

    # ---- 撤单（只碰 qbot 前缀） ------------------------------------
    def cancel(self, inst_id: str, cl_ord_id: str) -> dict:
        if not is_qbot_order(cl_ord_id):
            raise LiveExecError(f"not_qbot_order:{cl_ord_id}")
        try:
            return self.client.cancel_order(inst_id, cl_ord_id=cl_ord_id)
        except Exception as exc:
            raise LiveExecError(f"cancel_failed:{type(exc).__name__}:{exc}") from exc

    def cancel_all_qbot(self) -> List[str]:
        cancelled: List[str] = []
        try:
            pending = self.client.pending_orders()
        except Exception as exc:
            raise LiveExecError(f"pending_unreadable:{type(exc).__name__}:{exc}") from exc
        for row in pending:
            cid = str(row.get("clOrdId") or "")
            if not is_qbot_order(cid):
                continue
            sym = str(row.get("instId"))
            self.client.cancel_order(sym, cl_ord_id=cid)
            cancelled.append(cid)
        return cancelled

    # ---- 对账与全平 ------------------------------------------------
    def reconcile(self, tracked: Dict[str, float]) -> dict:
        try:
            positions = self.client.positions()
        except Exception as exc:
            raise LiveExecError(f"positions_unreadable:{type(exc).__name__}:{exc}") from exc
        exch_contracts: Dict[str, float] = {}
        for row in positions:
            sym = str(row.get("instId"))
            if sym in self.caps.symbols:
                exch_contracts[sym] = exch_contracts.get(sym, 0.0) + self._num(row.get("pos"))
        drift: List[tuple] = []
        for sym in self.caps.symbols:
            instrument = self.instruments.get(sym)
            if instrument is None:
                continue
            ct_val = instrument.ct_val  # type: ignore[attr-defined]
            lot = instrument.lot_sz  # type: ignore[attr-defined]
            tracked_contracts = tracked.get(sym, 0.0) / ct_val if ct_val else 0.0
            exch = exch_contracts.get(sym, 0.0)
            tol = max(0.5 * lot, 1e-9) + 1e-9
            if abs(exch - tracked_contracts) > tol:
                drift.append((sym, exch * ct_val, tracked.get(sym, 0.0)))
        return {"drift": drift, "checked_at": iso_now()}

    def flatten_tracked(self, tracked: Dict[str, float],
                        touch: Dict[str, tuple], reason: str = "qbot_flatten") -> List[dict]:
        """只按自记仓位 reduceOnly 市价全平；不做无依据的反向开仓。"""
        orders: List[dict] = []
        for sym, qty in tracked.items():
            if abs(qty) <= 1e-12 or sym not in self.caps.symbols:
                continue
            side = "sell" if qty > 0 else "buy"
            ref = touch.get(sym)
            ref_px = (float(ref[0]) + float(ref[1])) / 2.0 if ref else 0.0
            orders.append(self.place(sym, side, "market", qty_base=abs(qty),
                                     ref_px=ref_px, strategy="qbot_l0", tag=reason,
                                     reduce_only=True))
        return orders
