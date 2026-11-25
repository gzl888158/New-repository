"""
Core dashboard data routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: overview, positions, positions/risk, trades, equity_curve, batch.
"""
import json
import os
import time
import threading
from datetime import datetime
from flask import jsonify, request
from loguru import logger


# /api/batch 缓存（5秒内复用上次结果）
# 模块级定义：dashboard_api._invalidate_trading_caches 需要从这里延迟导入并失效
_batch_cache = {"data": None, "timestamp": 0}
_batch_lock = threading.Lock()


# ═══════════════════════════════════════════════════════════════════════
# #371：持仓出口的敞口谓词
# 交易所答上了（state=ok 且 source=exchange）才允许把「positions 为空」读成
# 「确实清仓」；DB 兜底与取数异常都必须自报未核实——否则调用方只能靠空集猜，
# 而「敞口未知」被当成「敞口为零」正是 11-25 那次误判的来源。
# ═══════════════════════════════════════════════════════════════════════
POSITION_EXIT_STATES = ("ok", "degraded", "error")
POSITION_EXIT_SOURCES = ("exchange", "db", "none")


def _positions_envelope(positions, *, state, source, gaps=(), error="", **extra):
    if state not in POSITION_EXIT_STATES or source not in POSITION_EXIT_SOURCES:
        raise ValueError(f"非法持仓出口判据: state={state!r} source={source!r}")
    envelope = {
        "positions": positions,
        "state": state,
        "source": source,
        "gaps": list(gaps),
        "exposure_verified": state == "ok" and source == "exchange",
    }
    if error:
        envelope["error"] = error
    envelope.update(extra)
    return envelope


def _blindness_of(api, key, answered):
    """#377：把「交易所上次真的答上是什么时候」与「熔断还剩多久」写进 200 的 body。

    #371 让出口能诚实说「没读到」，但没说**瞎了多久**；一次超时会把全局熔断打开 60 s，
    期间所有只读敞口判据都返回 error——盲区时长不落地，调用方就只能把「这次读不到」
    当成「一直读不到」，或者反过来以为下一轮就能读到。
    返回 (age_or_None, gaps)：答上了 ⇒ 年龄 0（就是这一刻）；从没答过 ⇒ None ＋ gap。
    """
    if answered:
        return 0.0, []
    gaps = []
    getter = getattr(api, "okx_answer_age", None)
    age = getter(key) if callable(getter) else None
    if age is None:
        gaps.append("answer_age_unknown")
    remoter = getattr(api, "circuit_remaining_sec", None)
    remaining = remoter() if callable(remoter) else 0.0
    if remaining:
        gaps.append(f"circuit_open:{remaining:.1f}s")
    return age, gaps



_POSITION_HISTORY_SQL = '''
                    SELECT ph.symbol, ph.side, ph.quantity, ph.avg_cost, ph.mark_price,
                           ph.unrealized_pnl, ph.margin, ph.leverage, ph.timestamp
                    FROM position_history ph
                    INNER JOIN (
                        SELECT symbol, side, MAX(timestamp) as max_time
                        FROM position_history
                        WHERE timestamp > datetime('now', 'localtime', '-5 minutes')
                        GROUP BY symbol, side
                    ) latest ON ph.symbol = latest.symbol
                            AND ph.side = latest.side
                            AND ph.timestamp = latest.max_time
                    WHERE ph.quantity > 0
                '''


def _recent_position_history(conn):
    """交易所没答上时才查库里 5 分钟内的行（#371：兜底必须自称 degraded/db，不许冒充实时）。"""
    cursor = conn.cursor()
    cursor.execute(_POSITION_HISTORY_SQL)
    records = cursor.fetchall()
    cursor.close()
    return records


def _exchange_position_rows(positions_data):
    """OKX 持仓行 → 出口行（`stale=False`）。pos 是合约张数，前端数量用币数。"""
    rows = []
    for pos in positions_data or []:
        pos_qty = float(pos.get("pos", 0))
        if pos_qty == 0:
            continue

        avg_px = float(pos.get("avgPx", 0))
        mark_px = float(pos.get("markPx", 0))
        upl = float(pos.get("upl", 0))
        margin = float(pos.get("margin", 0))
        notional = float(pos.get("notionalUsd", 0) or 0)

        # 线性U本位：币数 = 名义价值 / 标记价，等价于 pos × ctVal。
        coin_qty = abs(notional) / mark_px if mark_px > 0 else abs(pos_qty)
        rows.append({
            "symbol": pos.get("instId", ""),
            "side": pos.get("posSide", ""),
            "quantity": round(coin_qty, 8),
            "avg_cost": avg_px,
            "mark_price": mark_px,
            "unrealized_pnl": upl,
            "margin": margin,
            "leverage": int(pos.get("lever", 1)),
            "pnl_percent": (upl / margin * 100) if margin > 0 else 0,
            "timestamp": datetime.now().isoformat(),
            "stale": False,
        })
    return rows


def _db_position_rows(records):
    """库里 5 分钟内的持仓行 → 出口行（`stale=True`，#371：兜底数据必须自称过期）。"""
    rows = []
    for pos in records:
        margin = float(pos['margin'] or 0)
        lever = float(pos['leverage'] or 1)
        mark = float(pos['mark_price'] or 0)
        unrealized = pos['unrealized_pnl']
        # position_history.quantity 是合约张数，转回币数（名义价值≈margin×杠杆）
        coin_qty = (margin * lever) / mark if mark > 0 else float(pos['quantity'] or 0)
        rows.append({
            "symbol": pos['symbol'],
            "side": pos['side'],
            "quantity": round(coin_qty, 8),
            "avg_cost": pos['avg_cost'],
            "mark_price": pos['mark_price'],
            "unrealized_pnl": unrealized,
            "margin": pos['margin'],
            "leverage": pos['leverage'],
            "pnl_percent": (unrealized / margin * 100) if margin > 0 else 0,
            "timestamp": pos['timestamp'],
            "stale": True,
        })
    return rows


def register_routes(app):
    """Register core dashboard data routes"""

    # Lazy accessors for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api


    # ═══════════════════════════════════════════════════════════════
    # 核心 Dashboard 数据 API
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/overview', methods=['GET'])
    def get_overview():
        """获取系统概览"""
        api = _api()
        conn = None
        try:
            # 从OKX API获取实时账户数据
            account_data = api.fetch_okx_account()

            if account_data:
                # 优先从 USDT 明细读取可用余额（account级别availEq常为空字符串）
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
                # 兜底：account级别
                if available_balance <= 0:
                    available_balance = float(account_data.get("availEq", 0) or 0)

                # 已用资金 = USDT冻结余额（更准确反映保证金占用）
                # 但cross模式下实际保证金占用不体现在frozenBal中，需要从positions API汇总
                used_margin = usdt_frozen if usdt_frozen > 0 else max(0.0, total_equity - available_balance)
                # 从positions API获取实际保证金（cross模式用imr，isolated模式用margin），更准确
                positions_margin = api.calculate_used_margin()
                if positions_margin > used_margin:
                    used_margin = positions_margin
                utilization_rate = used_margin / total_equity if total_equity > 0 else 0.0

                cfg = api.load_config()
                strategies_cfg = cfg.get("strategies", {})
                active_strategies = sum(1 for s in strategies_cfg.values() if s.get("enabled", True))
                if active_strategies == 0:
                    active_strategies = len(strategies_cfg) or 6

                overview = {
                    "timestamp": datetime.now().isoformat(),
                    "account": {
                        "total_equity": total_equity,
                        "data_available": True,
                        "available_balance": available_balance,
                        "used_margin": used_margin,
                        "unrealized_pnl": 0.0,
                        "utilization_rate": utilization_rate,
                        "target_utilization": 0.85
                    },
                    "trading": {
                        "total_trades": 0,
                        "winning_trades": 0,
                        "total_pnl": 0,
                        "open_positions": 0,
                        "strategies": active_strategies
                    },
                    "system": {
                        "status": "running",
                        "uptime": datetime.now().strftime("%H:%M:%S"),
                        **api.get_system_health_summary()
                    }
                }
            else:
                # 回退到数据库
                conn = api.get_db_connection()
                cursor = conn.cursor()
                cursor.execute('''
                    SELECT total_equity, available_balance, used_margin, unrealized_pnl, timestamp
                    FROM account_history
                    ORDER BY timestamp DESC LIMIT 1
                ''')
                account = cursor.fetchone()

                overview = {
                    "timestamp": account['timestamp'] if account and 'timestamp' in account.keys() else datetime.now().isoformat(),
                    "account": {
                        # #371：库里没有权益行时回 0 并自称 data_available=False，
                        # 旧代码在这里回的是一个写死的假权益。
                        "total_equity": (account['total_equity'] or 0) if account else 0,
                        "data_available": account is not None,
                        "available_balance": account['available_balance'] if account else 0,
                        "used_margin": account['used_margin'] if account else 0,
                        "unrealized_pnl": account['unrealized_pnl'] if account else 0,
                        "utilization_rate": (account['used_margin'] / account['total_equity']) if account and account.get('total_equity', 0) > 0 else 0,
                        "target_utilization": 0.85
                    },
                    "trading": {
                        "total_trades": 0,
                        "winning_trades": 0,
                        "total_pnl": 0,
                        "open_positions": 0,
                        "strategies": 4
                    },
                    "system": {
                        "status": "running",
                        "uptime": datetime.now().strftime("%H:%M:%S"),
                        **api.get_system_health_summary()
                    }
                }

            return jsonify(overview)
        except Exception as e:
            logger.error(f"Error getting overview: {e}")
            return jsonify({"error": str(e), "account": {}, "trading": {}})
        finally:
            if conn:
                conn.close()

    @app.route('/api/positions', methods=['GET'])
    def get_positions():
        """获取当前持仓"""
        api = _api()
        conn = None
        try:
            # 从OKX API获取实时持仓数据（#371：None=没读到，[]=交易所确认空仓）
            positions_data = api.fetch_okx_positions_checked()
            exchange_answered = positions_data is not None

            position_list = _exchange_position_rows(positions_data)

            # #371：交易所答上了（含合法空仓）就到此为止——绝不拿过期 DB 行去污染
            # 「已核实空仓」；只有没读到的时候才回退库里 5 分钟内的行，且必须自称未核实。
            gaps = []
            state, source = ("ok", "exchange") if exchange_answered else ("error", "none")
            answer_age, blind_gaps = _blindness_of(api, "positions", exchange_answered)
            gaps.extend(blind_gaps)
            if not exchange_answered:
                gaps.append("positions_unreadable")
                conn = api.get_db_connection()
                position_list = _db_position_rows(_recent_position_history(conn))
                if position_list:
                    state, source = "degraded", "db"
                    gaps.append("db_fallback:exchange_unreadable")

            return jsonify(_positions_envelope(
                position_list, state=state, source=source, gaps=gaps,
                last_answer_age_sec=answer_age))
        except Exception as e:
            logger.error(f"Error getting positions: {e}")
            return jsonify(_positions_envelope(
                [], state="error", source="none",
                gaps=[f"read_failed:{type(e).__name__}"], error=str(e)))
        finally:
            if conn:
                conn.close()

    @app.route('/api/positions/risk', methods=['GET'])
    def get_position_risk_scores():
        """获取持仓风险评分（0-100，越高越危险）"""
        api = _api()
        try:
            positions_data = api.fetch_okx_positions_checked()
            exchange_answered = positions_data is not None
            account = api.fetch_okx_account()
            # #371：读不到账户不等于「权益等于 1」——那个假分母会把集中度算成 margin/1。
            total_equity = None
            if account and account.get("totalEq") not in (None, ""):
                try:
                    total_equity = float(account["totalEq"])
                except (TypeError, ValueError):
                    total_equity = None
            equity_known = total_equity is not None

            risk_list = []
            for pos in positions_data or []:
                pos_qty = float(pos.get("pos", 0))
                if pos_qty == 0:
                    continue

                symbol = pos.get("instId", "")
                mark_px = float(pos.get("markPx", 0))
                liq_px = float(pos.get("liqPx", 0)) if pos.get("liqPx") else 0
                margin = float(pos.get("margin", 0))
                upl = float(pos.get("upl", 0))
                pos_side = pos.get("posSide", "long")

                # 1. 清算距离评分 (0-40分)：距离越近分越高
                if liq_px > 0 and mark_px > 0:
                    liq_dist = abs(mark_px - liq_px) / mark_px
                    if liq_dist < 0.03:
                        liq_score = 40
                    elif liq_dist < 0.05:
                        liq_score = 30
                    elif liq_dist < 0.08:
                        liq_score = 20
                    elif liq_dist < 0.12:
                        liq_score = 10
                    else:
                        liq_score = 0
                else:
                    liq_score = 0
                    liq_dist = 0

                # 2. 仓位集中度评分 (0-30分)：单品种保证金/总权益
                concentration = margin / total_equity if equity_known and total_equity > 0 else 0
                if concentration > 0.25:
                    conc_score = 30
                elif concentration > 0.15:
                    conc_score = 20
                elif concentration > 0.10:
                    conc_score = 10
                else:
                    conc_score = 0

                # 3. 浮亏评分 (0-20分)
                if margin > 0:
                    pnl_pct = (upl / margin) * 100
                    if pnl_pct < -15:
                        pnl_score = 20
                    elif pnl_pct < -8:
                        pnl_score = 15
                    elif pnl_pct < -3:
                        pnl_score = 8
                    elif pnl_pct < 0:
                        pnl_score = 3
                    else:
                        pnl_score = 0
                else:
                    pnl_score = 0
                    pnl_pct = 0

                # 4. 杠杆评分 (0-10分)
                lever = int(pos.get("lever", 1))
                if lever >= 15:
                    lev_score = 10
                elif lever >= 10:
                    lev_score = 6
                elif lever >= 5:
                    lev_score = 3
                else:
                    lev_score = 0

                total_score = liq_score + conc_score + pnl_score + lev_score

                # 风险等级
                if total_score >= 60:
                    level = "danger"
                elif total_score >= 35:
                    level = "warning"
                elif total_score >= 15:
                    level = "caution"
                else:
                    level = "safe"

                risk_list.append({
                    "symbol": symbol,
                    "side": pos_side,
                    "risk_score": total_score,
                    "risk_level": level,
                    "breakdown": {
                        "liquidation_distance": {"score": liq_score, "value": f"{liq_dist*100:.1f}%"},
                        "concentration": {"score": conc_score,
                                          "value": f"{concentration*100:.1f}%" if equity_known else "n/a"},
                        "pnl": {"score": pnl_score, "value": f"{pnl_pct:+.1f}%"},
                        "leverage": {"score": lev_score, "value": f"{lever}x"},
                    },
                    "mark_price": mark_px,
                    "liquidation_price": liq_px,
                    "margin": margin,
                    "unrealized_pnl": upl,
                })

            # 按风险评分降序排列
            risk_list.sort(key=lambda x: x["risk_score"], reverse=True)

            gaps = [] if exchange_answered else ["positions_unreadable"]
            if not equity_known:
                gaps.append("equity_unavailable")
            # #377：两个持仓出口用同一把尺报盲区（否则「按哪个字段读盲区」又变回口头约定）
            answer_age, blind_gaps = _blindness_of(api, "positions", exchange_answered)
            gaps.extend(blind_gaps)

            return jsonify(_positions_envelope(
                risk_list,
                state="ok" if exchange_answered else "error",
                source="exchange" if exchange_answered else "none",
                gaps=gaps,
                last_answer_age_sec=answer_age,
                total_equity=total_equity,
                equity_source="exchange" if equity_known else "unavailable",
                timestamp=datetime.now().isoformat()
            ))
        except Exception as e:
            logger.error(f"Error calculating risk scores: {e}")
            return jsonify(_positions_envelope(
                [], state="error", source="none",
                gaps=[f"read_failed:{type(e).__name__}"], error=str(e),
                total_equity=None, equity_source="unavailable"))

    @app.route('/api/trades', methods=['GET'])
    def get_trades():
        """获取交易记录"""
        api = _api()
        conn = None
        try:
            symbol = request.args.get('symbol', None)
            strategy = request.args.get('strategy', None)
            limit = request.args.get('limit', 100, type=int)

            conn = api.get_db_connection()
            cursor = conn.cursor()

            query = '''
                SELECT id, symbol, strategy_name, side, order_type, quantity,
                       price, filled_price, leverage, margin, pnl, pnl_percent,
                       status, create_time, close_time
                FROM trade_records
                WHERE 1=1
            '''
            params = []

            if symbol:
                query += ' AND symbol = ?'
                params.append(symbol)
            if strategy:
                query += ' AND strategy_name = ?'
                params.append(strategy)

            query += f' ORDER BY create_time DESC LIMIT {limit}'

            cursor.execute(query, params)
            trades = cursor.fetchall()

            trade_list = []
            for t in trades:
                trade_list.append({
                    "id": t['id'],
                    "symbol": t['symbol'],
                    "strategy_name": t['strategy_name'],
                    "side": t['side'],
                    "order_type": t['order_type'],
                    "quantity": t['quantity'],
                    "price": t['price'],
                    "filled_price": t['filled_price'],
                    "leverage": t['leverage'],
                    "margin": t['margin'],
                    "pnl": t['pnl'],
                    "pnl_percent": t['pnl_percent'],
                    "status": t['status'],
                    "create_time": t['create_time'],
                    "close_time": t['close_time']
                })

            return jsonify({"trades": trade_list})
        except Exception as e:
            logger.error(f"Error getting trades: {e}")
            return jsonify({"trades": []})
        finally:
            if conn:
                conn.close()

    @app.route('/api/equity_curve', methods=['GET'])
    def get_equity_curve():
        """获取权益曲线"""
        api = _api()
        conn = None
        try:
            limit = request.args.get('limit', 100, type=int)

            conn = api.get_db_connection()
            cursor = conn.cursor()

            cursor.execute(f'''
                SELECT timestamp, total_equity, available_balance, used_margin, unrealized_pnl
                FROM account_history
                ORDER BY timestamp DESC
                LIMIT {limit}
            ''')
            records = cursor.fetchall()

            equity_curve = []
            for r in reversed(records):
                equity_curve.append({
                    "timestamp": r['timestamp'],
                    "equity": r['total_equity'],
                    "available": r['available_balance'],
                    "margin": r['used_margin'],
                    "pnl": r['unrealized_pnl']
                })

            return jsonify({"equity_curve": equity_curve})
        except Exception as e:
            logger.error(f"Error getting equity curve: {e}")
            return jsonify({"equity_curve": []})
        finally:
            if conn:
                conn.close()


    @app.route('/api/batch', methods=['POST'])
    def batch_fetch():
        """批量获取Dashboard数据 - 减少请求次数，解决限流问题
        请求体: { "include": ["overview", "positions", "trades", ...] }
        """
        api = _api()
        import time as _time
        now_ts = _time.time()

        # 5秒缓存窗口：避免相同请求重复执行
        with _batch_lock:
            if _batch_cache["data"] is not None and now_ts - _batch_cache["timestamp"] < 5.0:
                return jsonify(_batch_cache["data"])

        conn = None
        try:
            data = request.get_json() or {}
            include = set(data.get("include", []))

            if not include:
                include = {
                    "overview", "positions", "trades", "orders", "signals",
                    "performance", "risk_events", "system_status", "risk_status",
                    "adaptive_factors", "equity_curve", "fill_quality",
                    "signal_quality", "ab_tests", "black_swan_status", "correlation_matrix",
                    "strategy_config"
                }

            result = {}
            conn = api.get_db_connection()

            if "overview" in include:
                try:
                    account_data = api.fetch_okx_account()
                    if account_data:
                        total_equity = 0.0
                        available_balance = 0.0
                        used_margin = 0.0
                        for detail in account_data.get("details", []):
                            if detail.get("ccy") == "USDT":
                                total_equity = float(detail.get("eq", 0))
                                available_balance = float(detail.get("availBal", 0))
                                used_margin = float(detail.get("frozenBal", 0))
                        result["overview"] = {
                            "timestamp": datetime.now().isoformat(),
                            "account": {
                                "total_equity": total_equity,
                                "available_balance": available_balance,
                                "used_margin": used_margin,
                                "unrealized_pnl": 0.0
                            },
                            "trading": {
                                "total_trades": 0,
                                "winning_trades": 0,
                                "total_pnl": 0,
                                "open_positions": 0,
                                "strategies": 4
                            },
                            "system": {"status": "running", "uptime": datetime.now().strftime("%H:%M:%S")}
                        }
                    else:
                        cursor = conn.cursor()
                        cursor.execute('''
                            SELECT total_equity, available_balance, used_margin, unrealized_pnl, timestamp
                            FROM account_history ORDER BY timestamp DESC LIMIT 1
                        ''')
                        account = cursor.fetchone()
                        result["overview"] = {
                            "timestamp": account['timestamp'] if account else datetime.now().isoformat(),
                            "account": {
                                "total_equity": account['total_equity'] if account else 0,
                                "available_balance": account['available_balance'] if account else 0,
                                "used_margin": account['used_margin'] if account else 0,
                                "unrealized_pnl": account['unrealized_pnl'] if account else 0
                            },
                            "trading": {"total_trades": 0, "winning_trades": 0, "total_pnl": 0, "open_positions": 0, "strategies": 4},
                            "system": {"status": "running", "uptime": datetime.now().strftime("%H:%M:%S")}
                        }
                except Exception as e:
                    result["overview"] = {"error": str(e)}

            if "positions" in include:
                try:
                    positions_data = api.fetch_okx_positions()
                    position_list = []
                    for pos in positions_data:
                        pos_qty = float(pos.get("pos", 0))
                        if pos_qty == 0:
                            continue
                        pos_side = pos.get("posSide", "")
                        avg_px = float(pos.get("avgPx", 0))
                        upl = float(pos.get("upl", 0))
                        margin = float(pos.get("margin", 0))
                        lever = int(pos.get("lever", 1))
                        pnl_percent = (upl / margin * 100) if margin > 0 else 0
                        position_list.append({
                            "symbol": pos.get("instId", ""),
                            "side": pos_side,
                            "quantity": abs(pos_qty),
                            "avg_cost": avg_px,
                            "mark_price": float(pos.get("markPx", 0)),
                            "unrealized_pnl": upl,
                            "margin": margin,
                            "leverage": lever,
                            "pnl_percent": pnl_percent,
                            "timestamp": datetime.now().isoformat()
                        })
                    result["positions"] = {"positions": position_list}
                except Exception as e:
                    result["positions"] = {"positions": [], "error": str(e)}

            if "trades" in include:
                try:
                    cursor = conn.cursor()
                    cursor.execute('''
                        SELECT id, symbol, strategy_name, side, order_type, quantity,
                               price, filled_price, leverage, margin, pnl, pnl_percent,
                               status, create_time, close_time
                        FROM trade_records ORDER BY create_time DESC LIMIT 50
                    ''')
                    trades = [dict(r) for r in cursor.fetchall()]
                    result["trades"] = {"trades": trades}
                except Exception as e:
                    result["trades"] = {"trades": [], "error": str(e)}

            if "risk_status" in include:
                try:
                    risk_status_path = "./data/risk_status.json"
                    real_time_status = None
                    if os.path.exists(risk_status_path):
                        try:
                            import json as _json
                            with open(risk_status_path, "r", encoding="utf-8") as f:
                                real_time_status = _json.load(f)
                            last_update_str = real_time_status.get("last_update", "")
                            if last_update_str:
                                from datetime import datetime as dt
                                last_dt = dt.fromisoformat(last_update_str)
                                age = (dt.now() - last_dt).total_seconds()
                                real_time_status["status_age_seconds"] = age
                                real_time_status["process_running"] = age < 30
                        except Exception:
                            real_time_status = None

                    if real_time_status and real_time_status.get("process_running"):
                        current_equity = real_time_status.get("current_equity", 0)
                        peak_equity = real_time_status.get("peak_equity", current_equity)
                        effective_peak = real_time_status.get("effective_peak", peak_equity)
                        drawdown = (effective_peak - current_equity) / effective_peak if effective_peak > 0 else 0
                        result["risk_status"] = {
                            "source": "realtime",
                            "current_equity": current_equity,
                            "peak_equity": peak_equity,
                            "drawdown": drawdown,
                            "drawdown_pct": drawdown * 100,
                            "max_drawdown": real_time_status.get("max_drawdown", 0.25),
                            "max_drawdown_pct": real_time_status.get("max_drawdown", 0.25) * 100,
                            "is_paused": real_time_status.get("is_paused", False),
                            "daily_pnl": real_time_status.get("daily_pnl", 0),
                            "daily_pnl_pct": real_time_status.get("daily_pnl_pct", 0),
                            "process_running": True
                        }
                    else:
                        cursor = conn.cursor()
                        cursor.execute("SELECT MAX(total_equity) as peak FROM account_history")
                        peak_row = cursor.fetchone()
                        peak_equity = peak_row['peak'] if peak_row and peak_row['peak'] else 0
                        cursor.execute("SELECT total_equity, timestamp FROM account_history ORDER BY timestamp DESC LIMIT 1")
                        current_row = cursor.fetchone()
                        current_equity = current_row['total_equity'] if current_row else 0
                        drawdown = (peak_equity - current_equity) / peak_equity if peak_equity > 0 else 0
                        max_drawdown = api.config.get("trading", {}).get("max_drawdown", 0.25) if api.config else 0.25
                        result["risk_status"] = {
                            "source": "database",
                            "current_equity": current_equity,
                            "peak_equity": peak_equity,
                            "drawdown": drawdown,
                            "drawdown_pct": drawdown * 100,
                            "max_drawdown": max_drawdown,
                            "max_drawdown_pct": max_drawdown * 100,
                            "is_paused": drawdown >= max_drawdown,
                            "daily_pnl": 0,
                            "daily_pnl_pct": 0,
                            "process_running": False
                        }
                except Exception as e:
                    result["risk_status"] = {"error": str(e)}

            if "black_swan_status" in include:
                try:
                    from configs.settings import load_config
                    swan_cfg = load_config().get("risk", {}).get("black_swan", {})
                    result["black_swan_status"] = {
                        "enabled": swan_cfg.get("enabled", True),
                        "monitor_symbols": swan_cfg.get("monitor_symbols", []),
                        "flash_crash_threshold_pct": swan_cfg.get("btc_flash_crash_pct", 0.03),
                        "volatility_threshold_pct": swan_cfg.get("btc_volatility_spike_pct", 0.05),
                        "circuit_breaker_threshold_pct": swan_cfg.get("market_circuit_breaker_pct", 0.08),
                        "emergency_full_close_pct": swan_cfg.get("emergency_full_close_pct", 0.12),
                        "check_interval_seconds": swan_cfg.get("check_interval_seconds", 10),
                        "is_circuit_broken": False,
                        "recent_events": [],
                    }
                except Exception as e:
                    result["black_swan_status"] = {"error": str(e)}

            if "correlation_matrix" in include:
                try:
                    from configs.settings import load_config
                    corr_cfg = load_config().get("risk", {}).get("correlation", {})
                    cursor = conn.cursor()
                    cursor.execute("SELECT DISTINCT symbol FROM trade_records WHERE status = 'closed' ORDER BY symbol LIMIT 10")
                    symbols = [row[0] for row in cursor.fetchall()]

                    if len(symbols) < 2:
                        result["correlation_matrix"] = {
                            "symbols": symbols, "matrix": [], "positions": [],
                            "threshold": corr_cfg.get("threshold", 0.7),
                            "hedge_suggestions": [],
                            "message": "需要至少2个有交易记录的币种"
                        }
                    else:
                        symbol_returns = {}
                        for symbol in symbols:
                            cursor.execute("""
                                SELECT pnl / COALESCE(NULLIF(filled_price, 0), price, 1) as return_pct
                                FROM trade_records
                                WHERE symbol = ? AND status = 'closed'
                                  AND COALESCE(NULLIF(filled_price, 0), price, 0) > 0
                                ORDER BY create_time DESC LIMIT 30
                            """, (symbol,))
                            rets = [row[0] for row in cursor.fetchall() if row[0] is not None]
                            if len(rets) >= 5:
                                symbol_returns[symbol] = rets

                        valid_symbols = list(symbol_returns.keys())
                        n = len(valid_symbols)
                        matrix = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]

                        import numpy as np
                        for i in range(n):
                            for j in range(i + 1, n):
                                rets_i = symbol_returns[valid_symbols[i]]
                                rets_j = symbol_returns[valid_symbols[j]]
                                min_len = min(len(rets_i), len(rets_j))
                                if min_len >= 5:
                                    try:
                                        corr = float(np.corrcoef(rets_i[:min_len], rets_j[:min_len])[0, 1])
                                        if np.isnan(corr): corr = 0.0
                                    except Exception:
                                        corr = 0.0
                                    matrix[i][j] = round(corr, 4)
                                    matrix[j][i] = round(corr, 4)

                        cursor.execute("""
                            SELECT symbol, side, COUNT(*) as trade_count,
                                   SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END) as open_positions,
                                   SUM(pnl) as total_pnl
                            FROM trade_records WHERE status IN ('closed', 'open')
                            GROUP BY symbol, side ORDER BY symbol
                        """)
                        positions = [dict(r) for r in cursor.fetchall()]

                        result["correlation_matrix"] = {
                            "symbols": valid_symbols,
                            "matrix": matrix,
                            "positions": positions,
                            "threshold": corr_cfg.get("threshold", 0.7),
                            "hedge_suggestions": [],
                            "lookback_bars": corr_cfg.get("lookback_bars", 60),
                            "kline_bar": corr_cfg.get("kline_bar", "1H"),
                        }
                except Exception as e:
                    result["correlation_matrix"] = {"error": str(e), "symbols": [], "matrix": []}

            if "orders" in include:
                try:
                    rest_url = api.config.get("okx", {}).get("rest_url", "https://www.okx.com")
                    proxy = api.config.get("okx", {}).get("proxy")
                    path = "/api/v5/trade/orders-pending"
                    headers = api.get_okx_headers("GET", path + "?instType=SWAP")
                    import requests
                    session = requests.Session()
                    if proxy:
                        session.proxies = {"http": proxy, "https": proxy}
                    response = session.get(f"{rest_url}{path}?instType=SWAP", headers=headers, timeout=(3, 8))
                    data = response.json() if response is not None else None
                    orders = []
                    if isinstance(data, dict) and data.get("code") == "0":
                        for order in data["data"]:
                            orders.append({
                                "order_id": order.get("ordId", ""),
                                "symbol": order.get("instId", ""),
                                "side": order.get("side", ""),
                                "posSide": order.get("posSide", ""),
                                "order_type": order.get("ordType", ""),
                                "price": float(order.get("px", 0)),
                                "quantity": float(order.get("sz", 0)),
                                "filled_qty": float(order.get("fillSz", 0)),
                                "state": order.get("state", ""),
                                "create_time": order.get("cTime", ""),
                                "strategy": order.get("tag", "")
                            })
                    result["orders"] = {"orders": orders}
                except Exception as e:
                    result["orders"] = {"orders": [], "error": str(e)}

            if "signals" in include:
                try:
                    cursor = conn.cursor()
                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='trading_signals'")
                    if cursor.fetchone():
                        cursor.execute('''
                            SELECT timestamp, strategy, symbol, side, price, quantity,
                                   confidence, status, executed
                            FROM trading_signals
                            ORDER BY timestamp DESC LIMIT 50
                        ''')
                        signals = []
                        for s in cursor.fetchall():
                            signals.append({
                                "timestamp": s['timestamp'],
                                "strategy": s['strategy'],
                                "symbol": s['symbol'],
                                "side": s['side'],
                                "price": float(s['price']) if s['price'] else 0,
                                "quantity": float(s['quantity']) if s['quantity'] else 0,
                                "confidence": float(s['confidence']) if s['confidence'] else 0,
                                "status": s['status'],
                                "executed": bool(s['executed'])
                            })
                        result["signals"] = {"signals": signals}
                    else:
                        result["signals"] = {"signals": []}
                except Exception as e:
                    result["signals"] = {"signals": [], "error": str(e)}

            if "performance" in include:
                try:
                    perf_list = []
                    for p in api._get_strategy_performance_rows(conn):
                        perf_list.append({
                            "strategy_name": p['strategy_name'],
                            "symbol": p['symbol'],
                            "total_trades": p['total_trades'],
                            "winning_trades": p['winning_trades'],
                            "losing_trades": p['losing_trades'],
                            "total_pnl": p['total_pnl'],
                            "max_drawdown": p['max_drawdown'],
                            "win_rate": p['win_rate'],
                            "profit_factor": p['profit_factor'],
                            "last_update": p['last_update']
                        })
                    result["performance"] = {"performance": perf_list}
                except Exception as e:
                    result["performance"] = {"performance": [], "error": str(e)}

            if "risk_events" in include:
                try:
                    cursor = conn.cursor()
                    cursor.execute('''
                        SELECT id, event_type, severity, message, symbol, timestamp
                        FROM risk_events
                        ORDER BY timestamp DESC LIMIT 50
                    ''')
                    events = []
                    for e_row in cursor.fetchall():
                        events.append({
                            "id": e_row['id'],
                            "type": e_row['event_type'],
                            "severity": e_row['severity'],
                            "message": e_row['message'],
                            "symbol": e_row['symbol'],
                            "timestamp": e_row['timestamp']
                        })
                    result["risk_events"] = {"events": events}
                except Exception as e:
                    result["risk_events"] = {"events": [], "error": str(e)}

            if "system_status" in include:
                try:
                    import subprocess
                    proc_result = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq python.exe'],
                                                capture_output=True, text=True,
                                                encoding="utf-8", errors="replace")
                    running_processes = len([l for l in proc_result.stdout.split('\n') if 'python.exe' in l])
                    cursor = conn.cursor()
                    cursor.execute('''
                        SELECT MAX(timestamp) as last_update FROM account_history
                    ''')
                    last_update_row = cursor.fetchone()
                    ws_connected = False
                    last_update = None
                    if last_update_row and last_update_row['last_update']:
                        last_update = last_update_row['last_update']
                        try:
                            last_time = datetime.fromisoformat(last_update.replace('Z', '+00:00'))
                            time_diff = (datetime.now() - last_time.replace(tzinfo=None)).total_seconds()
                            ws_connected = time_diff < 60
                        except Exception:
                            pass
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
                    result["system_status"] = {
                        "status": "running" if running_processes > 0 else "stopped",
                        "trading_process": running_processes > 1,
                        "dashboard_process": True,
                        "ws_connected": ws_connected,
                        "last_update": last_update,
                        "redis": monitor_status.get("redis", {}),
                        "api_latency_ms": monitor_status.get("api_latency_ms", -1),
                        "api_latency_avg_ms": monitor_status.get("api_latency_avg_ms", 0),
                        "cpu": monitor_status.get("cpu", {}),
                        "memory": monitor_status.get("memory", {}),
                        "uptime": monitor_status.get("uptime", 0)
                    }
                except Exception as e:
                    result["system_status"] = {"status": "unknown", "error": str(e)}

            if "adaptive_factors" in include:
                try:
                    cursor = conn.cursor()
                    initial_capital = api.config.get("trading", {}).get("total_capital", 100) if api.config else 100
                    compound_reinvest = api.config.get("trading", {}).get("compound_reinvest_ratio", 0.5) if api.config else 0.5
                    cursor.execute("SELECT total_equity FROM account_history ORDER BY timestamp DESC LIMIT 1")
                    row = cursor.fetchone()
                    current_equity = row['total_equity'] if row else initial_capital
                    cursor.execute("SELECT MAX(total_equity) as peak FROM account_history")
                    peak_row = cursor.fetchone()
                    peak_equity = peak_row['peak'] if peak_row and peak_row['peak'] else current_equity
                    growth = current_equity / initial_capital if initial_capital > 0 else 1.0
                    compound_factor = max(0.5, min(3.0, growth ** compound_reinvest))
                    drawdown = (peak_equity - current_equity) / peak_equity if peak_equity > 0 else 0
                    drawdown_factor = max(0.3, 1 - drawdown * 3)
                    cursor.execute("SELECT pnl FROM trade_records WHERE status='closed' AND pnl != 0")
                    pnl_rows = cursor.fetchall()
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
                    cursor.execute('''
                        SELECT strategy_name, COUNT(*) as total,
                               SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                               SUM(pnl) as total_pnl
                        FROM trade_records
                        WHERE status='closed' AND pnl != 0
                        GROUP BY strategy_name
                    ''')
                    strategy_stats = {}
                    for r in cursor.fetchall():
                        strategy_stats[r['strategy_name']] = {
                            "total": r['total'],
                            "wins": r['wins'],
                            "win_rate": r['wins'] / r['total'] if r['total'] > 0 else 0,
                            "total_pnl": r['total_pnl']
                        }
                    base_allocations = {
                        "grid": api.config.get("trading", {}).get("grid_allocation", 0.30) if api.config else 0.30,
                        "trend": api.config.get("trading", {}).get("trend_allocation", 0.35) if api.config else 0.35,
                        "scalping": api.config.get("trading", {}).get("scalping_allocation", 0.20) if api.config else 0.20,
                        "arbitrage": api.config.get("trading", {}).get("arbitrage_allocation", 0.15) if api.config else 0.15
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
                    result["adaptive_factors"] = {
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
                    }
                except Exception as e:
                    result["adaptive_factors"] = {"error": str(e)}

            if "strategy_config" in include:
                try:
                    from configs.settings import load_config
                    cfg = load_config()
                    strategies_cfg = cfg.get("strategies", {})
                    trading_cfg = cfg.get("trading", {})
                    
                    strategy_config = {}
                    strategy_names = {
                        "grid": {"label": "网格策略", "icon": "🔲", "color": "#3b82f6"},
                        "trend": {"label": "趋势策略", "icon": "📈", "color": "#8b5cf6"},
                        "scalping": {"label": "剥头皮策略", "icon": "⚡", "color": "#f59e0b"},
                        "arbitrage": {"label": "套利策略", "icon": "🔄", "color": "#10b981"}
                    }
                    
                    for key, info in strategy_names.items():
                        strat_cfg = strategies_cfg.get(key, {})
                        base_alloc = trading_cfg.get(f"{key}_allocation", 0)
                        current_alloc = result.get("adaptive_factors", {}).get("allocations", {}).get(key, base_alloc)
                        stats = result.get("adaptive_factors", {}).get("strategy_stats", {}).get(key, {})
                        
                        strategy_config[key] = {
                            "name": key,
                            "label": info["label"],
                            "icon": info["icon"],
                            "color": info["color"],
                            "enabled": strat_cfg.get("enabled", False),
                            "status": "running" if strat_cfg.get("enabled", False) else "disabled",
                            "base_allocation": base_alloc,
                            "current_allocation": current_alloc,
                            "total_trades": stats.get("total", 0),
                            "winning_trades": stats.get("wins", 0),
                            "win_rate": stats.get("win_rate", 0),
                            "total_pnl": stats.get("total_pnl", 0),
                            "config": {k: v for k, v in strat_cfg.items() if k != "enabled"}
                        }
                    
                    result["strategy_config"] = strategy_config
                except Exception as e:
                    result["strategy_config"] = {"error": str(e)}

            if "equity_curve" in include:
                try:
                    cursor = conn.cursor()
                    cursor.execute('''
                        SELECT timestamp, total_equity, available_balance, used_margin, unrealized_pnl
                        FROM account_history
                        ORDER BY timestamp DESC
                        LIMIT 100
                    ''')
                    records = cursor.fetchall()
                    equity_curve = []
                    for r in reversed(records):
                        equity_curve.append({
                            "timestamp": r['timestamp'],
                            "equity": r['total_equity'],
                            "available": r['available_balance'],
                            "margin": r['used_margin'],
                            "pnl": r['unrealized_pnl']
                        })
                    result["equity_curve"] = {"equity_curve": equity_curve}
                except Exception as e:
                    result["equity_curve"] = {"equity_curve": [], "error": str(e)}

            if "grid_details" in include:
                try:
                    cursor = conn.cursor()
                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='grid_status'")
                    if cursor.fetchone():
                        cursor.execute('''
                            SELECT symbol, grid_count, grid_spacing, current_price,
                                   upper_price, lower_price, filled_count, total_pnl
                            FROM grid_status
                            WHERE timestamp > datetime('now', 'localtime', '-1 hour')
                            ORDER BY timestamp DESC
                        ''')
                        grids = []
                        for g in cursor.fetchall():
                            grids.append({
                                "symbol": g['symbol'],
                                "grid_count": g['grid_count'],
                                "grid_spacing": float(g['grid_spacing']) if g['grid_spacing'] else 0,
                                "current_price": float(g['current_price']) if g['current_price'] else 0,
                                "upper_price": float(g['upper_price']) if g['upper_price'] else 0,
                                "lower_price": float(g['lower_price']) if g['lower_price'] else 0,
                                "filled_count": g['filled_count'],
                                "total_pnl": float(g['total_pnl']) if g['total_pnl'] else 0
                            })
                        result["grid_details"] = {"grids": grids}
                    else:
                        result["grid_details"] = {"grids": []}
                except Exception as e:
                    result["grid_details"] = {"grids": [], "error": str(e)}

            if "capital_utilization" in include:
                try:
                    util_data = api._compute_capital_utilization(conn)
                    result["capital_utilization"] = util_data
                except Exception as e:
                    result["capital_utilization"] = {"error": str(e)}

            result["last_update"] = datetime.now().isoformat()

            # 写入缓存
            with _batch_lock:
                _batch_cache["data"] = result
                _batch_cache["timestamp"] = _time.time()

            return jsonify(result)
        except Exception as e:
            logger.error(f"Error in batch fetch: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()
