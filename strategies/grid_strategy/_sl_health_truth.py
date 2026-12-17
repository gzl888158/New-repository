# -*- coding: utf-8 -*-
"""r188 C：Grid 健康检查的「止损保护真相」只读判据（fail-safe，零 REST/零 IO）。

背景（r183 12-17 17:56:16 XRP/SUI 假 degraded）：
`_coin_health.py` 旧判据 `symbol not in self._stop_loss_orders` 只看一个永不填充的
本地字典（`_add_stop_loss_order` 全仓零调用点）；真实保护单由执行器
ConditionalOrderManager（COM，r187 B 起含共享在途登记）统一管理：
本地 `_active_orders`（stop_loss / move_stop）＋ `has_active_stop_loss(symbol, pos_side)`。

判据方向：
- 有正面保护证据（本地 active ∪ COM 按持仓方向确认）→ 不告警；
- 真无保护 → 仍返回原告警文本（保守）；
- provider 缺失/无方法/抛异常/方向无法判定 → 绝不静默清零，保持原告警并 logger 留痕；
- 本模块为纯内存只读判定：不调用任何交易所接口、不读写文件、不 await（可在事件循环内安全执行）。
"""
from typing import Any, Dict, Iterable, List, Optional

from loguru import logger

WARNING_TEXT = "Active positions without stop loss order"

_SIDE_TO_POS = {
    "buy": "long",
    "long": "long",
    "sell": "short",
    "short": "short",
}


def normalize_pos_side(side: Any) -> Optional[str]:
    """把网格 side（buy/sell）或 pos_side（long/short）归一到 long/short；未知返回 None。"""
    if not isinstance(side, str):
        return None
    return _SIDE_TO_POS.get(side.strip().lower())


def held_position_sides(grids: Iterable[Any], position_side: Any = None) -> List[str]:
    """从已成交网格（filled is True）推断应被保护的持仓方向（long/short）。

    优先取已成交网格自身的 side（buy→long / sell→short）；若已成交网格缺 side 字段，
    回退到策略的 `_position_side`（网格策略单币单方向持仓）。
    """
    sides: List[str] = []
    for g in grids or ():
        if not isinstance(g, dict) or g.get("filled") is not True:
            continue
        ps = normalize_pos_side(g.get("side"))
        if ps and ps not in sides:
            sides.append(ps)
    if not sides:
        ps = normalize_pos_side(position_side)
        if ps:
            sides.append(ps)
    return sides


def evaluate_grid_sl_protection(
    symbol: str,
    grids: Iterable[Any],
    local_stop_loss_orders: Optional[Dict[str, Any]] = None,
    conditional_manager: Any = None,
    position_side: Any = None,
) -> Dict[str, Any]:
    """只读评估某 symbol 的网格持仓是否受止损保护。

    返回 dict：
      protected: bool           是否有正面保护证据（无持仓时也视为 True，无需告警）
      source: str               no_position / local_active / conditional_manager /
                                missing_stop_loss / provider_unavailable / provider_error / side_unknown
      sides: [long|short]       被评估的持仓方向
      missing_sides: [...]      缺保护的方向
      detail: str               诊断说明（provider 失败原因等）
    """
    grids = list(grids or ())
    has_position = any(isinstance(g, dict) and g.get("filled") is True for g in grids)
    sides = held_position_sides(grids, position_side) if has_position else []

    local_order = (local_stop_loss_orders or {}).get(symbol)
    if isinstance(local_order, dict) and local_order.get("status") in (None, "active"):
        return {
            "protected": True, "source": "local_active",
            "sides": sides, "missing_sides": [], "detail": "",
        }
    if not has_position:
        return {
            "protected": True, "source": "no_position",
            "sides": [], "missing_sides": [], "detail": "",
        }
    if not sides:
        # 有已成交网格但方向无法判定：不盲目向 COM 两端询问放行，保持保守告警
        return {
            "protected": False, "source": "side_unknown",
            "sides": [], "missing_sides": [], "detail": "filled grid without side and no position_side",
        }

    provider = getattr(conditional_manager, "has_active_stop_loss", None)
    if not callable(provider):
        return {
            "protected": False, "source": "provider_unavailable",
            "sides": sides, "missing_sides": list(sides),
            "detail": "conditional_order_manager.has_active_stop_loss unavailable",
        }

    missing: List[str] = []
    try:
        for side in sides:
            if not provider(symbol, side):
                missing.append(side)
    except Exception as exc:  # noqa: BLE001 — fail-safe：provider 异常不得放行
        return {
            "protected": False, "source": "provider_error",
            "sides": sides, "missing_sides": list(sides),
            "detail": f"{type(exc).__name__}: {exc}",
        }
    if missing:
        return {
            "protected": False, "source": "missing_stop_loss",
            "sides": sides, "missing_sides": missing, "detail": "",
        }
    return {
        "protected": True, "source": "conditional_manager",
        "sides": sides, "missing_sides": [], "detail": "",
    }


def grid_sl_missing_warning(
    symbol: str,
    grids: Iterable[Any],
    local_stop_loss_orders: Optional[Dict[str, Any]] = None,
    conditional_manager: Any = None,
    position_side: Any = None,
) -> Optional[str]:
    """健康检查钩子：受保护/无持仓返回 None；否则返回保守告警文本（provider 异常时留痕）。"""
    verdict = evaluate_grid_sl_protection(
        symbol, grids, local_stop_loss_orders, conditional_manager, position_side,
    )
    if verdict["protected"]:
        return None
    source = verdict["source"]
    if source in ("provider_unavailable", "provider_error", "side_unknown"):
        logger.warning(
            "[r188][grid_sl_truth] {} 保护真相不可判定（{}: {}; sides={}）→ fail-safe 保持保守告警",
            symbol, source, verdict["detail"], verdict["sides"],
        )
    else:
        logger.debug(
            "[r188][grid_sl_truth] {} 无在挂/在途止损保护（missing={}）→ 保持告警",
            symbol, verdict["missing_sides"],
        )
    return WARNING_TEXT


def grid_sl_missing_warning_for(owner: Any, symbol: str, grids: Iterable[Any]) -> Optional[str]:
    """从网格策略实例取依赖（本地 SL 字典 / COM / _position_side）后交给判据（窄钩子用）。"""
    local = getattr(owner, "_stop_loss_orders", None) or {}
    com = getattr(owner, "_conditional_order_manager", None)
    pos_side = (getattr(owner, "_position_side", None) or {}).get(symbol)
    return grid_sl_missing_warning(symbol, grids, local, com, pos_side)
