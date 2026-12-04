"""OKX 公共行情适配器（只读，无密钥）。

只使用公共 REST：/public/instruments、/market/ticker、/market/trades。
每次请求记录实测 RTT，供延迟模型抽样；失败按符号记入 errors，由监督器判陈旧。
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional

import requests

from .config import FeedCfg


class FeedError(RuntimeError):
    """行情请求失败（HTTP / code!=0 / 解析）。"""


@dataclass(frozen=True)
class Instrument:
    symbol: str
    ct_val: float        # 每张合约对应基础币数量
    lot_sz: float        # 下单张数步长
    min_sz: float        # 最小下单张数
    tick_sz: float       # 价格最小变动
    lever: float         # 交易所允许最大杠杆（仅参考）

    def contracts_to_base(self, contracts: float) -> float:
        return contracts * self.ct_val

    def base_to_contracts(self, base_qty: float) -> float:
        return base_qty / self.ct_val if self.ct_val else 0.0

    def contracts_for_notional(self, usdt: float, price: float) -> float:
        """按名义金额取整到合法张数（>= min_sz，步长 lot_sz）。"""
        if price <= 0 or self.ct_val <= 0 or self.lot_sz <= 0:
            return 0.0
        raw = usdt / price / self.ct_val
        steps = int(raw / self.lot_sz)
        contracts = max(self.min_sz, steps * self.lot_sz)
        return round(contracts, 10)

    def round_price(self, price: float) -> float:
        if self.tick_sz <= 0:
            return price
        return round(round(price / self.tick_sz) * self.tick_sz, 10)


@dataclass(frozen=True)
class Ticker:
    symbol: str
    bid: float
    ask: float
    last: float
    bid_sz: float        # 张
    ask_sz: float        # 张
    ts_ms: int

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0


@dataclass(frozen=True)
class Trade:
    trade_id: str
    px: float
    sz: float            # 张
    side: str            # taker 方向: buy/sell
    ts_ms: int


@dataclass
class Snapshot:
    local_ts: float
    tickers: Dict[str, Ticker] = field(default_factory=dict)
    trades: Dict[str, List[Trade]] = field(default_factory=dict)
    rtts_ms: List[float] = field(default_factory=list)
    errors: Dict[str, str] = field(default_factory=dict)

    def exchange_age_s(self, symbol: str) -> Optional[float]:
        ticker = self.tickers.get(symbol)
        if ticker is None or not ticker.ts_ms:
            return None
        return self.local_ts - ticker.ts_ms / 1000.0


class OkxPublicFeed:
    def __init__(self, cfg: FeedCfg, session: Optional[requests.Session] = None) -> None:
        self.cfg = cfg
        self._session = session or requests.Session()
        self._proxies = {"http": cfg.proxy, "https": cfg.proxy} if cfg.proxy else None
        self._rtts: Deque[float] = deque(maxlen=200)
        self.instruments: Dict[str, Instrument] = {}

    # ---- low level -------------------------------------------------
    def _get(self, path: str, params: Dict[str, str]) -> dict:
        url = f"{self.cfg.base_url}{path}"
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            started = time.perf_counter()
            try:
                resp = self._session.get(url, params=params, timeout=self.cfg.timeout_s,
                                         proxies=self._proxies)
            except requests.RequestException as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.2)
                    continue
                raise FeedError(f"request_failed:{path}:{exc}") from exc
            finally:
                self._rtts.append((time.perf_counter() - started) * 1000.0)
            if resp.status_code >= 500 and attempt == 0:
                time.sleep(0.2)
                continue
            if resp.status_code != 200:
                raise FeedError(f"http_{resp.status_code}:{path}")
            try:
                payload = resp.json()
            except ValueError as exc:
                raise FeedError(f"bad_json:{path}") from exc
            if str(payload.get("code")) != "0":
                raise FeedError(f"okx_code_{payload.get('code')}:{path}:{payload.get('msg')}")
            return payload
        raise FeedError(f"request_failed:{path}:{last_exc}")

    # ---- public ----------------------------------------------------
    def recent_rtts(self) -> List[float]:
        return list(self._rtts)

    def load_instruments(self, symbols: List[str]) -> Dict[str, Instrument]:
        loaded: Dict[str, Instrument] = {}
        for symbol in symbols:
            payload = self._get("/api/v5/public/instruments",
                                {"instType": "SWAP", "instId": symbol})
            rows = payload.get("data") or []
            if not rows:
                raise FeedError(f"instrument_missing:{symbol}")
            row = rows[0]
            try:
                loaded[symbol] = Instrument(
                    symbol=symbol,
                    ct_val=float(row["ctVal"]),
                    lot_sz=float(row["lotSz"]),
                    min_sz=float(row["minSz"]),
                    tick_sz=float(row["tickSz"]),
                    lever=float(row.get("lever") or 0.0),
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise FeedError(f"instrument_parse:{symbol}:{exc}") from exc
        self.instruments = loaded
        return loaded

    def poll(self, symbols: List[str]) -> Snapshot:
        snap = Snapshot(local_ts=time.time())
        for symbol in symbols:
            try:
                t_payload = self._get("/api/v5/market/ticker", {"instId": symbol})
                rows = t_payload.get("data") or []
                if not rows:
                    raise FeedError(f"ticker_empty:{symbol}")
                row = rows[0]
                ticker = Ticker(
                    symbol=symbol,
                    bid=float(row["bidPx"]), ask=float(row["askPx"]),
                    last=float(row["last"]),
                    bid_sz=float(row.get("bidSz") or 0.0),
                    ask_sz=float(row.get("askSz") or 0.0),
                    ts_ms=int(row.get("ts") or 0),
                )
                if ticker.bid <= 0 or ticker.ask <= 0 or ticker.ask < ticker.bid:
                    raise FeedError(f"ticker_invalid:{symbol}:{ticker}")
                snap.tickers[symbol] = ticker
            except (FeedError, KeyError, ValueError) as exc:
                snap.errors[symbol] = f"ticker:{exc}"
                continue
            try:
                tr_payload = self._get("/api/v5/market/trades",
                                       {"instId": symbol, "limit": "50"})
                trades: List[Trade] = []
                for row in tr_payload.get("data") or []:
                    trades.append(Trade(
                        trade_id=str(row.get("tradeId") or f"{row.get('ts')}-{row.get('px')}-{row.get('sz')}"),
                        px=float(row["px"]), sz=float(row["sz"]),
                        side=str(row.get("side") or ""),
                        ts_ms=int(row.get("ts") or 0),
                    ))
                trades.sort(key=lambda t: t.ts_ms)
                snap.trades[symbol] = trades
            except (FeedError, KeyError, ValueError) as exc:
                snap.errors[symbol] = f"trades:{exc}"
        snap.rtts_ms = self.recent_rtts()
        return snap
