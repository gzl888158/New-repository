"""运营者授权窗口 / 待授权队列路由（台账#388/#389，第 86 轮）

从 `dashboard/risk_routes.py` 拆出：`register_routes` 已是全仓第 9 长的函数，
复杂度冻结的 [C] 判据明确写着「请先拆分而非加长」。本模块只做 HTTP 出入口，
判据本体在 `core/authorization_window.py` 与 `core/deferred_signal_queue.py`。

三条口径：
  · 下发/撤销窗口＝削弱安全方向，必须过 `authorize_toggle(False, supplied)` 同一枚令牌；
  · 令牌明文永不在响应里回显，磁盘只留 proof 摘要与 `actor_token_fp`；
  · GET 只读：不实例化 `KillSwitch`（它的 `__init__` 会在凭证不可信时回写盘），
    改读 `data/kill_switch_state.json` 的 `arm_class` 字段。
"""
import os
import uuid
from datetime import datetime

from flask import jsonify, request
from loguru import logger

from dashboard.risk_routes import _read_kill_switch_state


class _ReadOnlyArmClass:
    """给 `AuthorizationWindow` 用的只读 arm_class 适配器（不实例化引擎侧 KillSwitch）。"""

    def get_arm_class(self) -> str:
        return _read_kill_switch_state()["arm_class"]


def register_routes(app):
    @app.route('/api/kill_switch/authorization_window', methods=['GET', 'POST'])
    def authorization_window_route():
        """运营者授权窗口（台账#388）：GET 只读结论；POST 下发一次限时/限范围/限量授权。

        这是「KillSwitch 不得由人解除」的替代出口：运营者不再解除 L0，而是**下发一个会自己
        失效的窗口**。POST 与解除同枚令牌（`confirm_token`），令牌不在环境或不符 ⇒ 拒绝；
        令牌明文永不落盘、永不在响应里回显（只留 `actor_token_fp` 与 proof 摘要）。
        """
        from core.authorization_window import AuthorizationWindow
        from core.control_audit import append_control_audit
        from core.deferred_signal_queue import DeferredSignalQueue
        from utils.operator_authorization import (
            RECEIPT_APPLIED, RECEIPT_APPLIED_PROOF, actor_record, authorize_toggle,
        )
        try:
            win = AuthorizationWindow(audit=append_control_audit,
                                      kill_switch=_ReadOnlyArmClass())
            if request.method == "GET":
                st = win.status(symbol=str(request.args.get("symbol", "") or ""),
                                strategy=str(request.args.get("strategy", "") or ""))
                st["kill_switch"] = _read_kill_switch_state()
                st["queue"] = DeferredSignalQueue().stats()
                return jsonify({"success": True, **st})

            body = request.get_json(silent=True) or {}
            rid = body.get("request_id") or uuid.uuid4().hex
            supplied = body.get("confirm_token")
            receipt = authorize_toggle(False, supplied)      # 下发窗口＝削弱安全方向，必须验令牌
            actor = actor_record(
                request.headers.get("X-Forwarded-For") or request.remote_addr,
                request.headers.get("User-Agent"),
                RECEIPT_APPLIED_PROOF if receipt == RECEIPT_APPLIED else receipt,
                supplied,
            )
            if receipt != RECEIPT_APPLIED:
                append_control_audit("authorization_window_issue",
                                     {"actor": actor, "reason": str(body.get("reason", ""))[:200]},
                                     f"denied:{receipt}", request_id=rid, source="dashboard_http")
                return jsonify({"success": False, "denied": receipt, "actor": actor,
                                "error": "下发授权窗口需运营者令牌", "request_id": rid}), 403

            out = win.issue(
                expires_in_s=float(body.get("expires_in_s", 600) or 600),
                starts_in_s=float(body.get("starts_in_s", 0) or 0),
                symbols=list(body.get("symbols") or []),
                strategies=list(body.get("strategies") or []),
                allow_all_symbols=bool(body.get("allow_all_symbols", False)),
                allow_all_strategies=bool(body.get("allow_all_strategies", False)),
                max_orders=int(body.get("max_orders", 10) or 0),
                max_notional_usdt=float(body.get("max_notional_usdt", 10) or 0),
                reason=str(body.get("reason", "") or "dashboard_window"),
                actor=actor, request_id=rid,
            )
            out["kill_switch"] = _read_kill_switch_state()
            return jsonify({"success": bool(out.get("ok")), **out}), (200 if out.get("ok") else 403)
        except Exception as e:
            logger.error(f"Error handling authorization window: {e}")
            return jsonify({"success": False, "error": f"{type(e).__name__}: {e}"}), 500

    @app.route('/api/kill_switch/authorization_window/revoke', methods=['POST'])
    def authorization_window_revoke_route():
        """撤销当前授权窗口（往安全方向走，但仍要令牌与 rid）。"""
        from core.authorization_window import AuthorizationWindow
        from core.control_audit import append_control_audit
        from utils.operator_authorization import (
            RECEIPT_APPLIED, RECEIPT_APPLIED_PROOF, actor_record, authorize_toggle,
        )
        try:
            body = request.get_json(silent=True) or {}
            rid = body.get("request_id") or uuid.uuid4().hex
            supplied = body.get("confirm_token")
            receipt = authorize_toggle(False, supplied)
            actor = actor_record(
                request.headers.get("X-Forwarded-For") or request.remote_addr,
                request.headers.get("User-Agent"),
                RECEIPT_APPLIED_PROOF if receipt == RECEIPT_APPLIED else receipt, supplied)
            win = AuthorizationWindow(audit=append_control_audit,
                                      kill_switch=_ReadOnlyArmClass())
            if receipt != RECEIPT_APPLIED:
                return jsonify({"success": False, "denied": receipt, "request_id": rid}), 403
            out = win.revoke(reason=str(body.get("reason", "") or "dashboard_revoke"),
                             request_id=rid)
            return jsonify({"success": bool(out.get("ok")), **out}), 200
        except Exception as e:
            logger.error(f"Error revoking authorization window: {e}")
            return jsonify({"success": False, "error": f"{type(e).__name__}: {e}"}), 500

    @app.route('/api/kill_switch/deferred_queue', methods=['GET'])
    def deferred_queue_status_route():
        """待授权队列只读台账（#389）：现在有多少信号在等窗口、最旧等了多久。"""
        try:
            from core.deferred_signal_queue import DeferredSignalQueue
            return jsonify({"success": True, **DeferredSignalQueue().stats()})
        except Exception as e:
            logger.error(f"Error reading deferred signal queue: {e}")
            return jsonify({"success": False, "error": f"{type(e).__name__}: {e}"}), 500
