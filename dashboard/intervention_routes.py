"""
Intervention routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: intervention status, global pause/resume, cancel all orders, emergency close all, history.
"""
from flask import jsonify, request
from loguru import logger
from datetime import datetime
import json
import os
import time

from kernel.pause_state import derive_pause_state


def register_routes(app):
    """Register intervention routes"""

    def _write_intervention_signal(action: str, payload: dict):
        """写入干预信号文件到 data/intervention_signal.json，由 scheduler 检测执行"""
        try:
            signal_path = "./data/intervention_signal.json"
            os.makedirs(os.path.dirname(signal_path), exist_ok=True)
            signal = {
                "action": action,
                "timestamp": time.time(),
                "requested_at": datetime.now().isoformat(),
                "source": payload.get("source", "dashboard_web"),
                "reason": payload.get("reason", ""),
                "confirmed": payload.get("confirmed", False),
            }
            with open(signal_path, "w", encoding="utf-8") as f:
                json.dump(signal, f, ensure_ascii=False)
            logger.info("Intervention signal written: action={}, reason={}", action, signal["reason"])
            return signal
        except Exception as e:
            logger.error("Error writing intervention signal: {}", e)
            raise

    def _append_intervention_history(action: str, reason: str):
        """追加到干预历史"""
        try:
            hist_path = "./data/intervention_history.json"
            history = []
            if os.path.exists(hist_path):
                try:
                    with open(hist_path, "r", encoding="utf-8") as f:
                        history = json.load(f)
                except Exception:
                    history = []
            history.append({
                "timestamp": datetime.now().isoformat(),
                "action": action,
                "reason": reason,
            })
            # 只保留最近 100 条
            history = history[-100:]
            with open(hist_path, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False)
        except Exception as e:
            logger.debug("Append intervention history error: {}", e)

    def _invalidate_trading_caches():
        """手动平仓/干预后失效持仓、账户、批量查询缓存，确保前端立即刷新。"""
        try:
            from dashboard_api import _invalidate_trading_caches as _orig_invalidate
            _orig_invalidate()
        except Exception:
            pass

    def _get_scheduler_attr(attr_name: str):
        """安全获取交易引擎调度器属性（复用主进程注入的 okx_client，避免 dashboard 自建实例）"""
        try:
            from dashboard_api import _get_scheduler_attr as _orig
            return _orig(attr_name)
        except Exception:
            return None

    def _get_trading_client():
        """获取交易引擎注入的 okx_client；未就绪时返回 None。"""
        return _get_scheduler_attr("okx_client")

    # ═══════════════════════════════════════════════════════════════
    # 干预控制 API 端点
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/intervention/status', methods=['GET'])
    def get_intervention_status():
        """获取当前干预状态"""
        try:
            # r169/R1-3：暂停态只读 risk_gate_status.json（主进程已把全局熔断并入）。
            # 修改前这里另读 risk_status.is_paused，与 gate 的 L4/L5 各算一次；
            # 2026-12-12 全局 true / gate false 时看板会显示可交易。
            gate_path = "./data/risk_gate_status.json"
            gate_status = None
            if os.path.exists(gate_path):
                try:
                    with open(gate_path, "r", encoding="utf-8") as f:
                        gate_status = json.load(f)
                except Exception as e:
                    logger.warning("Failed to read risk_gate_status.json: {}", e)
                    gate_status = None

            state = derive_pause_state(gate_status)
            l4_state = gate_status.get("l4", {}) if isinstance(gate_status, dict) else {}
            l5_state = gate_status.get("l5", {}) if isinstance(gate_status, dict) else {}
            l4_paused = state["l4_paused"]
            l5_triggered = state["l5_triggered"]
            # 缺文件/读失败：fail-safe 显示为暂停，绝不让看板误报「可交易」。
            effective_paused = state["effective_paused"] or state["source"] == "missing"
            global_paused = state["global_paused"]

            # 读取干预历史
            history = []
            hist_path = "./data/intervention_history.json"
            if os.path.exists(hist_path):
                try:
                    with open(hist_path, "r", encoding="utf-8") as f:
                        history = json.load(f)
                    # 保留最近 20 条
                    history = history[-20:] if isinstance(history, list) else []
                except Exception:
                    history = []

            return jsonify({
                "global_paused": effective_paused,
                "risk_paused": effective_paused,  # 同义，兼容客户端
                "global_breaker_paused": global_paused,  # 全局熔断（EXTREME/回撤/日亏）原始布尔
                "pause_source": state["source"],  # global/l4/l5/gate/none/missing
                "global_state": state["global"],  # pause_reason/owner/pause_time/reset_required
                "l4_paused": l4_paused,
                "l5_triggered": l5_triggered,
                "l4_state": l4_state,
                "l5_state": l5_state,
                "intervention_history": history,
            })
        except Exception as e:
            logger.error("Error getting intervention status: {}", e)
            return jsonify({"error": str(e)}), 500


    @app.route('/api/intervention/global_pause', methods=['POST'])
    def intervention_global_pause():
        """全局暂停：写入信号文件，scheduler 检测后停止开新仓"""
        try:
            data = request.get_json(silent=True) or {}
            signal = _write_intervention_signal("global_pause", {
                "source": "dashboard_web",
                "reason": data.get("reason", "web 手动暂停"),
            })
            # 追加到历史
            _append_intervention_history("global_pause", signal["reason"])
            return jsonify({
                "success": True,
                "message": "全局暂停信号已发送，scheduler 将在下个周期停止开新仓",
                "signal": signal,
            })
        except Exception as e:
            return jsonify({"error": str(e)}), 500


    @app.route('/api/intervention/global_resume', methods=['POST'])
    def intervention_global_resume():
        """全局恢复"""
        try:
            data = request.get_json(silent=True) or {}
            signal = _write_intervention_signal("global_resume", {
                "source": "dashboard_web",
                "reason": data.get("reason", "web 手动恢复"),
            })
            _append_intervention_history("global_resume", signal["reason"])
            return jsonify({"success": True, "message": "全局恢复信号已发送", "signal": signal})
        except Exception as e:
            return jsonify({"error": str(e)}), 500


    @app.route('/api/intervention/cancel_all_orders', methods=['POST'])
    def intervention_cancel_all_orders():
        """撤销本系统挂单（含 TP/SL 条件单）。

        默认只撤本系统下的单（clOrdId 前缀 / 引擎条件单前缀），同一账户并存的
        用户手动单与第三方单不动。仅当请求体显式带 all_orders=true 才全账户撤单。

        警告：此操作会撤销所有 algo 条件单，包括持仓的 TP/SL 保护单，
        导致持仓裸奔（有仓位无平单委托）。撤销后 heartbeat 会自动补挂 SL，
        但 TP 需手动恢复。请在有持仓时谨慎使用。
        """
        try:
            data = request.get_json(silent=True) or {}
            # 复用交易引擎注入的 okx_client，避免 dashboard 自建实例绕过风控与状态管理
            client = _get_trading_client()
            if client is None:
                return jsonify({"error": "交易引擎未就绪，无法执行撤单操作"}), 503

            # 撤单前检查是否有活跃持仓（警告保护单将被清除）
            positions = client.get_positions() or []
            active_positions = [p for p in positions if abs(float(p.get("pos", 0))) > 0]
            has_algo_orders = bool(client.get_algo_orders() or [])

            all_orders = bool(data.get("all_orders", False))
            result = client.cancel_all_orders(only_own=not all_orders)
            signal = _write_intervention_signal("cancel_all_orders", {
                "source": "dashboard_web",
                "reason": data.get("reason", "web 撤销所有挂单"),
                "all_orders": all_orders,
                "skipped_foreign": (result or {}).get("skipped_foreign", 0),
            })
            _append_intervention_history("cancel_all_orders", signal["reason"])

            warning = ""
            if active_positions and has_algo_orders:
                warning = (f"⚠ 已撤销 {len(active_positions)} 个持仓的 TP/SL 保护单！"
                       f"heartbeat 将自动补挂 SL，但 TP 需手动恢复或等待下一轮 heartbeat。")
            skipped = (result or {}).get("skipped_foreign", 0)
            if skipped:
                warning = (warning + f" 另有 {skipped} 笔非本系统挂单未撤（手动/第三方单保持原样）。").strip()

            return jsonify({
                "success": True,
                "message": "撤销所有挂单请求已发送" + (f" ({warning})" if warning else ""),
                "scope": "all_orders" if all_orders else "own_only",
                "okx_result": result,
                "warning": warning,
                "signal": signal,
            })
        except Exception as e:
            logger.error("Cancel all orders error: {}", e)
            return jsonify({"error": str(e)}), 500


    @app.route('/api/intervention/emergency_close_all', methods=['POST'])
    def intervention_emergency_close_all():
        """紧急全平仓"""
        try:
            data = request.get_json(silent=True) or {}
            confirmed = data.get("confirmed", False)
            if not confirmed:
                return jsonify({"error": "需要 confirmed=true 才能执行紧急全平仓"}), 400

            signal = _write_intervention_signal("emergency_close_all", {
                "source": "dashboard_web",
                "reason": data.get("reason", "web 紧急全平仓"),
                "confirmed": True,
            })
            _append_intervention_history("emergency_close_all", signal["reason"])

            # 复用交易引擎注入的 okx_client 执行平仓，避免自建实例绕过风控
            okx_result = None
            try:
                client = _get_trading_client()
                if client is None:
                    okx_result = {"error": "交易引擎未就绪，仅写入干预信号由调度器执行"}
                else:
                    positions = client.get_positions() or []
                    closed = 0
                    for pos in positions:
                        if pos.get("pos") and float(pos.get("pos", 0)) != 0:
                            inst_id = pos.get("instId", "")
                            pos_side = pos.get("posSide", "net")
                            client.close_position(inst_id, pos_side)
                            closed += 1
                    okx_result = {"closed_count": closed}
            except Exception as inner_e:
                okx_result = {"error": str(inner_e)}

            _invalidate_trading_caches()
            return jsonify({
                "success": True,
                "message": "紧急全平仓信号已发送，并尝试直接平仓",
                "okx_result": okx_result,
                "signal": signal,
            })
        except Exception as e:
            logger.error("Emergency close all error: {}", e)
            return jsonify({"error": str(e)}), 500


    @app.route('/api/intervention/history', methods=['GET'])
    def get_intervention_history():
        """获取干预操作历史"""
        limit = request.args.get('limit', 20, type=int)

        try:
            state_path = "./data/health_status.json"
            if os.path.exists(state_path):
                with open(state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    history = data.get("intervention_history", [])
                    return jsonify({
                        "history": history[:limit],
                        "total": len(history)
                    })

            return jsonify({"history": [], "total": 0})
        except Exception as e:
            logger.error(f"Error getting intervention history: {e}")
            return jsonify({"error": str(e)}), 500
