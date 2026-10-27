"""
Operations and AGI routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: rejections/stats, funnel/stats, regime_gate/stats, perception/stats,
ops_self_heal/summary, auto_optimization/summary, top_level_agi/status,
agi/pending_actions, agi/pending_actions/confirm, agi/pending_actions/reject.
"""
import json
import os
import time
from datetime import datetime
from typing import Dict, Any
from flask import jsonify, request
from loguru import logger


def register_routes(app):
    """Register operations and AGI routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    _EVENT_REPLAYER = None

    def _get_event_replayer():
        """获取事件重放器（只读，懒加载缓存）。"""
        nonlocal _EVENT_REPLAYER
        try:
            if _EVENT_REPLAYER is None:
                from core.event_replay import EventReplayer
                _EVENT_REPLAYER = EventReplayer()
            return _EVENT_REPLAYER
        except Exception as e:
            logger.warning(f"Failed to init EventReplayer: {e}")
            return None

    def _parse_iso_ts(value: str):
        """解析 ISO 时间戳（空/非法返回 None）。"""
        if not value:
            return None
        try:
            return datetime.fromisoformat(value)
        except (ValueError, TypeError):
            return None

    def _load_observability_stats() -> Dict[str, Any]:
        """读取主进程导出的可观测统计（跨进程），文件不存在/过期/损坏返回空 dict。"""
        try:
            path = "./data/observability_stats.json"
            if not os.path.exists(path):
                return {}
            if time.time() - os.path.getmtime(path) > 300:
                return {}
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception as e:
            logger.debug(f"Load observability stats error: {e}")
            return {}

    def _get_agi_pending_path():
        """受限执行通道待确认队列文件路径。"""
        api = _api()
        try:
            cfg = api.load_config() or {}
            return (cfg.get("agi_orchestrator") or {}).get(
                "pending_path", "data/agi_pending_actions.json"
            )
        except Exception:
            return "data/agi_pending_actions.json"

    def _get_restricted_channel():
        """实例化受限执行通道（仅文件读写，跨进程安全）。"""
        from core.restricted_execution_channel import RestrictedExecutionChannel
        return RestrictedExecutionChannel(pending_path=_get_agi_pending_path())

    # ===================================================================
    # Operations & AGI API
    # ===================================================================

    @app.route('/api/rejections/stats', methods=['GET'])
    def get_rejections_stats():
        """开仓全链路拒单聚合"""
        api = _api()
        try:
            rp = _get_event_replayer()
            if rp is None:
                return jsonify({"success": False, "error": "EventReplayer unavailable"}), 503

            from_ts = _parse_iso_ts(request.args.get("from_ts", ""))
            to_ts = _parse_iso_ts(request.args.get("to_ts", ""))
            symbol_filter = request.args.get("symbol", "") or None
            limit = request.args.get("limit", 10000, type=int)
            limit = max(1, min(limit, 50000))

            events = rp.replay(from_ts=from_ts, to_ts=to_ts, limit=limit)
            rejections = [
                e for e in events
                if e.get("event_type") in ("signal_rejected", "order_rejected")
            ]

            by_layer: Dict[str, int] = {}
            by_reason_code: Dict[str, int] = {}
            by_symbol: Dict[str, int] = {}
            by_strategy: Dict[str, int] = {}
            by_type: Dict[str, int] = {}
            is_close_count = 0

            for e in rejections:
                d = e.get("data") or {}
                sym = (d.get("symbol") or e.get("symbol") or "")
                if symbol_filter and sym != symbol_filter:
                    continue
                evt_type = e.get("event_type", "")
                layer = str(d.get("layer") or "unknown")
                reason_code = str(d.get("reason_code") or d.get("reason") or "unknown")
                strategy = str(d.get("strategy") or "unknown")

                by_layer[layer] = by_layer.get(layer, 0) + 1
                by_reason_code[reason_code] = by_reason_code.get(reason_code, 0) + 1
                by_symbol[sym] = by_symbol.get(sym, 0) + 1
                by_strategy[strategy] = by_strategy.get(strategy, 0) + 1
                by_type[evt_type] = by_type.get(evt_type, 0) + 1
                if d.get("is_close"):
                    is_close_count += 1

            total = sum(by_type.values())
            return jsonify({
                "success": True,
                "total": total,
                "signal_rejected": by_type.get("signal_rejected", 0),
                "order_rejected": by_type.get("order_rejected", 0),
                "is_close_count": is_close_count,
                "by_layer": by_layer,
                "by_reason_code": by_reason_code,
                "by_symbol": by_symbol,
                "by_strategy": by_strategy,
                "signal_flow": _load_observability_stats().get("signal_flow", {}),
            })
        except Exception as e:
            logger.error(f"Error aggregating rejection stats: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/funnel/stats', methods=['GET'])
    def get_funnel_stats():
        """开单漏斗面板：从 order_attempts 表 SQL 聚合"""
        api = _api()
        try:
            hours = request.args.get("hours", 24, type=int)
            hours = max(1, min(hours, 24 * 30))
            symbol_filter = request.args.get("symbol", "") or None

            conn = api.get_db_connection()
            try:
                cur = conn.cursor()
                since = f"-{hours} hours"
                where = "WHERE ts >= datetime('now', ?)"
                params: list = [since]
                if symbol_filter:
                    where += " AND symbol = ?"
                    params.append(symbol_filter)

                cur.execute(
                    f"SELECT event_type, COUNT(*) FROM order_attempts {where} GROUP BY event_type",
                    params,
                )
                by_event = {r[0]: r[1] for r in cur.fetchall()}

                cur.execute(
                    f"SELECT event_type, layer, reason_code, COUNT(*) FROM order_attempts {where} "
                    "AND event_type IN ('signal_rejected', 'order_rejected') "
                    "GROUP BY event_type, layer, reason_code ORDER BY 4 DESC LIMIT 20",
                    params,
                )
                top_rejections = [
                    {"event_type": r[0], "layer": r[1], "reason_code": r[2], "count": r[3]}
                    for r in cur.fetchall()
                ]

                cur.execute(
                    f"SELECT symbol, event_type, COUNT(*) FROM order_attempts {where} "
                    "GROUP BY symbol, event_type ORDER BY symbol",
                    params,
                )
                by_symbol: Dict[str, Dict[str, int]] = {}
                for sym, et, cnt in cur.fetchall():
                    by_symbol.setdefault(sym, {})[et] = cnt
            finally:
                conn.close()

            attempted = sum(by_event.values())
            placed = by_event.get("order_placed", 0)
            filled = by_event.get("order_filled", 0)
            return jsonify({
                "success": True,
                "window_hours": hours,
                "symbol": symbol_filter,
                "total_events": attempted,
                "by_event": by_event,
                "conversion": {
                    "placed_rate": round(placed / attempted, 4) if attempted else 0,
                    "fill_rate_of_placed": round(filled / placed, 4) if placed else 0,
                },
                "top_rejections": top_rejections,
                "by_symbol": by_symbol,
            })
        except Exception as e:
            logger.error(f"Error getting funnel stats: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/regime_gate/stats', methods=['GET'])
    def get_regime_gate_stats_api():
        """L0 RegimeGate 门控统计"""
        api = _api()
        try:
            exported = _load_observability_stats().get("regime_gate")
            if exported:
                return jsonify({"success": True, **exported})
            sp = api._get_scheduler_attr("signal_processor")
            if sp is None:
                return jsonify({"success": False, "error": "SignalProcessor unavailable"}), 503
            if not hasattr(sp, "get_regime_gate_stats"):
                return jsonify({"success": False, "error": "regime gate stats unavailable"}), 503
            stats = sp.get_regime_gate_stats()
            return jsonify({"success": True, **stats})
        except Exception as e:
            logger.error(f"Error getting regime gate stats: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/perception/stats', methods=['GET'])
    def get_perception_stats_api():
        """感知侧闭环统计"""
        api = _api()
        try:
            exported = _load_observability_stats().get("perception")
            if exported:
                return jsonify({"success": True, **exported})
            sp = api._get_scheduler_attr("signal_processor")
            if sp is None:
                return jsonify({"success": False, "error": "SignalProcessor unavailable"}), 503
            if not hasattr(sp, "get_perception_stats"):
                return jsonify({"success": False, "error": "perception stats unavailable"}), 503
            stats = sp.get_perception_stats()
            return jsonify({"success": True, **stats})
        except Exception as e:
            logger.error(f"Error getting perception stats: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/ops_self_heal/summary', methods=['GET'])
    def get_ops_self_heal_summary_api():
        """运维自愈闭环统计"""
        api = _api()
        try:
            exported = _load_observability_stats().get("ops_self_heal")
            if exported:
                return jsonify({"success": True, **exported})
            orch = api._get_scheduler_attr("ops_self_heal")
            if orch is None:
                return jsonify({"success": False, "error": "OpsSelfHealCoordinator unavailable"}), 503
            if not hasattr(orch, "get_self_heal_summary"):
                return jsonify({"success": False, "error": "ops self heal summary unavailable"}), 503
            summary = orch.get_self_heal_summary()
            return jsonify({"success": True, **summary})
        except Exception as e:
            logger.error(f"Error getting ops self heal summary: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/auto_optimization/summary', methods=['GET'])
    def get_auto_optimization_summary_api():
        """自动寻优闭环统计"""
        api = _api()
        try:
            exported = _load_observability_stats().get("auto_optimization")
            if exported:
                return jsonify({"success": True, **exported})
            orch = api._get_scheduler_attr("auto_optimization")
            if orch is None:
                return jsonify({"success": False, "error": "AutoOptimizationCoordinator unavailable"}), 503
            if not hasattr(orch, "get_summary"):
                return jsonify({"success": False, "error": "auto optimization summary unavailable"}), 503
            summary = orch.get_summary()
            return jsonify({"success": True, **summary})
        except Exception as e:
            logger.error(f"Error getting auto optimization summary: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/top_level_agi/status', methods=['GET'])
    def get_top_level_agi_status_api():
        """顶层 AGI 编排状态"""
        api = _api()
        try:
            exported = _load_observability_stats().get("top_level_agi")
            if exported:
                return jsonify({"success": True, **exported})
            orch = api._get_scheduler_attr("top_level_agi")
            if orch is None:
                return jsonify({"success": False, "error": "TopLevelAGICoordinator unavailable"}), 503
            if not hasattr(orch, "get_status"):
                return jsonify({"success": False, "error": "top level agi status unavailable"}), 503
            status = orch.get_status()
            return jsonify({"success": True, **status})
        except Exception as e:
            logger.error(f"Error getting top level agi status: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/agi/pending_actions', methods=['GET'])
    def get_agi_pending_actions_api():
        """受限执行通道待确认队列"""
        try:
            status = request.args.get("status", "pending")
            if status in ("all", ""):
                status = ""
            items = _get_restricted_channel().list_pending(status)
            return jsonify({"success": True, "status": status or "all",
                            "count": len(items), "items": items})
        except Exception as e:
            logger.error(f"Error getting agi pending actions: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/agi/pending_actions/confirm', methods=['POST'])
    def confirm_agi_pending_action_api():
        """人工确认一条待处理 AGI 动作"""
        try:
            data = request.get_json(silent=True) or {}
            trace_id = str(data.get("trace_id") or "").strip()
            if not trace_id:
                return jsonify({"success": False, "error": "trace_id required"}), 400
            result = _get_restricted_channel().confirm(trace_id)
            code = 200 if result.get("success") else 404
            return jsonify(result), code
        except Exception as e:
            logger.error(f"Error confirming agi pending action: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/agi/pending_actions/reject', methods=['POST'])
    def reject_agi_pending_action_api():
        """人工拒绝一条待处理 AGI 动作"""
        try:
            data = request.get_json(silent=True) or {}
            trace_id = str(data.get("trace_id") or "").strip()
            reason = str(data.get("reason") or "")
            if not trace_id:
                return jsonify({"success": False, "error": "trace_id required"}), 400
            result = _get_restricted_channel().reject(trace_id, reason)
            code = 200 if result.get("success") else 404
            return jsonify(result), code
        except Exception as e:
            logger.error(f"Error rejecting agi pending action: {e}")
            return jsonify({"success": False, "error": str(e)}), 500
