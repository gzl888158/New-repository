"""
Health check routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: system_health/recovery, health, anti_debounce/status, health/v2,
health/liveness, health/readiness, health/startup, health_score, health_score/history.
"""
import json
import os
from datetime import datetime
from flask import jsonify
from loguru import logger
from dashboard.trading_health_view import assess_trading_health


def register_routes(app):
    """Register health check routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    # -------------------------------------------------------------------
    # /api/system_health/recovery  GET
    # -------------------------------------------------------------------
    @app.route('/api/system_health/recovery', methods=['GET'])
    def get_recovery_status():
        """自愈系统状态：故障历史、恢复成功率、故障模式分析、恢复建议"""
        try:
            recovery_data_path = "./data/recovery_history.json"
            recovery_history = []
            if os.path.exists(recovery_data_path):
                try:
                    with open(recovery_data_path, 'r', encoding='utf-8') as f:
                        recovery_history = json.load(f)
                except Exception:
                    recovery_history = []

            failure_types = [
                "NETWORK_FAILURE", "API_FAILURE", "DATABASE_FAILURE",
                "WEBSOCKET_DISCONNECT", "STRATEGY_ERROR", "POSITION_MISMATCH",
            ]

            stats = {}
            total_attempts = 0
            total_success = 0

            for ft in failure_types:
                records = [r for r in recovery_history if r.get("failure_type") == ft]
                if not records:
                    stats[ft] = {
                        "total_attempts": 0,
                        "successful": 0,
                        "success_rate": 0,
                        "avg_duration_ms": 0,
                    }
                    continue
                successful = sum(1 for r in records if r.get("success"))
                avg_dur = sum(r.get("duration_ms", 0) for r in records) / len(records)
                stats[ft] = {
                    "total_attempts": len(records),
                    "successful": successful,
                    "success_rate": round(successful / len(records) * 100, 2),
                    "avg_duration_ms": round(avg_dur, 2),
                }
                total_attempts += len(records)
                total_success += successful

            patterns = []
            for ft, s in stats.items():
                if s["total_attempts"] >= 2:
                    pattern = {
                        "failure_type": ft,
                        "frequency": s["total_attempts"],
                        "success_rate": s["success_rate"],
                        "severity": "high" if s["success_rate"] < 50 else ("medium" if s["success_rate"] < 80 else "low"),
                    }
                    if s["avg_duration_ms"] > 10000:
                        pattern["slow_recovery"] = True
                    patterns.append(pattern)

            recommendations = []
            for p in patterns:
                if p["success_rate"] < 50:
                    recommendations.append(f"{p['failure_type']}恢复成功率低，建议检查网络或增加重试策略")
                if p.get("slow_recovery"):
                    recommendations.append(f"{p['failure_type']}恢复时间过长，考虑优化恢复流程")
                if p["frequency"] > 5:
                    recommendations.append(f"{p['failure_type']}发生频繁，建议排查根因")

            if not recommendations:
                recommendations.append("系统恢复状态良好，暂无优化建议")

            return jsonify({
                "timestamp": datetime.now().isoformat(),
                "overall": {
                    "total_failures": total_attempts,
                    "total_recovered": total_success,
                    "overall_success_rate": round(total_success / total_attempts * 100, 2) if total_attempts > 0 else 100,
                },
                "by_failure_type": stats,
                "failure_patterns": patterns,
                "recommendations": recommendations,
                "recent_history": recovery_history[-20:],
            })
        except Exception as e:
            logger.error(f"Error getting recovery status: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/health  GET
    # -------------------------------------------------------------------
    @app.route('/api/health', methods=['GET'])
    def health_check():
        """健康检查端点 - 返回系统运行状态"""
        result = {
            "status": "ok",
            "timestamp": datetime.now().isoformat(),
            "dashboard": "running",
        }
        # 检查交易引擎心跳
        hb_path = os.path.join(os.path.dirname(__file__), "..", "data", "heartbeat.json")
        hb_path = os.path.normpath(hb_path)
        try:
            if os.path.exists(hb_path):
                with open(hb_path, "r", encoding="utf-8") as f:
                    hb = json.load(f)
                last = hb.get("last_update", "")
                if last:
                    age = (datetime.now() - datetime.fromisoformat(str(last))).total_seconds()
                    result["trading_engine"] = "healthy" if age < 120 else "stale"
                    result["heartbeat_age_seconds"] = int(age)
                else:
                    result["trading_engine"] = "unknown"
            else:
                result["trading_engine"] = "no_heartbeat"
        except Exception as e:
            result["trading_engine"] = f"error: {e}"
        # 检查启动状态文件
        status_path = os.path.join(os.path.dirname(__file__), "..", "data", "startup_status.json")
        status_path = os.path.normpath(status_path)
        try:
            if os.path.exists(status_path):
                with open(status_path, "r", encoding="utf-8") as f:
                    status = json.load(f)
                result["watchdog_phase"] = status.get("phase", "unknown")
                result["restart_count"] = status.get("restart_count", 0)
        except Exception:
            pass
        result.update(assess_trading_health(os.path.dirname(status_path)))
        if result["trading_ready"] is not True: result["status"] = "degraded"
        return jsonify(result)
    # -------------------------------------------------------------------
    # /api/anti_debounce/status  GET
    # -------------------------------------------------------------------
    @app.route('/api/anti_debounce/status', methods=['GET'])
    def anti_debounce_status():
        """企业级：统一防抖动/防频繁交易引擎状态（拦截计数 + 各层命中 + 自适应冷却）。"""
        filepath = os.path.join(os.path.dirname(__file__), "..", "data", "debounce_status.json")
        filepath = os.path.normpath(filepath)
        try:
            from core.anti_debounce_engine import AntiDebounceEngine
            status = AntiDebounceEngine.load_status(filepath)
            if status is None:
                return jsonify({
                    "enabled": False,
                    "message": "防抖动引擎状态文件尚未生成（交易引擎刚启动或未启用）",
                })
            return jsonify(status)
        except Exception as e:
            logger.error(f"anti_debounce_status error: {e}")
            return jsonify({"enabled": False, "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/health/v2  GET
    # -------------------------------------------------------------------
    @app.route('/api/health/v2', methods=['GET'])
    def health_check_v2():
        """生产级健康检查 v2 - 多级探针 + 依赖检查 + 加权评分"""
        from core.health_checker import get_health_checker, create_file_system_check, create_memory_check

        checker = get_health_checker()

        # 按需注册依赖检查（如果尚未注册）
        base_dir = os.path.dirname(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
        if "file_system" not in checker._dependency_checks:
            checker.register_dependency("file_system", create_file_system_check(base_dir))
        if "memory" not in checker._dependency_checks:
            checker.register_dependency("memory", create_memory_check())

        # 标记启动完成
        checker.mark_startup_complete()

        # 运行全部检查
        result = checker.run_all(force=True)

        # 写入健康状态文件
        checker.write_health_file(os.path.join(base_dir, "data", "health_status.json"))

        return jsonify(result.to_dict())

    # -------------------------------------------------------------------
    # /api/health/liveness  GET
    # -------------------------------------------------------------------
    @app.route('/api/health/liveness', methods=['GET'])
    def health_liveness():
        """存活探针 - 最轻量，仅检查进程是否存活"""
        from core.health_checker import get_health_checker
        checker = get_health_checker()
        result = checker.run_liveness()
        return jsonify({
            "status": result.status.value,
            "message": result.message,
            "latency_ms": result.latency_ms,
            "checked_at": result.checked_at,
        })

    # -------------------------------------------------------------------
    # /api/health/readiness  GET
    # -------------------------------------------------------------------
    @app.route('/api/health/readiness', methods=['GET'])
    def health_readiness():
        """就绪探针 - 检查是否准备好接收流量"""
        from core.health_checker import get_health_checker, create_file_system_check, create_memory_check

        checker = get_health_checker()
        base_dir = os.path.dirname(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

        if "file_system" not in checker._dependency_checks:
            checker.register_dependency("file_system", create_file_system_check(base_dir))
        if "memory" not in checker._dependency_checks:
            checker.register_dependency("memory", create_memory_check())

        checker.mark_startup_complete()
        result = checker.run_readiness()

        status_code = 200 if result.status.value == "healthy" else 503
        return jsonify({
            "status": result.status.value,
            "message": result.message,
            "latency_ms": result.latency_ms,
            "details": result.details,
            "suggestions": result.suggestions,
            "checked_at": result.checked_at,
        }), status_code

    # -------------------------------------------------------------------
    # /api/health/startup  GET
    # -------------------------------------------------------------------
    @app.route('/api/health/startup', methods=['GET'])
    def health_startup():
        """启动探针 - 检查初始化是否完成"""
        from core.health_checker import get_health_checker
        checker = get_health_checker()
        result = checker.run_startup()
        return jsonify({
            "status": result.status.value,
            "message": result.message,
            "latency_ms": result.latency_ms,
            "checked_at": result.checked_at,
        })

    # -------------------------------------------------------------------
    # /api/health_score  GET
    # -------------------------------------------------------------------
    @app.route('/api/health_score', methods=['GET'])
    def get_health_score():
        """获取系统健康度评分"""
        try:
            health_path = "./data/health_status.json"
            if os.path.exists(health_path):
                with open(health_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return jsonify(data)

            monitor_path = "./data/monitor_status.json"
            if os.path.exists(monitor_path):
                with open(monitor_path, "r", encoding="utf-8") as f:
                    monitor_data = json.load(f)

                cpu_score = 100 if monitor_data.get("cpu", {}).get("system", 0) < 60 else 70
                memory_score = 100 if monitor_data.get("memory", {}).get("system", 0) < 70 else 60
                redis_score = 100 if monitor_data.get("redis", {}).get("available", False) else 50
                api_score = 100 if monitor_data.get("api_latency_avg_ms", 0) < 1500 else 60

                overall_score = round((cpu_score * 0.15 + memory_score * 0.15 + redis_score * 0.10 + api_score * 0.20 + 100 * 0.40), 1)

                return jsonify({
                    "overall_score": overall_score,
                    "overall_level": "good" if overall_score >= 75 else "warning",
                    "timestamp": datetime.now().isoformat(),
                    "components": {
                        "cpu": {"score": cpu_score, "level": "good" if cpu_score >= 75 else "warning"},
                        "memory": {"score": memory_score, "level": "good" if memory_score >= 75 else "warning"},
                        "redis": {"score": redis_score, "level": "good" if redis_score >= 75 else "critical"},
                        "api": {"score": api_score, "level": "good" if api_score >= 75 else "warning"}
                    }
                })

            return jsonify({
                "overall_score": 0,
                "overall_level": "unknown",
                "timestamp": datetime.now().isoformat(),
                "components": {}
            })
        except Exception as e:
            logger.error(f"Error getting health score: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/health_score/history  GET
    # -------------------------------------------------------------------
    @app.route('/api/health_score/history', methods=['GET'])
    def get_health_history():
        """获取健康度评分历史"""
        try:
            health_path = "./data/health_status.json"
            if os.path.exists(health_path):
                with open(health_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if data.get("history"):
                        return jsonify({"history": data["history"][-20:]})

            return jsonify({"history": []})
        except Exception as e:
            logger.error(f"Error getting health history: {e}")
            return jsonify({"history": []})
