"""独立高杠杆短线通道（r186）——配置闸门与纯函数判据（唯一真源）。

Why：r186 新增一条独立的高杠杆短线通道（策略键 ``high_leverage_scalp``，杠杆 20x 封顶、
持仓 5–30 分钟），需要穿过聚焦分配、统一仓位、总杠杆、并发上限、合约风控、regime 门等
既有共享门控。若在每个门控里硬编码策略名，「谁是独立通道」会散落 7+ 处；这里集中做一处
共享判据：所有钩子只问 ``is_independent_lane_strategy(config, strategy_name)``，仅当
``strategies.<name>.enabled`` 为真且 ``strategies.<name>.independent_lane`` 为真时才为 True。

How to apply：
- 纯函数、无状态、无 IO；config 与持仓快照由调用方传入。
- 配置缺省（无该策略键 / 未启用 / 未声明 independent_lane）时全部返回「关闭」口径
  ⇒ 既有策略与全部旧行为逐字节不变（测试以既有策略名逐一钉住）。
- 杠杆封顶同时受 ``leverage_tiers.absolute_max`` 夹紧（通道配置不得越过全局绝对上限）。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Tuple

INDEPENDENT_LANE_FLAG = "independent_lane"
DEFAULT_LANE_MAX_POSITIONS = 1
DEFAULT_LANE_LEVERAGE_CAP = 20
_LANE_BASELINE_LEVERAGE = 3.0


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def lane_config(config: Optional[Mapping[str, Any]], strategy_name: str) -> Dict[str, Any]:
    """返回策略的通道配置块（非 dict / 缺失 ⇒ {}）。"""
    name = str(strategy_name or "").strip()
    if not name:
        return {}
    strategies = _as_mapping(_as_mapping(config).get("strategies"))
    cfg = strategies.get(name)
    return dict(cfg) if isinstance(cfg, Mapping) else {}


def is_independent_lane_strategy(config: Optional[Mapping[str, Any]], strategy_name: str) -> bool:
    """真源判据：策略启用且显式声明 ``independent_lane`` 才为 True。"""
    cfg = lane_config(config, strategy_name)
    return bool(cfg.get("enabled", False)) and bool(cfg.get(INDEPENDENT_LANE_FLAG, False))


def enabled_lane_strategies(config: Optional[Mapping[str, Any]]) -> Tuple[str, ...]:
    """全部已启用的独立通道策略键（升序）。"""
    strategies = _as_mapping(_as_mapping(config).get("strategies"))
    names = [
        str(key) for key, cfg in strategies.items()
        if isinstance(cfg, Mapping) and cfg.get("enabled") and cfg.get(INDEPENDENT_LANE_FLAG)
    ]
    return tuple(sorted(names))


def absolute_leverage_max(config: Optional[Mapping[str, Any]], default: int = 10) -> int:
    """全局杠杆绝对上限（leverage_tiers.absolute_max，非法值回退 default）。"""
    raw = _as_mapping(_as_mapping(config).get("leverage_tiers")).get("absolute_max", default)
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return default


def lane_leverage_cap(config: Optional[Mapping[str, Any]], strategy_name: str) -> int:
    """通道杠杆封顶：strategies.<name>.leverage 与 absolute_max 取小（默认 20）。"""
    raw = lane_config(config, strategy_name).get("leverage", DEFAULT_LANE_LEVERAGE_CAP)
    try:
        cap = int(DEFAULT_LANE_LEVERAGE_CAP if raw in (None, "") else raw)
    except (TypeError, ValueError):
        cap = DEFAULT_LANE_LEVERAGE_CAP
    return min(max(1, cap), absolute_leverage_max(config))


def lane_max_positions(config: Optional[Mapping[str, Any]], strategy_name: str) -> int:
    """通道自有并发上限（strategies.<name>.max_concurrent_positions，默认 1）。"""
    raw = lane_config(config, strategy_name).get("max_concurrent_positions", DEFAULT_LANE_MAX_POSITIONS)
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_LANE_MAX_POSITIONS


def _iter_snapshots(open_positions: Any):
    if open_positions is None:
        return ()
    if isinstance(open_positions, Mapping):
        return tuple(open_positions.values())
    try:
        return tuple(open_positions)
    except TypeError:
        return ()


def _field(snapshot: Any, key: str) -> Any:
    if isinstance(snapshot, Mapping):
        return snapshot.get(key)
    return getattr(snapshot, key, None)


def lane_open_position_count(open_positions: Any, strategy_name: str) -> int:
    """按持仓快照归属统计通道当前持仓数（journal PositionSnapshot / dict 均可）。"""
    name = str(strategy_name or "")
    if not name:
        return 0
    return sum(
        1 for snap in _iter_snapshots(open_positions)
        if str(_field(snap, "strategy_name") or "") == name
    )


def lane_position_margin(open_positions: Any, strategy_name: str) -> float:
    """通道当前持仓保证金合计（用于总杠杆口径把通道自有保证金按通道封顶计）。"""
    name = str(strategy_name or "")
    total = 0.0
    for snap in _iter_snapshots(open_positions):
        if str(_field(snap, "strategy_name") or "") != name:
            continue
        try:
            total += max(0.0, float(_field(snap, "margin") or 0.0))
        except (TypeError, ValueError):
            continue
    return total


def lane_position_ceilings(config: Optional[Mapping[str, Any]], open_positions: Any) -> Dict[str, int]:
    """``{symbol: 杠杆封顶}``：仅覆盖当前由独立通道持仓的 symbol（合约风控/降杠杆豁免用）。"""
    lanes = enabled_lane_strategies(config)
    ceilings: Dict[str, int] = {}
    if not lanes:
        return ceilings
    for snap in _iter_snapshots(open_positions):
        name = str(_field(snap, "strategy_name") or "")
        symbol = str(_field(snap, "symbol") or "")
        if name in lanes and symbol:
            ceilings[symbol] = lane_leverage_cap(config, name)
    return ceilings


def lane_symbol_ceiling(config: Optional[Mapping[str, Any]], open_positions: Any, symbol: str) -> int:
    if not symbol:
        return 0
    return int(lane_position_ceilings(config, open_positions).get(str(symbol), 0) or 0)


def _open_positions_of(source: Any) -> Any:
    if source is None or isinstance(source, (Mapping, list, tuple)):
        return source
    return getattr(source, "_open_positions", None)


def capacity_gate(config: Optional[Mapping[str, Any]], strategy_name: str, current_positions: Any,
                  trade_journal_or_positions: Any = None) -> Tuple[int, int]:
    """信号容量预检口径 ``(持仓数, 并发上限)``。

    独立通道 → ``(通道自有持仓数, 通道并发上限)``（不占既有策略全局并发额度）；
    其余策略 → ``(current_positions, trading.max_concurrent_positions 默认 12)``（原口径）。
    ``trade_journal_or_positions`` 可传 trade_journal（取其 ``_open_positions``）或持仓快照本身。
    r187：计数含在途开仓意图（`kernel.open_intent_registry`，平仓/拒单/超时/TTL 释放），
    消除「已成交持仓」快照与在途订单之间的 TOCTOU。
    """
    from kernel.open_intent_registry import get_open_intent_registry  # 局部导入避免循环依赖
    registry = get_open_intent_registry()
    if is_independent_lane_strategy(config, strategy_name):
        opened = _open_positions_of(trade_journal_or_positions)
        settled = lane_open_position_count(opened, strategy_name)
        return settled + registry.in_flight_count(strategy_name), lane_max_positions(config, strategy_name)
    trading = _as_mapping(_as_mapping(config).get("trading"))
    try:
        default_max = int(trading.get("max_concurrent_positions", 12))
    except (TypeError, ValueError):
        default_max = 12
    return int(current_positions) + registry.global_in_flight_count(config), default_max


def lane_total_position_value(config: Optional[Mapping[str, Any]], strategy_name: str,
                              existing_margin_total: Any, order_value: Any,
                              lane_margin: Any = 0.0) -> float:
    """独立通道下单时的「组合名义价值」估算（替代「既有保证金 × 新单杠杆」旧式）。

    口径：非通道既有保证金 × 3x 基线 + 通道自有保证金 × 通道封顶 + 新单名义。
    旧式 ``existing_margin * max(leverage, 3)`` 会把新单的 20x 乘到无关的既有仓位上；
    通道自有保证金仍按通道封顶计（不低估），非通道部分沿用旧推导的 3x 基线。
    """
    try:
        existing = max(0.0, float(existing_margin_total or 0.0))
    except (TypeError, ValueError):
        existing = 0.0
    try:
        order_val = max(0.0, float(order_value or 0.0))
    except (TypeError, ValueError):
        order_val = 0.0
    try:
        own = min(existing, max(0.0, float(lane_margin or 0.0)))
    except (TypeError, ValueError):
        own = 0.0
    cap = float(lane_leverage_cap(config, strategy_name))
    return (existing - own) * _LANE_BASELINE_LEVERAGE + own * cap + order_val


__all__ = [
    "INDEPENDENT_LANE_FLAG",
    "DEFAULT_LANE_MAX_POSITIONS",
    "DEFAULT_LANE_LEVERAGE_CAP",
    "lane_config",
    "is_independent_lane_strategy",
    "enabled_lane_strategies",
    "absolute_leverage_max",
    "lane_leverage_cap",
    "lane_max_positions",
    "lane_open_position_count",
    "lane_position_margin",
    "lane_position_ceilings",
    "lane_symbol_ceiling",
    "capacity_gate",
    "lane_total_position_value",
]
