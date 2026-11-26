"""RiskGate 的 L0 × 授权窗口 × 待授权队列编排（台账#388/#389，第 86 轮）

从 `core/risk_gate.py` 拆出为 Mixin，遵守本仓两条既有纪律：
  · 复杂度冻结的 [B]/[C] 判据——新逻辑进新文件，不给 2,300 行的存量文件再加长；
  · 「一把尺」——判据本体（令牌、proof、词表、额度）在 `core/authorization_window.py`，
    队列语义在 `core/deferred_signal_queue.py`；本 Mixin 只做编排，不重写任何谓词。

`RiskGate` 需要在 `__init__` 里准备 `_kill_switch`、`_authorization_window`、
`_deferred_queue`、`_authz_alert_sink`、`_authz_audit_sink`、`_authz_released`、
`_authz_deferred_count`、`_authz_alert_at` 八个属性；未接线时 L0 结论与拆分前逐字相同。

循环依赖：`RiskCheckResult/RiskLayer/RiskAction/RiskGateResult` 定义在 `core.risk_gate`，
而它又 import 本模块，所以这些名字一律在函数内延迟 import。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

from loguru import logger

__all__ = ["RiskGateAuthorizationMixin"]


class RiskGateAuthorizationMixin:
    # ══════════════════════════════════════════════════════════════════
    # L0 × 运营者授权窗口 × 待授权持久队列（台账#388/#389，第 86 轮）
    # ══════════════════════════════════════════════════════════════════
    def set_authorization_chain(self, window=None, queue=None, alerts=None,
                                audit=None) -> None:
        """把「授权窗口 + 待授权队列 + 告警出口」接到 L0 判据上（幂等，可重复调用）。

        只有接线之后 L0 才区分「挡住并排队等授权」与「挡住并丢弃」。窗口/队列本体在
        `core/authorization_window.py`、`core/deferred_signal_queue.py`；闸门只做编排，
        判据（凭证、范围、额度、风险在位）不在这里重写——一把尺。
        """
        if window is not None:
            self._authorization_window = window
        if queue is not None:
            self._deferred_queue = queue
        if callable(alerts):
            self._authz_alert_sink = alerts
        if audit is None:
            audit = getattr(self._authorization_window, "_audit", None)
        self._authz_audit_sink = audit if callable(audit) else None
        logger.info(
            f"[AUTHZ-CHAIN] L0 授权链路接线完成 window={'有' if self._authorization_window else '无'}"
            f" queue={'有' if self._deferred_queue else '无'}"
            f" alerts={'有' if self._authz_alert_sink else '无'}")

    def _signal_notional_usdt(self, signal: Any) -> float:
        """尽量取到这笔的名义金额，用于窗口额度；取不到就按 0 记账（额度仍由下单侧核销）。"""
        if not isinstance(signal, dict):
            return 0.0
        for key in ("notional_usdt", "notional", "stake_usdt", "stake", "amount_usdt",
                    "usdt_amount", "margin_usdt", "size_usdt"):
            raw = signal.get(key)
            if raw is None:
                continue
            try:
                val = abs(float(raw))
            except (TypeError, ValueError):
                continue
            if val > 0:
                return val
        return 0.0

    def _authz_audit(self, action: str, payload: Dict[str, Any], result: str,
                     request_id: str = "") -> bool:
        """授权链路的举证行（与 #386 同一个 rid）。写不上返回 False，由调用方 fail-closed。"""
        try:
            if self._authz_audit_sink is not None:
                self._authz_audit_sink(action=action, payload=payload, result=result,
                                       request_id=request_id, source="core.risk_gate")
            else:
                from core.control_audit import append_control_audit
                append_control_audit(action, payload, result, request_id=request_id,
                                     source="core.risk_gate")
            return True
        except Exception as e:
            logger.critical(f"[AUTHZ-CHAIN] 审计行丢失（{action}→{result}），按不可信处理: {e}")
            return False

    def _authz_alert(self, alert_type: str, message: str, severity: str, symbol: str,
                     metadata: Dict[str, Any], request_id: str = "") -> None:
        """告警出口：投递通道缺失（#340）时也必须留下可查的痕迹，所以审计行独立于 sink。"""
        sink = self._authz_alert_sink
        if callable(sink):
            kw = {"alert_type": alert_type, "message": message, "severity": severity,
                  "symbol": symbol, "metadata": metadata}
            try:
                sink(**kw)
            except TypeError:
                try:
                    sink(action=alert_type, payload={"message": message, "metadata": metadata},
                         result=f"alerted:{severity}", request_id=request_id,
                         source="core.risk_gate")
                except Exception as e:
                    logger.error(f"[AUTHZ-CHAIN] 告警出口（审计形状）调用失败: {e}")
            except Exception as e:
                logger.error(f"[AUTHZ-CHAIN] 告警出口调用失败（不影响风险结论）: {e}")
        self._authz_audit(alert_type, {"symbol": symbol, "message": message[:200],
                                       "metadata": metadata}, f"alerted:{severity}", request_id)

    def _arm_class(self) -> str:
        getter = getattr(self._kill_switch, "get_arm_class", None)
        if not callable(getter):
            return "unknown"
        try:
            return str(getter())
        except Exception:
            return "unknown"

    def _evaluate_l0_branch(self, signal: Dict[str, Any],
                            is_close: bool = False) -> RiskGateResult:
        """L0 判据 + 授权窗口链路：返回的 `RiskGateResult` 自带 `deferred` / `authorization`。

        三种结论（运营者 11-26 链路第 2 步）：
          · 有效窗口且凭证通过 ⇒ `passed=True`，放行归因（window_id/request_id）随结果下发；
          · 不在有效窗口且 verdict 属**等待类**（no_window/expired/not_started）⇒ 入持久队列 + 告警；
          · verdict 属**终态类**（额度用完、超出范围、凭证不符、风险自动武装…）⇒ 只审计归档，不排队。
        未接线（窗口为 None）时行为与今天逐字相同：直接拦截、不排队、无归因。
        """
        from core.authorization_window import DEFERRABLE_VERDICTS
        # 循环依赖：这四个名字定义在 core.risk_gate，而它 import 本模块 ⇒ 延迟 import
        from core.risk_gate import RiskAction, RiskCheckResult, RiskGateResult, RiskLayer

        results: List[RiskCheckResult] = []
        symbol = signal.get("symbol", "") if isinstance(signal, dict) else ""
        strategy = ""
        if isinstance(signal, dict):
            strategy = str(signal.get("strategy_name", "") or signal.get("strategy", "") or "")

        def _blocked(reason_text: str, authorization: Dict[str, Any],
                     deferred: bool) -> RiskGateResult:
            l0_result = RiskCheckResult(
                RiskLayer.L0_KILL_SWITCH, False, RiskAction.FREEZE, reason_text,
                {"kill_switch": True, "deferred": deferred, "authorization": authorization})
            results.append(l0_result)
            self._total_rejections += 1
            self._rejections_by_layer[RiskLayer.L0_KILL_SWITCH.value] += 1
            self._record_interception(RiskLayer.L0_KILL_SWITCH.value, l0_result.action,
                                      l0_result.reason, symbol)
            return RiskGateResult(passed=False, action=l0_result.action,
                                  blocked_layer=RiskLayer.L0_KILL_SWITCH, results=results,
                                  summary=f"L0 KillSwitch 拦截: {reason_text}", deferred=deferred,
                                  authorization=authorization)

        if not self._kill_switch.is_enabled():
            return RiskGateResult(passed=True, action=RiskAction.PASS, blocked_layer=None,
                                  results=results, summary="L0 未武装", deferred=False,
                                  authorization={})
        if is_close:
            return RiskGateResult(passed=True, action=RiskAction.PASS, blocked_layer=None,
                                  results=results, summary="L0 降风险信号穿透（不查窗口）",
                                  deferred=False, authorization={})

        window = self._authorization_window
        if window is None:
            return _blocked(
                f"全局 Kill Switch 已启用，禁止开仓: {self._kill_switch.get_reason()}", {}, False)

        st = window.verify(symbol=symbol, strategy=strategy,
                           notional_usdt=self._signal_notional_usdt(signal))
        verdict = str(st.get("verdict") or "")
        request_id = str(st.get("request_id") or "")
        window_id = str(st.get("window_id") or "")
        authorization: Dict[str, Any] = {
            "verdict": verdict, "window_id": window_id, "request_id": request_id,
            "expires_at": str(st.get("expires_at") or ""),
            "remaining_s": round(float(st.get("remaining_s") or 0.0), 1),
            "arm_class": self._arm_class(),
        }

        # ① 有效窗口 ⇒ 放行，但放行本身必须可举证（审计写不上就不放行）
        if st.get("active"):
            payload = {"symbol": symbol, "strategy": strategy, "signal_id": (
                signal.get("signal_id") if isinstance(signal, dict) else ""),
                "window_id": window_id, "remaining_s": authorization["remaining_s"],
                "arm_class": authorization["arm_class"]}
            if not self._authz_audit("l0_window_release", payload, f"passed:window:{verdict}",
                                     request_id):
                authorization["verdict"] = "audit_unavailable"
                return _blocked("L0 窗口放行无法举证（审计写失败）⇒ 按不可信挡住", authorization, False)
            self._authz_released += 1
            results.append(RiskCheckResult(
                RiskLayer.L0_KILL_SWITCH, True, RiskAction.PASS,
                f"L0 授权窗口放行 wid={window_id} 剩余={authorization['remaining_s']}s rid={request_id}",
                {"authorization": authorization}))
            logger.warning(
                f"🔓 [AUTHZ-CHAIN] L0 窗口放行 {strategy}/{symbol} wid={window_id} "
                f"剩余={authorization['remaining_s']}s rid={request_id}")
            return RiskGateResult(passed=True, action=RiskAction.PASS, blocked_layer=None,
                                  results=results,
                                  summary=f"L0 授权窗口放行: {window_id}", deferred=False,
                                  authorization=authorization)

        # ② 等待类 ⇒ 入持久队列 + 告警（判据 1：落不了盘就不算排队，绝不因排不上而放行）
        reason_text = (f"全局 Kill Switch 已启用: {self._kill_switch.get_reason()} "
                       f"| 授权窗口 verdict={verdict} arm={authorization['arm_class']}")
        deferred = False
        if verdict in DEFERRABLE_VERDICTS and self._deferred_queue is not None:
            entry_id = None
            try:
                entry_id = self._deferred_queue.push(
                    signal, verdict=verdict, reason=reason_text[:200], window_id=window_id,
                    request_id=request_id)
            except Exception as e:
                logger.error(f"[AUTHZ-CHAIN] 入队异常（按未排队处理）: {e}")
                entry_id = None
            deferred = bool(entry_id)
            authorization["entry_id"] = entry_id or ""
            if deferred:
                self._authz_deferred_count += 1
                # 告警节流：同一个 (symbol, verdict) 60 s 内只报一次，但首条必报——
                # 熔断期间每几秒就有一个新信号，不节流的告警等于没有告警。
                key = (str(symbol), verdict)
                now_ts = datetime.now().timestamp()
                last = self._authz_alert_at.get(key)
                if last is None or now_ts - last >= 60.0:
                    self._authz_alert_at[key] = now_ts
                    self._authz_alert(
                        "signal_deferred_waiting_authorization",
                        f"{strategy}/{symbol} 已被 L0 拦截并入待授权队列（verdict={verdict}，"
                        f"累计第 {self._authz_deferred_count} 条），等待运营者下发授权窗口",
                        "ERROR", symbol,
                        {"entry_id": entry_id, "verdict": verdict, "window_id": window_id,
                         "arm_class": authorization["arm_class"]}, request_id)
            else:
                self._authz_audit("signal_defer_drop",
                                  {"symbol": symbol, "strategy": strategy, "verdict": verdict,
                                   "signal_id": (signal.get("signal_id")
                                                 if isinstance(signal, dict) else "")},
                                  f"dropped:{verdict}", request_id)
            return _blocked(f"{reason_text} → 待授权队列{'已落盘' if deferred else '落盘失败'}",
                            authorization, deferred)

        # ③ 终态否决 ⇒ 审计归档，不排队（等下去也轮不到）
        self._authz_audit("signal_archived",
                          {"symbol": symbol, "strategy": strategy, "verdict": verdict,
                           "signal_id": (signal.get("signal_id") if isinstance(signal, dict) else ""),
                           "window_id": window_id, "arm_class": authorization["arm_class"],
                           "detail": str(st.get("usage") or "")[:160]},
                          f"denied:{verdict}", request_id)
        logger.warning(f"⛔ [AUTHZ-CHAIN] L0 窗口否决归档 {strategy}/{symbol} verdict={verdict} "
                       f"rid={request_id}")
        return _blocked(f"{reason_text}（终态否决，已归档）", authorization, False)
