"""r228: 交易所真实成交/账单的持久化幂等认领账本（不参与交易放行）。

先落唯一键再记账；同一 fill 被 algo/order_tracking/ghost 重复看到时只认领一次。
本模块只提供存储/状态机，尚未接入运行时写入路径。
"""
from __future__ import annotations

import sqlite3
import time
from typing import Any, Dict, Optional, Tuple


_SCHEMA = """
CREATE TABLE IF NOT EXISTS authoritative_fill_ledger (
    claim_key TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    source TEXT NOT NULL,
    ord_id TEXT DEFAULT '',
    trade_id TEXT DEFAULT '',
    bill_ts_ms INTEGER DEFAULT 0,
    gross_pnl REAL NOT NULL DEFAULT 0,
    fee REAL NOT NULL DEFAULT 0,
    size REAL NOT NULL DEFAULT 0,
    px REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    applied_trade_id TEXT DEFAULT '',
    created_at REAL NOT NULL,
    applied_at REAL
)
"""


def okx_fill_key(fill: Dict[str, Any]) -> str:
    """OKX fills 中一个 fill 由 ordId+tradeId（或fillTime）唯一标识。"""
    ord_id = str(fill.get("ordId") or fill.get("ord_id") or "")
    trade_id = str(fill.get("tradeId") or fill.get("trade_id") or "")
    if not trade_id:
        trade_id = str(fill.get("fillTime") or fill.get("ts") or "")
    return f"okx_fill:{ord_id}:{trade_id}"


def okx_bill_key(bill: Dict[str, Any]) -> str:
    """平仓账单优先billId；旧候选无billId时使用资产/时间/净额/费/量的完整组合。"""
    bill_id = str(bill.get("billId") or bill.get("bill_id") or "")
    if bill_id:
        return f"okx_bill_id:{bill_id}"
    return "okx_bill:" + ":".join(str(bill.get(k, "")) for k in
                                  ("instId", "ts", "pnl", "fee", "sz", "ordId"))


class AuthoritativeFillLedger:
    """单事务幂等认领；API fail-closed，未认领不得进入权威财务写入。"""

    def __init__(self, path: str):
        self.path = path
        con = self._connect()
        try:
            con.execute(_SCHEMA)
            con.commit()
        finally:
            con.close()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=10000")
        return con

    def claim(self, key: str, *, symbol: str, source: str, gross: float = 0.0,
              fee: float = 0.0, size: float = 0.0, px: float = 0.0,
              ord_id: str = "", trade_id: str = "", bill_ts_ms: int = 0) -> bool:
        """INSERT OR IGNORE原子认领；True=首次认领，False=重复（不得再记账）。"""
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            cur = con.execute(
                "INSERT OR IGNORE INTO authoritative_fill_ledger"
                "(claim_key,symbol,source,ord_id,trade_id,bill_ts_ms,gross_pnl,fee,size,px,status,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?)",
                (key, symbol, source, ord_id, trade_id, int(bill_ts_ms or 0),
                 float(gross), float(fee), float(size), float(px), time.time()))
            con.execute("COMMIT")
            return cur.rowcount == 1
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def mark_applied(self, key: str, trade_id: str) -> None:
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("UPDATE authoritative_fill_ledger SET status='applied',applied_trade_id=?,applied_at=?"
                        " WHERE claim_key=? AND status='pending'", (str(trade_id), time.time(), key))
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        con = self._connect()
        try:
            row = con.execute("SELECT * FROM authoritative_fill_ledger WHERE claim_key=?", (key,)).fetchone()
            return dict(row) if row else None
        finally:
            con.close()

    def claim_okx_fill(self, fill: Dict[str, Any], source: str = "algo") -> bool:
        """认领OKX fills原始记录；调用方仅在True时允许进入权威财务写入。"""
        key = okx_fill_key(fill)
        return self.claim(
            key, symbol=str(fill.get("instId") or fill.get("symbol") or ""), source=source,
            gross=float(fill.get("fillPnl") or 0), fee=abs(float(fill.get("fee") or 0)),
            size=float(fill.get("fillSz") or 0), px=float(fill.get("fillPx") or 0),
            ord_id=str(fill.get("ordId") or ""), trade_id=str(fill.get("tradeId") or ""),
            bill_ts_ms=int(fill.get("ts") or fill.get("fillTime") or 0),
        )

    def claim_okx_bill(self, bill: Dict[str, Any], source: str = "ghost_bill") -> bool:
        """认领平仓账单候选；重复返回False，ghost不得追加金额。"""
        key = okx_bill_key(bill)
        fee = bill.get("fee")
        try:
            fee_abs = abs(float(fee))
        except (TypeError, ValueError):
            fee_abs = abs(float(str(fee or "0").split(" ")[0]))
        return self.claim(
            key, symbol=str(bill.get("instId") or bill.get("symbol") or ""), source=source,
            gross=float(bill.get("pnl") or 0), fee=fee_abs, size=float(bill.get("sz") or 0),
            px=float(bill.get("px") or 0), ord_id=str(bill.get("ordId") or ""),
            bill_ts_ms=int(bill.get("ts") or 0),
        )
