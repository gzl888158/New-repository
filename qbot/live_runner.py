"""Qbot 实盘运行器：签字件 + 排他预检 + 硬上限 + 归属撤单/对账/全平。

与纸面引擎（runner.py）同构，但执行层换成真实的 LiveExecutor：
- 启动前：prepare() 加载签字件（缺失/过期/越界 → ArmError），armed 模式还需
  通过排他预检（L0、风控暂停、外仓/外挂单/条件单、权益地板）；
- 每 tick：签字有效期复审 → 磁盘门禁 → 行情 → 权益 → 监督器门禁 →
  （armed）仓位对账 → 挂单轮询入账 → 策略出意向 → 执行器下单；
- 停机：撤掉全部 qbot 前缀挂单、按自记仓位 reduceOnly 全平、落 halt.json；
- dry_run：全程零 POST（下单/撤单/全平皆跳过），只读跑通接线。

任何门禁无法判定 ⇒ 停机（fail-closed）。live 数据目录只读，绝不写入。
"""
from __future__ import annotations

import os
import time
from collections import deque
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Deque, Dict, List, Optional

from .broker import PaperSnapshot
from .config import QbotConfig
from .feed import Instrument, OkxPublicFeed, Snapshot, Ticker
from .live_arm import ArmError, ArmLimits, load_arm
from .live_exec import LiveExecError, LiveExecutor
from .metrics import build_report, render_markdown
from .state import (append_jsonl, atomic_write_json, day_key, iso_now,
                    read_json_opt, utc_stamp)
from .strategies import MarketContext, build_strategies
from .supervisor import QbotSupervisor


class LiveRunner:
    def __init__(self, cfg: QbotConfig, client, arm_path: Path,
                 feed: Optional[OkxPublicFeed] = None, dry_run: bool = False,
                 env: Optional[Dict[str, str]] = None, tag: Optional[str] = None,
                 now_fn=time.time, sleep_fn=time.sleep) -> None:
        self.cfg = cfg
        self.client = client
        self.arm_path = Path(arm_path)
        self.dry_run = bool(dry_run)
        self.env = env if env is not None else dict(os.environ)
        self._now = now_fn
        self._sleep = sleep_fn
        self.tag = tag or f"live_{utc_stamp()}"
        self.runtime_root = Path(cfg.paper.state_dir) / "live"
        self.run_dir = self.runtime_root / "runs" / self.tag
        self.journal_path = self.run_dir / "journal.jsonl"
        self.heartbeat_path = self.run_dir / "heartbeat.json"
        self.halt_path = self.run_dir / "halt.json"
        self.data_dir = Path(cfg.supervisor.live.data_dir)
        self.supervisor = QbotSupervisor(
            cfg.supervisor, runtime_dir=self.runtime_root,
            live_data_dir=self.data_dir, now_fn=self._wall_now)

        self.feed = feed or OkxPublicFeed(cfg.feed)
        self.arm: Optional[ArmLimits] = None
        self.executor: Optional[LiveExecutor] = None
        self.instruments: Dict[str, Instrument] = {}
        self.strategies: List[object] = []
        self.hist: Dict[str, Deque[float]] = {}
        self.mids: Dict[str, float] = {}
        self.touch: Dict[str, tuple] = {}
        self.tracked: Dict[str, float] = {}
        self.open_orders: List[dict] = []
        self.equity = float(cfg.paper.initial_equity_usdt)
        self.day_anchor = float(cfg.paper.initial_equity_usdt)
        self.day = ""
        self.tick_index = 0
        self.halted = False
        self._halt_breaches: List[dict] = []
        self._equity_failures = 0
        self._drift_streak: Dict[str, int] = {}
        self._started = False

    def _wall_now(self):
        return datetime.fromtimestamp(self._now()).astimezone()

    # ---- 初始化 -----------------------------------------------------
    def prepare(self) -> None:
        self.arm = load_arm(self.arm_path, self.env, self._now())
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.instruments = self.feed.load_instruments(list(self.cfg.feed.symbols))
        self.strategies = build_strategies(self.cfg.strategies)
        self.executor = LiveExecutor(
            client=self.client, instruments=self.instruments, caps=self.arm,
            data_dir=self.data_dir, dry_run=self.dry_run, now_fn=self._now)
        self.hist = {s: deque(maxlen=400) for s in self.cfg.feed.symbols}
        self.tracked = {s: 0.0 for s in self.cfg.feed.symbols}
        self._drift_streak = {}
        self.day = day_key(tz_offset_hours=self.cfg.supervisor.live.tz_offset_hours)

        if not self.dry_run:
            observed = self.executor.preflight()
            self.equity = float(observed["equity"])
        else:
            try:
                self.equity = float(self.client.usdt_balance().get("eq") or 0.0)
            except Exception:
                self.equity = float(self.cfg.paper.initial_equity_usdt)
        if self.equity <= 0:
            self.equity = float(self.cfg.paper.initial_equity_usdt)
        self.day_anchor = self.equity
        self._started = True

    # ---- 主循环 -----------------------------------------------------
    def run(self, duration_s: Optional[float] = None,
            max_ticks: Optional[int] = None) -> dict:
        if not self._started:
            self.prepare()
        assert self.executor is not None and self.arm is not None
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
        assert self.executor is not None
        self.tick_index += 1
        now = self._now()
        self._roll_day(now)

        # 1) 签字有效期逐 tick 复审（窗口收窄/过期立即停机）
        try:
            self.arm = load_arm(self.arm_path, self.env, now)
        except ArmError as exc:
            self._halt(now, [{"rule": "arm_invalid", "detail": str(exc)}])
            return
        self.executor.caps = self.arm

        # 2) 磁盘门禁（L0 / 风控暂停；armed 模式缺失文件同样停机）
        gate = self._disk_gate()
        if gate is not None:
            self._halt(now, [gate])
            return

        # 3) 行情
        snap = self.feed.poll(list(self.cfg.feed.symbols))
        self._absorb_snapshot(snap)
        data_age = self._data_age(snap)

        # 4) 权益（读失败 3 次连续则停机）
        self._refresh_equity()

        # 5) 监督器门禁（复用纸面门禁口径）
        paper_snap = self._snapshot(now)
        verdict = self.supervisor.gate_paper(
            paper_snap, self.mids, data_age, self.day_anchor)
        if verdict.status == "RED":
            self._halt(now, [b.__dict__ for b in verdict.breaches])
            return

        # 6) 挂单轮询 → 成交入账（必须先于对账：刚成交的仓位若还没入账，
        #    对账会把它误判成漂移）
        self._process_open_orders(now)

        # 7) 仓位对账（仅 armed；同一标的连续 2 tick 漂移才停机，吸收成交回报延迟）
        if not self.dry_run:
            try:
                rec = self.executor.reconcile(self.tracked)
            except LiveExecError as exc:
                self._halt(now, [{"rule": "reconcile_unreadable", "detail": str(exc)}])
                return
            drift = rec["drift"]
            if drift:
                details = []
                for sym, ex, tr in drift:
                    self._drift_streak[sym] = self._drift_streak.get(sym, 0) + 1
                    details.append({"rule": "position_drift",
                                    "detail": f"{sym}: exchange={ex:.6f} "
                                              f"tracked={tr:.6f} "
                                              f"streak={self._drift_streak[sym]}"})
                if any(self._drift_streak.get(sym, 0) >= 2 for sym, _, _ in drift):
                    self._halt(now, details)
                    return
                self._journal({"type": "drift_pending", "ts": now,
                               "details": details})
            else:
                self._drift_streak.clear()

        # 8) 策略
        self._run_strategies(now, snap)

        # 9) 账本与心跳
        self._journal_tick(now, snap, data_age, verdict.observed)
        self._heartbeat(now, "running")

    # ---- 门禁辅助 ---------------------------------------------------
    def _disk_gate(self) -> Optional[dict]:
        ks = read_json_opt(self.data_dir / "kill_switch_state.json")
        if isinstance(ks, dict):
            if bool(ks.get("enabled")):
                return {"rule": "kill_switch_enabled",
                        "detail": str(ks.get("reason") or "")}
        elif not self.dry_run:
            return {"rule": "kill_switch_unreadable", "detail": str(self.data_dir)}
        rs = read_json_opt(self.data_dir / "risk_status.json")
        if isinstance(rs, dict):
            if bool(rs.get("is_paused")):
                return {"rule": "risk_paused", "detail": "risk_status.is_paused=true"}
        elif not self.dry_run:
            return {"rule": "risk_status_unreadable", "detail": str(self.data_dir)}
        return None

    def _refresh_equity(self) -> None:
        try:
            eq = float(self.client.usdt_balance().get("eq") or 0.0)
        except Exception:
            eq = 0.0
        if eq > 0:
            self.equity = eq
            self._equity_failures = 0
            return
        self._equity_failures += 1
        if self._equity_failures >= 3 and not self.dry_run:
            self._halt(self._now(), [{"rule": "equity_unreadable",
                                      "detail": "usdt_balance 连续 3 次失败/非正"}])

    def _snapshot(self, now: float) -> PaperSnapshot:
        gross = 0.0
        symbol_notional: Dict[str, float] = {}
        for sym, qty in self.tracked.items():
            mid = self.mids.get(sym)
            if mid is None or abs(qty) <= 1e-12:
                continue
            notional = abs(qty) * mid
            gross += notional
            symbol_notional[sym] = notional
        leverage = (gross / self.equity) if self.equity > 0 else 0.0
        return PaperSnapshot(ts=now, equity=self.equity, cash=self.equity,
                             gross_notional=gross, leverage=leverage,
                             positions=dict(self.tracked),
                             symbol_notional=symbol_notional)

    def _roll_day(self, now: float) -> None:
        current = day_key(datetime.fromtimestamp(now).astimezone(),
                          tz_offset_hours=self.cfg.supervisor.live.tz_offset_hours)
        if current != self.day:
            self.day = current
            self.day_anchor = self.equity

    # ---- 行情辅助 ---------------------------------------------------
    def _absorb_snapshot(self, snap: Snapshot) -> None:
        for symbol, ticker in snap.tickers.items():
            self.mids[symbol] = ticker.mid
            self.touch[symbol] = (ticker.bid, ticker.ask)
            self.hist[symbol].append(ticker.mid)

    def _data_age(self, snap: Snapshot) -> Optional[float]:
        ages = []
        for symbol in self.cfg.feed.symbols:
            age = snap.exchange_age_s(symbol)
            if age is None:
                return None
            ages.append(age)
        return max(ages) if ages else None

    # ---- 挂单与成交 -------------------------------------------------
    def _process_open_orders(self, now: float) -> None:
        assert self.executor is not None
        keep: List[dict] = []
        for od in self.open_orders:
            try:
                detail = self.executor.poll_order(od["inst_id"], od["cl_ord_id"])
            except LiveExecError:
                keep.append(od)  # 查询失败不丢单，下一 tick 再查
                continue
            state = str(detail.get("state") or "")
            filled = LiveExecutor._num(detail.get("accFillSz"))
            if filled > od["filled_contracts"] + 1e-12:
                instrument = self.instruments[od["inst_id"]]
                delta_contracts = filled - od["filled_contracts"]
                px = float(LiveExecutor._num(detail.get("avgPx")))
                if px <= 0:
                    px = float(od.get("px") or self.mids.get(od["inst_id"], 0.0))
                fee_total = abs(LiveExecutor._num(detail.get("fee")))
                fee_delta = max(0.0, fee_total - od["fee_recorded"])
                qty_base = instrument.contracts_to_base(delta_contracts)
                side = od["side"]
                signed = qty_base if side == "buy" else -qty_base
                self.tracked[od["inst_id"]] = \
                    self.tracked.get(od["inst_id"], 0.0) + signed
                self._journal({"type": "fill", "iso": iso_now(), "fill": {
                    "ts": now, "symbol": od["inst_id"], "side": side,
                    "qty": qty_base, "px": px, "fee": fee_delta,
                    "kind": od["kind"], "strategy": od["strategy"],
                    "tag": od["tag"], "latency_ms": 0.0,
                    "cash_after": self.equity, "equity_after": self.equity}})
                od["filled_contracts"] = filled
                od["fee_recorded"] = fee_total
            if state in ("live", "partially_filled", "new"):
                ttl = int(od.get("ttl_ticks") or 0)
                if ttl > 0 and self.tick_index - od["placed_tick"] >= ttl \
                        and not od.get("cancel_requested"):
                    od["cancel_requested"] = True
                    if not self.dry_run:
                        try:
                            self.executor.cancel(od["inst_id"], od["cl_ord_id"])
                        except LiveExecError:
                            od["cancel_requested"] = False  # 下 tick 重试
                    self._journal({"type": "cancel", "ts": now, "symbol": od["inst_id"],
                                   "cl_ord_id": od["cl_ord_id"], "reason": "ttl",
                                   "filled_contracts": filled})
                keep.append(od)
            elif state in ("filled", "canceled", "mmp_canceled"):
                self._journal({"type": "order_done", "ts": now,
                               "cl_ord_id": od["cl_ord_id"], "symbol": od["inst_id"],
                               "state": state, "filled_contracts": filled})
            else:
                keep.append(od)
        self.open_orders = keep

    # ---- 策略 -------------------------------------------------------
    def _run_strategies(self, now: float, snap: Snapshot) -> None:
        for symbol in self.cfg.feed.symbols:
            ticker = snap.tickers.get(symbol)
            if ticker is None:
                continue
            for strategy in self.strategies:
                has_resting = any(
                    o["strategy"] == strategy.name and o["inst_id"] == symbol  # type: ignore[attr-defined]
                    for o in self.open_orders)
                ctx = MarketContext(
                    symbol=symbol, ticker=ticker, hist=self.hist[symbol],
                    tick_index=self.tick_index,
                    position=self.tracked.get(symbol, 0.0), equity=self.equity,
                    instrument=self.instruments[symbol], has_resting=has_resting)
                try:
                    intents = strategy.on_tick(ctx)  # type: ignore[attr-defined]
                except Exception as exc:
                    self._journal({"type": "strategy_error", "ts": now,
                                   "symbol": symbol,
                                   "strategy": getattr(strategy, "name", "?"),
                                   "error": f"{type(exc).__name__}: {exc}"})
                    continue
                for intent in intents:
                    self._submit(now, intent)

    def _submit(self, now: float, intent) -> None:
        assert self.executor is not None
        if intent.qty <= 0:
            return
        if not self.supervisor.allow_orders():
            self._journal({"type": "reject", "ts": now, "symbol": intent.symbol,
                           "strategy": intent.strategy,
                           "reason": "supervisor_blocked"})
            return
        try:
            order = self.executor.place(
                intent.symbol, intent.side, intent.kind, qty_base=intent.qty,
                px=intent.px, ref_px=self.mids.get(intent.symbol, 0.0),
                strategy=intent.strategy, tag=intent.tag,
                ttl_ticks=intent.ttl_ticks, reduce_only=(intent.tag == "exit"))
        except LiveExecError as exc:
            self._journal({"type": "reject", "ts": now, "symbol": intent.symbol,
                           "strategy": intent.strategy, "reason": str(exc)})
            return
        self.supervisor.record_paper_order(now)
        self._journal({"type": "place", "ts": now, "iso": iso_now(),
                       "symbol": intent.symbol, "side": intent.side,
                       "kind": intent.kind, "qty": intent.qty, "px": intent.px,
                       "strategy": intent.strategy, "tag": intent.tag,
                       "cl_ord_id": order["cl_ord_id"],
                       "dry_run": order.get("dry_run", False)})
        if order.get("dry_run"):
            return
        self.open_orders.append({
            "cl_ord_id": order["cl_ord_id"], "inst_id": intent.symbol,
            "side": intent.side, "kind": "taker" if intent.kind == "market" else "maker",
            "px": order.get("px"), "sz_contracts": order["sz_contracts"],
            "filled_contracts": 0.0, "fee_recorded": 0.0,
            "strategy": intent.strategy, "tag": intent.tag,
            "ttl_ticks": intent.ttl_ticks, "placed_tick": self.tick_index,
            "cancel_requested": False,
        })

    # ---- 停机 -------------------------------------------------------
    def _halt(self, now: float, breaches: List[dict]) -> None:
        assert self.executor is not None
        self.halted = True
        self._halt_breaches = list(breaches)
        cancelled: List[str] = []
        if not self.dry_run:
            try:
                cancelled = self.executor.cancel_all_qbot()
            except LiveExecError as exc:
                self._halt_breaches.append({"rule": "cancel_failed",
                                            "detail": str(exc)})
            try:
                self.executor.flatten_tracked(self.tracked, self.touch,
                                              reason="qbot_halt")
            except LiveExecError as exc:
                self._halt_breaches.append({"rule": "flatten_failed",
                                            "detail": str(exc)})
        self._journal({"type": "cancel_all", "ts": now, "count": len(cancelled),
                       "dry_run": self.dry_run})
        atomic_write_json(self.halt_path, {"ts": now, "iso": iso_now(),
                                           "breaches": self._halt_breaches,
                                           "dry_run": self.dry_run})
        self._journal({"type": "halt", "ts": now, "iso": iso_now(),
                       "breaches": self._halt_breaches, "tick": self.tick_index})
        self._heartbeat(now, "halted")

    def _finish(self) -> None:
        assert self.executor is not None
        now = self._now()
        if not self.halted:
            if not self.dry_run:
                # 撤单与全平各自独立兜底：撤单失败不等于放弃平仓
                try:
                    self.executor.cancel_all_qbot()
                except LiveExecError as exc:
                    self._journal({"type": "finish_error", "ts": now,
                                   "op": "cancel_all", "error": str(exc)})
                try:
                    self.executor.flatten_tracked(self.tracked, self.touch,
                                                  reason="run_end")
                except LiveExecError as exc:
                    self._journal({"type": "finish_error", "ts": now,
                                   "op": "flatten", "error": str(exc)})
            self._heartbeat(now, "finished")

    # ---- 账本 -------------------------------------------------------
    def _journal(self, record: dict) -> None:
        append_jsonl(self.journal_path, record)

    def _journal_tick(self, now: float, snap: Snapshot, data_age: Optional[float],
                      observed: Dict[str, float]) -> None:
        self._journal({
            "type": "tick", "ts": now, "iso": iso_now(), "tick": self.tick_index,
            "equity": self.equity, "cash": self.equity,
            "positions": dict(self.tracked),
            "mids": dict(self.mids), "data_age_s": data_age,
            "observed": observed, "feed_errors": dict(snap.errors),
            "dry_run": self.dry_run,
        })

    def _heartbeat(self, now: float, status: str) -> None:
        atomic_write_json(self.heartbeat_path, {
            "ts": now, "iso": iso_now(), "tag": self.tag, "tick": self.tick_index,
            "status": status, "halted": self.halted, "equity": self.equity,
            "dry_run": self.dry_run,
        })

    def _report(self) -> dict:
        if not self.journal_path.exists():
            return {"error": "journal_missing", "run_dir": str(self.run_dir),
                    "halted": self.halted, "dry_run": self.dry_run}
        report = build_report(self.journal_path)
        payload = asdict(report)
        payload.update({"tag": self.tag, "halted": self.halted,
                        "breaches": self._halt_breaches, "dry_run": self.dry_run,
                        "journal": str(self.journal_path)})
        atomic_write_json(self.run_dir / "report.json", payload)
        (self.run_dir / "report.md").write_text(
            render_markdown(report, self.tag), encoding="utf-8")
        return payload
