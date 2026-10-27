"""
ML decision engine routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: model status, versions, predictions, drift detection, training, feedback, rollback.
"""
from flask import jsonify, request
from loguru import logger
from datetime import datetime
import importlib.util


def _detect_ml_libs():
    """检测可用的ML库（用于状态展示，仅返回已安装的库）"""
    return {
        name: True
        for name in ("sklearn", "xgboost", "lightgbm", "scipy", "torch")
        if importlib.util.find_spec(name) is not None
    }


def register_routes(app):
    """Register ML decision engine routes"""

    def _get_ml_decision_engine():
        """获取MLDecisionEngine实例（从scheduler引用）"""
        try:
            scheduler = getattr(app, '_scheduler', None)
            if scheduler and hasattr(scheduler, 'ml_decision_engine'):
                return scheduler.ml_decision_engine
        except Exception:
            pass
        return None

    # ═══════════════════════════════════════════════════════
    # 机器学习决策引擎 API 端点
    # ═══════════════════════════════════════════════════════

    @app.route('/api/ml/status', methods=['GET'])
    def get_ml_status():
        """获取ML决策引擎综合状态（模型版本、在线学习、漂移、健康度）"""
        try:
            ml = _get_ml_decision_engine()
            if not ml:
                return jsonify({"error": "MLDecisionEngine not available (trading system not running)"}), 503

            # 在线学习状态
            drift_status = ml.online_trainer.get_drift_status()

            # 模型版本
            active_v = ml.model_registry.get_active_model(ml._model_id)
            version_history = ml.model_registry.get_version_history(ml._model_id)

            # 健康监控
            degraded, degradation = ml.health_monitor.check_quality_degradation()

            return jsonify({
                "model_id": ml._model_id,
                "enabled": ml._enabled,
                "fitted": ml.model_ensemble.is_fitted(),
                "active_version": active_v,
                "total_versions": len(version_history),
                "prediction_count": ml._prediction_counter,
                "online_trainer": drift_status,
                "health": {
                    "quality_degraded": degraded,
                    "degradation_pct": round(degradation * 100, 2) if degradation else 0,
                },
                "ml_libs": _detect_ml_libs(),
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting ML status: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/ml/versions', methods=['GET'])
    def get_ml_versions():
        """获取ML模型版本历史"""
        try:
            ml = _get_ml_decision_engine()
            if not ml:
                return jsonify({"error": "MLDecisionEngine not available"}), 503

            versions = ml.model_registry.get_version_history(ml._model_id)
            active_v = ml.model_registry.get_active_model(ml._model_id)

            return jsonify({
                "model_id": ml._model_id,
                "active_version": active_v,
                "versions": versions,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting ML versions: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/ml/predictions', methods=['GET'])
    def get_ml_predictions():
        """获取ML预测历史

        Query params:
            limit:  返回条数（默认50，最大200）
        """
        try:
            ml = _get_ml_decision_engine()
            if not ml:
                return jsonify({"error": "MLDecisionEngine not available"}), 503

            limit = min(int(request.args.get("limit", 50)), 200)
            history = list(ml._prediction_history)[-limit:]

            # 统计
            directions = {"buy": 0, "sell": 0, "hold": 0}
            confidences = []
            for p in history:
                d = p.get("direction", "hold")
                directions[d] = directions.get(d, 0) + 1
                confidences.append(p.get("confidence", 0))
            avg_confidence = round(sum(confidences) / max(len(confidences), 1), 4)

            return jsonify({
                "model_id": ml._model_id,
                "total_predictions": ml._prediction_counter,
                "history_size": len(history),
                "direction_distribution": directions,
                "avg_confidence": avg_confidence,
                "predictions": list(history)[-20:],  # 只返回最近20条详情
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting ML predictions: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/ml/drift', methods=['GET'])
    def get_ml_drift():
        """获取ML特征漂移状态"""
        try:
            ml = _get_ml_decision_engine()
            if not ml:
                return jsonify({"error": "MLDecisionEngine not available"}), 503

            drift_status = ml.online_trainer.get_drift_status()
            degraded, degradation = ml.health_monitor.check_quality_degradation()

            return jsonify({
                "model_id": ml._model_id,
                "drift": drift_status,
                "quality_degraded": degraded,
                "degradation_pct": round(degradation * 100, 2) if degradation else 0,
                "last_retrain_seconds_ago": drift_status.get("last_retrain_ago", 0),
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting ML drift: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/ml/features', methods=['GET'])
    def get_ml_features():
        """获取ML特征工程信息（特征列表、重要性、统计）"""
        try:
            ml = _get_ml_decision_engine()
            if not ml:
                return jsonify({"error": "MLDecisionEngine not available"}), 503

            fp = ml.feature_pipeline
            feature_names = fp.get_feature_names()
            importance = ml.model_ensemble.get_feature_importance() if ml.model_ensemble.is_fitted() else {}
            feature_stats = {}
            for name in feature_names:
                stats = fp._feature_stats.get(name, {})
                feature_stats[name] = {
                    "mean": stats.get("mean", 0),
                    "std": stats.get("std", 0),
                    "nan_rate": stats.get("nan_rate", 0),
                    "is_valid": stats.get("is_valid", True),
                }

            return jsonify({
                "model_id": ml._model_id,
                "n_features": len(feature_names),
                "n_valid": sum(1 for s in feature_stats.values() if s["is_valid"]),
                "is_fitted": fp.is_fitted(),
                "feature_names": feature_names,
                "importance": {k: round(v, 6) for k, v in sorted(importance.items(), key=lambda x: -x[1])[:20]},
                "feature_stats": feature_stats,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting ML features: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/ml/train', methods=['POST'])
    def trigger_ml_training():
        """手动触发ML模型重训练

        JSON body:
            {"labels": [-1, 0, 1, ...], "symbol": "BTC-USDT-SWAP"}
        注：labels由客户端提供或从交易日志提取，body中需包含labels数组
        """
        try:
            ml = _get_ml_decision_engine()
            if not ml:
                return jsonify({"error": "MLDecisionEngine not available"}), 503

            data = request.get_json(silent=True) or {}
            labels = data.get("labels", [])
            symbol = data.get("symbol", "")

            if not labels:
                return jsonify({"error": "Missing 'labels' array in request body"}), 400

            # 需要原始数据来训练 — 从历史缓存中获取
            raw_data = data.get("raw_data", [])
            if len(raw_data) < 20:
                return jsonify({
                    "error": "Insufficient raw_data (need >= 20 samples)",
                    "provided": len(raw_data),
                }), 400

            ret = ml.train(raw_data, labels, symbol=symbol)
            ml.model_registry.persist(ml._model_id)

            return jsonify({
                "success": True,
                "model_id": ret.model_id,
                "version": ret.version,
                "status": ret.status.value,
                "n_samples": ret.n_samples_trained,
                "training_duration_seconds": ret.training_duration_seconds,
                "feature_importance": {k: round(v, 4) for k, v in list(ret.feature_importance.items())[:10]},
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error triggering ML training: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/ml/feedback', methods=['POST'])
    def submit_ml_feedback():
        """提交ML预测实际结果反馈（在线学习）

        JSON body:
            {
                "raw_data": {...},         # 原始行情数据
                "actual_label": 1,         # -1=sell, 0=hold, 1=buy
                "symbol": "BTC-USDT-SWAP"
            }
        """
        try:
            ml = _get_ml_decision_engine()
            if not ml:
                return jsonify({"error": "MLDecisionEngine not available"}), 503

            data = request.get_json(silent=True) or {}

            raw_data = data.get("raw_data", {})
            actual_label = data.get("actual_label")
            symbol = data.get("symbol", "")

            if actual_label is None:
                return jsonify({"error": "Missing 'actual_label' (-1=sell, 0=hold, 1=buy)"}), 400
            if not raw_data:
                return jsonify({"error": "Missing 'raw_data' object"}), 400

            ml.feed_result(raw_data, int(actual_label), symbol=symbol)

            return jsonify({
                "success": True,
                "buffer_size": ml.online_trainer.get_buffer_size(),
                "drift_status": ml.online_trainer.get_drift_status(),
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error submitting ML feedback: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/ml/rollback', methods=['POST'])
    def trigger_ml_rollback():
        """手动触发ML模型回滚到上一版本

        JSON body (可选):
            {"version": "3"}   # 指定版本号，不传则自动对比回滚
        """
        try:
            ml = _get_ml_decision_engine()
            if not ml:
                return jsonify({"error": "MLDecisionEngine not available"}), 503

            data = request.get_json(silent=True) or {}
            target_version = data.get("version")

            if target_version:
                # 手动指定版本回滚
                versions = ml.model_registry.get_version_history(ml._model_id)
                target_exists = any(str(v["version"]) == str(target_version) for v in versions)
                if not target_exists:
                    return jsonify({"error": f"Version {target_version} not found"}), 404
                ml.model_registry._active_versions[ml._model_id] = str(target_version)
                ml.model_registry.persist(ml._model_id)
                return jsonify({
                    "success": True,
                    "rolled_back_to": target_version,
                    "timestamp": datetime.now().isoformat(),
                })
            else:
                # 自动A/B对比回滚
                rolled_back = ml.model_registry.compare_and_rollback(ml._model_id)
                if rolled_back:
                    ml.model_registry.persist(ml._model_id)
                    return jsonify({
                        "success": True,
                        "auto_rolled_back_to": rolled_back,
                        "timestamp": datetime.now().isoformat(),
                    })
                else:
                    return jsonify({
                        "success": False,
                        "message": "No rollback needed — current version is optimal",
                        "active_version": ml.model_registry.get_active_model(ml._model_id),
                        "timestamp": datetime.now().isoformat(),
                    })
        except Exception as e:
            logger.error(f"Error triggering ML rollback: {e}")
            return jsonify({"error": str(e)}), 500


