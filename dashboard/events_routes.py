"""
Event replay routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: event tail, replay, verify, count, order state reconciliation, stats.
"""
from flask import jsonify, request
from loguru import logger
from datetime import datetime


def register_routes(app):
    """Register event replay routes"""

    _EVENT_REPLAYER = None

    def _get_event_replayer():
        """获取事件重放器（只读，懒加载缓存；dashboard 与主进程共享 data/events 文件）。"""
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

    def _filter_events(events, symbol=None):
        """按 symbol 过滤事件（EventStore.replay 不支持 symbol 过滤，此处内存过滤）。"""
        if not symbol:
            return events
        return [
            e for e in events
            if (e.get("symbol") or (e.get("data") or {}).get("symbol") or "") == symbol
        ]

    # ═══════════════════════════════════════════════════════════════
    # 事件溯源 API 端点
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/events/tail', methods=['GET'])
    def get_events_tail():
        """获取最近 N 条事件（按时间升序）。"""
        try:
            rp = _get_event_replayer()
            if rp is None:
                return jsonify({"success": False, "error": "EventReplayer unavailable"}), 503
            n = request.args.get("n", 50, type=int)
            n = max(1, min(n, 1000))
            events = rp.tail(n=n)
            return jsonify({"success": True, "count": len(events), "events": events})
        except Exception as e:
            logger.error(f"Error getting events tail: {e}")
            return jsonify({"success": False, "error": str(e)}), 500


    @app.route('/api/events/replay', methods=['GET'])
    def get_events_replay():
        """按条件重放事件流（时间范围 / 类型 / symbol / 条数 / 序列号 / 校验和）。"""
        try:
            rp = _get_event_replayer()
            if rp is None:
                return jsonify({"success": False, "error": "EventReplayer unavailable"}), 503
            from_ts = _parse_iso_ts(request.args.get("from_ts", ""))
            to_ts = _parse_iso_ts(request.args.get("to_ts", ""))
            event_type = request.args.get("event_type", "") or None
            limit = request.args.get("limit", 500, type=int)
            limit = max(1, min(limit, 5000)) if limit else None
            symbol = request.args.get("symbol", "") or None
            from_seq = request.args.get("from_seq", None, type=int)
            verify_checksum = request.args.get("verify_checksum", "0", type=str).lower() in ("1", "true", "yes")

            events = rp.replay(
                from_ts=from_ts, to_ts=to_ts, event_type=event_type,
                limit=limit, from_seq=from_seq, verify_checksum=verify_checksum,
            )
            events = _filter_events(events, symbol=symbol)
            return jsonify({"success": True, "count": len(events), "events": events})
        except Exception as e:
            logger.error(f"Error replaying events: {e}")
            return jsonify({"success": False, "error": str(e)}), 500


    @app.route('/api/events/verify', methods=['GET'])
    def get_events_verify():
        """全链完整性校验（不可篡改）：重算哈希链，检出篡改/删除/重排。"""
        try:
            rp = _get_event_replayer()
            if rp is None:
                return jsonify({"success": False, "error": "EventReplayer unavailable"}), 503
            report = rp.verify_chain()
            return jsonify({"success": True, **report})
        except Exception as e:
            logger.error(f"Error verifying event chain: {e}")
            return jsonify({"success": False, "error": str(e)}), 500


    @app.route('/api/events/count', methods=['GET'])
    def get_events_count():
        """按类型统计事件总数。"""
        try:
            rp = _get_event_replayer()
            if rp is None:
                return jsonify({"success": False, "error": "EventReplayer unavailable"}), 503
            event_type = request.args.get("event_type", "") or None
            total = rp.count(event_type=event_type)
            return jsonify({"success": True, "total": total, "event_type": event_type})
        except Exception as e:
            logger.error(f"Error counting events: {e}")
            return jsonify({"success": False, "error": str(e)}), 500


    @app.route('/api/events/order_state', methods=['GET'])
    def get_events_order_state():
        """重放事件日志，重建订单生命周期并对账（悬单 / 在途 / 持仓 / 已平）。"""
        try:
            rp = _get_event_replayer()
            if rp is None:
                return jsonify({"success": False, "error": "EventReplayer unavailable"}), 503
            from_ts = _parse_iso_ts(request.args.get("from_ts", ""))
            to_ts = _parse_iso_ts(request.args.get("to_ts", ""))
            orphan_timeout = request.args.get("orphan_timeout", 600, type=int)
            report = rp.reconcile(
                from_ts=from_ts, to_ts=to_ts,
                limit=request.args.get("limit", 5000, type=int) or None,
                orphan_timeout_seconds=max(0, orphan_timeout),
            )
            return jsonify({"success": True, **report})
        except Exception as e:
            logger.error(f"Error reconciling order state: {e}")
            return jsonify({"success": False, "error": str(e)}), 500


    @app.route('/api/events/stats', methods=['GET'])
    def get_events_stats():
        """事件溯源内核可观测性：写入/去重/损坏/校验异常统计 + 当前序列号。"""
        try:
            rp = _get_event_replayer()
            if rp is None:
                return jsonify({"success": False, "error": "EventReplayer unavailable"}), 503
            stats = rp.store.stats()
            return jsonify({"success": True, **stats})
        except Exception as e:
            logger.error(f"Error getting event store stats: {e}")
            return jsonify({"success": False, "error": str(e)}), 500
