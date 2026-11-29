"""授权链路调度环（台账#390，第 86 轮）
=======================================

= 为什么存在 =
运营者 11-26 的链路里，「窗口」和「队列」本身都不产生动作——必须有人**周期性地**去做三件事：

  1. 窗口有效时把待授权队列里的新鲜信号重新推回主链（`signal_processor._process_signal`），
     让它在闸门里重新走一遍（判据 2：排队时的结论不算数）；
  2. 窗口一旦失效，**立刻**停止消费并重新武装 L0（链路第 5 步）——否则超时等于没超时，
     窗口过期后系统会继续在没有授权的状态下开仓；
  3. 熔断期间把「有多少信号在等授权」说出来（告警），否则运营者无从知道该不该下发窗口。

= 三条判据 =
1. **回武装只做一次**：`_authz_last_active` 记录上一个 tick 的结论，只在「有效 → 失效」这
   一次沿上武装 + 记审计 + 发 CRITICAL。否则每 5 s 刷一条 CRITICAL，历史很快就没法看了
   （#390 同族的无界增长问题）。
2. **消费必须重过全链**：本环不判断这笔该不该下，只把原始信号交回 `_process_signal`；
   窗口/额度的核销由闸门（`core/risk_gate.py:_evaluate_l0_branch`）与下单侧重新发生。
3. **回武装用 `by=authorization_window`**：`derive_arm_class` 把它归为 `policy_expiry`，
   于是**新窗口可以覆盖它**，而 `risk_auto` / `boot_fail_closed` 永远盖不过（判据 3 在窗口侧）。

本环对宿主只做鸭子类型要求：`risk_gate`（或 `kill_switch`）、`signal_processor`、
`_get_loop_interval`、`_audit_now`；缺任何一件都只降级、不抛。
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

from core.authorization_window import AuthorizationWindow, default_window_path
from core.deferred_signal_queue import (DEFAULT_DRAIN_LIMIT, DeferredSignalQueue,
                                        default_queue_path)

CHAIN_LOOP_NAME = "authorization_chain"
DEFAULT_CHAIN_INTERVAL_S = 5.0
LAPSE_REARM_BY = "authorization_window"
IDLE_ALERT_THROTTLE_S = 120.0

__all__ = ["AuthorizationChainMixin", "CHAIN_LOOP_NAME", "DEFAULT_CHAIN_INTERVAL_S",
           "LAPSE_REARM_BY"]


class AuthorizationChainMixin:
    """调度器侧的「窗口 → 队列消费 → 超时回武装」循环。"""

    # ── 组件获取（懒建；宿主可用 `_authz_window`/`_authz_queue` 显式注入） ──
    # 只认命名空间化的属性名：`window`/`queue` 这类泛名在调度器里迟早会撞到别的东西。
    def _chain_window(self) -> Optional[AuthorizationWindow]:
        win = (getattr(self, "_authz_window", None)
               or getattr(self, "authorization_window", None))
        if win is None:
            try:
                audit = getattr(self, "audit", None)
                if not callable(audit):
                    from core.control_audit import append_control_audit
                    audit = append_control_audit
                win = AuthorizationWindow(path=default_window_path(None), audit=audit,
                                          kill_switch=self._chain_kill_switch())
            except Exception as e:
                logger.error(f"[AUTHZ-CHAIN] 窗口对象构造失败（本环降级为不消费）: {e}")
                return None
        self._authz_window = win
        return win

    def _chain_queue(self) -> Optional[DeferredSignalQueue]:
        q = (getattr(self, "_authz_queue", None)
             or getattr(self, "deferred_queue", None))
        if q is None:
            try:
                audit = getattr(self, "audit", None)
                if not callable(audit):
                    from core.control_audit import append_control_audit
                    audit = append_control_audit
                q = DeferredSignalQueue(path=default_queue_path(None), audit=audit)
                q.load()      # 重启重建：磁盘上还等着的信号要能被看见
            except Exception as e:
                logger.error(f"[AUTHZ-CHAIN] 队列对象构造失败（本环降级为不消费）: {e}")
                return None
            self._authz_queue = q
        return q

    def _chain_kill_switch(self):
        gate = getattr(self, "risk_gate", None)
        ks = getattr(gate, "_kill_switch", None)
        return ks or getattr(self, "kill_switch", None)

    def _chain_interval(self) -> float:
        getter = getattr(self, "_get_loop_interval", None)
        fallback = float(getattr(self, "_authz_refresh_default", DEFAULT_CHAIN_INTERVAL_S)
                         or DEFAULT_CHAIN_INTERVAL_S)
        if callable(getter):
            try:
                return float(getter(CHAIN_LOOP_NAME, fallback) or fallback)
            except Exception:
                return fallback
        return fallback

    def _chain_drain_limit(self) -> int:
        return int(getattr(self, "_authz_drain_limit", DEFAULT_DRAIN_LIMIT) or DEFAULT_DRAIN_LIMIT)

    def _authz_now(self) -> datetime:
        return datetime.now()

    # ── 接线 ────────────────────────────────────────────────
    def wire_authorization_chain(self, risk_gate=None) -> bool:
        """把窗口/队列接到 L0 判据上（幂等）；没接成也不影响其他闸门。"""
        gate = risk_gate or getattr(self, "risk_gate", None)
        setter = getattr(gate, "set_authorization_chain", None)
        if not callable(setter):
            logger.warning("[AUTHZ-CHAIN] risk_gate 不支持授权链路接线（跳过）")
            return False
        setter(window=self._chain_window(), queue=self._chain_queue(),
               alerts=self._chain_alert_sink())
        return True

    def _chain_alert_sink(self):
        async_send = None
        am = getattr(self, "alert_manager", None)
        if am is not None and hasattr(am, "send_alert"):
            async_send = am.send_alert

        def _sink(alert_type: str = "", message: str = "", severity: str = "WARNING",
                  symbol: str = "", metadata: Optional[Dict[str, Any]] = None) -> None:
            if async_send is None:
                logger.warning(f"[AUTHZ-CHAIN][{severity}] {alert_type} {symbol} {message}")
                return
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(async_send(alert_type=alert_type, message=message,
                                            severity=severity, symbol=symbol,
                                            metadata=metadata or {}))
            except RuntimeError:
                logger.warning(f"[AUTHZ-CHAIN][{severity}] {alert_type} {symbol} {message}"
                               "（无运行中的事件循环，未投递）")
            except Exception as e:
                logger.warning(f"[AUTHZ-CHAIN] 告警投递不可用（痕迹留在审计行里）: {e}")

        return _sink

    def _chain_audit(self, action: str, payload: Dict[str, Any], result: str,
                     request_id: str = "") -> bool:
        try:
            audit = getattr(self, "audit", None)
            if callable(audit):
                audit(action=action, payload=payload, result=result, request_id=request_id,
                      source="scheduler.authorization_chain")
                return True
            from core.control_audit import append_control_audit
            append_control_audit(action, payload, result, request_id=request_id,
                                 source="scheduler.authorization_chain")
            return True
        except Exception as e:
            logger.critical(f"[AUTHZ-CHAIN] 审计行丢失（{action}→{result}）: {e}")
            return False

    # ── 一次 tick ──────────────────────────────────────────
    async def _authorization_chain_tick(self) -> Dict[str, Any]:
        win, q = self._chain_window(), self._chain_queue()
        out: Dict[str, Any] = {"active": False, "verdict": "state_unreadable", "dispatched": 0,
                               "denied": 0, "expired": 0, "rearmed": False, "pending": 0}
        if win is None or q is None:
            logger.warning("[AUTHZ-CHAIN] 窗口或队列不可用，本 tick 不消费队列")
            return out

        st = win.verify()
        active = bool(st.get("active"))
        verdict = str(st.get("verdict") or "")
        window_id = str(st.get("window_id") or "")
        rid = str(st.get("request_id") or "")
        # 窗口失效回武装是安全动作，必须先于任何队列操作；清理异常不能阻断 L0。
        was_active = bool(getattr(self, "_authz_last_active", False))
        if was_active and not active:
            out["rearmed"] = self._lapse_rearm(win, st)
        self._authz_last_active = active

        # #485：陈旧清理不能依赖「窗口有效」——无窗口时陈旧条目也会占满上限并挤掉新信号。
        # 每轮只清理一个有界批次，JSONL 落盘留在工作线程，避免授权环被同步写拖住。
        expiry_ok = True
        try:
            expired = await asyncio.to_thread(q.expire_stale, limit=self._chain_drain_limit())
        except Exception as e:
            expiry_ok = False
            expired = 0
            logger.error(f"[AUTHZ-CHAIN] 陈旧信号清理失败（本 tick 不消费队列）: {e}")
        out.update(active=active, verdict=verdict, window_id=window_id, expired=expired,
                   pending=q.pending_count())

        if not active:
            if out["pending"]:
                self._throttled_idle_notice(q, verdict, out["pending"])
            return out
        if not expiry_ok:
            return out                       # 新鲜度无法确认时 fail-closed，绝不重放旧信号

        entries: List[Dict[str, Any]] = q.due(limit=self._chain_drain_limit())
        for entry in entries:
            ok = False
            detail = ""
            try:
                ok = bool(await self._dispatch_deferred_signal(entry))
            except Exception as e:
                detail = f"{type(e).__name__}: {e}"
                logger.error(f"[AUTHZ-CHAIN] 队列信号重投失败 {entry.get('signal_id')}: {e}")
            if ok:
                q.mark(entry["entry_id"], "dispatched", window_id=window_id,
                       request_id=str(entry.get("request_id") or rid), detail="requeued_to_pipeline")
                out["dispatched"] += 1
            else:
                q.mark(entry["entry_id"], "denied", window_id=window_id,
                       request_id=str(entry.get("request_id") or rid),
                       detail=(detail or "dispatch_rejected")[:200])
                out["denied"] += 1

        if out["dispatched"] or out["denied"]:
            win.consume(window_id=window_id, dispatched=out["dispatched"],
                        detail=f"drain dispatched={out['dispatched']} denied={out['denied']}",
                        request_id=rid)
            logger.info(f"[AUTHZ-CHAIN] 窗口消费 wid={window_id} dispatched={out['dispatched']} "
                        f"denied={out['denied']} remaining={q.pending_count()}")
        return out

    def _lapse_rearm(self, win: AuthorizationWindow, st: Dict[str, Any]) -> bool:
        """判据 1：窗口失效的沿上，停止消费 + 回武装 L0 + CRITICAL + 审计，且只发生一次。"""
        window_id = str(st.get("window_id") or "")
        rid = str(st.get("request_id") or "")
        reason = (f"authorization_window_expired wid={window_id} verdict={st.get('verdict')} "
                  f"expires_at={st.get('expires_at')}")
        gate = getattr(self, "risk_gate", None)
        enabler = getattr(gate, "enable_kill_switch", None)
        ks = self._chain_kill_switch()
        rearmed = False
        try:
            if callable(enabler):
                enabler(reason=reason, by=LAPSE_REARM_BY)
                rearmed = True
            elif ks is not None and hasattr(ks, "enable"):
                ks.enable(reason=reason, by=LAPSE_REARM_BY)
                rearmed = True
            else:
                logger.critical("[AUTHZ-CHAIN] 找不到 L0 武装出口，窗口超时无法回阻断——请人工介入")
        except Exception as e:
            logger.critical(f"[AUTHZ-CHAIN] 窗口超时回武装失败: {e}")
        self._chain_audit("authorization_window_lapsed",
                          {"window_id": window_id, "verdict": str(st.get("verdict")),
                           "expires_at": str(st.get("expires_at")),
                           "usage": st.get("usage"), "rearmed": rearmed},
                          "rearmed:policy_expiry" if rearmed else "failed:rearm", rid)
        self._chain_alert_sink()(
            alert_type="authorization_window_expired",
            message=f"授权窗口 {window_id} 已失效（verdict={st.get('verdict')}），"
                    f"已停止消费待授权队列并重新武装 L0",
            severity="CRITICAL", symbol="",
            metadata={"window_id": window_id, "rearmed": rearmed})
        logger.warning(f"🔒 [AUTHZ-CHAIN] 窗口失效 → L0 回武装 wid={window_id} rearmed={rearmed}")
        return rearmed

    def _throttled_idle_notice(self, q: DeferredSignalQueue, verdict: str, pending: int) -> None:
        now_ts = self._authz_now().timestamp()
        last = float(getattr(self, "_authz_idle_alert_at", 0.0) or 0.0)
        if now_ts - last < IDLE_ALERT_THROTTLE_S:
            return
        self._authz_idle_alert_at = now_ts
        stats = q.stats()
        fresh = stats.get("fresh_pending")
        stale = stats.get("stale_pending")
        self._chain_alert_sink()(
            alert_type="deferred_signals_waiting",
            message=f"待授权队列有 {pending} 条信号在等，其中新鲜（≤{stats.get('max_age_s')}s）"
                    f"{fresh} 条、陈旧 {stale} 条（verdict={verdict}，最旧 "
                    f"{stats.get('oldest_pending_age_s')}s），L0 仍在阻断开仓",
            severity="ERROR", symbol="",
            metadata={"pending": pending, "verdict": verdict,
                      "fresh_pending": fresh, "stale_pending": stale,
                      "by_state": stats.get("by_state"), "max_age_s": stats.get("max_age_s")})

    async def _dispatch_deferred_signal(self, entry: Dict[str, Any]) -> bool:
        """默认重投路径：交回信号主链，让闸门重新判一次（判据 2）。"""
        processor = getattr(self, "signal_processor", None) or getattr(self, "_signal_processor", None)
        handler = getattr(processor, "_process_signal", None)
        if not callable(handler):
            logger.warning("[AUTHZ-CHAIN] 无 signal_processor，队列信号未重投")
            return False
        signal = entry.get("signal") or {}
        if not signal:
            logger.warning(f"[AUTHZ-CHAIN] 队列条目缺 signal 载荷 {entry.get('entry_id')}")
            return False
        signal = dict(signal)
        signal["deferred_replay"] = {"entry_id": entry.get("entry_id"),
                                     "window_id": entry.get("window_id"),
                                     "queued_at": entry.get("queued_at")}
        await handler(signal)
        return True

    async def _authorization_chain_loop(self) -> None:
        interval = self._chain_interval()
        logger.info(f"[AUTHZ-CHAIN] 授权链路循环启动 interval={interval}s")
        while True:
            try:
                await self._authorization_chain_tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[AUTHZ-CHAIN] tick 异常（不致命，下一轮继续）: {e}")
            await asyncio.sleep(interval)

    def authorization_chain_status(self) -> Dict[str, Any]:
        """只读出口（看板/CLI）：窗口结论 + 队列统计，不写盘、不联网。"""
        win, q = self._chain_window(), self._chain_queue()
        return {"window": win.status() if win is not None else {"verdict": "state_unreadable"},
                "queue": q.stats() if q is not None else {"pending": None},
                "last_active": bool(getattr(self, "_authz_last_active", False)),
                "interval_s": self._chain_interval(),
                "writable_evidence": "read-only: no disk write on this path"}
