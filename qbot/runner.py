"""纸面高频运行器：行情 → 策略 → 监督门禁 → 延迟执行 → 纸面撮合 → 账本。

隔离原则：
- 所有状态写在 runtime/qbot/（gitignore），绝不写实盘 data/；
- 每笔下单先过 QbotSupervisor.gate_paper + allow_orders（fail-closed）；
- 延迟模型按实测量的 RTT 抽样，下单在到期后的下一次行情快照成交；
- 行情缺失/过期/时钟偏移 → 监督器红灯 → 撤挂单、全平（纸面 L0）、停引擎。
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Deque, Dict, List, Optional

from .broker import OrderRejected, PaperBroker
from .config import QbotConfig
from .feed import Instrument, OkxPublicFeed, Snapshot, Ticker
from .latency import LatencyModel
from .metrics import build_report, render_markdown
from .queue import QueueModel, RestingOrder
from .state import append_jsonl, atomic_write_json, day_key, iso_now, utc_stamp
from .strategies import Intent, MarketContext, build_strategies
from .supervisor import QbotSupervisor


@dataclass
class _Pending:
    due: float
    intent: Intent
    intent_ts: float
    sampled_latency_ms: float


class PaperRunner:
    def __init__(self, cfg: QbotConfig, feed: Optional[OkxPublicFeed] = None,
                 tag: Optional[str] = None, now_fn=time.time,
                 sleep_fn=time.sleep, runtime_root: Optional[Path] = None) -> None:
        self.cfg = cfg
        self._now = now_fn
        self._sleep = sleep_fn
        self.tag = tag or utc_stamp()
        self.runtime_root = Path(runtime_root or cfg.paper.state_dir)
        self.run_dir = self.runtime_root / "runs" / self.tag
        self.journal_path = self.run_dir / "journal.jsonl"
        self.heartbeat_path = self.run_dir / "heartbeat.json"
        self.halt_path = self.run_dir / "halt.json"
        self.supervisor = QbotSupervisor(
            cfg.supervisor, runtime_dir=self.runtime_root,
            live_data_dir=Path(cfg.supervisor.live.data_dir), now_fn=self._wall_now)
        self.feed = feed or OkxPublicFeed(cfg.feed)
        self.instruments: Dict[str, Instrument] = {}
        self.broker: Optional[PaperBroker] = None
        self.latency: Optional[LatencyModel] = None
        self.queue = QueueModel()
        self.strategies: List[object] = []
        self.hist: Dict[str, Deque[float]] = {}
        self.mids: Dict[str, float] = {}
        self.touch: Dict[str, tuple] = {}
        self.pending: List[_Pending] = []
        self.resting: Dict[str, List[RestingOrder]] = {}
        self.new_trades: Dict[str, list] = {}
        self._prev_trade_ids: Dict[str, set] = {}
        self.tick_index = 0
        self.day = ""
        self.day_anchor = cfg.paper.initial_equity_usdt
        self.halted = False
        self._halt_breaches: List[dict] = []
        self._started = False

    # ---- 初始化 -----------------------------------------------------
    def prepare(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.instruments = self.feed.load_instruments(list(self.cfg.feed.symbols))
        self.broker = PaperBroker(
            initial_equity=self.cfg.paper.initial_equity_usdt,
            taker_fee=self.cfg.paper.taker_fee,
            maker_fee=self.cfg.paper.maker_fee,
            min_notional_usdt=self.cfg.paper.min_notional_usdt,
            maintenance_margin_rate=self.cfg.paper.maintenance_margin_rate,
            instruments=self.instruments)
        self.latency = LatencyModel(self.cfg.latency, rtt_source=self.feed.recent_rtts)
        self.strategies = build_strategies(self.cfg.strategies)
        self.hist = {s: deque(maxlen=400) for s in self.cfg.feed.symbols}
        self.resting = {s: [] for s in self.cfg.feed.symbols}
        self.new_trades = {s: [] for s in self.cfg.feed.symbols}
        self._prev_trade_ids = {s: set() for s in self.cfg.feed.symbols}
        self.day = day_key(tz_offset_hours=self.cfg.supervisor.live.tz_offset_hours)
        self.day_anchor = self.cfg.paper.initial_equity_usdt
        self._started = True

    def _wall_now(self):
        """监督器需要 datetime；用本地时区。"""
        from datetime import datetime
        return datetime.fromtimestamp(self._now()).astimezone()

    # ---- 主循环 -----------------------------------------------------
    def run(self, duration_s: Optional[float] = None, max_ticks: Optional[int] = None) -> dict:
        if not self._started:
            self.prepare()
        assert self.broker is not None and self.latency is not None
        start = self._now()
        duration = float(duration_s if duration_s is not None else 0.0)
        try:
            while True:
                if max_ticks is not None and self.tick_index >= max_ticks:
                    break
                if duration > 0 and self._now() - start >= duration:
                    break
                self._tick()
                if self.halted:
                    break
                elapsed = self._now() - start
                stay = self.cfg.paper.poll_interval_s
                if duration > 0:
                    stay = min(stay, max(0.0, duration - elapsed))
                if stay > 0:
                    self._sleep(stay)
        except KeyboardInterrupt:
            self._journal({"type": "interrupted", "ts": self._now(), "iso": iso_now()})
        finally:
            self._finish()
        return self._report()

    def _tick(self) -> None:
        assert self.broker is not None and self.latency is not None
        self.tick_index += 1
        now = self._now()
        self._roll_day(now)
        snap = self.feed.poll(list(self.cfg.feed.symbols))
        self._absorb_snapshot(snap)
        data_age = self._data_age(snap)
        # 纸面门禁：先按当前市值评估，红灯则不再执行任何新动作
        try:
            paper_snap = self.broker.snapshot(self.mids, now)
        except OrderRejected as exc:
            self._halt(now, [])
            self._journal({"type": "halt_detail", "ts": now, "reason": exc.reason})
            return
        verdict = self.supervisor.gate_paper(paper_snap, self.mids, data_age, self.day_anchor)
        if verdict.status == "RED":
            self._halt(now, verdict.breaches)
            return
        self._process_resting(now, snap)
        self._process_pending(now)
        self._run_strategies(now, snap)
        self._journal_tick(now, snap, data_age, verdict.observed)
        self._heartbeat(now, "running")

    def _roll_day(self, now: float) -> None:
        from datetime import datetime
        current = day_key(datetime.fromtimestamp(now).astimezone(),
                          tz_offset_hours=self.cfg.supervisor.live.tz_offset_hours)
        if current != self.day:
            self.day = current
            if self.broker is not None:
                try:
                    self.day_anchor = self.broker.equity(self.mids) if self.mids else self.broker.cash
                except OrderRejected:
                    pass

    def _absorb_snapshot(self, snap: Snapshot) -> None:
        assert self.broker is not None
        for symbol, ticker in snap.tickers.items():
            self.mids[symbol] = ticker.mid
            self.touch[symbol] = (ticker.bid, ticker.ask)
            self.hist[symbol].append(ticker.mid)
        # 只把「上一次快照之后新出现的成交」喂给队列模型，避免同一笔 trade
        # 在后续每个 tick 都被重复计为成交量（否则被动单成交会被系统性高估）。
        for symbol, trades in snap.trades.items():
            prev = self._prev_trade_ids.get(symbol, set())
            self.new_trades[symbol] = [t for t in trades if t.trade_id not in prev]
            self._prev_trade_ids[symbol] = {t.trade_id for t in trades}

    def _data_age(self, snap: Snapshot) -> Optional[float]:
        ages = []
        for symbol in self.cfg.feed.symbols:
            age = snap.exchange_age_s(symbol)
            if age is None:
                return None
            ages.append(age)
        return max(ages) if ages else None

    # ---- 执行层 -----------------------------------------------------
    def _process_resting(self, now: float, snap: Snapshot) -> None:
        assert self.broker is not None
        for symbol in list(self.resting):
            trades = self.new_trades.get(symbol) or []
            keep: List[RestingOrder] = []
            for order in self.resting[symbol]:
                fills = self.queue.on_trades(order, trades, self.instruments[symbol].ct_val)
                for qty, px in fills:
                    try:
                        fill = self.broker.fill(
                            symbol, order.side, qty, px, kind="maker",
                            strategy=order.strategy, tag="quote",
                            latency_ms=0.0, ts=now, mids=self.mids)
                        self._journal_fill(fill)
                    except OrderRejected as exc:
                        self._journal({"type": "reject", "ts": now, "symbol": symbol,
                                       "strategy": order.strategy,
                                       "reason": f"maker_fill:{exc.reason}"})
                if order.done:
                    continue
                if order.ttl_ticks > 0 and self.tick_index - order.placed_tick >= order.ttl_ticks:
                    self._journal({"type": "cancel", "ts": now, "symbol": symbol,
                                   "strategy": order.strategy, "px": order.px,
                                   "reason": "ttl", "filled": order.filled})
                    continue
                keep.append(order)
            self.resting[symbol] = keep

    def _process_pending(self, now: float) -> None:
        assert self.broker is not None
        due = [p for p in self.pending if p.due <= now]
        self.pending = [p for p in self.pending if p.due > now]
        for item in due:
            intent = item.intent
            ticker = self._ticker(intent.symbol)
            if ticker is None or intent.symbol not in self.mids:
                self._journal({"type": "reject", "ts": now, "symbol": intent.symbol,
                               "strategy": intent.strategy, "reason": "no_price_at_exec"})
                continue
            if intent.kind == "market":
                px = ticker.ask if intent.side == "buy" else ticker.bid
                self._execute_market(now, item, px)
            else:
                self._execute_limit(now, item, ticker)

    def _execute_market(self, now: float, item: _Pending, px: float) -> None:
        assert self.broker is not None
        intent = item.intent
        try:
            self.broker.check_order(intent.symbol, intent.side, intent.qty, px, self.mids,
                                    self.cfg.supervisor.paper.leverage_cap,
                                    self.cfg.supervisor.paper.symbol_notional_cap_pct,
                                    self.cfg.supervisor.paper.min_free_margin_pct)
        except OrderRejected as exc:
            self._journal({"type": "reject", "ts": now, "symbol": intent.symbol,
                           "strategy": intent.strategy, "reason": exc.reason})
            return
        try:
            fill = self.broker.fill(intent.symbol, intent.side, intent.qty, px,
                                    kind="taker", strategy=intent.strategy, tag=intent.tag,
                                    latency_ms=(now - item.intent_ts) * 1000.0,
                                    ts=now, mids=self.mids)
        except OrderRejected as exc:
            self._journal({"type": "reject", "ts": now, "symbol": intent.symbol,
                           "strategy": intent.strategy, "reason": exc.reason})
            return
        self.supervisor.record_paper_order(now)
        self._journal_fill(fill)

    def _execute_limit(self, now: float, item: _Pending, ticker: Ticker) -> None:
        assert self.broker is not None
        intent = item.intent
        assert intent.px is not None
        marketable = (intent.side == "buy" and intent.px >= ticker.ask) or \
                     (intent.side == "sell" and intent.px <= ticker.bid)
        fill_px = ticker.ask if intent.side == "buy" else ticker.bid
        try:
            self.broker.check_order(intent.symbol, intent.side, intent.qty,
                                    intent.px, self.mids,
                                    self.cfg.supervisor.paper.leverage_cap,
                                    self.cfg.supervisor.paper.symbol_notional_cap_pct,
                                    self.cfg.supervisor.paper.min_free_margin_pct)
        except OrderRejected as exc:
            self._journal({"type": "reject", "ts": now, "symbol": intent.symbol,
                           "strategy": intent.strategy, "reason": exc.reason})
            return
        if marketable:
            try:
                fill = self.broker.fill(intent.symbol, intent.side, intent.qty, fill_px,
                                        kind="taker", strategy=intent.strategy,
                                        tag=intent.tag,
                                        latency_ms=(now - item.intent_ts) * 1000.0,
                                        ts=now, mids=self.mids)
            except OrderRejected as exc:
                self._journal({"type": "reject", "ts": now, "symbol": intent.symbol,
                               "strategy": intent.strategy, "reason": exc.reason})
                return
            self.supervisor.record_paper_order(now)
            self._journal_fill(fill)
            return
        top = ticker.bid_sz if intent.side == "buy" else ticker.ask_sz
        order = self.queue.place(
            order_id=f"{self.tag}-{self.tick_index}-{intent.symbol}-{intent.side}",
            symbol=intent.symbol, side=intent.side, px=float(intent.px),
            qty=intent.qty, top_size_base=top * self.instruments[intent.symbol].ct_val,
            depth_fraction=0.5, ts=now, strategy=intent.strategy)
        order.ttl_ticks = intent.ttl_ticks
        order.placed_tick = self.tick_index
        self.resting[intent.symbol].append(order)
        self.supervisor.record_paper_order(now)
        self._journal({"type": "place", "ts": now, "iso": iso_now(), "symbol": intent.symbol,
                       "side": intent.side, "px": order.px, "qty": order.qty,
                       "strategy": intent.strategy, "queue_ahead": order.queue_ahead})

    # ---- 策略 -------------------------------------------------------
    def _run_strategies(self, now: float, snap: Snapshot) -> None:
        assert self.broker is not None and self.latency is not None
        try:
            equity = self.broker.equity(self.mids) if self.mids else self.broker.cash
        except OrderRejected:
            return
        for symbol in self.cfg.feed.symbols:
            ticker = snap.tickers.get(symbol)
            if ticker is None:
                continue
            for strategy in self.strategies:
                has_resting = any(o.strategy == strategy.name for o in self.resting[symbol])
                ctx = MarketContext(
                    symbol=symbol, ticker=ticker, hist=self.hist[symbol],
                    tick_index=self.tick_index,
                    position=self.broker.position(symbol), equity=equity,
                    instrument=self.instruments[symbol], has_resting=has_resting)
                try:
                    intents = strategy.on_tick(ctx)  # type: ignore[attr-defined]
                except Exception as exc:  # 策略异常不拖垮引擎，但记入账本
                    self._journal({"type": "strategy_error", "ts": now, "symbol": symbol,
                                   "strategy": getattr(strategy, "name", "?"),
                                   "error": f"{type(exc).__name__}: {exc}"})
                    continue
                for intent in intents:
                    self._submit(now, intent)

    def _submit(self, now: float, intent: Intent) -> None:
        assert self.latency is not None
        if intent.qty <= 0:
            return
        if not self.supervisor.allow_orders():
            self._journal({"type": "reject", "ts": now, "symbol": intent.symbol,
                           "strategy": intent.strategy, "reason": "supervisor_blocked"})
            return
        sampled = self.latency.sample_ms()
        self.pending.append(_Pending(due=now + sampled / 1000.0, intent=intent,
                                     intent_ts=now, sampled_latency_ms=sampled))
        self._journal({"type": "intent", "ts": now, "iso": iso_now(),
                       "symbol": intent.symbol, "side": intent.side,
                       "kind": intent.kind, "qty": intent.qty, "px": intent.px,
                       "strategy": intent.strategy, "tag": intent.tag,
                       "sampled_latency_ms": round(sampled, 1),
                       "due": round(now + sampled / 1000.0, 3)})

    def _ticker(self, symbol: str) -> Optional[Ticker]:
        # 执行时用最新一次快照的价格（由 _absorb_snapshot 维护 touch/mids）
        if symbol not in self.touch or symbol not in self.mids:
            return None
        bid, ask = self.touch[symbol]
        return Ticker(symbol=symbol, bid=bid, ask=ask, last=self.mids[symbol],
                      bid_sz=0.0, ask_sz=0.0, ts_ms=0)

    # ---- 停机 -------------------------------------------------------
    def _halt(self, now: float, breaches) -> None:
        assert self.broker is not None
        self.halted = True
        self._halt_breaches = [b.__dict__ for b in breaches]
        for symbol in self.resting:
            self._journal({"type": "cancel_all", "ts": now, "symbol": symbol,
                           "count": len(self.resting[symbol])})
            self.resting[symbol] = []
        if all(s in self.touch for s in self.broker.positions):
            before = len(self.broker.fills)
            try:
                self.broker.close_all(self.touch, self.mids, now, reason="qbot_halt")
            except OrderRejected:
                pass
            else:
                for fill in self.broker.fills[before:]:
                    self._journal_fill(fill)
        atomic_write_json(self.halt_path, {"ts": now, "iso": iso_now(),
                                           "breaches": self._halt_breaches})
        self._journal({"type": "halt", "ts": now, "iso": iso_now(),
                       "breaches": self._halt_breaches, "tick": self.tick_index})
        self._heartbeat(now, "halted")

    def _finish(self) -> None:
        assert self.broker is not None
        if not self.halted:
            now = self._now()
            if all(s in self.touch for s in self.broker.positions):
                before = len(self.broker.fills)
                self.broker.close_all(self.touch, self.mids, now, reason="run_end")
                for fill in self.broker.fills[before:]:
                    self._journal_fill(fill)
            self._heartbeat(now, "finished")

    # ---- 账本 -------------------------------------------------------
    def _journal(self, record: dict) -> None:
        append_jsonl(self.journal_path, record)

    def _journal_fill(self, fill) -> None:
        self._journal({"type": "fill", "iso": iso_now(), "fill": asdict(fill)})

    def _journal_tick(self, now: float, snap: Snapshot, data_age: Optional[float],
                      observed: Dict[str, float]) -> None:
        assert self.broker is not None
        self._journal({
            "type": "tick", "ts": now, "iso": iso_now(), "tick": self.tick_index,
            "equity": self.broker.cash + sum(
                q * self.mids[s] for s, q in self.broker.positions.items() if s in self.mids),
            "cash": self.broker.cash,
            "positions": dict(self.broker.positions),
            "mids": dict(self.mids),
            "data_age_s": data_age,
            "observed": observed,
            "feed_errors": dict(snap.errors),
        })

    def _heartbeat(self, now: float, status: str) -> None:
        atomic_write_json(self.heartbeat_path, {
            "ts": now, "iso": iso_now(), "tag": self.tag, "tick": self.tick_index,
            "status": status, "halted": self.halted,
            "equity": (self.broker.cash if self.broker else None),
        })

    def _report(self) -> dict:
        if not self.journal_path.exists():
            return {"error": "journal_missing", "run_dir": str(self.run_dir)}
        report = build_report(self.journal_path)
        payload = asdict(report)
        payload.update({"tag": self.tag, "halted": self.halted,
                        "breaches": self._halt_breaches,
                        "journal": str(self.journal_path)})
        atomic_write_json(self.run_dir / "report.json", payload)
        (self.run_dir / "report.md").write_text(
            render_markdown(report, self.tag), encoding="utf-8")
        return payload
