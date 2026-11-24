"""
Operational data and action routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: stale_order/stats, stale_order/list, stale_order/paused_directions,
stale_order/reset_pause, data_cleanup/stats, data_cleanup/trigger,
epoch-baseline, epoch-baseline/reset, epoch-baseline/archive,
position/close, strategy/toggle, grid/reset_coin.
"""
import json
import os
from datetime import datetime
from flask import jsonify, request
from loguru import logger
import yaml

from kernel.algo_order_scope import own_algos


def register_routes(app):
    """Register operational data and action routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    # -------------------------------------------------------------------
    # Module-level helpers (used only by routes in this module)
    # -------------------------------------------------------------------
    def _get_stale_order_manager():
        """获取StaleOrderManager实例（从scheduler引用）"""
        try:
            scheduler = getattr(app, '_scheduler', None)
            if scheduler and hasattr(scheduler, 'stale_order_manager'):
                return scheduler.stale_order_manager
        except Exception:
            pass
        return None

    def _get_data_cleaner():
        """获取DataCleaner实例（从scheduler引用）"""
        try:
            scheduler = getattr(app, '_scheduler', None)
            if scheduler and hasattr(scheduler, 'data_cleaner'):
                return scheduler.data_cleaner
        except Exception:
            pass
        return None

    # -------------------------------------------------------------------
    # /api/stale_order/stats  GET
    # -------------------------------------------------------------------
    @app.route('/api/stale_order/stats', methods=['GET'])
    def get_stale_order_stats():
        """获取挂单时效统计"""
        try:
            mgr = _get_stale_order_manager()
            if not mgr:
                return jsonify({"error": "StaleOrderManager not available (trading system not running)"}), 503
            return jsonify(mgr.get_stats())
        except Exception as e:
            logger.error(f"Error getting stale order stats: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/stale_order/list  GET
    # -------------------------------------------------------------------
    @app.route('/api/stale_order/list', methods=['GET'])
    def get_stale_order_list():
        """获取当前超时挂单列表"""
        try:
            mgr = _get_stale_order_manager()
            if not mgr:
                return jsonify({"error": "StaleOrderManager not available"}), 503
            orders = mgr.get_stale_orders()
            return jsonify({
                "count": len(orders),
                "stale_orders": orders,
            })
        except Exception as e:
            logger.error(f"Error getting stale order list: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/stale_order/paused_directions  GET
    # -------------------------------------------------------------------
    @app.route('/api/stale_order/paused_directions', methods=['GET'])
    def get_paused_directions():
        """获取被暂停的交易方向"""
        try:
            mgr = _get_stale_order_manager()
            if not mgr:
                return jsonify({"error": "StaleOrderManager not available"}), 503
            stats = mgr.get_stats()
            return jsonify({
                "paused_directions": stats.get("direction_paused", {}),
            })
        except Exception as e:
            logger.error(f"Error getting paused directions: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/stale_order/reset_pause  POST
    # -------------------------------------------------------------------
    @app.route('/api/stale_order/reset_pause', methods=['POST'])
    def reset_stale_order_pause():
        """手动重置某方向的暂停状态"""
        try:
            mgr = _get_stale_order_manager()
            if not mgr:
                return jsonify({"error": "StaleOrderManager not available"}), 503
            data = request.get_json() or {}
            symbol = data.get("symbol", "")
            side = data.get("side", "")
            pos_side = data.get("pos_side", "")
            if not symbol or not side or not pos_side:
                return jsonify({"error": "symbol, side, pos_side required"}), 400
            mgr.reset_direction_pause(symbol, side, pos_side)
            return jsonify({
                "success": True,
                "message": f"Direction pause reset: {symbol} {side} {pos_side}"
            })
        except Exception as e:
            logger.error(f"Error resetting stale order pause: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/data_cleanup/stats  GET
    # -------------------------------------------------------------------
    @app.route('/api/data_cleanup/stats', methods=['GET'])
    def get_cleanup_stats():
        """获取数据清理统计"""
        try:
            cleaner = _get_data_cleaner()
            if not cleaner:
                return jsonify({"error": "DataCleaner not available (trading system not running)"}), 503
            return jsonify(cleaner.get_stats())
        except Exception as e:
            logger.error(f"Error getting cleanup stats: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/data_cleanup/trigger  POST
    # -------------------------------------------------------------------
    @app.route('/api/data_cleanup/trigger', methods=['POST'])
    def trigger_cleanup():
        """手动触发全量清理"""
        try:
            cleaner = _get_data_cleaner()
            if not cleaner:
                return jsonify({"error": "DataCleaner not available"}), 503
            data = request.get_json() or {}
            cleanup_type = data.get("type", "full")
            if cleanup_type == "memory":
                stats = cleaner.trigger_memory_cleanup()
            else:
                stats = cleaner.trigger_full_cleanup()
            return jsonify({"success": True, "stats": stats})
        except Exception as e:
            logger.error(f"Error triggering cleanup: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/epoch-baseline  GET
    # -------------------------------------------------------------------
    @app.route('/api/epoch-baseline', methods=['GET'])
    def get_epoch_baseline_info():
        """获取分析 epoch 基线信息：基线时间 + pre-epoch 交易数 + 归档表 pnl。"""
        try:
            api = _api()
            storage = api._get_sqlite_storage()
            if not storage:
                return jsonify({"error": "storage not available"}), 503
            import json as _json
            from sqlalchemy import text as _sa_text
            with storage.get_connection() as conn:
                row = conn.execute(_sa_text(
                    "SELECT value FROM learning_state WHERE key = 'analysis_epoch_baseline'"
                )).fetchone()
            baseline = None
            if row:
                baseline = _json.loads(row[0]).get("baseline")
            pre_count = 0
            if baseline:
                from datetime import datetime as _dt
                pre_count = storage.get_pre_epoch_trade_count(_dt.fromisoformat(baseline))
            archived_pnl = storage.get_archived_trades_pnl() if hasattr(storage, 'get_archived_trades_pnl') else 0.0
            return jsonify({
                "baseline": baseline,
                "pre_epoch_count": pre_count,
                "archived_pnl": round(archived_pnl, 4),
            })
        except Exception as e:
            logger.error(f"Error getting epoch baseline: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/epoch-baseline/reset  POST
    # -------------------------------------------------------------------
    @app.route('/api/epoch-baseline/reset', methods=['POST'])
    def reset_epoch_baseline():
        """重置分析 epoch 基线为当前时刻（用于标记新修复点）。"""
        try:
            api = _api()
            storage = api._get_sqlite_storage()
            if not storage:
                return jsonify({"error": "storage not available"}), 503
            import json as _json
            from sqlalchemy import text as _sa_text
            from datetime import datetime as _dt
            now = _dt.now()
            with storage.get_connection() as conn:
                conn.execute(_sa_text(
                    "INSERT OR REPLACE INTO learning_state (key, value, updated_at) "
                    "VALUES (:key, :value, :updated_at)"
                ), {
                    "key": "analysis_epoch_baseline",
                    "value": _json.dumps({"baseline": now.isoformat()}),
                    "updated_at": now.isoformat(),
                })
                conn.commit()
            logger.info(f"Epoch baseline reset to {now.isoformat()} via API")
            return jsonify({"success": True, "baseline": now.isoformat()})
        except Exception as e:
            logger.error(f"Error resetting epoch baseline: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/epoch-baseline/archive  POST
    # -------------------------------------------------------------------
    @app.route('/api/epoch-baseline/archive', methods=['POST'])
    def trigger_epoch_archive():
        """手动触发 pre-epoch 旧数据归档到 trades_archive 冷表。"""
        try:
            api = _api()
            storage = api._get_sqlite_storage()
            if not storage:
                return jsonify({"error": "storage not available"}), 503
            import json as _json
            from sqlalchemy import text as _sa_text
            with storage.get_connection() as conn:
                row = conn.execute(_sa_text(
                    "SELECT value FROM learning_state WHERE key = 'analysis_epoch_baseline'"
                )).fetchone()
            if not row:
                return jsonify({"error": "epoch baseline not set"}), 400
            baseline_str = _json.loads(row[0]).get("baseline")
            if not baseline_str:
                return jsonify({"error": "epoch baseline invalid"}), 400
            from datetime import datetime as _dt
            result = storage.archive_pre_epoch_trades(_dt.fromisoformat(baseline_str))
            return jsonify({"success": True, "result": result})
        except Exception as e:
            logger.error(f"Error triggering epoch archive: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/position/close  POST
    # -------------------------------------------------------------------
    @app.route('/api/position/close', methods=['POST'])
    def close_position():
        """平仓单个持仓"""
        try:
            api = _api()
            data = request.get_json(silent=True) or {}
            symbol = data.get("symbol") or data.get("instId")
            pos_side = data.get("pos_side", "net")
            if not symbol:
                return jsonify({"error": "missing symbol param"}), 400

            from core.okx_client import OKXClient
            from configs.settings import load_config
            # 优先复用交易引擎注入的 okx_client；仅在引擎未就绪时回退自建实例
            client = api._get_scheduler_attr("okx_client")
            if client is None:
                client = OKXClient(load_config())
            result = client.close_position(symbol, pos_side)
            # Best-effort intervention history (defined in intervention_routes module)
            try:
                from dashboard.intervention_routes import register_routes as _ir
                # _append_intervention_history is local to intervention_routes.register_routes
                # so we cannot call it directly; skip silently
            except Exception:
                pass
            if result and result.get("success"):
                api._invalidate_trading_caches()
                # P0-手动平仓清理链：撤销交易所端该 symbol 的 **本系统** algo 单（止损/止盈/计划委托）
                # 避免平仓后 algo 单仍挂着，触发时尝试平仓不存在的仓位 → 51169 错误
                # 按 pos_side 过滤：双向持仓模式下只撤被平方向的 algo 单，保留另一方向止损
                # 归属边界（#76）：用户手动挂的条件单不在本系统前缀里，一律不撤
                try:
                    for algo_type in ("conditional", "oco", "trigger", "move_order_stop"):
                        algos = own_algos(client.get_algo_orders(symbol=symbol, ord_type=algo_type),
                                          prefix=getattr(client, "_cl_ord_id_prefix", ""))
                        for algo in algos:
                            algo_id = algo.get("algoId", "")
                            algo_pos_side = (algo.get("posSide", "") or "").lower()
                            if not algo_id:
                                continue
                            # 净仓模式 pos_side="net" 撤全部；双向模式仅撤匹配 pos_side 的 algo 单
                            if pos_side != "net" and algo_pos_side and algo_pos_side != pos_side:
                                continue
                            client.cancel_algo_order(symbol, algo_id)
                            logger.info(f"Manual close: cancelled algo {algo_type} {symbol} {algo_id} (pos_side={algo_pos_side})")
                except Exception as algo_err:
                    logger.warning(f"Manual close: cancel algo failed for {symbol}: {algo_err}")
                # P-数据质量：手动平仓成功后立即关闭本地 open 记录，避免沉沦为 ghost_close 假数据
                try:
                    api._get_sqlite_storage().close_open_record(symbol, exit_reason="manual_close")
                except Exception as _mark_err:
                    logger.warning(f"close_position: mark local closed failed for {symbol}: {_mark_err}")
                return jsonify({
                    "success": True,
                    "message": f"平仓请求已发送: {symbol} {pos_side}",
                    "okx_result": result,
                    "symbol": symbol,
                })
            err = (result or {}).get("error", "平仓失败")
            logger.error("Close position failed for {} {}: {}", symbol, pos_side, err)
            return jsonify({"success": False, "error": err, "symbol": symbol})
        except Exception as e:
            logger.error("Close position error: {}", e)
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/strategy/toggle  POST
    # -------------------------------------------------------------------
    @app.route('/api/strategy/toggle', methods=['POST'])
    def toggle_strategy():
        try:
            api = _api()
            data = request.get_json()
            strategy = data.get("strategy")
            enabled = data.get("enabled", False)
            if not strategy:
                return jsonify({"error": "missing 策略 param"}), 400
            config = api.config
            if "strategies" not in config:
                config["strategies"] = {}
            if strategy not in config["strategies"]:
                config["strategies"][strategy] = {}
            config["strategies"][strategy]["enabled"] = enabled
            # 写主 W4（#308）：路径走权威定位、落盘走原子门，且 yaml 参数原样保留
            from configs import settings as _settings
            from utils.atomic_writer import atomic_write_yaml
            config_path = _settings.config_yaml_path()
            with open(config_path, "r", encoding="utf-8") as f:
                raw = yaml.safe_load(f)
            if "strategies" not in raw:
                raw["strategies"] = {}
            if strategy not in raw["strategies"]:
                raw["strategies"][strategy] = {}
            raw["strategies"][strategy]["enabled"] = enabled
            if not atomic_write_yaml(config_path, raw, allow_unicode=True,
                                     default_flow_style=False):
                logger.error("Strategy {} toggle not persisted (atomic write failed)", strategy)
                return jsonify({"success": False, "error": "config.yaml write failed",
                                "strategy": strategy, "enabled": enabled}), 500
            logger.info("Strategy {} toggled to enabled={}", strategy, enabled)
            return jsonify({"success": True, "strategy": strategy, "enabled": enabled})
        except Exception as e:
            logger.error("Error toggling strategy: {}", e)
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/grid/reset_coin  POST
    # -------------------------------------------------------------------
    @app.route('/api/grid/reset_coin', methods=['POST'])
    def reset_coin_grid_state_api():
        """重置单币种网格状态（含撤销该币种残留 SL/TP 条件单，不影响其他币种）。

        双通道执行（同 reset_capital_utilization 范式）：
        1. 进程内即时重置：若 app._scheduler 已注入，直接调用 grid_strategy.reset_coin_grid_state。
        2. 控制命令通道：send_command 写 data/control_commands.jsonl，由主进程
           CommandDispatcher 消费（≤60s 生效，带请求 ID 幂等 + 审计）。
        """
        try:
            api = _api()
            _get_scheduler_attr = api._get_scheduler_attr

            symbol = ((request.get_json(silent=True) or {}).get("symbol") or "").strip()
            if not symbol:
                return jsonify({"error": "symbol required (e.g. ETH-USDT-SWAP)"}), 400
            grid = _get_scheduler_attr("grid_strategy")
            if grid and hasattr(grid, "reset_coin_grid_state"):
                result = grid.reset_coin_grid_state(symbol)
                logger.warning(f"Grid state reset in-process via dashboard: {symbol}")
                return jsonify({"success": True, "mode": "in_process", "symbol": symbol, "result": result})
            from core.control_channel import send_command
            rid = send_command("grid_reset", {"symbol": symbol}, source="dashboard_api")
            logger.info(f"Grid reset command sent for {symbol} (request_id={rid})")
            return jsonify({"success": True, "mode": "channel", "symbol": symbol, "request_id": rid,
                            "message": "Reset command sent; consumed by trading process (<=60s)"})
        except Exception as e:
            logger.error(f"Error resetting coin grid state: {e}")
            return jsonify({"error": str(e)}), 500
