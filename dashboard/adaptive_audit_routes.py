# -*- coding: utf-8 -*-
"""调参闭环审计路由（#258）——把 #251/#252 的回执从日志考古变成只读接口。

Extracted from the dashboard God-Object refactor convention: 每个能力一个 `*_routes.py`
模块，暴露 `register_routes(app)`，由 `dashboard_api.py` 统一注册。

Includes: adaptive_tuning/audit.

= 本轮为什么动看板 =
第 67 轮交付「写一次记一行」的账本闭合（#251），第 68 轮交付「到底改到了谁」的下发回执
与阈值放松快照（#252）。11-23 21:44 取证（`scripts/ops/_r69_audit_pre_change_probe.py`）：

* `get_tuning_status()` 在 444 个生产 `.py` 文件里**真实调用处 = 0**（只有定义那一行）；
* `GET /api/adaptive_tuning/audit` → **404**；`/api/capital_utilization` 200 但 30 个键里
  没有 `closure` / `ledger` / `signal_threshold_adaptation` / `..._stats`；
* ⇒ 闭合率与回执覆盖率在实盘上任何接口都读不到，每轮验证只能扫 50 万行日志考古。

取向＝**接线而不是删码**：回执本身有价值，缺的是消费方。

第 72 轮把同一个口子接到「暂停判据」与「仓位生效口径」（#298/#284）：11-24 10:24:29 实盘
`drawdown_pct=0.7007` 下发了 global_pause，而磁盘上唯一可读的 `current_drawdown` 是 0.0015
（差约 450 倍，根因是单测 fixture 顶掉了分母，见 #301）。当时只能靠反推算术才能归因，
因为分子来自看板快照、分母来自 `risk_status.json`，两个进程各算各的。

= 只读契约（本模块绝不成为第二个写主）=
零 `atomic_write_json` / 零 `open(..., "w")` / 零 `os.replace` / 零 `send_command`：
写点必须可枚举（#251/#259 的教训——审计口一旦写盘就成了新的未记账写入者）。
零资金动作、零阈值改动、零闸门变化；读的全是引擎已经落盘的 JSON 快照。
文件读不到也回 200 并把「读不到」如实写进 `verdict`：诊断口不得变成裸 500
（#63/#157/#169 同一课——空消息与不可归因的失败等于没有证据）。
"""
import os

from flask import jsonify
from loguru import logger

from core.adaptive_audit import collect_adaptive_audit

LEDGER_FILENAME = "adaptive_tuning_ledger.json"
STATE_FILENAME = "capital_utilization_state.json"
# #298：暂停判据的三个证据文件（引擎写、看板读，跨进程两个分母）
RISK_STATUS_FILENAME = "risk_status.json"
INTERVENTION_SIGNAL_FILENAME = "intervention_signal.json"
INTERVENTION_HISTORY_FILENAME = "intervention_history.json"
TAIL_ROWS = 10


def _data_dir():
    """快照目录＝与交易库同目录（沿用 #251 写入者 `_tuning_ledger_path_value` 的口径）。

    懒导入 `dashboard_api`：本模块由它注册，模块级反向 import 会形成循环导入。
    """
    db_path = None
    try:
        import dashboard_api

        db_path = ((getattr(dashboard_api, "config", None) or {}).get("sqlite") or {}).get(
            "db_path"
        )
    except Exception as exc:  # noqa: BLE001 - 路径推导失败只降级为相对目录，不得抛给调用方
        logger.warning(
            f"[ADAPTIVE-AUDIT] 读 config.sqlite.db_path 失败，回退 ./data: "
            f"{type(exc).__name__}: {exc}"
        )
    if db_path and db_path != ":memory:":
        return os.path.dirname(str(db_path)) or "data"
    return "data"


def _audit_paths():
    """(账本, 利用率快照, risk_status, intervention_signal, intervention_history)——绝对路径。

    单列成模块级函数，便于探针与单测注入。后三个是 #298 的判据证据面：暂停值 0.7007
    当年只能靠反推算术复核，因为分子来自看板快照、分母来自风控文件，两个进程各算各的。
    """
    base = _data_dir()
    return (
        os.path.join(base, LEDGER_FILENAME),
        os.path.join(base, STATE_FILENAME),
        os.path.join(base, RISK_STATUS_FILENAME),
        os.path.join(base, INTERVENTION_SIGNAL_FILENAME),
        os.path.join(base, INTERVENTION_HISTORY_FILENAME),
    )


def _in_process_tuning_status():
    """#258 的正题：给 `get_tuning_status()` 接上它的第一个生产消费方。

    同进程部署（看板内嵌调度器）时拿到内存闭环桶，聚合器会与磁盘账本逐行数对账；
    生产实态是「引擎写盘、看板独立进程读盘」，此时返回 None 属**常态**而非错误，
    跨进程磁盘路径仍是完备答案。
    """
    try:
        from dashboard_api import _get_scheduler_attr

        controller = _get_scheduler_attr("adaptive_controller")
        getter = getattr(controller, "get_tuning_status", None)
        if not callable(getter):
            return None
        payload = getter()
        return payload if isinstance(payload, dict) else None
    except Exception as exc:  # noqa: BLE001 - 内存态不可用属常态，报出类型即可
        logger.warning(
            f"[ADAPTIVE-AUDIT] 进程内 get_tuning_status 不可用: {type(exc).__name__}: {exc}"
        )
        return None


def register_routes(app):
    """Register adaptive tuning audit routes（全部只读 GET）"""

    # -------------------------------------------------------------------
    # /api/adaptive_tuning/audit  GET
    # -------------------------------------------------------------------
    @app.route('/api/adaptive_tuning/audit', methods=['GET'])
    def get_adaptive_tuning_audit():
        """调参闭环体检：账本闭合率 + 下发回执覆盖率 + 阈值放松快照 + 循环存活证据。"""
        try:
            (ledger_path, state_path, risk_status_path,
             signal_path, history_path) = _audit_paths()
            audit = collect_adaptive_audit(
                ledger_path=ledger_path,
                state_path=state_path,
                in_process_status=_in_process_tuning_status(),
                tail=TAIL_ROWS,
                risk_status_path=risk_status_path,
                intervention_signal_path=signal_path,
                intervention_history_path=history_path,
            )
            # 诊断口保持扁平结构（探针与看板脚本直接取 verdict/ledger/threshold_adaptation，
            # 不再解一层 data 信封）；写点枚举契约用 readonly 自证。
            audit["success"] = True
            audit["readonly"] = True
            return jsonify(audit), 200
        except Exception as exc:  # noqa: BLE001 - 诊断口不得把异常变成裸 500
            logger.error(f"[ADAPTIVE-AUDIT] API error: {type(exc).__name__}: {exc}")
            return jsonify({
                "success": False,
                "readonly": True,
                "error": f"{type(exc).__name__}: {exc}",
                "verdict": {
                    "evidence_empty": True,
                    "gaps": [f"审计口自身异常，未读到任何证据: {type(exc).__name__}: {exc}"],
                    "headline": "审计口异常（无证据）",
                },
            }), 200
