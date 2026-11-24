# -*- coding: utf-8 -*-
"""仲裁融合面只读路由（#272）——把「regime 冲突率与折叠是否生效」变成可读接口。

Extracted from the dashboard God-Object refactor convention: 每个能力一个 `*_routes.py`
模块，暴露 `register_routes(app)`，由 `dashboard_api.py` 统一注册。

Includes: regime_gate/arbiter.

= 本轮为什么动这块 =
第70轮取证：`services/regime_arbiter.py::get_conflict_stats`（第 530 行，自己的 docstring
就写着「供 dashboard 调用」）与 `get_arbiter_history` 在生产里**0 个消费方**（#272）。
后果不是"少个面板"，而是融合面**不可证伪**：11-24 观察窗里「六因子融合 vs 主流引擎谁赢了」
「#271 承诺的每键每窗一条有没有兑现」只能靠手扫 335 MB `conflicts.jsonl` 考古，
且进程内计数重启即清零。本路由给这两个方法接上它们文档里承诺的消费方。

取向＝**接线而不是加严**：零新拦截、零阈值改动、零判定分支改动，只把已有证据聚合出来。

= 只读契约（本模块绝不成为第二个写主）=
零 `atomic_write_json` / 零 `open(..., "w")` / 零 `os.replace` / 零 `send_command`（#251/#259
的教训——审计口一旦写盘就成了新的未记账写入者，#282/#301 已经实证过双写主的代价）。
读的是引擎已经落盘的 `conflicts.jsonl` 尾部字节，不把 335 MB 读进内存。
读不到也回 200 并把「读不到」如实写进 `verdict`，不得变成裸 500（#63/#157/#169 同一课）。
"""
import os

from flask import jsonify, request
from loguru import logger

from core.arbiter_audit import (
    DEFAULT_TAIL_BYTES,
    DEFAULT_WINDOW_SECONDS,
    authoritative_conflict_log,
    collect_arbiter_audit,
)

CONFLICT_LOG_BASENAME = os.path.join("regime_arbiter", "conflicts.jsonl")
MAX_WINDOW_SECONDS = 24 * 3600
MAX_TAIL_BYTES = 16 * 1024 * 1024


def _in_process_arbiter():
    """同进程部署时拿到 arbiter 实例；生产实态是「引擎写盘、看板独立进程读盘」，
    此时返回 None 属**常态**而非错误（#282/#301 实证），磁盘口径仍是完备答案。
    """
    try:
        from dashboard_api import _get_scheduler_attr

        arbiter = _get_scheduler_attr("regime_arbiter")
        return arbiter if arbiter is not None else None
    except Exception as exc:  # noqa: BLE001 - 内存态不可用属常态，报出类型即可
        logger.warning(
            f"[REGIME-ARBITER] 进程内 arbiter 不可用: {type(exc).__name__}: {exc}"
        )
        return None


def _in_process_snapshot(arbiter):
    """#272 的正题：`get_conflict_stats()` / `get_arbiter_history()` 的第一个生产消费方。

    任一方法缺失或抛错只降级为 None，不得把诊断口本身变成 500。
    """
    stats = None
    history = None
    if arbiter is not None:
        try:
            getter = getattr(arbiter, "get_conflict_stats", None)
            if callable(getter):
                payload = getter()
                stats = payload if isinstance(payload, dict) else None
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[REGIME-ARBITER] get_conflict_stats 失败: {type(exc).__name__}: {exc}")
        try:
            getter = getattr(arbiter, "get_arbiter_history", None)
            if callable(getter):
                payload = getter(200)
                history = payload if isinstance(payload, list) else None
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[REGIME-ARBITER] get_arbiter_history 失败: {type(exc).__name__}: {exc}")
    return stats, history


def _conflict_log_path(arbiter=None):
    """冲突账本的绝对路径——三级来源，每一级都不猜。

    1) 进程内 arbiter 的 `_conflict_log`（引擎自己解析过的权威值，#269/#264）；
    2) 用看板 config 现调 `RegimeArbiter._resolve_conflict_log`（同进程/同配置时与引擎等价）；
    3) 退回 `<sqlite.db_path 同目录>/regime_arbiter/conflicts.jsonl`。
    """
    candidate = getattr(arbiter, "_conflict_log", None) if arbiter is not None else None
    if candidate and os.path.isabs(str(candidate)):
        return str(candidate)
    try:
        import dashboard_api

        cfg = dict((getattr(dashboard_api, "config", None) or {}).get("regime_arbiter") or {})
        # 解析器在 core 侧（`core→services` 是既有包级边，`dashboard→services` 不是）；
        # 返回 None＝这条路走不通，继续退回磁盘推断，而不是把诊断口变成 500。
        resolved = authoritative_conflict_log(cfg)
        if resolved:
            return resolved
    except Exception as exc:  # noqa: BLE001 - 解析器在测试会话会 fail-loud（#285），退回磁盘推断
        logger.debug(
            f"[REGIME-ARBITER] _resolve_conflict_log 不可用，退回 sqlite 同目录: "
            f"{type(exc).__name__}: {exc}"
        )
    try:
        import dashboard_api

        db_path = ((getattr(dashboard_api, "config", None) or {}).get("sqlite") or {}).get(
            "db_path"
        )
        base = os.path.dirname(str(db_path)) if db_path and db_path != ":memory:" else "data"
    except Exception:  # noqa: BLE001 - 配置读不到时退回相对 data/，由 log.status 自证
        base = "data"
    return os.path.abspath(os.path.join(base or "data", CONFLICT_LOG_BASENAME))


def _positive_int(raw, default, upper):
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return min(max(value, 1), upper)


def register_routes(app):
    """Register regime arbiter fusion audit routes（全部只读 GET）"""

    # -------------------------------------------------------------------
    # /api/regime_gate/arbiter  GET
    # -------------------------------------------------------------------
    @app.route('/api/regime_gate/arbiter', methods=['GET'])
    def get_regime_arbiter_audit():
        """融合面体检：窗内冲突分布 + 自启动分母 + 折叠可证伪性（磁盘为主证据）。"""
        arbiter = _in_process_arbiter()
        try:
            stats, history = _in_process_snapshot(arbiter)
            audit = collect_arbiter_audit(
                conflict_log_path=_conflict_log_path(arbiter),
                window_seconds=_positive_int(
                    request.args.get("window_seconds"), DEFAULT_WINDOW_SECONDS, MAX_WINDOW_SECONDS
                ),
                tail_bytes=_positive_int(
                    request.args.get("tail_bytes"), DEFAULT_TAIL_BYTES, MAX_TAIL_BYTES
                ),
                in_process_stats=stats,
                in_process_history=history,
            )
            # 保持与 /api/adaptive_tuning/audit 相同的扁平结构（探针直接取 verdict/window/fold）
            audit["success"] = True
            audit["readonly"] = True
            return jsonify(audit), 200
        except Exception as exc:  # noqa: BLE001 - 诊断口不得把异常变成裸 500
            logger.error(f"[REGIME-ARBITER] API error: {type(exc).__name__}: {exc}")
            return jsonify({
                "success": False,
                "readonly": True,
                "error": f"{type(exc).__name__}: {exc}",
                "verdict": {
                    "gaps": [f"审计口自身异常，未读到任何证据: {type(exc).__name__}: {exc}"],
                    "evidence_empty": True,
                    "headline": "审计口异常（无证据）",
                },
            }), 200
