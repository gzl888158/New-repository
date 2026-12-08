"""
Alert management routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: alert_rules, alert_summary, alert_evaluate, alert_rules/<category>,
alerts/v2/registry, alerts/v2/evaluate, alerts/enhanced_stats, alerts/enhanced_list.
"""
import json
import os
from flask import jsonify, request
from loguru import logger
from datetime import datetime


def _tail_jsonl(path: str, limit: int, max_bytes: int = 512 * 1024) -> list:
    """读 JSONL 尾部 limit 条完整记录（大文件不整读；坏行跳过）。"""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()  # 丢弃被截断的半行
            raw = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out[-limit:]


def _delivery_ledger_payload(data_dir: str, limit: int) -> dict:
    """r132：告警投递两本账的只读汇总（`alert_delivery.jsonl` + `alerts_failed/`）。

    拆成纯函数便于单测隔离（测试用 tmp 目录），路由只负责取参和定位 data 目录。
    """
    receipts = _tail_jsonl(os.path.join(data_dir, "alert_delivery.jsonl"), limit)
    counts = {}
    for r in receipts:
        key = str(r.get("delivery") or "unknown")
        counts[key] = counts.get(key, 0) + 1
    slim = [{
        "ts": r.get("ts"),
        "severity": r.get("severity"),
        "alert_type": r.get("alert_type"),
        "symbol": r.get("symbol"),
        "delivery": r.get("delivery"),
        "channels": r.get("channels") or [],
        "message": str(r.get("message") or "")[:160],
    } for r in receipts]

    failed_dir = os.path.join(data_dir, "alerts_failed")
    try:
        names = sorted(n for n in os.listdir(failed_dir) if n.endswith(".jsonl"))
    except OSError:
        names = []
    files = []
    for name in names[-10:]:
        path = os.path.join(failed_dir, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        files.append({
            "file": name,
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
        })
    recent_failed = _tail_jsonl(os.path.join(failed_dir, names[-1]), limit) if names else []
    slim_failed = [{
        "ts": r.get("timestamp") or r.get("ts"),
        "severity": r.get("severity"),
        "alert_type": r.get("alert_type"),
        "message": str(r.get("message") or "")[:160],
    } for r in recent_failed]

    return {
        "ledger": "alert_delivery.jsonl",
        "recent_receipts": slim,
        "delivery_counts": counts,
        "failed_fallback": {"files": files, "recent": slim_failed},
    }


def register_routes(app):
    """Register alert management routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    # -------------------------------------------------------------------
    # /api/alert_rules  GET
    # -------------------------------------------------------------------
    @app.route('/api/alert_rules', methods=['GET'])
    def get_alert_rules():
        """获取所有告警规则（使用集中式注册中心）"""
        try:
            from core.alert_registry import get_alert_registry
            registry = get_alert_registry()
            rules = registry.get_all_rules()
            summary = registry.get_summary()
            categories = registry.get_categories()
            return jsonify({
                "rules": rules,
                "total": len(rules),
                "by_category": summary["by_category"],
                "by_severity": summary["by_severity"],
                "categories": categories,
            })
        except Exception as e:
            logger.error(f"Error getting alert rules: {e}")
            return jsonify({"rules": [], "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/alert_summary  GET
    # -------------------------------------------------------------------
    @app.route('/api/alert_summary', methods=['GET'])
    def get_alert_summary():
        """获取告警规则摘要（使用集中式注册中心）"""
        try:
            from core.alert_registry import get_alert_registry
            registry = get_alert_registry()
            summary = registry.get_summary()
            return jsonify(summary)
        except Exception as e:
            logger.error(f"Error getting alert summary: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/alert_evaluate  POST
    # -------------------------------------------------------------------
    @app.route('/api/alert_evaluate', methods=['POST'])
    def evaluate_alert_metrics():
        """评估指标值，返回触发的告警规则（使用集中式注册中心）

        请求体: {"metrics": {"metric_name": value, ...}}
        响应: 包含触发的告警列表，每项含规则信息、指标值、建议动作等
        """
        try:
            from core.alert_registry import get_alert_registry
            registry = get_alert_registry()

            data = request.get_json() or {}
            metrics = data.get("metrics", {})
            clear_cooldown = data.get("clear_cooldown", False)

            if clear_cooldown:
                registry.clear_cooldowns()

            # 评估指标
            triggered = registry.evaluate(metrics)

            # 构建响应
            triggered_alerts = [a.to_dict() for a in triggered]

            # 按严重度分组统计
            by_severity = {}
            for a in triggered_alerts:
                sev = a["severity"]
                by_severity[sev] = by_severity.get(sev, 0) + 1

            # 按类别分组统计
            by_category = {}
            for a in triggered_alerts:
                cat = a["category"]
                by_category[cat] = by_category.get(cat, 0) + 1

            return jsonify({
                "triggered_alerts": triggered_alerts,
                "count": len(triggered_alerts),
                "evaluated_metrics": len(metrics),
                "by_severity": by_severity,
                "by_category": by_category,
                "has_emergency": any(a["severity"] == "emergency" for a in triggered_alerts),
                "has_critical": any(a["severity"] == "critical" for a in triggered_alerts),
                "evaluate_time": registry._last_evaluate_time.isoformat()
                    if registry._last_evaluate_time else None,
            })
        except Exception as e:
            logger.error(f"Error evaluating alert metrics: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/alert_rules/<category>  GET
    # -------------------------------------------------------------------
    @app.route('/api/alert_rules/<category>', methods=['GET'])
    def get_alert_rules_by_category(category):
        """按类别获取告警规则（使用集中式注册中心）"""
        try:
            from core.alert_registry import get_alert_registry
            registry = get_alert_registry()
            rules = registry.get_rules_by_category(category)
            if not rules:
                return jsonify({"error": f"Invalid category: {category}", "valid_categories": [c["value"] for c in registry.get_categories()]}), 400
            return jsonify({"rules": rules, "category": category, "count": len(rules)})
        except Exception as e:
            logger.error(f"Error getting alert rules by category: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/alerts/v2/registry  GET
    # -------------------------------------------------------------------
    @app.route('/api/alerts/v2/registry', methods=['GET'])
    def get_alert_registry_v2():
        """获取告警注册中心完整信息（v2）"""
        try:
            from core.alert_registry import get_alert_registry
            registry = get_alert_registry()
            return jsonify({
                "rules": registry.get_all_rules(),
                "summary": registry.get_summary(),
                "categories": registry.get_categories(),
                "triggered": registry.get_triggered_alerts(),
                "trigger_history": registry.get_trigger_history(limit=20),
            })
        except Exception as e:
            logger.error(f"Error getting alert registry v2: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/alerts/v2/evaluate  POST
    # -------------------------------------------------------------------
    @app.route('/api/alerts/v2/evaluate', methods=['POST'])
    def evaluate_alerts_v2():
        """评估告警 v2：基于当前指标实时触发匹配规则

        请求体: {
            "metrics": {"metric_name": value, ...},
            "clear_cooldown": false
        }
        """
        try:
            from core.alert_registry import get_alert_registry
            registry = get_alert_registry()

            data = request.get_json() or {}
            metrics = data.get("metrics", {})
            clear_cooldown = data.get("clear_cooldown", False)

            if clear_cooldown:
                registry.clear_cooldowns()

            triggered = registry.evaluate(metrics)
            triggered_alerts = [a.to_dict() for a in triggered]

            by_severity = {}
            by_category = {}
            for a in triggered_alerts:
                by_severity[a["severity"]] = by_severity.get(a["severity"], 0) + 1
                by_category[a["category"]] = by_category.get(a["category"], 0) + 1

            return jsonify({
                "triggered_alerts": triggered_alerts,
                "count": len(triggered_alerts),
                "evaluated_metrics": len(metrics),
                "by_severity": by_severity,
                "by_category": by_category,
                "has_emergency": any(a["severity"] == "emergency" for a in triggered_alerts),
                "has_critical": any(a["severity"] == "critical" for a in triggered_alerts),
                "evaluate_time": registry._last_evaluate_time.isoformat()
                    if registry._last_evaluate_time else None,
                "summary": registry.get_summary(),
            })
        except Exception as e:
            logger.error(f"Error evaluating alerts v2: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/alerts/enhanced_stats  GET
    # -------------------------------------------------------------------
    @app.route('/api/alerts/enhanced_stats', methods=['GET'])
    def get_enhanced_alert_stats():
        """获取增强版告警统计"""
        try:
            state_path = "./data/health_status.json"
            if os.path.exists(state_path):
                with open(state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    alert_stats = data.get("alert_manager", {})
                    if alert_stats:
                        return jsonify(alert_stats)

            return jsonify({
                "enabled": True,
                "total_alerts": 0,
                "by_type": {},
                "by_severity": {},
                "suppressed": 0,
                "escalated": 0,
                "enabled_channels": ["webhook"]
            })
        except Exception as e:
            logger.error(f"Error getting enhanced alert stats: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/alerts/enhanced_list  GET
    # -------------------------------------------------------------------
    @app.route('/api/alerts/enhanced_list', methods=['GET'])
    def get_enhanced_alert_list():
        """获取增强版告警列表"""
        limit = request.args.get('limit', 20, type=int)
        alert_type = request.args.get('type', '')
        severity = request.args.get('severity', '')

        try:
            state_path = "./data/health_status.json"
            if os.path.exists(state_path):
                with open(state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    alerts = data.get("recent_alerts", [])

                    # 过滤
                    if alert_type:
                        alerts = [a for a in alerts if a.get("alert_type") == alert_type]
                    if severity:
                        alerts = [a for a in alerts if a.get("severity") == severity]

                    return jsonify({
                        "alerts": alerts[:limit],
                        "total": len(alerts)
                    })

            return jsonify({"alerts": [], "total": 0})
        except Exception as e:
            logger.error(f"Error getting enhanced alert list: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/alerts/delivery_recent  GET   （r132：ledger_only 兜底的看板可见面）
    # -------------------------------------------------------------------
    @app.route('/api/alerts/delivery_recent', methods=['GET'])
    def get_alert_delivery_recent():
        """告警投递账本只读视图（不触发任何投递）。

        2026-12-08 运营者拍板（ledger_only）：暂不接 Telegram/企微，正式兜底
        通道＝① data/alert_delivery.jsonl 逐条投递回执；② data/alerts_failed/
        高危告警落盘（#148/#241）。本端点给看板提供这两本账的可见面。
        参数：limit（默认 50，上限 500）。
        """
        try:
            limit = max(1, min(int(request.args.get("limit", 50)), 500))
        except (TypeError, ValueError):
            limit = 50
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return jsonify(_delivery_ledger_payload(os.path.join(project_root, "data"), limit))
