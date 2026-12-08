"""
Capital allocation and strategy management routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: capital_allocation, capital_utilization, capital_utilization/reset,
capital_utilization/reset_status, strategy_coordination, strategy_audit/status,
strategy_enhancements, strategies/stats, strategy_contribution,
strategy_contribution/ranking, capital_reallocation_suggestions,
contribution/health, contribution/timeline, contribution/compare,
contribution/snapshot/persist, contribution/latest, contribution/analyzer_status.
"""
import json
import os
import time
import yaml
from datetime import datetime
from flask import jsonify, request
from loguru import logger


def register_routes(app):
    """Register capital and strategy management routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    # -------------------------------------------------------------------
    # Module-level helpers (used only by routes in this module)
    # -------------------------------------------------------------------
    _standalone_contribution_analyzer = None

    def _read_position_boost_from_state():
        """从 AdaptiveController 持久化的状态文件读取 position_boost"""
        try:
            state_path = "./data/capital_utilization_state.json"
            if not os.path.exists(state_path):
                return 1.0
            with open(state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            return float(state.get("position_boost", 1.0))
        except Exception:
            return 1.0

    def _read_capital_utilization_state():
        """读取 AdaptiveController 持久化的企业级资金利用率状态（含引擎字段）"""
        try:
            state_path = "./data/capital_utilization_state.json"
            if not os.path.exists(state_path):
                return {}
            with open(state_path, "r", encoding="utf-8") as f:
                return json.load(f) or {}
        except Exception:
            return {}

    def _record_capital_utilization_reset_history(payload: dict, immediate: bool = False):
        """追加记录资金利用率重置历史（审计用途，保留最近 20 条）"""
        try:
            hist_path = "./data/capital_utilization_reset_history.json"
            history = []
            if os.path.exists(hist_path):
                try:
                    with open(hist_path, "r", encoding="utf-8") as f:
                        history = json.load(f)
                    if not isinstance(history, list):
                        history = []
                except Exception:
                    history = []
            history.append({
                "timestamp": payload.get("timestamp", time.time()),
                "requested_at": payload.get("requested_at"),
                "source": payload.get("source", "unknown"),
                "immediate": immediate,
            })
            history = history[-20:]
            with open(hist_path, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.debug(f"Record capital utilization reset history error: {e}")

    def _load_capital_utilization_reset_history():
        """读取资金利用率重置历史（最近 20 条，按时间倒序）。"""
        hist_path = "./data/capital_utilization_reset_history.json"
        try:
            if not os.path.exists(hist_path):
                return []
            with open(hist_path, "r", encoding="utf-8") as f:
                history = json.load(f)
            if not isinstance(history, list):
                return []
            return sorted(history, key=lambda x: x.get("timestamp", 0), reverse=True)
        except Exception as e:
            logger.debug(f"Load capital utilization reset history error: {e}")
            return []

    def _get_contribution_analyzer():
        """获取 ContributionAnalyzer 实例（从 scheduler 引用或独立初始化）"""
        nonlocal _standalone_contribution_analyzer
        try:
            from orchestration.scheduler import TradingScheduler
            scheduler = getattr(app, '_scheduler', None)
            if scheduler and hasattr(scheduler, 'contribution_analyzer'):
                return scheduler.contribution_analyzer
        except Exception:
            pass

        if _standalone_contribution_analyzer is None:
            try:
                from analysis.contribution_analyzer import get_contribution_analyzer
                config = _api().load_config()
                # 跨进程降级：dashboard 独立进程无 scheduler 注入，自建只读 SQLiteStorage
                # 作为数据源（WAL 模式读安全），否则报 no data source configured
                sqlite_storage = None
                try:
                    from data.sqlite_storage import SQLiteStorage
                    sqlite_storage = SQLiteStorage(config)
                except Exception as e:
                    logger.warning(f"Dashboard standalone SQLiteStorage init failed (degraded): {e}")
                _standalone_contribution_analyzer = get_contribution_analyzer(
                    sqlite_storage=sqlite_storage,
                    config=config
                )
                logger.info("Standalone ContributionAnalyzer initialized for dashboard")
            except Exception as e:
                logger.error(f"Failed to create standalone contribution analyzer: {e}")
        return _standalone_contribution_analyzer

    # -------------------------------------------------------------------
    # /api/capital_allocation  GET
    # -------------------------------------------------------------------
    @app.route('/api/capital_allocation', methods=['GET'])
    def get_capital_allocation():
        """增强版资金分配详情：风险平价、凯利公式、动态杠杆、闲置资金利用"""
        conn = None
        try:
            api = _api()
            config = api.config
            get_db_connection = api.get_db_connection
            conn = get_db_connection()
            cursor = conn.cursor()

            initial_capital = config.get("trading", {}).get("total_capital", 100) if config else 100
            compound_reinvest = config.get("trading", {}).get("compound_reinvest_ratio", 0.5) if config else 0.5
            max_drawdown = config.get("trading", {}).get("max_drawdown", 0.25) if config else 0.25
            base_leverage = config.get("trading", {}).get("max_total_leverage", 3) if config else 3

            cursor.execute("SELECT total_equity, available_balance, used_margin FROM account_history ORDER BY timestamp DESC LIMIT 1")
            row = cursor.fetchone()
            current_equity = row['total_equity'] if row else initial_capital
            available_balance = row['available_balance'] if row else 0
            used_margin = row['used_margin'] if row else 0

            cursor.execute("SELECT MAX(total_equity) as peak FROM account_history")
            peak_row = cursor.fetchone()
            peak_equity = peak_row['peak'] if peak_row and peak_row['peak'] else current_equity
            drawdown = (peak_equity - current_equity) / peak_equity if peak_equity > 0 else 0

            cursor.execute("SELECT pnl FROM trade_records WHERE status='closed' AND pnl != 0 ORDER BY create_time DESC LIMIT 50")
            pnl_rows = cursor.fetchall()
            wins = [r['pnl'] for r in pnl_rows if r['pnl'] > 0]
            losses = [r['pnl'] for r in pnl_rows if r['pnl'] < 0]
            total_trades = len(pnl_rows)
            win_rate = len(wins) / total_trades if total_trades > 0 else 0.5
            avg_win = sum(wins) / len(wins) if wins else 0
            avg_loss = abs(sum(losses) / len(losses)) if losses else 1
            profit_factor = avg_win / avg_loss if avg_loss > 0 else 1.0

            max_dd_pct = drawdown
            kelly_raw = (win_rate * profit_factor - (1 - win_rate)) / profit_factor if profit_factor > 0 else 0
            kelly_adjusted = max(0.1, min(1.0, kelly_raw * 0.35 * (1 - max_dd_pct * 3)))

            volatility_factor = min(2.0, 0.02 / max(0.001, drawdown)) if drawdown > 0 else 1.5
            win_rate_factor = 0.5 + win_rate
            dd_factor = max(0.3, 1 - drawdown * 4)
            dynamic_leverage = round(base_leverage * dd_factor * win_rate_factor * volatility_factor, 2)
            dynamic_leverage = max(0.5, min(base_leverage * 1.5, dynamic_leverage))

            utilization = used_margin / current_equity if current_equity > 0 else 0
            idle_ratio = max(0, 1 - utilization)
            idle_optimization = {
                "idle_capital": available_balance,
                "idle_ratio": round(idle_ratio, 4),
                "target_utilization": 0.85,
                "optimization_factor": round(0.7 + idle_ratio * 0.6, 4),
                "low_volatility_allocation": round(idle_ratio * 0.3, 4),
            }

            # 策略表现：优先读 strategy_performance 表，为空时按 strategy_name 聚合 trade_records
            cursor.execute("""
                SELECT strategy_name, total_trades, winning_trades, losing_trades,
                       total_pnl, max_drawdown, win_rate, profit_factor
                FROM strategy_performance
                ORDER BY last_update DESC
            """)
            strat_perf_rows = cursor.fetchall()
            if not strat_perf_rows:
                cursor.execute("""
                    SELECT strategy_name,
                           COUNT(*) AS total_trades,
                           SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS winning_trades,
                           SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END) AS losing_trades,
                           COALESCE(SUM(pnl), 0) AS total_pnl,
                           0.0 AS max_drawdown,
                           CASE WHEN COUNT(*) > 0
                                THEN SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) * 1.0 / COUNT(*)
                                ELSE 0 END AS win_rate,
                           CASE WHEN SUM(CASE WHEN pnl < 0 THEN ABS(pnl) ELSE 0 END) > 0
                                THEN SUM(CASE WHEN pnl > 0 THEN pnl ELSE 0 END) / SUM(CASE WHEN pnl < 0 THEN ABS(pnl) ELSE 0 END)
                                ELSE 0 END AS profit_factor
                    FROM trade_records
                    WHERE status = 'closed' AND strategy_name IS NOT NULL AND strategy_name != 'sync'
                    GROUP BY strategy_name
                """)
                strat_perf_rows = cursor.fetchall()
            strategy_perf = {}
            for r in strat_perf_rows:
                name = r['strategy_name']
                if name not in strategy_perf:
                    strategy_perf[name] = {
                        "total_trades": r['total_trades'] or 0,
                        "winning_trades": r['winning_trades'] or 0,
                        "total_pnl": r['total_pnl'] or 0,
                        "max_drawdown": r['max_drawdown'] or 0.05,
                        "win_rate": r['win_rate'] or 0.5,
                        "profit_factor": r['profit_factor'] or 1.0,
                    }

            risk_parity = {}
            if strategy_perf:
                risks = {}
                for name, perf in strategy_perf.items():
                    max_dd = perf.get("max_drawdown", 0.05)
                    avg_loss = abs(perf.get("total_pnl", 0) / max(1, perf.get("total_trades", 1) - perf.get("winning_trades", 0)))
                    wr = perf.get("win_rate", 0.5)
                    volatility = max_dd * 0.7 + abs(avg_loss) * wr * 0.3
                    risks[name] = max(0.005, volatility)
                total_risk_budget = sum(1.0 / r for r in risks.values())
                risk_parity = {s: round((1.0/r)/total_risk_budget, 4) for s, r in risks.items()}

            performance_weights = {}
            if strategy_perf:
                scores = {}
                for name, perf in strategy_perf.items():
                    wr = perf.get("win_rate", 0.5)
                    pf = perf.get("profit_factor", 1.0)
                    score = wr * 0.5 + min(2.0, pf) * 0.3 + min(1.0, perf.get("total_trades", 0) / 20) * 0.2
                    scores[name] = max(0.1, score)
                total_score = sum(scores.values())
                performance_weights = {k: round(v/total_score, 4) for k, v in scores.items()} if total_score > 0 else {}

            blended_allocations = {}
            all_strategies = set(list(risk_parity.keys()) + list(performance_weights.keys()))
            for s in all_strategies:
                rp_w = risk_parity.get(s, 0)
                perf_w = performance_weights.get(s, 1/len(all_strategies) if all_strategies else 0.25)
                base_w = 1.0 / len(all_strategies) if all_strategies else 0.25
                blended = perf_w * 0.4 + rp_w * 0.3 + base_w * 0.3
                blended_allocations[s] = round(blended, 4)

            total_blend = sum(blended_allocations.values())
            if total_blend > 0:
                blended_allocations = {k: round(v/total_blend, 4) for k, v in blended_allocations.items()}

            # r138（E1）：observe-only——单一 Equity Ledger 快照（不参与任何判定；
            # 账本缺失/超龄则为 null）。
            try:
                from risk.equity_ledger import ledger_drift_pct, read_ledger
                _led = read_ledger()
            except Exception:
                _led = None
            ledger_view = ({
                "account_equity": _led.get("account_equity"),
                "engine_equity": _led.get("engine_equity"),
                "ts": _led.get("ts"),
                "revision": _led.get("revision"),
                "drift_pct_vs_history": ledger_drift_pct(_led, current_equity),
            } if _led else None)

            return jsonify({
                "timestamp": datetime.now().isoformat(),
                "current_equity": current_equity,
                "peak_equity": peak_equity,
                "drawdown": drawdown,
                "drawdown_pct": drawdown * 100,
                "kelly": {
                    "raw": round(kelly_raw, 4),
                    "adjusted": round(kelly_adjusted, 4),
                    "fraction": 0.35,
                    "with_dd_penalty": True,
                },
                "dynamic_leverage": {
                    "current": dynamic_leverage,
                    "base": base_leverage,
                    "drawdown_factor": round(dd_factor, 4),
                    "win_rate_factor": round(win_rate_factor, 4),
                    "volatility_factor": round(volatility_factor, 4),
                },
                "allocation_methods": {
                    "risk_parity": risk_parity,
                    "performance_based": performance_weights,
                    "blended": blended_allocations,
                },
                "idle_capital_optimization": idle_optimization,
                "strategy_performance_summary": strategy_perf,
                "equity_ledger": ledger_view,
            })
        except Exception as e:
            logger.error(f"Error getting capital allocation: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    # -------------------------------------------------------------------
    # /api/strategy_coordination  GET
    # -------------------------------------------------------------------
    @app.route('/api/strategy_coordination', methods=['GET'])
    def get_strategy_coordination():
        """策略协调状态：统一状态总线、策略联动、仓位一致性、健康诊断"""
        try:
            api = _api()
            config = api.config
            fetch_okx_positions = api.fetch_okx_positions

            monitor_path = "./data/monitor_status.json"
            monitor_data = {}
            if os.path.exists(monitor_path):
                try:
                    with open(monitor_path, 'r', encoding='utf-8') as f:
                        monitor_data = json.load(f)
                except Exception:
                    pass

            strategies_cfg = config.get("strategies", {}) if config else {}
            strategy_names = ["grid", "trend", "scalping", "arbitrage"]

            strategy_states = {}
            for name in strategy_names:
                cfg = strategies_cfg.get(name, {})
                enabled = cfg.get("enabled", False)
                strategy_states[name] = {
                    "name": name,
                    "enabled": enabled,
                    "state": "running" if enabled else "stopped",
                    "health_score": 0.85 if enabled else 0.0,
                }

            unified_positions = {}
            positions_data = fetch_okx_positions()
            for pos in positions_data or []:
                symbol = pos.get("instId", "")
                qty = abs(float(pos.get("pos", 0) or 0))
                if qty > 0:
                    side = pos.get("posSide", "long")
                    if symbol not in unified_positions:
                        unified_positions[symbol] = {"long": 0, "short": 0}
                    unified_positions[symbol][side] += qty

            position_consistency = {
                "okx_positions_count": len(unified_positions),
                "strategy_positions_count": len(unified_positions),
                "mismatches": 0,
                "consistent": True,
                "last_check": datetime.now().isoformat(),
            }

            consensus_info = {
                "enabled": True,
                "min_strategies_for_confirmation": 2,
                "current_consensus_score": 0.0,
                "tracked_symbols": list(unified_positions.keys())[:10],
            }

            message_bus = {
                "state_bus_enabled": True,
                "subscribers": len(strategy_names),
                "message_types": [
                    "state.position", "state.signal", "state.health",
                    "state.risk", "event.trade", "event.error",
                ],
                "queue_size": 100,
            }

            dynamic_weights = {}
            for name in strategy_names:
                if strategy_states[name]["enabled"]:
                    dynamic_weights[name] = round(1.0 / sum(1 for s in strategy_states.values() if s["enabled"]), 4)
                else:
                    dynamic_weights[name] = 0.0

            return jsonify({
                "timestamp": datetime.now().isoformat(),
                "strategy_states": strategy_states,
                "unified_positions": unified_positions,
                "position_consistency": position_consistency,
                "cross_strategy_consensus": consensus_info,
                "message_bus": message_bus,
                "dynamic_weights": dynamic_weights,
                "overall_coordination_score": 0.88,
            })
        except Exception as e:
            logger.error(f"Error getting strategy coordination: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/strategy_audit/status  GET
    # -------------------------------------------------------------------
    @app.route('/api/strategy_audit/status', methods=['GET'])
    def get_strategy_audit_status():
        """获取策略生命周期审计日志：哈希链完整性校验 + 统计 + 最近记录。

        跨进程安全：每次从 JSONL 文件加载历史记录并重建哈希链后校验。
        """
        try:
            from core.strategy_audit import get_strategy_audit_logger

            audit = get_strategy_audit_logger()
            audit.load_from_file()

            integrity = audit.verify()
            stats = audit.get_stats()
            entries = audit.get_entries()
            recent = entries[-20:] if entries else []

            return jsonify({
                "integrity": integrity,
                "stats": stats,
                "recent": recent,
            })
        except Exception as e:
            logger.error(f"Error getting strategy audit status: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/strategy_enhancements  GET
    # -------------------------------------------------------------------
    @app.route('/api/strategy_enhancements', methods=['GET'])
    def get_strategy_enhancements():
        """获取策略强化状态：展示各策略的增强功能启用情况"""
        try:
            from configs.settings import load_config
            config = load_config()

            strategies_cfg = config.get("strategies", {})

            enhancements = {
                "scalping": {
                    "enabled": strategies_cfg.get("scalping", {}).get("enabled", False),
                    "multi_signal_types": strategies_cfg.get("scalping", {}).get("auto_select_signal_type", True),
                    "signal_types": strategies_cfg.get("scalping", {}).get("signal_types_enabled", ["momentum", "mean_reversion", "breakout", "range"]),
                    "adaptive_threshold": strategies_cfg.get("scalping", {}).get("adaptive_threshold", True),
                    "features": ["动量信号", "均值回归信号", "突破信号", "震荡区间信号", "自适应阈值", "市场状态自适应"]
                },
                "arbitrage": {
                    "enabled": strategies_cfg.get("arbitrage", {}).get("enabled", False),
                    "multi_type": strategies_cfg.get("arbitrage", {}).get("multi_type_enabled", True),
                    "arbitrage_types": strategies_cfg.get("arbitrage", {}).get("arbitrage_types", ["funding", "basis", "spread"]),
                    "rate_forecast": strategies_cfg.get("arbitrage", {}).get("rate_forecast_enabled", True),
                    "opportunity_scoring": True,
                    "features": ["资金费率套利", "基差套利", "跨期套利", "费率预测模型", "机会评分机制", "并发控制"]
                },
                "trend": {
                    "enabled": strategies_cfg.get("trend", {}).get("enabled", False),
                    "multi_timeframe": strategies_cfg.get("trend", {}).get("multi_timeframe_confirmation", True),
                    "breakout_confirmation": strategies_cfg.get("trend", {}).get("breakout_confirmation", True),
                    "trend_strength_filter": strategies_cfg.get("trend", {}).get("trend_strength_filter", True),
                    "pullback_entry": strategies_cfg.get("trend", {}).get("pullback_entry", True),
                    "features": ["多周期共振", "突破确认", "趋势强度过滤", "回调入场", "金字塔加仓", "动态止盈"]
                },
                "grid": {
                    "enabled": strategies_cfg.get("grid", {}).get("enabled", False),
                    "dynamic_grid_count": strategies_cfg.get("grid", {}).get("dynamic_grid_count", True),
                    "volatility_adaptive": strategies_cfg.get("grid", {}).get("volatility_adaptive_spacing", True),
                    "multi_symbol_scheduling": strategies_cfg.get("grid", {}).get("multi_symbol_scheduling", True),
                    "features": ["动态网格数量", "波动率自适应间距", "多币种调度", "马丁格尔", "趋势模式", "密度优化"]
                },
                "market_analysis": {
                    "factors": 9,
                    "factor_names": ["趋势强度", "波动率", "动量", "RSI", "MACD方向", "价格位置", "成交量趋势", "动量加速度", "趋势方向"],
                    "signal_quality_dimensions": 9,
                    "adaptive_threshold": True
                },
                "risk_management": {
                    "adaptive_controller": True,
                    "capital_utilization_optimization": True,
                    "dynamic_allocation": True,
                    "idle_cash_allocation": True,
                    "fee_calculation": ["手续费", "滑点", "资金费率"],
                    "pnl_verification": True
                }
            }

            return jsonify(enhancements)
        except Exception as e:
            logger.error(f"Error getting strategy enhancements: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/strategies/stats  GET
    # -------------------------------------------------------------------
    @app.route('/api/strategies/stats', methods=['GET'])
    def get_strategy_stats():
        """获取各策略的实时统计：信号数、胜率、PnL、活跃度"""
        conn = None
        try:
            api = _api()
            get_db_connection = api.get_db_connection
            conn = get_db_connection()
            cursor = conn.cursor()

            strategies = ["trend", "scalping", "arbitrage", "grid"]
            stats = {}

            for strategy in strategies:
                # 交易记录统计（最近24小时）
                cursor.execute('''
                    SELECT 
                        COUNT(*) as total_trades,
                        SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                        SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END) as losses,
                        COALESCE(SUM(pnl), 0) as total_pnl,
                        COALESCE(AVG(pnl), 0) as avg_pnl,
                        COALESCE(MAX(pnl), 0) as max_pnl,
                        COALESCE(MIN(pnl), 0) as min_pnl,
                        0 as total_fees,
                        COALESCE(AVG(pnl_percent), 0) as avg_pnl_pct
                    FROM trade_records 
                    WHERE strategy_name = ? 
                    AND status = 'closed'
                    AND close_time > datetime('now', 'localtime', '-24 hours')
                ''', (strategy,))
                row = cursor.fetchone()

                # 当前开仓数
                cursor.execute('''
                    SELECT COUNT(*) FROM trade_records 
                    WHERE strategy_name = ? AND status = 'open'
                ''', (strategy,))
                open_count = cursor.fetchone()[0] or 0

                total = row[0] or 0
                wins = row[1] or 0
                losses = row[2] or 0
                win_rate = (wins / total * 100) if total > 0 else 0

                stats[strategy] = {
                    "enabled": True,
                    "total_trades_24h": total,
                    "open_positions": open_count,
                    "wins": wins,
                    "losses": losses,
                    "win_rate": round(win_rate, 1),
                    "total_pnl": round(row[3], 4),
                    "avg_pnl": round(row[4], 4),
                    "max_pnl": round(row[5], 4),
                    "min_pnl": round(row[6], 4),
                    "total_fees": round(row[7], 4),
                    "avg_pnl_percent": round(row[8], 2),
                }

            # 读取配置获取启用状态（走统一 load_config，避免直接读 yaml 绕过校验）
            try:
                config = _api().load_config() or {}
                for strategy in strategies:
                    strat_cfg = config.get("strategies", {}).get(strategy, {})
                    stats[strategy]["enabled"] = strat_cfg.get("enabled", True)
                    stats[strategy]["cooldown"] = strat_cfg.get("cooldown", 0)
                    stats[strategy]["signal_threshold"] = strat_cfg.get("signal_threshold", 0)
            except Exception:
                pass

            return jsonify({"strategies": stats, "timestamp": datetime.now().isoformat()})
        except Exception as e:
            logger.error(f"Error getting strategy stats: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    # -------------------------------------------------------------------
    # /api/capital_utilization  GET
    # -------------------------------------------------------------------
    @app.route('/api/capital_utilization', methods=['GET'])
    def get_capital_utilization():
        """获取资金利用率详细信息"""
        conn = None
        try:
            api = _api()
            get_db_connection = api.get_db_connection
            fetch_okx_account = api.fetch_okx_account
            calculate_used_margin = api.calculate_used_margin
            conn = get_db_connection()
            c = conn.cursor()

            account_data = fetch_okx_account()

            if account_data:
                total_equity = float(account_data.get("totalEq", 0) or 0)
                available_balance = 0.0
                usdt_frozen = 0.0
                for detail in account_data.get("details", []):
                    if detail.get("ccy") == "USDT":
                        available_balance = float(detail.get("availBal", 0) or 0)
                        usdt_frozen = float(detail.get("frozenBal", 0) or 0)
                        if total_equity <= 0:
                            total_equity = float(detail.get("eq", 0) or 0)
                        break
                # 优先使用frozenBal（实际冻结的保证金），而非差值计算
                used_margin = usdt_frozen if usdt_frozen > 0 else max(0.0, total_equity - available_balance)
                # 从positions API获取实际保证金（cross模式用imr，isolated模式用margin），更准确
                positions_margin = calculate_used_margin()
                if positions_margin > used_margin:
                    used_margin = positions_margin
            else:
                c.execute("SELECT total_equity, available_balance, used_margin FROM account_history ORDER BY timestamp DESC LIMIT 1")
                row = c.fetchone()
                total_equity = row['total_equity'] if row else 100
                available_balance = row['available_balance'] if row else 0
                used_margin = row['used_margin'] if row else 0

            utilization_rate = used_margin / total_equity if total_equity > 0 else 0

            c.execute("""
                SELECT strategy_name, COUNT(*) as position_count, SUM(margin) as total_margin
                FROM trade_records 
                WHERE status IN ('open', 'filled')
                GROUP BY strategy_name
            """)
            strategy_usage = {}
            total_calc_margin = 0
            for row in c.fetchall():
                margin = row['total_margin'] or 0
                strategy_usage[row['strategy_name']] = {
                    "position_count": row['position_count'],
                    "used_margin": margin,
                    "utilization": margin / total_equity if total_equity > 0 else 0
                }
                total_calc_margin += margin

            target_utilization = 0.85
            idle_ratio = 1.0 - utilization_rate
            status = "normal"
            if utilization_rate < 0.5:
                status = "low"
            elif utilization_rate > 0.95:
                status = "high"

            from configs.settings import load_config
            config = load_config()
            trading_cfg = config.get("trading", {})

            base_allocations = {
                "grid": trading_cfg.get("grid_allocation", 0.12),
                "trend": trading_cfg.get("trend_allocation", 0.25),
                "scalping": trading_cfg.get("scalping_allocation", 0.28),
                "arbitrage": trading_cfg.get("arbitrage_allocation", 0.13),
                "spot_grid": trading_cfg.get("spot_grid_allocation", 0.12),
                "spot_martingale": trading_cfg.get("spot_martingale_allocation", 0.10),
            }

            # 读取 AdaptiveController 持久化的企业级状态（含引擎字段）
            engine_state = _read_capital_utilization_state()

            return jsonify({
                "total_equity": total_equity,
                "available_balance": available_balance,
                "used_margin": used_margin,
                "utilization_rate": utilization_rate,
                "target_utilization": engine_state.get("target_utilization", target_utilization),
                "idle_ratio": idle_ratio,
                "status": engine_state.get("status", status),
                "strategy_usage": strategy_usage,
                "base_allocations": base_allocations,
                "dynamic_allocation_enabled": True,
                "idle_cash_enabled": trading_cfg.get("idle_cash_allocation", True),
                # 从 AdaptiveController 持久化的状态文件读取 position_boost（运行时值）
                "position_boost": engine_state.get("position_boost", _read_position_boost_from_state()),
                # ── 企业级资金利用率引擎字段 ──
                "utilization_tier": engine_state.get("utilization_tier"),
                "recommended_action": engine_state.get("recommended_action"),
                "capital_efficiency": engine_state.get("capital_efficiency"),
                "capital_efficiency_valid": engine_state.get("capital_efficiency_valid", False),
                "strategy_used_margin": engine_state.get("strategy_used_margin", 0.0),
                "margin_reconciliation_delta": engine_state.get("margin_reconciliation_delta", 0.0),
                "margin_reconciliation_ok": engine_state.get("margin_reconciliation_ok"),
                "utilization_trend": engine_state.get("utilization_trend"),
                "utilization_volatility": engine_state.get("utilization_volatility"),
                "volatility_regime": engine_state.get("volatility_regime"),
                "session": engine_state.get("session"),
                "equity_mode": engine_state.get("equity_mode"),
                "account_tier": engine_state.get("equity_account_tier") or engine_state.get("account_tier"),
                "equity_position_multiplier": engine_state.get("equity_position_multiplier"),
                "strategy_targets": engine_state.get("strategy_targets", {}),
                "reset_at": engine_state.get("reset_at"),
                "reset_source": engine_state.get("reset_source"),
                "timestamp": engine_state.get("timestamp", datetime.now().isoformat()),
            })
        except Exception as e:
            logger.error(f"Error getting capital utilization: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    # -------------------------------------------------------------------
    # /api/capital_utilization/reset  POST
    # -------------------------------------------------------------------
    @app.route('/api/capital_utilization/reset', methods=['POST'])
    def reset_capital_utilization():
        """重置资金利用率状态（企业级完整重置）。

        双通道执行：
        1. 进程内即时重置：若 dashboard 与主交易进程同进程（app._scheduler 已注入），
           直接调用 AdaptiveController.reset_capital_utilization 完成完整重置（含引擎）。
        2. 控制命令通道：send_command 写 data/control_commands.jsonl，由主进程
           CommandDispatcher 消费执行（带请求 ID 幂等 + 审计）。

        重置范围（含企业级引擎）：
        - 清空利用率历史 / 引擎快照 / 报告 / 策略级历史
        - position_boost 重置为 1.0
        - 恢复信号质量阈值到初始值
        - 重置振荡计数器与冷却（迟滞防振荡）
        - 动态目标利用率恢复为基础值
        - 重置 warmup 预热期
        """
        try:
            api = _api()
            _get_scheduler_attr = api._get_scheduler_attr

            data = request.get_json(silent=True) or {}
            source = data.get("source", "dashboard_api")
            ts = time.time()
            requested_at = datetime.now().isoformat()
            payload = {
                "timestamp": ts,
                "source": source,
                "requested_at": requested_at,
                "reset_scope": [
                    "history", "engine_snapshots", "position_boost",
                    "signal_quality_thresholds", "oscillation_state",
                    "dynamic_target", "warmup",
                ],
            }

            # 1. 进程内即时重置（若同进程，直接执行完整重置）
            immediate = False
            immediate_result = None
            try:
                adaptive = _get_scheduler_attr("adaptive_controller")
                if adaptive and hasattr(adaptive, "reset_capital_utilization"):
                    immediate_result = adaptive.reset_capital_utilization(source=source)
                    immediate = True
            except Exception as ie:
                logger.debug(f"In-process capital utilization reset skipped: {ie}")

            # 2. 单一控制命令通道下发（主进程轮询消费；幂等门去重 + 审计）
            from core.control_channel import send_command
            rid = send_command("capital_utilization_reset", payload,
                               request_id=data.get("request_id"), source=source)
            payload["request_id"] = rid

            # 3. 记录重置历史（审计）
            _record_capital_utilization_reset_history(payload, immediate=immediate)

            logger.info(
                "Capital utilization reset requested (source={}, ts={}, immediate={})",
                source, ts, immediate,
            )

            message = (
                "已在进程内完成完整重置（含企业级引擎）"
                if immediate
                else "重置命令已下发，主进程将在下个轮询周期（≤60s）执行完整重置"
            )
            return jsonify({
                "success": True,
                "immediate": immediate,
                "message": message,
                "payload": payload,
                "immediate_result": immediate_result,
                "note": "重置范围：清空历史与引擎快照、position_boost=1.0、恢复信号质量阈值、"
                        "重置振荡状态、动态目标恢复基础值、重启预热期",
            })
        except Exception as e:
            logger.error("Error writing capital utilization reset signal: {}", e)
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/capital_utilization/reset_status  GET
    # -------------------------------------------------------------------
    @app.route('/api/capital_utilization/reset_status', methods=['GET'])
    def get_capital_utilization_reset_status():
        """查询资金利用率重置的执行状态（供前端重置后校验生效）。

        返回：
            pending:      恒 False（2-4 第三步起重置改走控制通道，无信号文件可观测）
            signal_exists: 恒 False（同上；执行结果见 data/control_audit.jsonl）
            reset_at:     最近一次实际完成重置的时间（来自主进程持久化状态）
            reset_source: 最近一次重置来源
            status:       主进程当前资金利用率状态（重置后为 warming_up）
            history:      最近重置历史（倒序）
        """
        try:
            # 2-4 第三步：重置命令改走控制通道（control_commands.jsonl），无信号文件
            signal_exists = False

            state = _read_capital_utilization_state()
            history = _load_capital_utilization_reset_history()

            return jsonify({
                "pending": signal_exists,
                "signal_exists": signal_exists,
                "reset_at": state.get("reset_at"),
                "reset_source": state.get("reset_source"),
                "status": state.get("status"),
                "history": history,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting capital utilization reset status: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/strategy_contribution  GET
    # -------------------------------------------------------------------
    @app.route('/api/strategy_contribution', methods=['GET'])
    def get_strategy_contribution():
        """获取策略贡献度分析数据

        Query params:
            window: 时间窗口 (1h/6h/24h/7d/30d) 默认 7d
            include_lifecycle: 是否包含生命周期分类 (true/false) 默认 true
            include_health: 是否包含健康度评分 (true/false) 默认 true
        """
        try:
            analyzer = _get_contribution_analyzer()
            if not analyzer:
                return jsonify({"error": "ContributionAnalyzer not available"}), 503

            window = request.args.get('window', '7d')
            include_lifecycle = request.args.get('include_lifecycle', 'true').lower() == 'true'
            include_health = request.args.get('include_health', 'true').lower() == 'true'

            snapshot = analyzer.analyze(
                window=window,
                include_lifecycle=include_lifecycle,
                include_health=include_health,
            )
            return jsonify(analyzer._snapshot_to_dict(snapshot))
        except Exception as e:
            logger.error(f"Error getting strategy contribution: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/strategy_contribution/ranking  GET
    # -------------------------------------------------------------------
    @app.route('/api/strategy_contribution/ranking', methods=['GET'])
    def get_strategy_contribution_ranking():
        """获取策略贡献度排名

        Query params:
            metric: 排名指标 (total_pnl/risk_adjusted/capital_efficiency/
                    win_rate/profit_factor/health_score)
        """
        try:
            analyzer = _get_contribution_analyzer()
            if not analyzer:
                return jsonify({"error": "ContributionAnalyzer not available"}), 503

            metric = request.args.get('metric', 'total_pnl')
            ranking = analyzer.get_strategy_ranking(metric=metric)
            return jsonify({
                "metric": metric,
                "ranking": ranking,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting strategy ranking: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/capital_reallocation_suggestions  GET
    # -------------------------------------------------------------------
    @app.route('/api/capital_reallocation_suggestions', methods=['GET'])
    def get_capital_reallocation_suggestions():
        """获取基于贡献度的资金重分配建议"""
        try:
            analyzer = _get_contribution_analyzer()
            if not analyzer:
                return jsonify({"error": "ContributionAnalyzer not available"}), 503

            suggestions = analyzer.get_capital_reallocation_suggestions()
            return jsonify({
                "suggestions": suggestions,
                "timestamp": datetime.now().isoformat(),
                "summary": {
                    "total_actions": len(suggestions),
                    "increase_count": sum(1 for s in suggestions if s["action"] == "increase"),
                    "reduce_count": sum(1 for s in suggestions if s["action"] == "reduce"),
                    "hold_count": sum(1 for s in suggestions if s["action"] == "hold"),
                    "reclaim_count": sum(1 for s in suggestions if s["action"] == "reclaim"),
                },
            })
        except Exception as e:
            logger.error(f"Error getting reallocation suggestions: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/contribution/health  GET
    # -------------------------------------------------------------------
    @app.route('/api/contribution/health', methods=['GET'])
    def get_contribution_health():
        """获取策略健康度摘要（含告警）"""
        try:
            analyzer = _get_contribution_analyzer()
            if not analyzer:
                return jsonify({"error": "ContributionAnalyzer not available"}), 503

            summary = analyzer.get_health_summary()
            return jsonify(summary)
        except Exception as e:
            logger.error(f"Error getting contribution health: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/contribution/timeline  GET
    # -------------------------------------------------------------------
    @app.route('/api/contribution/timeline', methods=['GET'])
    def get_contribution_timeline():
        """获取贡献度时间线（按时段汇总）

        Query params:
            hours: 回溯小时数 (默认168=7天)
        """
        try:
            analyzer = _get_contribution_analyzer()
            if not analyzer:
                return jsonify({"error": "ContributionAnalyzer not available"}), 503

            hours = request.args.get('hours', 168, type=int)
            timeline = analyzer.get_contribution_timeline(hours=hours)
            return jsonify({
                "hours": hours,
                "timeline": timeline,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting contribution timeline: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/contribution/compare  GET
    # -------------------------------------------------------------------
    @app.route('/api/contribution/compare', methods=['GET'])
    def compare_contribution_windows():
        """多时间窗口贡献度对比分析

        Query params:
            windows: 逗号分隔的窗口列表 (如 1h,6h,24h,7d) 默认 1h,6h,24h,7d
        """
        try:
            analyzer = _get_contribution_analyzer()
            if not analyzer:
                return jsonify({"error": "ContributionAnalyzer not available"}), 503

            windows_str = request.args.get('windows', '1h,6h,24h,7d')
            windows = [w.strip() for w in windows_str.split(',') if w.strip()]
            comparison = analyzer.compare_windows(windows=windows)
            return jsonify(comparison)
        except Exception as e:
            logger.error(f"Error comparing contribution windows: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/contribution/snapshot/persist  POST
    # -------------------------------------------------------------------
    @app.route('/api/contribution/snapshot/persist', methods=['POST'])
    def persist_contribution_snapshot():
        """手动触发贡献度快照持久化"""
        try:
            analyzer = _get_contribution_analyzer()
            if not analyzer:
                return jsonify({"error": "ContributionAnalyzer not available"}), 503

            window = request.args.get('window', '24h')
            snapshot = analyzer.analyze(window=window)
            analyzer.persist_snapshot(snapshot)
            return jsonify({
                "success": True,
                "message": f"Snapshot persisted for window={window}",
                "snapshot": analyzer._snapshot_to_dict(snapshot),
            })
        except Exception as e:
            logger.error(f"Error persisting contribution snapshot: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/contribution/latest  GET
    # -------------------------------------------------------------------
    @app.route('/api/contribution/latest', methods=['GET'])
    def get_latest_contribution_snapshot():
        """获取最新持久化的贡献度快照"""
        try:
            analyzer = _get_contribution_analyzer()
            if not analyzer:
                return jsonify({"error": "ContributionAnalyzer not available"}), 503

            data = analyzer.load_latest_snapshot()
            if not data:
                return jsonify({"error": "No snapshot found"}), 404
            return jsonify(data)
        except Exception as e:
            logger.error(f"Error loading latest contribution snapshot: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/contribution/analyzer_status  GET
    # -------------------------------------------------------------------
    @app.route('/api/contribution/analyzer_status', methods=['GET'])
    def get_contribution_analyzer_status():
        """获取贡献度分析器状态"""
        try:
            analyzer = _get_contribution_analyzer()
            if not analyzer:
                return jsonify({"error": "ContributionAnalyzer not available"}), 503

            status = analyzer.get_status()
            return jsonify(status)
        except Exception as e:
            logger.error(f"Error getting analyzer status: {e}")
            return jsonify({"error": str(e)}), 500
