"""Qbot 监督器：硬规则、只读观察实盘、对纸面引擎执行 fail-closed 门禁。

三层职责：
1. 纸面门禁（gate_paper）：日亏上限→停（纸面 L0）、杠杆/单标的敞口/保证金下限、
   频率上限、行情陈旧/时钟偏移即停；未知输入默认拒绝下单（fail_closed）。
2. 实盘只读观察（check_live）：心跳陈旧、risk_status 陈旧、日亏候选、委托频率、
   L0 状态；只写 qbot 自己的 runtime 目录，**绝不写实盘目录、不撤单、不触发 L0**。
3. 状态与事件：live_status.json / events.jsonl（仅状态迁移时追加）。

实盘执行接线（若要 Qbot 真正拦单/触发 L0）必须另行签字并走重启链，本模块不提供。
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Deque, Dict, List, Optional

from collections import deque

from .broker import PaperSnapshot
from .config import SupervisorCfg
from .state import append_jsonl, atomic_write_json, read_json_opt


@dataclass
class Breach:
    rule: str
    severity: str        # info / warn / critical
    detail: str
    halt_paper: bool = False


@dataclass
class PaperVerdict:
    status: str          # GREEN / RED
    allow_orders: bool
    breaches: List[Breach] = field(default_factory=list)
    observed: Dict[str, float] = field(default_factory=dict)


@dataclass
class LiveReport:
    status: str          # GREEN / YELLOW / RED
    breaches: List[Breach] = field(default_factory=list)
    observed: Dict[str, object] = field(default_factory=dict)
    checked_at: str = ""


class QbotSupervisor:
    def __init__(self, cfg: SupervisorCfg, runtime_dir: Path, live_data_dir: Path,
                 now_fn=None) -> None:
        self.cfg = cfg
        self.runtime_dir = Path(runtime_dir)
        self.live_data_dir = Path(live_data_dir)
        self.paper = cfg.paper
        self.live = cfg.live
        self._now = now_fn or (lambda: datetime.now().astimezone())
        self._paper_order_ts: Deque[float] = deque(maxlen=10000)
        self._last_verdict: Optional[PaperVerdict] = None
        self._live_state_path = self.runtime_dir / "live_supervisor_state.json"
        self._live_status_path = self.runtime_dir / "live_status.json"
        self._events_path = self.runtime_dir / "events.jsonl"

    # ---- 纸面 -------------------------------------------------------
    def record_paper_order(self, ts: Optional[float] = None) -> None:
        self._paper_order_ts.append(ts if ts is not None else time.time())

    def _paper_orders_since(self, cutoff_epoch: float) -> int:
        return sum(1 for ts in self._paper_order_ts if ts >= cutoff_epoch)

    def gate_paper(self, snap: PaperSnapshot, mids: Dict[str, float],
                   data_age_s: Optional[float], day_anchor_equity: float) -> PaperVerdict:
        breaches: List[Breach] = []
        now = time.time()

        if self.paper.data_stale_after_s > 0:
            if data_age_s is None:
                breaches.append(Breach("feed_missing", "critical",
                                       "行情快照缺失（fail-closed）", halt_paper=True))
            elif data_age_s < -self.paper.max_future_s:
                breaches.append(Breach("clock_skew", "critical",
                                       f"行情时间戳超前本机 {data_age_s:.1f}s", halt_paper=True))
            elif data_age_s > self.paper.data_stale_after_s:
                breaches.append(Breach("data_stale", "critical",
                                       f"行情陈旧 {data_age_s:.1f}s > {self.paper.data_stale_after_s:.0f}s",
                                       halt_paper=True))

        if snap.liquidated:
            breaches.append(Breach("liquidated", "critical", "账户已触发维持保证金", halt_paper=True))
        if snap.equity <= 0:
            breaches.append(Breach("equity_non_positive", "critical",
                                   f"equity={snap.equity:.2f}", halt_paper=True))
        elif day_anchor_equity > 0:
            loss = 1.0 - snap.equity / day_anchor_equity
            if loss >= self.paper.daily_loss_pct:
                breaches.append(Breach(
                    "daily_loss", "critical",
                    f"回撤 {loss:.2%} >= {self.paper.daily_loss_pct:.2%}（锚 {day_anchor_equity:.2f}）",
                    halt_paper=True))
        if snap.leverage > self.paper.leverage_cap + 1e-9:
            breaches.append(Breach("leverage_cap", "critical",
                                   f"{snap.leverage:.2f}x > {self.paper.leverage_cap:.2f}x",
                                   halt_paper=True))
        for symbol, notional in snap.symbol_notional.items():
            if snap.equity > 0 and notional > self.paper.symbol_notional_cap_pct * snap.equity:
                breaches.append(Breach(
                    "symbol_cap", "critical",
                    f"{symbol} 敞口 {notional:.2f} > {self.paper.symbol_notional_cap_pct:.0%} 权益",
                    halt_paper=True))
        used_margin = snap.gross_notional / self.paper.leverage_cap if self.paper.leverage_cap else 0.0
        free_margin = snap.equity - used_margin
        if snap.equity > 0 and free_margin < self.paper.min_free_margin_pct * snap.equity:
            breaches.append(Breach(
                "margin_floor", "critical",
                f"可用保证金 {free_margin:.2f} < {self.paper.min_free_margin_pct:.0%} 权益",
                halt_paper=True))
        per_min = self._paper_orders_since(now - 60.0)
        if per_min >= self.paper.max_orders_per_min:
            breaches.append(Breach("order_rate_min", "critical",
                                   f"{per_min} 单/分钟 >= {self.paper.max_orders_per_min}",
                                   halt_paper=True))
        per_day = self._paper_orders_since(now - 86400.0)
        if per_day >= self.paper.max_orders_per_day:
            breaches.append(Breach("order_rate_day", "critical",
                                   f"{per_day} 单/24h >= {self.paper.max_orders_per_day}",
                                   halt_paper=True))

        halted = any(b.halt_paper for b in breaches)
        verdict = PaperVerdict(
            status="RED" if halted else "GREEN",
            allow_orders=(not halted) and not (self.cfg.fail_closed and data_age_s is None),
            breaches=breaches,
            observed={"equity": snap.equity, "leverage": snap.leverage,
                      "gross_notional": snap.gross_notional, "free_margin": free_margin,
                      "orders_per_min": float(per_min), "orders_per_day": float(per_day)},
        )
        if self.cfg.fail_closed and self._last_verdict is None and data_age_s is None:
            verdict.allow_orders = False
        self._last_verdict = verdict
        return verdict

    def allow_orders(self) -> bool:
        if self._last_verdict is None:
            return False  # fail-closed：没有有效门禁结论前不下单
        return self._last_verdict.allow_orders

    # ---- 实盘只读 ---------------------------------------------------
    def check_live(self) -> LiveReport:
        now = self._now()
        breaches: List[Breach] = []
        observed: Dict[str, object] = {"checked_at": now.isoformat(timespec="seconds")}
        if not self.live.enabled:
            return LiveReport(status="GREEN", observed=observed, breaches=breaches,
                              checked_at=observed["checked_at"])

        breaches.extend(self._check_heartbeat(now, observed))
        equity = self._check_risk_status(now, observed, breaches)
        self._check_kill_switch(observed, breaches)
        if equity is None:
            breaches.append(Breach("equity_unavailable", "warn",
                                   "risk_status 无有效当前权益（live 仅观察）"))
        else:
            self._check_live_daily_loss(now, equity, breaches)
        self._check_order_rate(now, observed, breaches)

        critical = any(b.severity == "critical" for b in breaches)
        warn = any(b.severity == "warn" for b in breaches)
        status = "RED" if critical else ("YELLOW" if warn else "GREEN")
        return LiveReport(status=status, breaches=breaches, observed=observed,
                          checked_at=observed["checked_at"])

    def _read_live_json(self, name: str) -> Optional[dict]:
        return read_json_opt(self.live_data_dir / name)

    def _check_heartbeat(self, now: datetime, observed: Dict[str, object]) -> List[Breach]:
        hb = self._read_live_json("heartbeat.json")
        if not isinstance(hb, dict):
            return [Breach("heartbeat_unreadable", "critical", "heartbeat.json 缺失或不可解析")]
        out: List[Breach] = []
        observed["heartbeat_status"] = hb.get("status")
        observed["heartbeat_pid"] = hb.get("pid")
        try:
            last = datetime.fromisoformat(str(hb.get("last_update")))
            if last.tzinfo is None:
                last = last.astimezone()
            age = (now - last).total_seconds()
            observed["heartbeat_age_s"] = round(age, 1)
            if age > self.live.heartbeat_stale_after_s:
                out.append(Breach("heartbeat_stale", "critical",
                                  f"心跳陈旧 {age:.1f}s > {self.live.heartbeat_stale_after_s:.0f}s"))
        except (TypeError, ValueError):
            out.append(Breach("heartbeat_bad_timestamp", "critical",
                              f"last_update 不可解析: {hb.get('last_update')!r}"))
        if str(hb.get("status")) != "running":
            out.append(Breach("heartbeat_not_running", "critical",
                              f"status={hb.get('status')!r}"))
        return out

    def _check_risk_status(self, now: datetime, observed: Dict[str, object],
                           breaches: List[Breach]) -> Optional[float]:
        path = self.live_data_dir / "risk_status.json"
        rs = read_json_opt(path)
        if not isinstance(rs, dict):
            breaches.append(Breach("risk_status_unreadable", "critical",
                                   "risk_status.json 缺失或不可解析"))
            return None
        try:
            age = now.timestamp() - path.stat().st_mtime
            observed["risk_status_age_s"] = round(age, 1)
            if age > self.live.risk_status_stale_after_s:
                breaches.append(Breach("risk_status_stale", "critical",
                                       f"{age:.0f}s 未更新 > {self.live.risk_status_stale_after_s:.0f}s"))
        except OSError:
            breaches.append(Breach("risk_status_stat_failed", "critical", str(path)))
        equity = rs.get("current_equity")
        try:
            equity_f = float(equity) if equity is not None else None
        except (TypeError, ValueError):
            equity_f = None
        observed["equity"] = equity_f
        observed["is_paused"] = bool(rs.get("is_paused"))
        return equity_f

    def _check_kill_switch(self, observed: Dict[str, object], breaches: List[Breach]) -> None:
        ks = self._read_live_json("kill_switch_state.json")
        if not isinstance(ks, dict):
            breaches.append(Breach("kill_switch_unreadable", "warn", "kill_switch_state.json 缺失"))
            return
        enabled = bool(ks.get("enabled"))
        observed["kill_switch_enabled"] = enabled
        if enabled:
            breaches.append(Breach("kill_switch_enabled", "info",
                                   f"L0 已启用: {ks.get('reason')}"))

    def _check_live_daily_loss(self, now: datetime, equity: float,
                               breaches: List[Breach]) -> None:
        day = self._day_key(now)
        state = read_json_opt(self._live_state_path)
        anchor: Optional[float] = None
        if isinstance(state, dict) and state.get("day") == day:
            try:
                anchor = float(state.get("equity_anchor"))
            except (TypeError, ValueError):
                anchor = None
        if anchor is None:
            atomic_write_json(self._live_state_path,
                              {"day": day, "equity_anchor": equity,
                               "saved_at": now.isoformat(timespec="seconds")})
            return
        if anchor > 0 and equity < anchor * (1.0 - self.live.daily_loss_pct):
            loss = 1.0 - equity / anchor
            breaches.append(Breach(
                "live_daily_loss_candidate", "critical",
                f"日亏候选 {loss:.2%} >= {self.live.daily_loss_pct:.2%}（锚 {anchor:.2f}）；"
                f"live 只读，不自动动作"))

    def _check_order_rate(self, now: datetime, observed: Dict[str, object],
                          breaches: List[Breach]) -> None:
        db = self.live_data_dir / "orders.db"
        if not db.exists():
            breaches.append(Breach("orders_db_missing", "warn", str(db)))
            return
        try:
            uri = f"file:{db.as_posix()}?mode=ro"
            con = sqlite3.connect(uri, uri=True, timeout=2.0)
            try:
                day_start = self._day_start_epoch(now)
                last_min = con.execute(
                    "SELECT COUNT(*) FROM orders WHERE CAST(create_time AS REAL) >= ?",
                    (now.timestamp() - 60.0,)).fetchone()[0]
                today = con.execute(
                    "SELECT COUNT(*) FROM orders WHERE CAST(create_time AS REAL) >= ?",
                    (day_start,)).fetchone()[0]
            finally:
                con.close()
        except sqlite3.Error as exc:
            breaches.append(Breach("orders_db_unreadable", "warn", f"{type(exc).__name__}: {exc}"))
            return
        observed["orders_last_min"] = int(last_min)
        observed["orders_today"] = int(today)
        if last_min >= self.live.max_orders_per_min:
            breaches.append(Breach("live_order_rate_min", "critical",
                                   f"{last_min} 单/分钟 >= {self.live.max_orders_per_min}"))
        if today >= self.live.max_orders_per_day:
            breaches.append(Breach("live_order_rate_day", "critical",
                                   f"{today} 单/日 >= {self.live.max_orders_per_day}"))

    def _day_key(self, ts: datetime) -> str:
        tz = timezone(timedelta(hours=self.live.tz_offset_hours))
        return ts.astimezone(tz).strftime("%Y-%m-%d")

    def _day_start_epoch(self, ts: datetime) -> float:
        tz = timezone(timedelta(hours=self.live.tz_offset_hours))
        local = ts.astimezone(tz)
        return datetime(local.year, local.month, local.day, tzinfo=tz).timestamp()

    # ---- 状态写入 ---------------------------------------------------
    def record_live_status(self, report: LiveReport) -> None:
        previous = read_json_opt(self._live_status_path) or {}
        prev_status = previous.get("status") if isinstance(previous, dict) else None
        payload = {"status": report.status, "checked_at": report.checked_at,
                   "breaches": [b.__dict__ for b in report.breaches],
                   "observed": report.observed}
        atomic_write_json(self._live_status_path, payload)
        if prev_status != report.status:
            append_jsonl(self._events_path, {
                "ts": report.checked_at, "event": "live_status_transition",
                "from": prev_status, "to": report.status,
                "breaches": [b.rule for b in report.breaches]})
