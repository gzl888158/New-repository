"""
Risk monitoring routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: risk_status, risk_events, kill_switch/status, kill_switch/toggle,
black_swan_status, correlation_matrix, stress_test, stress_test/scenarios,
stress_gate/status.
"""
import json
import os
import time
import uuid
import numpy as np
from datetime import datetime
from flask import jsonify, request
from loguru import logger


KILL_SWITCH_STATE_PATH = "./data/kill_switch_state.json"


def _read_kill_switch_state() -> dict:
    """读取 Kill Switch 持久化状态（SSOT：data/kill_switch_state.json）。"""
    state = {"enabled": False, "reason": "", "enabled_by": "", "triggered_at": None,
             "arm_class": "unknown"}
    try:
        if os.path.exists(KILL_SWITCH_STATE_PATH):
            with open(KILL_SWITCH_STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            state["enabled"] = bool(data.get("enabled", False))
            state["reason"] = data.get("reason", "") or ""
            state["enabled_by"] = data.get("enabled_by", "") or ""
            state["triggered_at"] = data.get("triggered_at")
            # 台账#388 判据 3 的看板侧只读影子：risk_auto / boot_fail_closed 的武装
            # 任何授权窗口都压不过。这里只读数，不构造 KillSwitch——看板的 GET 不该写盘。
            state["arm_class"] = str(data.get("arm_class") or "unknown")
    except Exception as e:
        logger.warning(f"Failed to read kill switch state, defaulting to ENABLED (fail-closed): {e}")
        state["enabled"] = True
        state["reason"] = f"状态读取失败，保守禁开仓: {e}"
        state["arm_class"] = "boot_fail_closed"
    return state



def _audit_toggle_success(enable: bool, reason: str, by: str, actor: dict, immediate: bool,
                          receipt: str, rid: str) -> None:
    """成功路径的举证行（模块级函数：`register_routes` 已是超长函数，只加一行调用）。"""
    try:
        from core.control_audit import append_control_audit
        append_control_audit(
            "kill_switch_toggle",
            {"enable": enable, "reason": reason, "by": by, "actor": actor,
             "immediate": immediate},
            ("applied:in_process" if immediate else "queued:control_channel")
            + ("" if enable else f":{receipt}"),
            request_id=rid, source="dashboard_http",
        )
    except Exception as ae:
        logger.error(f"Kill switch toggle 成功路径审计写入失败: {ae}")

def _load_persisted_stress_gate_result():
    """读取主交易进程落盘的最新压测门禁结果（跨进程）。"""
    try:
        path = os.path.join("data", "strategy_manager", "stress_gate_result.json")
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("result") is not None:
            return data
    except Exception as e:
        logger.error(f"Failed to load persisted stress gate result: {e}")
    return None


def _load_persisted_opening_blocks():
    """#474：本进程新建的 StrategyManager 恒空，开仓封锁表只能从主进程落盘读回。"""
    path = os.path.join("data", "strategy_manager", "state.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        logger.debug(f"Persisted opening blocks unavailable: {e}")
        return None
    blocks = data.get("stress_opening_blocks")
    return (blocks, data.get("timestamp")) if isinstance(blocks, dict) else None


def register_routes(app):
    """Register risk monitoring routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    # ===================================================================
    # Risk Monitoring API
    # ===================================================================

    @app.route('/api/risk_status', methods=['GET'])
    def get_risk_status():
        """获取风控状态：优先读取交易系统导出的实时状态，回退到数据库推断"""
        api = _api()
        conn = None
        try:
            risk_status_path = "./data/risk_status.json"
            real_time_status = None
            if os.path.exists(risk_status_path):
                try:
                    with open(risk_status_path, "r", encoding="utf-8") as f:
                        real_time_status = json.load(f)
                    last_update_str = real_time_status.get("last_update", "")
                    if last_update_str:
                        last_dt = datetime.fromisoformat(last_update_str)
                        age = (datetime.now() - last_dt).total_seconds()
                        real_time_status["status_age_seconds"] = age
                        real_time_status["process_running"] = age < 30
                except Exception as e:
                    logger.warning(f"Failed to read risk_status.json: {e}")
                    real_time_status = None

            if real_time_status and real_time_status.get("process_running"):
                current_equity = real_time_status.get("current_equity", 0)
                peak_equity = real_time_status.get("peak_equity", current_equity)
                effective_peak = real_time_status.get("effective_peak", peak_equity)
                drawdown = (effective_peak - current_equity) / effective_peak if effective_peak > 0 else 0
                max_drawdown = real_time_status.get("max_drawdown", 0.25)
                is_paused = real_time_status.get("is_paused", False)
                pause_reason = real_time_status.get("pause_reason")
                tier_triggered = real_time_status.get("tier_triggered", {})
                consecutive_losses = real_time_status.get("consecutive_losses", 0)
                daily_pnl = real_time_status.get("daily_pnl", 0)
                initial_capital = real_time_status.get("initial_capital", 100)
                total_pnl = current_equity - initial_capital
                total_pnl_pct = total_pnl / initial_capital * 100 if initial_capital > 0 else 0
                daily_pnl_pct = daily_pnl / initial_capital * 100 if initial_capital > 0 else 0

                return jsonify({
                    "source": "realtime",
                    "current_equity": current_equity,
                    "peak_equity": peak_equity,
                    "effective_peak": real_time_status.get("effective_peak", peak_equity),
                    "initial_capital": initial_capital,
                    "drawdown": drawdown,
                    "drawdown_pct": drawdown * 100,
                    "max_drawdown": max_drawdown,
                    "max_drawdown_pct": max_drawdown * 100,
                    "is_paused": is_paused,
                    "pause_reason": pause_reason,
                    "pause_time": real_time_status.get("pause_time"),
                    "last_resume_time": real_time_status.get("last_resume_time"),
                    "tier_triggered": tier_triggered,
                    "tier_thresholds": real_time_status.get("tier_thresholds", {}),
                    "consecutive_losses": consecutive_losses,
                    "emergency": drawdown >= max_drawdown * 2,
                    "total_pnl": total_pnl,
                    "total_pnl_pct": total_pnl_pct,
                    "daily_pnl": daily_pnl,
                    "daily_pnl_pct": daily_pnl_pct,
                    "daily_max_loss": real_time_status.get("daily_max_loss", 0.04),
                    "hourly_pnl": real_time_status.get("hourly_pnl", 0),
                    "current_drawdown": real_time_status.get("current_drawdown", drawdown),
                    "circuit_breakers": real_time_status.get("circuit_breakers", {}),
                    "process_running": True,
                    "last_update": real_time_status.get("last_update")
                })

            # Fallback: infer from database
            conn = api.get_db_connection()
            c = conn.cursor()

            c.execute("SELECT MAX(total_equity) as peak FROM account_history")
            peak_row = c.fetchone()
            peak_equity = peak_row['peak'] if peak_row and peak_row['peak'] else 0

            c.execute("SELECT total_equity, timestamp FROM account_history ORDER BY timestamp DESC LIMIT 1")
            current_row = c.fetchone()
            current_equity = current_row['total_equity'] if current_row else 0
            last_update = current_row['timestamp'] if current_row else None

            lifetime_drawdown = (peak_equity - current_equity) / peak_equity if peak_equity > 0 else 0
            tier2_threshold = 0.15
            if lifetime_drawdown >= tier2_threshold:
                effective_peak = current_equity
            else:
                effective_peak = peak_equity
            drawdown = (effective_peak - current_equity) / effective_peak if effective_peak > 0 else 0

            cfg = api.config
            max_drawdown = cfg.get("trading", {}).get("max_drawdown", 0.25) if cfg else 0.25
            daily_max_loss = cfg.get("trading", {}).get("daily_max_loss", 0.04) if cfg else 0.04

            is_paused = drawdown >= max_drawdown
            emergency = drawdown >= max_drawdown * 2

            initial_capital = cfg.get("trading", {}).get("total_capital", 100) if cfg else 100
            total_pnl = current_equity - initial_capital
            total_pnl_pct = total_pnl / initial_capital * 100 if initial_capital > 0 else 0

            c.execute("SELECT total_equity FROM account_history WHERE date(timestamp) = date('now', 'start of day') ORDER BY timestamp ASC LIMIT 1")
            daily_start = c.fetchone()
            daily_start_equity = daily_start['total_equity'] if daily_start else current_equity
            daily_pnl = current_equity - daily_start_equity
            daily_pnl_pct = daily_pnl / daily_start_equity * 100 if daily_start_equity > 0 else 0

            return jsonify({
                "source": "database",
                "current_equity": current_equity,
                "peak_equity": peak_equity,
                "effective_peak": effective_peak,
                "lifetime_drawdown": lifetime_drawdown,
                "initial_capital": initial_capital,
                "drawdown": drawdown,
                "drawdown_pct": drawdown * 100,
                "max_drawdown": max_drawdown,
                "max_drawdown_pct": max_drawdown * 100,
                "is_paused": is_paused,
                "pause_reason": None,
                "tier_triggered": {},
                "consecutive_losses": 0,
                "emergency": emergency,
                "total_pnl": total_pnl,
                "total_pnl_pct": total_pnl_pct,
                "daily_pnl": daily_pnl,
                "daily_pnl_pct": daily_pnl_pct,
                "daily_max_loss": daily_max_loss,
                "process_running": False,
                "last_update": last_update
            })
        except Exception as e:
            logger.error(f"Error getting risk status: {e}")
            return jsonify({"error": str(e)})
        finally:
            if conn:
                conn.close()

    @app.route('/api/risk_events', methods=['GET'])
    def get_risk_events():
        """获取风险事件"""
        api = _api()
        conn = None
        try:
            limit = request.args.get('limit', 50, type=int)

            conn = api.get_db_connection()
            cursor = conn.cursor()

            cursor.execute(f'''
                SELECT id, event_type, severity, message, symbol, timestamp
                FROM risk_events
                ORDER BY timestamp DESC
                LIMIT {limit}
            ''')
            events = cursor.fetchall()

            event_list = []
            for e in events:
                event_list.append({
                    "id": e['id'],
                    "type": e['event_type'],
                    "severity": e['severity'],
                    "message": e['message'],
                    "symbol": e['symbol'],
                    "timestamp": e['timestamp']
                })

            return jsonify({"events": event_list})
        except Exception as e:
            logger.error(f"Error getting risk events: {e}")
            return jsonify({"events": []})
        finally:
            if conn:
                conn.close()

    @app.route('/api/kill_switch/status', methods=['GET'])
    def get_kill_switch_status():
        """获取全局 Kill Switch 状态"""
        try:
            state = _read_kill_switch_state()
            # 2-4 第三步：切换命令改走控制通道（control_commands.jsonl），不再有待消费信号文件
            pending = None
            return jsonify({
                "success": True,
                "enabled": state["enabled"],
                "reason": state["reason"],
                "enabled_by": state["enabled_by"],
                "arm_class": state["arm_class"],
                "triggered_at": state["triggered_at"],
                "pending_signal": pending,
            })
        except Exception as e:
            logger.error(f"Error getting kill switch status: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/kill_switch/toggle', methods=['POST'])
    def toggle_kill_switch():
        """一键切换全局 Kill Switch

        #355/#356：解除（enable=false）是削弱安全的动作，须运营者令牌；武装不受限。
        拒绝时既不进程内切换、也不下发控制命令，并且当场落一条带归因材料的审计行。
        """
        api = _api()
        try:
            data = request.get_json(silent=True) or {}
            reason = data.get("reason", "dashboard_manual")
            by = data.get("by", "dashboard")
            current = _read_kill_switch_state()
            if "enable" in data:
                enable = bool(data["enable"])
            else:
                enable = not current["enabled"]

            from utils.operator_authorization import (
                RECEIPT_APPLIED, actor_record, authorize_toggle, disable_proof,
            )
            rid = data.get("request_id") or uuid.uuid4().hex
            supplied = data.get("confirm_token")
            receipt = authorize_toggle(enable, supplied)
            actor = actor_record(
                request.headers.get("X-Forwarded-For") or request.remote_addr,
                request.headers.get("User-Agent"), receipt, supplied,
            )
            if receipt != RECEIPT_APPLIED and not enable:
                from core.control_audit import append_control_audit
                append_control_audit(
                    "kill_switch_toggle",
                    {"enable": enable, "reason": reason, "by": by, "actor": actor},
                    receipt, request_id=rid, source="dashboard_http",
                )
                logger.warning(f"Kill switch DISABLE denied by operator-authorization gate: "
                               f"{receipt} actor={actor}")
                return jsonify({
                    "success": False, "denied": receipt, "enabled": current["enabled"],
                    "error": f"解除 KillSwitch 需运营者授权（{receipt}）",
                    "actor": actor,
                }), 403

            payload = {
                "enable": enable,
                "reason": reason,
                "by": f"{by}:{actor['actor_token_fp']}" if not enable else by,
                "actor": actor,
                "request_id": rid,
                # 令牌明文不进通道、不进磁盘：只进绑定本次请求的一次性证明。
                "disable_proof": disable_proof(supplied, rid) if not enable else "",
                "requested_at": datetime.now().isoformat(),
                "timestamp": time.time(),
            }

            # In-process toggle (if same process)
            immediate = False
            try:
                risk_gate = api._get_scheduler_attr("risk_gate")
                if risk_gate is not None:
                    if enable:
                        risk_gate.enable_kill_switch(reason=reason, by=by)
                    else:
                        risk_gate.disable_kill_switch(reason=reason, by=payload["by"],
                                                      receipt=receipt, actor=actor,
                                                      # #386：与 send_command 用同一个 rid
                                                      request_id=rid)
                    immediate = True
            except Exception as ie:
                logger.debug(f"In-process kill switch toggle skipped: {ie}")

            # 单一控制命令通道（2-4 第三步：替换信号文件总线，带请求 ID 幂等 + 审计）
            from core.control_channel import send_command
            rid = send_command("kill_switch_toggle", payload,
                               request_id=rid, source="dashboard")

            # #367/#375 的补口：拒绝路径早有审计行，成功路径一直没有——「谁在什么时候
            # 解除了 L0」必须与「谁被拒绝了」记在同一张台账上，rid 同源（#386 同一纪律）。
            _audit_toggle_success(enable, reason, payload["by"], actor, immediate, receipt, rid)

            logger.warning(
                f"Kill switch toggle requested: enable={enable}, reason={reason}, immediate={immediate}"
            )
            return jsonify({
                "success": True,
                "immediate": immediate,
                "enabled": enable,
                "reason": reason,
                "request_id": rid,
                "message": (
                    "已在进程内立即切换"
                    if immediate
                    else "切换命令已下发，主进程将在下个轮询周期（≤60s）执行"
                ),
            })
        except Exception as e:
            logger.error(f"Error toggling kill switch: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/black_swan_status', methods=['GET'])
    def get_black_swan_status():
        """获取黑天鹅保护系统状态"""
        try:
            from configs.settings import load_config
            config = load_config()
            swan_cfg = config.get("risk", {}).get("black_swan", {})

            status = {
                "enabled": swan_cfg.get("enabled", True),
                "monitor_symbols": swan_cfg.get("monitor_symbols", []),
                "flash_crash_threshold_pct": swan_cfg.get("btc_flash_crash_pct", 0.03),
                "volatility_threshold_pct": swan_cfg.get("btc_volatility_spike_pct", 0.05),
                "circuit_breaker_threshold_pct": swan_cfg.get("market_circuit_breaker_pct", 0.08),
                "emergency_full_close_pct": swan_cfg.get("emergency_full_close_pct", 0.12),
                "check_interval_seconds": swan_cfg.get("check_interval_seconds", 10),
                "is_circuit_broken": False,
                "circuit_breaker_end_time": None,
                "recent_events": [],
                "note": "Black swan protection module loaded. Run main.py to activate real-time monitoring.",
            }

            return jsonify(status)
        except Exception as e:
            logger.error(f"Error getting black swan status: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/correlation_matrix', methods=['GET'])
    def get_correlation_matrix():
        """获取相关性风险矩阵数据"""
        api = _api()
        conn = None
        try:
            from configs.settings import load_config
            config = load_config()
            corr_cfg = config.get("risk", {}).get("correlation", {})

            conn = api.get_db_connection()

            cursor = conn.execute("""
                SELECT DISTINCT symbol FROM trade_records
                WHERE status = 'closed'
                ORDER BY symbol
                LIMIT 10
            """)
            symbols = [row[0] for row in cursor.fetchall()]

            if len(symbols) < 2:
                return jsonify({
                    "symbols": symbols,
                    "matrix": [],
                    "positions": [],
                    "threshold": corr_cfg.get("threshold", 0.7),
                    "hedge_suggestions": [],
                    "message": "需要至少2个有交易记录的币种才能计算相关性",
                })

            symbol_returns = {}
            for symbol in symbols:
                cursor = conn.execute("""
                    SELECT pnl / COALESCE(NULLIF(filled_price, 0), price, 1) as return_pct
                    FROM trade_records
                    WHERE symbol = ? AND status = 'closed'
                      AND COALESCE(NULLIF(filled_price, 0), price, 0) > 0
                    ORDER BY create_time DESC
                    LIMIT 30
                """, (symbol,))
                rets = [row[0] for row in cursor.fetchall() if row[0] is not None]
                if len(rets) >= 5:
                    symbol_returns[symbol] = rets

            valid_symbols = list(symbol_returns.keys())
            n = len(valid_symbols)
            matrix = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]

            for i in range(n):
                for j in range(i + 1, n):
                    s_i, s_j = valid_symbols[i], valid_symbols[j]
                    rets_i = symbol_returns[s_i]
                    rets_j = symbol_returns[s_j]
                    min_len = min(len(rets_i), len(rets_j))
                    if min_len < 5:
                        continue
                    try:
                        corr = float(np.corrcoef(rets_i[:min_len], rets_j[:min_len])[0, 1])
                        if np.isnan(corr):
                            corr = 0.0
                    except Exception:
                        corr = 0.0
                    matrix[i][j] = round(corr, 4)
                    matrix[j][i] = round(corr, 4)

            cursor = conn.execute("""
                SELECT symbol, side, COUNT(*) as trade_count,
                       SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END) as open_positions,
                       SUM(pnl) as total_pnl
                FROM trade_records
                WHERE status IN ('closed', 'open')
                GROUP BY symbol, side
                ORDER BY symbol
            """)
            positions = [dict(r) for r in cursor.fetchall()]

            hedge_suggestions = []
            high_corr_pairs = []
            threshold = corr_cfg.get("threshold", 0.7)
            for i in range(n):
                for j in range(i + 1, n):
                    if abs(matrix[i][j]) >= threshold:
                        high_corr_pairs.append({
                            "symbol_a": valid_symbols[i],
                            "symbol_b": valid_symbols[j],
                            "correlation": matrix[i][j],
                            "risk_level": "critical" if abs(matrix[i][j]) >= 0.9 else "high",
                        })

            if high_corr_pairs:
                hedge_suggestions.append({
                    "type": "correlation_concentration",
                    "severity": "high",
                    "title": f"检测到 {len(high_corr_pairs)} 对高相关性币种",
                    "description": "建议降低同向高相关仓位集中度，或添加反向对冲",
                    "high_corr_pairs": high_corr_pairs[:5],
                })

            return jsonify({
                "symbols": valid_symbols,
                "matrix": matrix,
                "positions": positions,
                "threshold": threshold,
                "max_concentration": corr_cfg.get("max_concentration", 0.5),
                "hedge_suggestions": hedge_suggestions,
                "lookback_bars": corr_cfg.get("lookback_bars", 60),
                "kline_bar": corr_cfg.get("kline_bar", "1H"),
                "note": "相关性基于历史交易PnL计算。实盘运行时CorrelationRiskControl会用K线数据实时计算。",
            })
        except Exception as e:
            logger.error(f"Error getting correlation matrix: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    @app.route('/api/stress_test', methods=['POST'])
    def run_stress_test():
        """运行压力测试"""
        try:
            from configs.settings import load_config
            from backtest.stress_test import StressTestEngine

            config = load_config()
            data = request.get_json() or {}

            initial_capital = float(data.get("initial_capital", 100.0))
            positions = data.get("positions", [])

            if not positions:
                positions = [
                    {"symbol": "BTC-USDT-SWAP", "side": "long", "quantity": 0.01, "entry_price": 50000, "leverage": 5, "margin": 100},
                    {"symbol": "ETH-USDT-SWAP", "side": "long", "quantity": 1.0, "entry_price": 3000, "leverage": 5, "margin": 60},
                ]

            engine = StressTestEngine(config)
            result = engine.run_all_tests(initial_capital, positions)

            return jsonify(result)
        except Exception as e:
            logger.error(f"Error running stress test: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/stress_test/scenarios', methods=['GET'])
    def list_stress_test_scenarios():
        """列出压力测试场景"""
        try:
            from configs.settings import load_config
            from backtest.stress_test import StressTestEngine

            config = load_config()
            engine = StressTestEngine(config)
            scenarios = engine.list_scenarios()

            return jsonify({"scenarios": scenarios, "total": len(scenarios)})
        except Exception as e:
            logger.error(f"Error listing stress test scenarios: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/stress_gate/status', methods=['GET'])
    def get_stress_gate_status():
        """获取上线门禁 - 压力测试状态"""
        api = _api()
        try:
            refresh = (request.args.get("refresh", "false") or "false").lower() == "true"

            sm = api._get_scheduler_attr("strategy_manager")
            if sm is None:
                from configs.settings import load_config
                from core.strategy_manager import get_strategy_manager
                sm = get_strategy_manager(load_config())

            if sm is None or not hasattr(sm, "get_stress_gate_status"):
                return jsonify({"error": "StrategyManager 未初始化"}), 503

            status = sm.get_stress_gate_status(refresh=refresh)

            if not status.get("engine_injected") or not status.get("latest_result"):
                persisted = _load_persisted_stress_gate_result()
                if persisted:
                    status["latest_result"] = persisted["result"]
                    status["engine_injected"] = True
                    ts = persisted.get("ts")
                    if ts:
                        status["cache_age_seconds"] = round(time.time() - ts, 1)

            if not status.get("opening_blocks"):
                persisted_blocks = _load_persisted_opening_blocks()
                if persisted_blocks:
                    status["opening_blocks"], status["opening_blocks_saved_at"] = persisted_blocks
                    status["opening_blocks_source"] = "persisted:state.json"

            return jsonify(status)
        except Exception as e:
            logger.error(f"Error getting stress gate status: {e}")
            return jsonify({"error": str(e)}), 500
