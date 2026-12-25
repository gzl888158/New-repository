"""r204：场地净仓 vs 引擎台账持仓 超额识别（只告警，绝不处置）。

背景（2026-12-25 15:31）：运营者在 OKX 手动买入 XRP 14.84 张（=1484 币，clOrdId 空串），
场地净仓 7 币 → 1491 币，而引擎台账仍只有 7 币。随后 contract_risk 把杠杆 20x→5x，
单品种保证金占比升到 99.34%，触发 25% 单品种上限减仓；该成交因超出在册 record 的 7 币被
`fill_ledger_runtime._quarantine(quantity_overclaim)` 正确拒账，PnL 不入账，连锁触发
时亏暂停与 L0 KillSwitch（risk_correlation 1.0000）。本模块把这件事实在 5s 风险环里当场
说出来——**只写日志告警，不改阈值、不减仓、不写库**。

口径（与 `scripts/ops/r203_excess_position_watch.py` 同一把尺子，防两处漂移）：
- 场地侧：`notionalUsd / markPx` 换币（线性 USDT 合约恒等于 张数 × ctVal × markPx，
  免去 instruments 的 ctVal 往返）；缺字段的持仓跳过，不猜；
- 台账侧：`trade_records.status='open'` 的 quantity（币数），只读打开 + TTL 缓存；
- 只在「台账里有这笔仓」的品种上判超额：台账不可读/为空、或该品种台账无记录 ⇒ 不判
  （纯跟单/框架外品种由 #497 的来源识别负责，不在这里重复告警）。
"""
from __future__ import annotations

import math
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger

from kernel.external_trade_flow import DEFAULT_POSITION_STATE_PATH

#: 台账数量的相对容差（与 ops 脚本 REL_TOL 一致）
REL_TOL = 0.02
ABS_TOL = 1e-8
#: 台账读库缓存时长（5s 风险环不必每 tick 打盘）
LEDGER_TTL = 60.0
#: 同品种告警最小间隔（防 5s 环刷屏）
ALERT_COOLDOWN = 300.0

DEFAULT_DB_PATH = str(Path(__file__).resolve().parents[1] / "data" / "trading.db")


def _f(value: Any) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    return out if math.isfinite(out) else 0.0


def venue_coins(position: Any) -> Optional[float]:
    """场地净仓换币：notionalUsd / markPx；取不到返回 None（不拿张数冒充币数）。"""
    mark = abs(_f(getattr(position, "mark_price", 0.0)))
    notional = abs(_f(getattr(position, "notional_usd", 0.0)))
    if mark <= 0 or notional <= 0:
        return None
    return notional / mark


def ledger_coins(db_path: str = DEFAULT_DB_PATH) -> Optional[Dict[str, float]]:
    """只读台账：open record 的币数按 symbol 汇总；不可读返回 None（不臆测为 0）。"""
    try:
        con = sqlite3.connect(
            f"file:{Path(db_path).as_posix()}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error as e:  # 库不存在/被锁 ⇒ 本次不判
        logger.warning(f"[r204] 台账不可读，本次跳过超额判定: {e}")
        return None
    try:
        rows = con.execute(
            "SELECT symbol, quantity FROM trade_records WHERE status='open'").fetchall()
    except sqlite3.Error as e:
        logger.warning(f"[r204] 台账查询失败，本次跳过超额判定: {e}")
        return None
    finally:
        con.close()
    out: Dict[str, float] = {}
    for symbol, qty in rows:
        key = str(symbol or "")
        if key:
            out[key] = out.get(key, 0.0) + _f(qty)
    return out


class VenueExcessWatcher:
    """5s 风险环里的超额识别器：只算、只记日志，不下单也不改账。"""

    def __init__(self, db_path: str = DEFAULT_DB_PATH, ttl: float = LEDGER_TTL,
                 rel_tol: float = REL_TOL, cooldown: float = ALERT_COOLDOWN):
        self._db_path = db_path
        self._ttl = max(0.0, float(ttl))
        self._rel_tol = max(0.0, float(rel_tol))
        self._cooldown = max(0.0, float(cooldown))
        self._cached_at: Optional[float] = None
        self._cached_book: Optional[Dict[str, float]] = None
        self._last_alert_at: Dict[str, float] = {}

    def _book(self, now: float) -> Optional[Dict[str, float]]:
        if self._cached_at is not None and (now - self._cached_at) < self._ttl:
            return self._cached_book
        self._cached_book = ledger_coins(self._db_path)
        self._cached_at = now
        return self._cached_book

    def detect(self, positions, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """返回超额明细（场地币数 > 台账币数 ×(1+容差)）；台账不可读 ⇒ 空。

        场地侧按 symbol 汇总：同一品种多策略各是一行持仓，逐行比台账会把超额拆没。
        """
        now = time.monotonic() if now is None else now
        book = self._book(now)
        if not book:
            return []
        exposed: Dict[str, float] = {}
        notional: Dict[str, float] = {}
        for pos in positions or []:
            symbol = str(getattr(pos, "symbol", "") or "")
            if not symbol or symbol not in book:
                continue
            coins = venue_coins(pos)
            if coins is None:
                continue
            exposed[symbol] = exposed.get(symbol, 0.0) + coins
            notional[symbol] = notional.get(symbol, 0.0) + abs(
                _f(getattr(pos, "notional_usd", 0.0)))
        gaps: List[Dict[str, Any]] = []
        for symbol, venue in exposed.items():
            ledger = book[symbol]
            if venue > ledger * (1.0 + self._rel_tol) + ABS_TOL:
                gaps.append({
                    "symbol": symbol,
                    "venue_coins": round(venue, 10),
                    "ledger_coins": round(ledger, 10),
                    "excess_coins": round(venue - ledger, 10),
                    "excess_ratio_pct": round((venue - ledger) / venue * 100.0, 2),
                    "notional_usd": round(notional.get(symbol, 0.0), 4),
                })
        return sorted(gaps, key=lambda g: -g["excess_coins"])

    def alert(self, positions, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """识别 + 限频告警（同品种 300s）。返回本次命中的超额明细，便于调用方留痕。"""
        now = time.monotonic() if now is None else now
        gaps = self.detect(positions, now)
        for gap in gaps:
            last = self._last_alert_at.get(gap["symbol"], 0.0)
            if now - last < self._cooldown:
                continue
            self._last_alert_at[gap["symbol"]] = now
            logger.warning(
                f"[r204] 场地净仓超过引擎台账（框架外超额，只告警不减仓）: "
                f"{gap['symbol']} 场地={gap['venue_coins']:.6f} 币 "
                f"台账={gap['ledger_coins']:.6f} 币 超额={gap['excess_coins']:.6f} 币 "
                f"({gap['excess_ratio_pct']:.1f}%) 名义≈{gap['notional_usd']:.2f}U"
            )
        return gaps


def build_watcher(config: Dict[str, Any],
                  ext_cfg: Optional[Dict[str, Any]]) -> Optional[VenueExcessWatcher]:
    """装配入口：库路径跟随台账目录（测试注入 tmp 目录即不碰生产 data/）。"""
    cfg = (config.get("risk", {}) or {}).get("venue_excess_watch", {}) or {}
    if not bool(cfg.get("enabled", True)):
        return None
    state_path = str((ext_cfg or {}).get("position_state_path", DEFAULT_POSITION_STATE_PATH))
    db_path = cfg.get("db_path") or str(Path(state_path).parent / "trading.db")
    return VenueExcessWatcher(db_path=str(db_path))


def alert_venue_excess(positions,
                       watcher: Optional[VenueExcessWatcher] = None) -> List[Dict[str, Any]]:
    """5s 风险环入口：任何异常都吞掉并降级为一条告警，绝不让巡检扰动主环。"""
    if watcher is None:
        return []
    try:
        return watcher.alert(positions)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[r204] 超额识别异常（不影响风控环）: {e}")
        return []
