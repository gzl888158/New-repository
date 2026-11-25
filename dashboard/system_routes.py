"""
System management routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: system_status, system/restart, config GET, config/update POST.
"""
import json
import os
import time
from datetime import datetime
from flask import jsonify, request
from loguru import logger


def register_routes(app):
    """Register system management routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    # ═══════════════════════════════════════════════════════════════
    # 系统管理 API
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/system_status', methods=['GET'])
    def get_system_status():
        """获取系统运行状态"""
        api = _api()
        conn = None
        try:
            # 检查交易系统进程是否运行
            import subprocess
            result = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq python.exe'],
                                   capture_output=True, text=True,
                                   encoding="utf-8", errors="replace")
            running_processes = len([l for l in result.stdout.split('\n') if 'python.exe' in l])

            # 检查WebSocket连接状态
            conn = api.get_db_connection()
            cursor = conn.cursor()

            # 获取最近账户更新时间判断连接状态
            cursor.execute('''
                SELECT MAX(timestamp) as last_update
                FROM account_history
            ''')
            last_update = cursor.fetchone()

            ws_connected = False
            if last_update and last_update['last_update']:
                last_time = datetime.fromisoformat(last_update['last_update'].replace('Z', '+00:00'))
                time_diff = (datetime.now() - last_time.replace(tzinfo=None)).total_seconds()
                ws_connected = time_diff < 60

            # 读取监控指标文件（如果performance_monitor导出了）
            monitor_status = {}
            monitor_path = "./data/monitor_status.json"
            try:
                if os.path.exists(monitor_path):
                    mtime = os.path.getmtime(monitor_path)
                    if (datetime.now().timestamp() - mtime) < 60:
                        with open(monitor_path, 'r', encoding='utf-8') as f:
                            monitor_status = json.load(f)
            except Exception:
                pass

            return jsonify({
                "status": "running" if running_processes > 0 else "stopped",
                "trading_process": running_processes > 1,
                "dashboard_process": True,
                "ws_connected": ws_connected,
                "last_update": last_update['last_update'] if last_update else None,
                "redis": monitor_status.get("redis", {}),
                "api_latency_ms": monitor_status.get("api_latency_ms", -1),
                "api_latency_avg_ms": monitor_status.get("api_latency_avg_ms", 0),
                "cpu": monitor_status.get("cpu", {}),
                "memory": monitor_status.get("memory", {}),
                "uptime": monitor_status.get("uptime", 0)
            })
        except Exception as e:
            logger.error(f"Error getting system status: {e}")
            return jsonify({"status": "unknown", "error": str(e)})
        finally:
            if conn:
                conn.close()


    @app.route('/api/system/restart', methods=['POST'])
    def restart_system():
        """重启整个交易系统（Dashboard + 交易引擎）

        1. 使用 subprocess 启动守护进程，等待2秒后重新启动 dashboard_api.py
        2. 当前进程退出
        （2-4 第三步：删除无人消费的 data/system_restart.json 死写）
        """
        try:
            import subprocess
            import sys
            import threading

            logger.info("System restart requested, preparing restart...")
            
            # 启动重启守护进程：等2秒后重新启动dashboard_api.py
            restart_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_api.py")
            daemon_cmd = [
                sys.executable, "-c",
                f"import time, subprocess, sys; time.sleep(2); subprocess.Popen([sys.executable, r'{restart_script}'])"
            ]
            # 使用 DETACHED_PROCESS 避免被父进程杀死
            if sys.platform == 'win32':
                subprocess.Popen(
                    daemon_cmd,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
                    close_fds=True,
                )
            else:
                subprocess.Popen(
                    daemon_cmd,
                    start_new_session=True,
                    close_fds=True,
                )
            
            logger.info("Restart daemon launched, scheduling exit...")
            
            # 在返回响应后延迟退出当前进程
            def _shutdown():
                import time as _time
                _time.sleep(1)
                os._exit(0)
            threading.Thread(target=_shutdown, daemon=True).start()
            
            return jsonify({
                "success": True,
                "message": "系统正在重启，Dashboard 将在 3-5 秒后恢复",
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"System restart failed: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/config', methods=['GET'])
    def get_config():
        """获取配置信息"""
        api = _api()
        try:
            if not api.config:
                return jsonify({"error": "Config not loaded"}), 500
            
            safe_config = {
                "trading": {
                    "total_capital": api.config.get("trading", {}).get("total_capital", 0),
                    "trading_capital_ratio": api.config.get("trading", {}).get("trading_capital_ratio", 0),
                    "max_drawdown": api.config.get("trading", {}).get("max_drawdown", 0),
                    "daily_max_loss": api.config.get("trading", {}).get("daily_max_loss", 0),
                    "max_total_leverage": api.config.get("trading", {}).get("max_total_leverage", 1)
                },
                "strategies": {
                    "grid_enabled": api.config.get("strategies", {}).get("grid", {}).get("enabled", False),
                    "trend_enabled": api.config.get("strategies", {}).get("trend", {}).get("enabled", False),
                    "scalping_enabled": api.config.get("strategies", {}).get("scalping", {}).get("enabled", False),
                    "arbitrage_enabled": api.config.get("strategies", {}).get("arbitrage", {}).get("enabled", False)
                },
                "currencies": {
                    "tier1": api.config.get("currencies", {}).get("tier1_symbols", []),
                    "tier2": api.config.get("currencies", {}).get("tier2_symbols", []),
                    "tier3": api.config.get("currencies", {}).get("tier3_symbols", [])
                }
            }
            
            return jsonify(safe_config)
        except Exception as e:
            logger.error(f"Error getting config: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/config/file_status', methods=['GET'])
    def get_config_file_status():
        """只读出口：config.yaml 与 config_versions/ 的 mtime/大小（#308 B1 第三条款）。

        契约与 #272 同形：读不到也回 200 并把「读不到」写进 `state`/`gaps`，
        不抛 500——否则运维只能从 HTTP 状态码反推「到底是不存在还是没读到」。
        """
        try:
            from core.config_file_audit import config_file_status
            return jsonify(config_file_status())
        except Exception as e:
            logger.error("Error reading config file status: {}", e)
            return jsonify({"state": "stat_error", "error": str(e),
                            "config_yaml": {}, "versions": {},
                            "gaps": [f"reader_error:{type(e).__name__}"]})


    @app.route('/api/system/boot_fingerprint', methods=['GET'])
    def get_system_boot_fingerprint():
        """只读出口：磁盘上的装载指纹 + 与当前 HEAD 的比对（第 78 轮 台账#330）。

        契约与 #272/#318 同形：读不到也回 200，并把「读不到」写进 `state`/`gaps`。
        存在理由：`start.py` 印的 `Git 提交` 过去只活在控制台缓冲里，装载证明
        事后无从复核；本端点把「盘上指纹 == 当前 HEAD」变成一条可随时问的判据。
        """
        try:
            from utils.boot_fingerprint import read_boot_fingerprint
            return jsonify(read_boot_fingerprint())
        except Exception as e:
            logger.error("Error reading boot fingerprint: {}", e)
            return jsonify({"state": "stat_error", "error": str(e),
                            "gaps": [f"reader_error:{type(e).__name__}"]})


    @app.route('/api/system/clock_skew', methods=['GET'])
    def get_system_clock_skew():
        """只读出口：本机与交易所的时钟偏移读数（第 78 轮 台账#326）。

        读侧**不联网**（看板每次刷新不该打交易所 API），只读 `exchange_drift_check`
        落过盘的那次测量；没测过/太旧/上次失败是三种不同的 `state`，不塌成同一个 0。
        """
        try:
            from utils.clock_skew import read_status
            return jsonify(read_status())
        except Exception as e:
            logger.error("Error reading clock skew status: {}", e)
            return jsonify({"state": "stat_error", "error": str(e), "skew_ms": None,
                            "gaps": [f"reader_error:{type(e).__name__}"]})


    @app.route('/api/config/update', methods=['POST'])
    def update_config():
        api = _api()
        try:
            data = request.get_json()
            updates = data.get("updates", {})
            if not updates:
                return jsonify({"error": "missing updates param"}), 400
            
            allowed_prefixes = [
                "trading.max_drawdown",
                "trading.risk_per_trade",
                "trading.trading_capital_ratio",
                "strategies.",
                "currencies.",
                "dashboard.",
            ]
            
            # 写主 W5（#308）：路径取权威定位（不是 CWD 相对量），落盘走原子门
            from configs import settings as _settings
            from utils.atomic_writer import atomic_write_yaml
            import yaml
            config_path = _settings.config_yaml_path()
            with open(config_path, "r", encoding="utf-8") as f:
                raw = yaml.safe_load(f) or {}
            applied = []
            rejected = []
            for key_path, value in updates.items():
                allowed = False
                for prefix in allowed_prefixes:
                    if key_path.startswith(prefix):
                        allowed = True
                        break
                if not allowed:
                    rejected.append(key_path)
                    logger.warning(f"Config update rejected (not in whitelist): {key_path}")
                    continue
                
                parts = key_path.split(".")
                target = raw
                mem_target = api.config
                for part in parts[:-1]:
                    if part not in target:
                        target[part] = {}
                    if part not in mem_target:
                        mem_target[part] = {}
                    target = target[part]
                    mem_target = mem_target[part]
                last = parts[-1]
                old_val = target.get(last)
                target[last] = value
                mem_target[last] = value
                applied.append({"key": key_path, "old": old_val, "new": value})
                logger.info("Config updated: {} = {}", key_path, value)
            if not atomic_write_yaml(config_path, raw, allow_unicode=True,
                                     default_flow_style=False):
                logger.error("Config update NOT persisted (atomic write failed): {}",
                             [a["key"] for a in applied])
                return jsonify({"success": False, "error": "config.yaml write failed",
                                "applied_in_memory": applied,
                                "note": "磁盘配置未改动，内存配置已被改动 ⇒ 需重试或重启"}, 500)
            result = {"success": True, "applied": applied}
            if rejected:
                result["rejected"] = rejected
            return jsonify(result)
        except Exception as e:
            logger.error("Error updating config: {}", e)
            return jsonify({"error": str(e)}), 500
