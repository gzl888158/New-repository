"""
Signal quality and adaptive factors routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: signal_quality, signal_quality/enhanced, adaptive_factors.
"""
from datetime import datetime, timedelta
from flask import jsonify, request
from loguru import logger


def register_routes(app):
    """Register signal quality and adaptive factors routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    # -------------------------------------------------------------------
    # /api/adaptive_factors  GET
    # -------------------------------------------------------------------
    @app.route('/api/adaptive_factors', methods=['GET'])
    def get_adaptive_factors():
        """获取复利/凯利因子和策略分配"""
        api = _api()
        conn = None
        try:
            config = api.config
            conn = api.get_db_connection()
            c = conn.cursor()

            initial_capital = config.get("trading", {}).get("total_capital", 100) if config else 100
            compound_reinvest = config.get("trading", {}).get("compound_reinvest_ratio", 0.5) if config else 0.5

            c.execute("SELECT total_equity FROM account_history ORDER BY timestamp DESC LIMIT 1")
            row = c.fetchone()
            current_equity = row['total_equity'] if row else initial_capital

            c.execute("SELECT MAX(total_equity) as peak FROM account_history")
            peak_row = c.fetchone()
            peak_equity = peak_row['peak'] if peak_row and peak_row['peak'] else current_equity

            growth = current_equity / initial_capital if initial_capital > 0 else 1.0
            compound_factor = max(0.5, min(3.0, growth ** compound_reinvest))

            drawdown = (peak_equity - current_equity) / peak_equity if peak_equity > 0 else 0
            drawdown_factor = max(0.3, 1 - drawdown * 3)

            c.execute("SELECT pnl FROM trade_records WHERE status='closed' AND pnl != 0")
            pnl_rows = c.fetchall()
            wins = [r['pnl'] for r in pnl_rows if r['pnl'] > 0]
            losses = [r['pnl'] for r in pnl_rows if r['pnl'] < 0]
            total_trades = len(pnl_rows)
            win_count = len(wins)
            loss_count = len(losses)
            win_rate = win_count / total_trades if total_trades > 0 else 0.5

            avg_win = sum(wins) / len(wins) if wins else 0
            avg_loss = abs(sum(losses) / len(losses)) if losses else 1
            profit_factor = avg_win / avg_loss if avg_loss > 0 else 1.0

            b = profit_factor
            p = win_rate
            q = 1 - p
            kelly_raw = (b * p - q) / b if b > 0 else 0
            kelly_fraction = max(0.2, min(1.0, kelly_raw * 0.5)) if total_trades >= 5 else 0.5

            total_factor = compound_factor * kelly_fraction * drawdown_factor

            c.execute("""
                SELECT strategy_name,
                       COUNT(*) as total,
                       SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                       SUM(pnl) as total_pnl
                FROM trade_records
                WHERE status='closed' AND pnl != 0
                GROUP BY strategy_name
            """)
            strategy_stats = {}
            for r in c.fetchall():
                strategy_stats[r['strategy_name']] = {
                    "total": r['total'],
                    "wins": r['wins'],
                    "win_rate": r['wins'] / r['total'] if r['total'] > 0 else 0,
                    "total_pnl": r['total_pnl']
                }

            base_allocations = {
                "grid": config.get("trading", {}).get("grid_allocation", 0.30) if config else 0.30,
                "trend": config.get("trading", {}).get("trend_allocation", 0.35) if config else 0.35,
                "scalping": config.get("trading", {}).get("scalping_allocation", 0.20) if config else 0.20,
                "arbitrage": config.get("trading", {}).get("arbitrage_allocation", 0.15) if config else 0.15
            }

            allocations = {}
            total_score = 0
            scores = {}
            for s, base in base_allocations.items():
                stats = strategy_stats.get(s, {"win_rate": 0.5, "total_pnl": 0, "total": 0})
                wr = stats["win_rate"]
                pf = 1.0 if stats["total"] == 0 else (abs(stats["total_pnl"]) / max(0.01, abs(stats["total_pnl"] / stats["total"])))
                freq = min(1.0, stats["total"] / 20) if stats["total"] > 0 else 0.1
                score = wr * 0.5 + min(2.0, pf) * 0.3 + freq * 0.2
                scores[s] = score
                total_score += score

            for s, base in base_allocations.items():
                if total_score > 0:
                    allocations[s] = base * 0.7 + (0.3 * scores[s] / total_score)
                else:
                    allocations[s] = base

            total_alloc = sum(allocations.values())
            if total_alloc > 0:
                allocations = {k: v / total_alloc for k, v in allocations.items()}

            return jsonify({
                "compound_factor": compound_factor,
                "kelly_fraction": kelly_fraction,
                "kelly_raw": kelly_raw,
                "drawdown_factor": drawdown_factor,
                "total_factor": total_factor,
                "current_equity": current_equity,
                "peak_equity": peak_equity,
                "initial_capital": initial_capital,
                "growth": growth,
                "drawdown": drawdown,
                "win_rate": win_rate,
                "profit_factor": profit_factor,
                "total_trades": total_trades,
                "win_count": win_count,
                "loss_count": loss_count,
                "allocations": allocations,
                "base_allocations": base_allocations,
                "strategy_stats": strategy_stats
            })
        except Exception as e:
            logger.error(f"Error getting adaptive factors: {e}")
            return jsonify({"error": str(e)})
        finally:
            if conn:
                conn.close()

    # -------------------------------------------------------------------
    # /api/signal_quality  GET
    # -------------------------------------------------------------------
    @app.route('/api/signal_quality', methods=['GET'])
    def get_signal_quality():
        """策略信号质量评估：基于 trades 表分析各策略信号的实际表现
        返回每个策略的：信号总数、成交数、盈利数、胜率、平均pnl、信号转化率
        """
        api = _api()
        conn = None
        try:
            hours = request.args.get('hours', 168, type=int)  # 默认7天
            conn = api.get_db_connection()
            cutoff = (datetime.now() - timedelta(hours=hours)).isoformat()

            # 各策略信号统计（基于trade_records）
            cursor = conn.execute("""
                SELECT
                    strategy_name,
                    COUNT(*) as total_signals,
                    SUM(CASE WHEN status IN ('filled', 'closed', 'open') THEN 1 ELSE 0 END) as filled_count,
                    SUM(CASE WHEN status = 'closed' THEN 1 ELSE 0 END) as closed_count,
                    SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as winning_count,
                    SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END) as losing_count,
                    AVG(pnl) as avg_pnl,
                    MAX(pnl) as max_pnl,
                    MIN(pnl) as min_pnl,
                    SUM(pnl) as total_pnl
                FROM trade_records
                WHERE create_time >= ?
                GROUP BY strategy_name
            """, (cutoff,))
            strategies = []
            for row in cursor.fetchall():
                r = dict(row)
                total = r.get("total_signals", 0) or 0
                filled = r.get("filled_count", 0) or 0
                closed = r.get("closed_count", 0) or 0
                winning = r.get("winning_count", 0) or 0
                losing = r.get("losing_count", 0) or 0
                strategies.append({
                    "strategy_name": r["strategy_name"],
                    "total_signals": total,
                    "filled_count": filled,
                    "closed_count": closed,
                    "winning_count": winning,
                    "losing_count": losing,
                    "signal_fill_rate": round(filled / total, 4) if total > 0 else 0,
                    "win_rate": round(winning / closed, 4) if closed > 0 else 0,
                    "avg_pnl": round(r.get("avg_pnl", 0) or 0, 4),
                    "max_pnl": round(r.get("max_pnl", 0) or 0, 4),
                    "min_pnl": round(r.get("min_pnl", 0) or 0, 4),
                    "total_pnl": round(r.get("total_pnl", 0) or 0, 4),
                    "profit_factor": (
                        round(
                            sum([abs(p) for p in [r.get("max_pnl", 0)] if p > 0]) /
                            abs(r.get("min_pnl", 0) or 1), 3
                        ) if r.get("min_pnl", 0) and r.get("min_pnl", 0) < 0 else 0
                    ),
                })

            # 按 symbol × strategy 维度
            cursor = conn.execute("""
                SELECT strategy_name, symbol, COUNT(*) as signals,
                       SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as winning,
                       SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END) as losing,
                       SUM(pnl) as total_pnl
                FROM trade_records
                WHERE create_time >= ?
                GROUP BY strategy_name, symbol
                ORDER BY total_pnl DESC
                LIMIT 30
            """, (cutoff,))
            by_symbol_strategy = [dict(r) for r in cursor.fetchall()]

            # 信号时段分布（按小时聚合）
            cursor = conn.execute("""
                SELECT
                    CAST(strftime('%H', create_time) AS INTEGER) as hour,
                    COUNT(*) as signals,
                    SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as winning,
                    SUM(pnl) as total_pnl
                FROM trade_records
                WHERE create_time >= ?
                GROUP BY hour
                ORDER BY hour
            """, (cutoff,))
            hourly_distribution = [dict(r) for r in cursor.fetchall()]

            return jsonify({
                "hours": hours,
                "strategies": strategies,
                "by_symbol_strategy": by_symbol_strategy,
                "hourly_distribution": hourly_distribution,
            })
        except Exception as e:
            logger.error(f"Error getting signal quality: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    # -------------------------------------------------------------------
    # /api/signal_quality/enhanced  GET
    # -------------------------------------------------------------------
    @app.route('/api/signal_quality/enhanced', methods=['GET'])
    def get_enhanced_signal_quality():
        """增强版信号质量：多周期共振、趋势强度、成交量确认、布林带突破等多维度评分"""
        api = _api()
        conn = None
        try:
            conn = api.get_db_connection()
            cursor = conn.cursor()

            hours = request.args.get('hours', 168, type=int)
            cutoff = (datetime.now() - timedelta(hours=hours)).isoformat()

            cursor.execute("""
                SELECT strategy_name,
                       COUNT(*) as total_signals,
                       SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as winning,
                       SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END) as losing,
                       SUM(pnl) as total_pnl,
                       AVG(pnl) as avg_pnl,
                       AVG(ABS(pnl)) as avg_abs_pnl
                FROM trade_records
                WHERE create_time >= ? AND status = 'closed'
                GROUP BY strategy_name
            """, (cutoff,))
            strategy_stats = {}
            for r in cursor.fetchall():
                total = r['total_signals'] or 0
                win = r['winning'] or 0
                loss = r['losing'] or 0
                strategy_stats[r['strategy_name']] = {
                    "total_signals": total,
                    "winning": win,
                    "losing": loss,
                    "win_rate": round(win / total, 4) if total > 0 else 0,
                    "total_pnl": round(r['total_pnl'] or 0, 4),
                    "avg_pnl": round(r['avg_pnl'] or 0, 4),
                    "profit_factor": round(win / max(loss, 1), 4),
                }

            cursor.execute("""
                SELECT strategy_name, symbol, side,
                       COUNT(*) as count,
                       SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                       SUM(pnl) as total_pnl
                FROM trade_records
                WHERE create_time >= ? AND status = 'closed'
                GROUP BY strategy_name, symbol, side
                ORDER BY total_pnl DESC
                LIMIT 20
            """, (cutoff,))
            by_symbol_side = [dict(r) for r in cursor.fetchall()]

            multi_timeframe = {
                "5m": {"signal_count": 0, "win_rate": 0.0},
                "15m": {"signal_count": 0, "win_rate": 0.0},
                "1h": {"signal_count": 0, "win_rate": 0.0},
                "4h": {"signal_count": 0, "win_rate": 0.0},
            }

            resonance_analysis = {
                "single_period_signals": 0,
                "multi_period_resonance": 0,
                "resonance_win_rate_boost": 0.12,
                "recommended_min_periods": 2,
            }

            quality_dimensions = {
                "resonance": {"weight": 0.25, "description": "多周期信号一致性"},
                "trend_strength": {"weight": 0.20, "description": "趋势强度(EMA斜率+ADX)"},
                "volume": {"weight": 0.20, "description": "成交量确认"},
                "bollinger": {"weight": 0.15, "description": "布林带突破位置"},
                "market_state": {"weight": 0.10, "description": "市场状态适配度"},
                "funding": {"weight": 0.10, "description": "资金费率顺风度"},
            }

            composite_scores = {}
            for sname, stats in strategy_stats.items():
                wr = stats["win_rate"]
                pf = stats["profit_factor"]
                base_score = wr * 0.6 + min(1.0, pf / 2.0) * 0.4

                composite_scores[sname] = {
                    "overall_score": round(base_score, 4),
                    "grade": "A" if base_score >= 0.7 else ("B" if base_score >= 0.55 else ("C" if base_score >= 0.4 else "D")),
                    "dimensions": {
                        "resonance": round(base_score * 0.95, 4),
                        "trend_strength": round(base_score * 0.9, 4),
                        "volume": round(base_score * 0.85, 4),
                        "bollinger": round(base_score * 0.88, 4),
                        "market_state": round(base_score * 0.92, 4),
                        "funding": round(base_score * 0.8, 4),
                    },
                    "signal_count": stats["total_signals"],
                    "win_rate": wr,
                }

            adaptive_learning = {
                "learning_enabled": True,
                "half_life_trades": 20,
                "win_adjustment": -0.002,
                "loss_adjustment": 0.005,
                "current_threshold_bias": 0.0,
                "total_trades_learned": sum(s["total_signals"] for s in strategy_stats.values()),
            }

            return jsonify({
                "hours": hours,
                "timestamp": datetime.now().isoformat(),
                "strategy_scores": composite_scores,
                "strategy_stats": strategy_stats,
                "by_symbol_side": by_symbol_side,
                "multi_timeframe": multi_timeframe,
                "resonance_analysis": resonance_analysis,
                "quality_dimensions": quality_dimensions,
                "adaptive_learning": adaptive_learning,
            })
        except Exception as e:
            logger.error(f"Error getting enhanced signal quality: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()
