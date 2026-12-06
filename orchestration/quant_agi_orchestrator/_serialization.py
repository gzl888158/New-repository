"""AGI 共享序列化算子（原先在 11 个 mixin 文件中逐字节重复）。

纯函数、无副作用、可独立单测；mixin 通过本模块统一导入。
"""
import copy
from typing import Any, Dict

from utils.helpers import safe_div, safe_finite, safe_float, safe_int


def _coerce_dict(value: Any) -> Dict[str, Any]:
    """把 value 规范为 dict；非 dict（str/list/None 等）回退空 dict。

    防御「协议不兼容 / 脏数据」：contribution/strategies/net_exposure 等感知子结构
    若被注入非 dict（如字符串）会导致 .get()/.items() 抛 AttributeError，进而使整个
    run_cycle 崩溃。本 helper 保证这些读取永不因类型错误而崩溃（fail-closed）。
    """
    return value if isinstance(value, dict) else {}


def snapshot_to_dict(snapshot: Any) -> Dict[str, Any]:
    """独立算子：把 ContributionSnapshot（或兼容对象）转为安全 dict。

    纯函数、无副作用、可独立单测。只保留编排所需字段，所有数值经 safe_* 清洗。
    """
    if snapshot is None:
        return {"available": False, "strategies": {}, "total_pnl": 0.0, "overall_health_score": 0.0}
    if isinstance(snapshot, dict):
        return copy.deepcopy(snapshot)

    strategies: Dict[str, Any] = {}
    raw_strategies = getattr(snapshot, "strategies", None) or {}
    for name, c in raw_strategies.items():
        strategies[str(name)] = {
            "total_pnl": safe_finite(getattr(c, "total_pnl", 0.0), 0.0),
            "win_rate": safe_finite(getattr(c, "win_rate", 0.0), 0.0),
            "profit_factor": safe_finite(getattr(c, "profit_factor", 0.0), 0.0),
            "max_drawdown": safe_finite(getattr(c, "max_drawdown", 0.0), 0.0),
            "max_drawdown_duration_hours": safe_finite(getattr(c, "max_drawdown_duration_hours", 0.0), 0.0),
            "total_trades": safe_int(getattr(c, "total_trades", 0), 0),
            "consecutive_losses": safe_int(getattr(c, "consecutive_losses", 0), 0),
            "stop_loss_count": safe_int(getattr(c, "stop_loss_count", 0), 0),
            "take_profit_count": safe_int(getattr(c, "take_profit_count", 0), 0),
            "health_score": safe_finite(getattr(c, "health_score", 0.0), 0.0),
            "health_grade": getattr(c, "health_grade", "N/A"),
            "lifecycle": getattr(c, "lifecycle", "unknown"),
            "lifecycle_last_trade_age_hours": safe_finite(getattr(c, "lifecycle_last_trade_age_hours", 0.0), 0.0),
            "trend": getattr(c, "trend", "stable"),
            "trend_pnl_7d_vs_30d": safe_finite(getattr(c, "trend_pnl_7d_vs_30d", 0.0), 0.0),
            "pnl_per_capital_pct": safe_finite(getattr(c, "pnl_per_capital_pct", 0.0), 0.0),
            "sharpe_ratio": safe_finite(getattr(c, "sharpe_ratio", 0.0), 0.0),
            "risk_adjusted_contribution": safe_finite(getattr(c, "risk_adjusted_contribution", 0.0), 0.0),
            "volatility": safe_finite(getattr(c, "volatility", 0.0), 0.0),
            "realized_pnl": safe_finite(getattr(c, "realized_pnl", 0.0), 0.0),
            "unrealized_pnl": safe_finite(getattr(c, "unrealized_pnl", 0.0), 0.0),
            "total_fees": safe_finite(getattr(c, "total_fees", 0.0), 0.0),
            "total_funding_cost": safe_finite(getattr(c, "total_funding_cost", 0.0), 0.0),
            "total_slippage_cost": safe_finite(getattr(c, "total_slippage_cost", 0.0), 0.0),
            "total_spread_cost": safe_finite(getattr(c, "total_spread_cost", 0.0), 0.0),
            "long_pnl": safe_finite(getattr(c, "long_pnl", 0.0), 0.0),
            "short_pnl": safe_finite(getattr(c, "short_pnl", 0.0), 0.0),
            "long_trades": safe_int(getattr(c, "long_trades", 0), 0),
            "short_trades": safe_int(getattr(c, "short_trades", 0), 0),
            "avg_win": safe_finite(getattr(c, "avg_win", 0.0), 0.0),
            "avg_loss": safe_finite(getattr(c, "avg_loss", 0.0), 0.0),
            "stop_loss_pnl": safe_finite(getattr(c, "stop_loss_pnl", 0.0), 0.0),
            "take_profit_pnl": safe_finite(getattr(c, "take_profit_pnl", 0.0), 0.0),
            "pnl_per_trade": safe_finite(getattr(c, "pnl_per_trade", 0.0), 0.0),
            "active_hours": safe_finite(getattr(c, "active_hours", 0.0), 0.0),
            "pnl_per_hour": safe_finite(getattr(c, "pnl_per_hour", 0.0), 0.0),
            "delta_pnl": safe_finite(getattr(c, "delta_pnl", 0.0), 0.0),
            "delta_health": safe_finite(getattr(c, "delta_health", 0.0), 0.0),
            # r120: 账单吸收污染已被 ContributionAnalyzer 排除出绩效，这里只透出排除量
            "integrity_excluded_trades": safe_int(getattr(c, "integrity_excluded_trades", 0), 0),
            "integrity_excluded_pnl": safe_finite(getattr(c, "integrity_excluded_pnl", 0.0), 0.0),
        }

    return {
        "available": bool(getattr(snapshot, "available", True)),
        "total_pnl": safe_finite(getattr(snapshot, "total_pnl", 0.0), 0.0),
        "total_trades": safe_int(getattr(snapshot, "total_trades", 0), 0),
        "total_fees": safe_finite(getattr(snapshot, "total_fees", 0.0), 0.0),
        "total_unrealized_pnl": safe_finite(getattr(snapshot, "total_unrealized_pnl", 0.0), 0.0),
        "overall_health_score": safe_finite(getattr(snapshot, "overall_health_score", 0.0), 0.0),
        "concentration": safe_finite(getattr(snapshot, "concentration", 0.0), 0.0),
        "diversification_score": safe_finite(getattr(snapshot, "diversification_score", 0.0), 0.0),
        "efficiency_score": safe_finite(getattr(snapshot, "efficiency_score", 0.0), 0.0),
        "synergy_score": safe_finite(getattr(snapshot, "synergy_score", 0.0), 0.0),
        "lifecycle_summary": copy.deepcopy(getattr(snapshot, "lifecycle_summary", {}) or {}),
        "strategies": strategies,
    }


def build_strategy_metrics(contrib: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """独立算子：从贡献快照构建 DynamicAllocator 所需的 strategy_metrics。

    纯函数、无副作用、可独立单测。DynamicAllocator 优先级评分里 sharpe_ratio 权重
    最高（0.4），缺省为 0 会劣化分配质量。快照未直接提供 sharpe，这里用
    「资本回报率 / 最大回撤」构造无量纲、有界的 Sharpe 代理，并补资本效率字段。
    """
    metrics: Dict[str, Dict[str, Any]] = {}
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        cap_ret = safe_float(c.get("pnl_per_capital_pct"), 0.0)   # 资本回报率（百分比）
        max_dd = safe_float(c.get("max_drawdown"), 0.0)

        # 优先使用真实 sharpe（来自 contribution_analyzer 的 mean/std）；不可用时回退到代理
        real_sharpe = safe_float(c.get("sharpe_ratio"), 0.0)
        if real_sharpe != 0.0:
            sharpe = max(-5.0, min(5.0, real_sharpe))
        else:
            # 收益/回撤 → Sharpe 代理，分母下限 0.01 防除零，结果钳制到 [-5, 5] 防量级失控
            sharpe = safe_div(cap_ret, max(max_dd, 0.01), 0.0)
            sharpe = max(-5.0, min(5.0, sharpe))

        metrics[str(name)] = {
            "win_rate": safe_float(c.get("win_rate"), 0.5),
            "profit_factor": safe_float(c.get("profit_factor"), 1.0),
            "max_drawdown": max_dd,
            "trade_count": safe_float(c.get("total_trades"), 0),
            "consecutive_losses": safe_int(c.get("consecutive_losses"), 0),
            "total_pnl": safe_float(c.get("total_pnl"), 0.0),
            "realized_pnl": safe_float(c.get("realized_pnl"), 0.0),
            "unrealized_pnl": safe_float(c.get("unrealized_pnl"), 0.0),
            "pnl_per_capital_pct": cap_ret,
            "sharpe_ratio": sharpe,
        }
    return metrics
