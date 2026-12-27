"""AGI 账户/组合级诊断插件（自 _diagnosis 三个内联方法逐批迁出，逻辑原样保留）。

- 账户健康/账户信号签名: plugin(host, perception, equity, equity_status, mode, alerts)
- 组合级签名: plugin(host, perception, contrib, alerts)
各插件原地追加 alerts；注册表顺序即执行顺序，与原内联顺序一致。
"""
from typing import Any, Dict, List, Optional

from loguru import logger

from utils.helpers import safe_div, safe_finite, safe_float, safe_int

from ._serialization import _coerce_dict, build_strategy_metrics
from ._range_strategy import select_cold_start_candidates


# ============================================================================
# 账户健康诊断插件（自 _diagnosis._diagnose_account_health 迁出）
# ============================================================================

def diagnose_non_positive_equity(host, perception, equity, equity_status, mode, alerts):
    """权益非正 → 最高优先级告警。"""
    if equity is not None and safe_float(equity, 0.0) <= 0:
        alerts.append({
            "level": "critical",
            "type": "non_positive_equity",
            "message": "账户权益 <= 0，自治闭环进入 fail-closed 状态",
        })


def diagnose_equity_mode_state(host, perception, equity, equity_status, mode, alerts):
    """账户状态机（EquityMonitor 的 mode）：按状态分层收敛/进攻。"""
    if mode == "emergency":
        alerts.append({
            "level": "critical",
            "type": "equity_emergency",
            "mode": mode,
            "message": "账户处于 EMERGENCY 紧急状态，全面收敛（禁开新仓）",
        })
    elif mode == "decline":
        alerts.append({
            "level": "warning",
            "type": "equity_decline",
            "mode": mode,
            "message": "账户处于 DECLINE 衰退状态，谨慎收敛敞口",
        })
    elif mode == "recovery":
        alerts.append({
            "level": "info",
            "type": "equity_recovery",
            "mode": mode,
            "message": "账户处于 RECOVERY 恢复期，渐进恢复（谨慎进攻）",
        })


def diagnose_drawdown_acceleration(host, perception, equity, equity_status, mode, alerts):
    """回撤加速预警：跟踪 max_drawdown_pct 跨周期时序，连续加深 → 先行指标抑制进攻。"""
    if host._drawdown_accel_enabled:
        dd = safe_float(equity_status.get("max_drawdown_pct"), 0.0)
        host._drawdown_history.append(dd)
        if (
            len(host._drawdown_history) == host._drawdown_accel_window
            and all(
                host._drawdown_history[i] > host._drawdown_history[i - 1]
                for i in range(1, len(host._drawdown_history))
            )
            and host._drawdown_history[-1] > 0  # 确有回撤（非全 0）
        ):
            alerts.append({
                "level": "warning",
                "type": "drawdown_accelerating",
                "current_drawdown": dd,
                "window": host._drawdown_accel_window,
                "message": (
                    f"账户回撤连续 {host._drawdown_accel_window} 周期加深"
                    f"（当前 {dd:.1%}），趋势恶化，暂停进攻防扩散"
                ),
            })


def diagnose_market_overheated(host, perception, equity, equity_status, mode, alerts):
    """追涨抑制：连续上涨周期过多 → 市场过热，暂停进攻性加仓（不追高）。"""
    if host._momentum_guard_enabled:
        consecutive_up = safe_int(equity_status.get("consecutive_up"), 0)
        if consecutive_up >= host._momentum_max_consecutive_up:
            alerts.append({
                "level": "warning",
                "type": "market_overheated",
                "consecutive_up": consecutive_up,
                "message": (
                    f"账户连续上涨 {consecutive_up} 周期（≥ "
                    f"{host._momentum_max_consecutive_up}），市场过热，"
                    f"暂停追高加仓"
                ),
            })


def diagnose_market_panicking(host, perception, equity, equity_status, mode, alerts):
    """连续下跌收敛（momentum_guard 镜像）：连续下跌过多 → 主动降杠杆收敛（不抄底）。"""
    if host._downside_momentum_enabled:
        consecutive_down = safe_int(equity_status.get("consecutive_down"), 0)
        if consecutive_down >= host._downside_momentum_max_consecutive_down:
            alerts.append({
                "level": "warning",
                "type": "market_panicking",
                "consecutive_down": consecutive_down,
                "message": (
                    f"账户连续下跌 {consecutive_down} 周期（≥ "
                    f"{host._downside_momentum_max_consecutive_down}），权益持续失血，"
                    f"主动降杠杆收敛"
                ),
            })


def diagnose_capital_utilization(host, perception, equity, equity_status, mode, alerts):
    """资金利用率过低/过高/趋势外推三守卫。"""
    # r277: 优先消费 r276 的 capital_utilization 快照（账户口径），避免
    # dynamic_allocator 台账 used_margin=0 与真实占用 0.4% 口径打架（告警 0.0%）。
    utilization = None
    util_snap = _coerce_dict(perception.get("capital_utilization"))
    if util_snap and util_snap.get("available") is not False:
        snap_util = safe_float(
            util_snap.get("current_utilization", util_snap.get("utilization_rate")), -1.0
        )
        if snap_util >= 0:
            utilization = snap_util
    if utilization is None:
        used_margin = perception.get("used_margin")
        if equity is not None and safe_float(equity, 0.0) > 0 and used_margin is not None:
            utilization = safe_div(used_margin, equity, 1.0)
    if utilization is not None:
        if utilization < host.utilization_low_threshold:
            alerts.append({
                "level": "warning",
                "type": "low_capital_utilization",
                "utilization": utilization,
                "message": (
                    f"资金利用率 {utilization:.1%} 低于阈值 "
                    f"{host.utilization_low_threshold:.0%}，存在闲置资金"
                ),
            })
        # 资金利用率过高：敞口接近满仓/过度杠杆，有强平风险
        if host._utilization_guard_enabled and utilization > host._utilization_high_threshold:
            alerts.append({
                "level": "warning",
                "type": "high_capital_utilization",
                "utilization": utilization,
                "message": (
                    f"资金利用率 {utilization:.1%} 超过阈值 "
                    f"{host._utilization_high_threshold:.0%}，敞口过高需收敛"
                ),
            })
        # 资金利用率趋势外推：追踪 utilization 时序，连续上升 → 杠杆/敞口持续放大预警。
        # 与 utilization_guard（阈值型，事后）区分：本守卫看「杠杆持续放大」的轨迹，
        # 即使尚未触及 high_utilization_threshold。与 drawdown_acceleration（回撤深度
        # 加深，亏损侧）区分：本守卫看利用率上升（杠杆侧），二者正交。
        if host._utilization_trend_enabled:
            host._utilization_history.append(utilization)
            # r278: 去噪——必须达到绝对水平下限且每步增量≥min_step，避免 0.4% 噪声误报
            trend_min_level = safe_float(
                getattr(host, "_utilization_trend_min_utilization", 0.05), 0.05)
            trend_min_step = safe_float(
                getattr(host, "_utilization_trend_min_step", 0.005), 0.005)
            if (
                len(host._utilization_history) == host._utilization_trend_window
                and utilization >= trend_min_level
                and all(
                    host._utilization_history[i] - host._utilization_history[i - 1]
                    >= trend_min_step - 1e-12
                    for i in range(1, len(host._utilization_history))
                )
            ):
                alerts.append({
                    "level": "warning",
                    "type": "utilization_rising",
                    "utilization": utilization,
                    "message": (
                        f"资金利用率连续 {host._utilization_trend_window} 周期上升"
                        f"（当前 {utilization:.1%}），杠杆持续放大，收敛敞口防强平"
                    ),
                })


def diagnose_account_leverage(host, perception, equity, equity_status, mode, alerts):
    """账户级杠杆守卫：当前杠杆 ≥ soft_threshold_ratio × max_total_leverage → 事前收敛。"""
    # 与 utilization_guard（used_margin/equity，保证金占用率）区分：本守卫看「杠杆倍数」
    # （含未实现浮亏放大），更直接反映强平风险——浮亏抬杠杆时 utilization 未必高，但杠杆已逼近上限。
    if host._account_leverage_enabled:
        al = _coerce_dict(perception.get("account_leverage"))
        cur_lev = safe_float(al.get("current"), 0.0)
        max_lev = safe_float(al.get("max"), 0.0)
        if cur_lev > 0 and max_lev > 0 and cur_lev >= host._account_leverage_soft_ratio * max_lev:
            alerts.append({
                "level": "warning",
                "type": "high_account_leverage",
                "current_leverage": cur_lev,
                "max_leverage": max_lev,
                "leverage_ratio": cur_lev / max_lev,
                "message": (
                    f"账户级杠杆 {cur_lev:.2f}x 达到上限 {max_lev:.2f}x 的 "
                    f"{host._account_leverage_soft_ratio:.0%}（{cur_lev / max_lev:.0%}），"
                    f"事前收敛敞口避免强平"
                ),
            })


def diagnose_pending_margin(host, perception, equity, equity_status, mode, alerts):
    """挂单保证金守卫：挂单锁定保证金占权益比例过高 → 事前收敛隐性挂单敞口。"""
    # 与 utilization_guard（已成交持仓的 used_margin/equity）区分：本守卫看「未成交挂单」锁定的
    # 隐性保证金——大量挂单（如网格密集挂单）会锁定资金，成交后敞口立即兑现、杠杆突增，
    # 但 utilization/leverage 都感知不到（它们只看已成交持仓）。与 account_manager._check_leverage_exposure
    # （把挂单保证金纳入杠杆的硬减仓）区分：本守卫在挂单保证金占比过高时「事前主动」收敛 + 暂停进攻。
    if host._pending_margin_enabled:
        pm = _coerce_dict(perception.get("pending_margin"))
        pending = safe_float(pm.get("pending"), 0.0)
        if equity is not None and safe_float(equity, 0.0) > 0 and pending > 0:
            pending_ratio = pending / safe_float(equity, 0.0)
            if pending_ratio >= host._pending_margin_ratio_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "high_pending_margin",
                    "pending_margin": pending,
                    "pending_margin_ratio": pending_ratio,
                    "message": (
                        f"挂单保证金 {pending:.2f} 占权益 {pending_ratio:.0%} ≥ "
                        f"{host._pending_margin_ratio_threshold:.0%}，隐性挂单敞口过高，"
                        f"事前收敛避免成交后敞口突增"
                    ),
                })


# 账户健康诊断注册表（顺序即执行顺序，与原内联顺序一致）
ACCOUNT_HEALTH_PLUGINS = (
    diagnose_non_positive_equity,
    diagnose_equity_mode_state,
    diagnose_drawdown_acceleration,
    diagnose_market_overheated,
    diagnose_market_panicking,
    diagnose_capital_utilization,
    diagnose_account_leverage,
    diagnose_pending_margin,
)


# ============================================================================
# 组合级诊断插件（自 _diagnosis._diagnose_portfolio_level 迁出）
# ============================================================================

def diagnose_consecutive_streaks(host, perception, contrib, alerts):
    """连续亏损（借助 dynamic_allocator 的 streaks 检测，若可用）。"""
    if host.dynamic_allocator is not None and _coerce_dict(contrib.get("strategies")):
        try:
            check = getattr(host.dynamic_allocator, "check_consecutive_streaks", None)
            if callable(check):
                streaks = check(build_strategy_metrics(contrib))
                for name, s in (streaks or {}).items():
                    if isinstance(s, dict) and s.get("action") == "decrease":
                        alerts.append({
                            "level": "warning",
                            "type": "consecutive_losses",
                            "strategy": name,
                            "message": f"策略 {name} 连续亏损，建议减配",
                            "detail": {k: safe_finite(v, 0.0) if isinstance(v, (int, float)) else v
                                       for k, v in s.items()},
                        })
        except Exception as e:
            logger.debug(f"[AGI-Diagnose] consecutive streaks check failed: {e}")


def diagnose_freeze_state_machine(host, perception, contrib, alerts):
    """冻结策略观察期 / 缩量试探 / 永久冻结（AGI 能力：感知自动解冻状态机）。"""
    freeze_state = _coerce_dict(perception.get("freeze_state"))
    for name, fs in freeze_state.items():
        if not isinstance(fs, dict):
            continue
        reason = fs.get("reason", "")
        probing = bool(fs.get("probing", False))
        attempts = safe_int(fs.get("probe_attempts"), 0)
        max_attempts = safe_int(fs.get("probe_max_attempts"), 0)
        remaining = safe_float(fs.get("remaining_seconds"), 0.0)
        if fs.get("permanently_frozen"):
            alerts.append({
                "level": "warning",
                "type": "strategy_permanently_frozen",
                "strategy": name,
                "message": f"策略 {name} 缩量试探 {max_attempts} 次仍未恢复，永久冻结需人工确认",
            })
        elif probing:
            alerts.append({
                "level": "info",
                "type": "strategy_probing",
                "strategy": name,
                "message": f"策略 {name} 缩量试探中（第 {attempts}/{max_attempts} 次）",
            })
        else:
            alerts.append({
                "level": "info",
                "type": "strategy_frozen_observing",
                "strategy": name,
                "message": (
                    f"策略 {name} 已冻结（{reason}），"
                    f"观察期剩余 {remaining / 60:.0f} 分钟"
                ),
            })


def diagnose_contribution_metrics(host, perception, contrib, alerts):
    """资金集中度 / 分散化 / 资金效率 / 交易成本感知（贡献快照跨策略指标）。"""
    if contrib:
        concentration = safe_float(contrib.get("concentration"), 0.0)
        diversification = safe_float(contrib.get("diversification_score"), 0.0)
        efficiency = safe_float(contrib.get("efficiency_score"), 0.0)
        total_trades = safe_int(contrib.get("total_trades"), 0)

        if concentration > host.concentration_high_threshold:
            alerts.append({
                "level": "warning",
                "type": "high_concentration",
                "concentration": concentration,
                "concentration_source": contrib.get("concentration_source") or "contribution_snapshot",
                "concentration_timestamp": contrib.get("concentration_timestamp"),
                "message": (
                    f"资金集中度过高 {concentration:.0%}（HHI > "
                    f"{host.concentration_high_threshold:.0%}），单一策略风险敞口过大"
                ),
            })
        # 仅当存在多个策略时，分散化评分才有意义
        if len(_coerce_dict(contrib.get("strategies"))) > 1 and diversification < host.diversification_low_threshold:
            alerts.append({
                "level": "warning",
                "type": "low_diversification",
                "diversification_score": diversification,
                "message": (
                    f"策略分散化不足 {diversification:.0%}（< "
                    f"{host.diversification_low_threshold:.0%}），组合相关性风险偏高"
                ),
            })
        # 无成交时效率恒为 0，仅在存在成交记录时才评估资金效率
        if total_trades > 0 and efficiency < host.capital_efficiency_low_threshold:
            alerts.append({
                "level": "info",
                "type": "low_capital_efficiency",
                "efficiency_score": efficiency,
                "message": (
                    f"资金效率偏低 {efficiency:.0%}（< "
                    f"{host.capital_efficiency_low_threshold:.0%}）"
                ),
            })

        # 交易成本感知：手续费占毛利比例过高 → 交易过频侵蚀利润
        if host._cost_awareness_enabled:
            total_fees = safe_float(contrib.get("total_fees"), 0.0)
            total_pnl = safe_float(contrib.get("total_pnl"), 0.0)
            gross = total_pnl + total_fees  # 毛利（手续费前利润）
            if gross > 0 and total_fees > 0:
                fee_ratio = total_fees / gross
                if fee_ratio >= host._cost_awareness_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "high_trading_cost",
                        "fee_ratio": fee_ratio,
                        "total_fees": total_fees,
                        "message": (
                            f"手续费侵蚀过高（{fee_ratio:.0%} ≥ "
                            f"{host._cost_awareness_threshold:.0%}），交易过频消耗资金，"
                            f"建议降低交易频率"
                        ),
                    })


def diagnose_strategy_correlation(host, perception, contrib, alerts):
    """策略间相关性（StrategyCorrelationAnalyzer）：高相关 / 有效 N 侵蚀 → 组合相关性风险。"""
    if host._correlation_enabled:
        corr = perception.get("correlation") or {}
        max_pair = safe_float(corr.get("max_pair_correlation"), 0.0)
        avg_corr = safe_float(corr.get("average_correlation"), 0.0)
        if max_pair >= host._correlation_high_threshold:
            alerts.append({
                "level": "warning",
                "type": "high_correlation",
                "max_pair_correlation": max_pair,
                "average_correlation": avg_corr,
                "message": (
                    f"策略间相关性过高（最大 pair {max_pair:.0%} ≥ "
                    f"{host._correlation_high_threshold:.0%}），组合分散失效"
                ),
            })
        if bool(corr.get("diversification_erosion", False)):
            alerts.append({
                "level": "warning",
                "type": "diversification_eroding",
                "effective_n": safe_float(corr.get("effective_n"), 0.0),
                "message": (
                    "有效 N 持续侵蚀（策略收益趋同），组合实际分散度下降"
                ),
            })


def diagnose_portfolio_correlation_trend(host, perception, contrib, alerts):
    """组合级相关性趋势外推：追踪 max_pair_correlation 时序，连续上升 → 联动风险加剧预警。"""
    # 与 correlation（阈值型：max_pair 超阈值才收敛）区分：本守卫在相关性触及阈值之前
    # 收敛（事前）。与 portfolio_concentration_trend（集中度上升）区分：本守卫看策略间
    # 收益联动（相关性），集中度看资金配置权重，二者正交。
    if host._portfolio_correlation_trend_enabled:
        corr = perception.get("correlation") or {}
        max_pair = safe_float(corr.get("max_pair_correlation"), 0.0)
        host._portfolio_correlation_history.append(max_pair)
        if (
            len(host._portfolio_correlation_history) == host._portfolio_correlation_trend_window
            and all(
                host._portfolio_correlation_history[i] > host._portfolio_correlation_history[i - 1]
                for i in range(1, len(host._portfolio_correlation_history))
            )
        ):
            alerts.append({
                "level": "warning",
                "type": "portfolio_correlation_rising",
                "max_pair_correlation": max_pair,
                "message": (
                    f"策略间相关性连续 {host._portfolio_correlation_trend_window} 周期上升"
                    f"（当前 max pair {max_pair:.0%}），联动风险加剧，收敛敞口防同步下跌"
                ),
            })


def diagnose_portfolio_resonance(host, perception, contrib, alerts):
    """组合级风险共振：多维度组合风险同时恶化 → 升级全局收敛。"""
    # 与策略级 resonance_guard（单策略多维衰退共振）对称：组合级看多维度组合风险
    # （相关性/权重集中/盈利集中/尾部风险）同时触发，比单维度风险严重得多，需要
    # 更保守的全局收敛。按独立维度去重计数（避免同一维度多告警重复计数）。
    if host._portfolio_resonance_enabled:
        from ._diagnosis import _PORTFOLIO_RISK_DIMENSIONS
        triggered_dims = {
            dim for dim, types in _PORTFOLIO_RISK_DIMENSIONS.items()
            if any(a.get("type") in types for a in alerts)
        }
        if len(triggered_dims) >= host._portfolio_resonance_threshold:
            alerts.append({
                "level": "critical",
                "type": "portfolio_risk_resonance",
                "dimensions": sorted(triggered_dims),
                "message": (
                    f"组合级风险多维度共振（{len(triggered_dims)} 维："
                    f"{'、'.join(sorted(triggered_dims))}），升级全局收敛"
                ),
            })


def diagnose_portfolio_health_threshold(host, perception, contrib, alerts):
    """组合级健康度阈值收敛：overall_health_score 跌破健康线（绝对值差）→ 组合级健康度差。"""
    # 与 portfolio_health_trend_guard（趋势型：连续下降）区分：本守卫看组合整体健康度的
    # 「绝对水平」——即使未在连续下降，只要已跌破 health_threshold 就应收敛。与策略级
    # strategy_health_critical/strategy_declining（grade F/D 阈值型）对称：组合级补足阈值层。
    if host._portfolio_health_enabled:
        total_trades = safe_int(contrib.get("total_trades"), 0)
        if total_trades >= host._portfolio_health_min_sample:
            oh = safe_float(contrib.get("overall_health_score"), 0.0)
            if oh < host._portfolio_health_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "portfolio_health_low",
                    "health_score": oh,
                    "message": (
                        f"组合整体健康度 {oh:.0f} 低于阈值 {host._portfolio_health_threshold:.0f}"
                        f"，组合级健康度差，收敛敞口防恶化"
                    ),
                })


def diagnose_portfolio_health_trend(host, perception, contrib, alerts):
    """组合级健康度趋势外推：追踪 overall_health_score 时序，连续下降 → 组合级衰退预警。"""
    # 与策略级 health_trend_guard 对称：策略级看单策略 health_score 连续下降，本守卫看
    # 组合整体健康度连续下降（可能所有策略轻微衰退，单策略均未触发）——温水煮青蛙式
    # 组合级衰退。仅在成交数达 min_sample 时追踪，避免样本不足的噪声误触发。
    if host._portfolio_health_trend_enabled:
        total_trades = safe_int(contrib.get("total_trades"), 0)
        if total_trades >= host._portfolio_health_trend_min_sample:
            oh = safe_float(contrib.get("overall_health_score"), 0.0)
            host._portfolio_health_history.append(oh)
            if (
                len(host._portfolio_health_history) == host._portfolio_health_trend_window
                and all(
                    host._portfolio_health_history[i] < host._portfolio_health_history[i - 1]
                    for i in range(1, len(host._portfolio_health_history))
                )
            ):
                alerts.append({
                    "level": "warning",
                    "type": "portfolio_health_deteriorating",
                    "health_score": oh,
                    "message": (
                        f"组合整体健康度连续 {host._portfolio_health_trend_window} 周期下降"
                        f"（当前 {oh:.0f}），组合级衰退，收敛敞口防恶化"
                    ),
                })


def diagnose_portfolio_concentration_trend(host, perception, contrib, alerts):
    """组合级集中度趋势外推：追踪 concentration（HHI）时序，连续上升 → 分散度侵蚀预警。"""
    # 与 portfolio_health_trend（健康度下降）区分：本守卫看资金配置集中度（结构维度）。
    # HHI 是结构性指标，无需成交数门控（无成交时 concentration 为 0，稳定不上升）。
    if host._portfolio_concentration_trend_enabled:
        concentration = safe_float(contrib.get("concentration"), 0.0)
        host._portfolio_concentration_history.append(concentration)
        if (
            len(host._portfolio_concentration_history) == host._portfolio_concentration_trend_window
            and all(
                host._portfolio_concentration_history[i] > host._portfolio_concentration_history[i - 1]
                for i in range(1, len(host._portfolio_concentration_history))
            )
        ):
            alerts.append({
                "level": "warning",
                "type": "portfolio_concentration_rising",
                "concentration": concentration,
                "message": (
                    f"组合集中度连续 {host._portfolio_concentration_trend_window} 周期上升"
                    f"（当前 HHI {concentration:.0%}），分散度被侵蚀，收敛敞口防集中"
                ),
            })


# 组合级诊断注册表（顺序即执行顺序；共振必须位于相关性/集中度等维度守卫之后）
PORTFOLIO_LEVEL_PLUGINS = (
    diagnose_consecutive_streaks,
    diagnose_freeze_state_machine,
    diagnose_contribution_metrics,
    diagnose_strategy_correlation,
    diagnose_portfolio_correlation_trend,
    diagnose_portfolio_resonance,
    diagnose_portfolio_health_threshold,
    diagnose_portfolio_health_trend,
    diagnose_portfolio_concentration_trend,
)


# ============================================================================
# 账户信号诊断插件（自 _diagnosis._diagnose_account_signals 迁出）
# ============================================================================

def diagnose_regime_shift(host, perception, equity, equity_status, mode, alerts):
    """市场状态突变（低置信度只作「疑似变化」提示，不触发突变告警）。"""
    market_regime = perception.get("market_regime") or {}
    regime = market_regime.get("regime")
    confidence = safe_float(market_regime.get("confidence"), 0.0)
    if regime:
        if host._last_regime is not None and regime != host._last_regime:
            if confidence >= host.regime_confidence_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "regime_shift",
                    "confidence": confidence,
                    "message": (
                        f"市场状态突变：{host._last_regime} → {regime} "
                        f"(置信度 {confidence:.0%})"
                    ),
                })
                # 记录突变周期，供进攻冷却（突变后暂停进攻，等趋势重新确认）
                host._last_regime_shift_cycle = host._cycle_count
            else:
                # 低置信度的“疑似变化”不应保留上一段真实突变的冷却记录；
                # 这类事件仅提示，不触发进攻冷却。
                host._last_regime_shift_cycle = None
                alerts.append({
                    "level": "info",
                    "type": "regime_shift_low_confidence",
                    "confidence": confidence,
                    "message": (
                        f"市场状态疑似变化：{host._last_regime} → {regime}，"
                        f"置信度偏低 {confidence:.0%}，暂不触发突变告警"
                    ),
                })
        host._last_regime = str(regime)


def diagnose_profit_take(host, perception, equity, equity_status, mode, alerts):
    """账户级收益检测自动平仓（profit_take）：账户整体浮盈达阈值 → 生成平仓建议。"""
    if host._profit_take_enabled:
        upl = safe_float(perception.get("unrealized_pnl"), 0.0)
        eq = safe_float(perception.get("equity"), 0.0)
        if eq > 0 and upl > 0:
            upl_pct = upl / eq
            # 市场状态自适应 + 学习记忆：动态调整落袋激活阈值
            regime_now = (perception.get("market_regime") or {}).get("regime")
            activation_pct = host._effective_profit_take_activation(regime_now)
            if upl_pct >= activation_pct:
                span = max(host._profit_take_max_pct - activation_pct, 1e-6)
                intensity = min(1.0, (upl_pct - activation_pct) / span)
                close_ratio = host._profit_take_max_close_ratio * intensity
                alerts.append({
                    "level": "info",
                    "type": "profit_take_signal",
                    "unrealized_pnl": upl,
                    "unrealized_pnl_pct": upl_pct,
                    "close_ratio": close_ratio,
                    "activation_pct": activation_pct,
                    "message": (
                        f"账户整体浮盈 {upl_pct:.1%}，建议落袋 {close_ratio:.0%} 仓位"
                    ),
                })


def diagnose_goal_planning(host, perception, equity, equity_status, mode, alerts):
    """目标导向规划（goal_planning）：收益目标达成 / 接近最大回撤约束。"""
    if host._goal_planning_enabled:
        eq = safe_float(perception.get("equity"), 0.0)
        if eq > 0:
            gs = host._update_goal_planning_state(eq, perception.get("total_capital"))
            if gs["return_pct"] >= host._goal_daily_target_pct:
                alerts.append({
                    "level": "info",
                    "type": "goal_reached",
                    "return_pct": gs["return_pct"],
                    "target_pct": host._goal_daily_target_pct,
                    "message": (
                        f"收益目标达成 {gs['return_pct']:.1%} "
                        f"(目标 {host._goal_daily_target_pct:.1%})，建议减仓落袋"
                    ),
                })
            near_dd = host._goal_max_drawdown_pct * host._goal_near_drawdown_ratio
            if gs["drawdown"] >= near_dd:
                alerts.append({
                    "level": "warning",
                    "type": "near_drawdown_limit",
                    "drawdown_pct": gs["drawdown"],
                    "limit_pct": host._goal_max_drawdown_pct,
                    "message": (
                        f"回撤 {gs['drawdown']:.1%} 接近约束 "
                        f"{host._goal_max_drawdown_pct:.1%}，建议降仓防守"
                    ),
                })


def diagnose_offensive_opportunity(host, perception, equity, equity_status, mode, alerts):
    """自主进攻性资金分配：趋势确认 + 账户健康 + A/B 健康策略 + 风险偏好充足 → 进攻机会。"""
    if host._offensive_enabled:
        regime = (perception.get("market_regime") or {}).get("regime")
        strength = safe_float((perception.get("market_regime") or {}).get("strength"), 0.0)
        # 账户状态机门控：DECLINE/EMERGENCY 下收敛不进攻；RECOVERY 下默认不进攻，
        # 但启用 recovery_offense 且恢复期乘数达标时允许渐进进攻（谨慎恢复）。
        # mode 未知时放行（向后兼容）。
        offense_allowed = mode not in ("decline", "recovery", "emergency")
        recovery_multiplier: Optional[float] = None
        recovery_gear_scale: float = 1.0
        if mode == "recovery" and host._recovery_offense_enabled:
            _pm = safe_float(equity_status.get("position_multiplier"), 0.0)
            if _pm >= host._recovery_offense_min_multiplier:
                offense_allowed = True
                recovery_multiplier = _pm
                # 恢复期多档渐进曲线：按 position_multiplier 分档缩放 boost
                if host._recovery_offense_gears_enabled:
                    if _pm < host._recovery_gear_emergency_threshold:
                        recovery_gear_scale = host._recovery_gear_emergency_scale
                    elif _pm < host._recovery_gear_ramp_threshold:
                        recovery_gear_scale = host._recovery_gear_ramp_scale
                    elif _pm < host._recovery_gear_full_threshold:
                        # 线性插值：ramp_threshold → full_threshold 之间从 ramp_scale → 1.0
                        _span = host._recovery_gear_full_threshold - host._recovery_gear_ramp_threshold
                        if _span > 0:
                            _ratio = (_pm - host._recovery_gear_ramp_threshold) / _span
                            recovery_gear_scale = (
                                host._recovery_gear_ramp_scale
                                + (1.0 - host._recovery_gear_ramp_scale) * _ratio
                            )
                        else:
                            recovery_gear_scale = 1.0
                    # else: _pm >= full_threshold → recovery_gear_scale = 1.0 (default)
        # 趋势市进攻：趋势确认（趋势市 + 足够强度）且不极端（≤ max_regime_strength，
        # 避免趋势末端追涨杀跌）
        trend_offense = (
            regime in ("trend_bullish", "trend_bearish")
            and strength >= host._offensive_min_regime_strength
            and strength <= host._offensive_max_regime_strength
        )
        # 震荡市进攻：range_bound 下为震荡策略（grid 高抛低吸）开单，强度要求略低
        range_offense = (
            host._offensive_range_bound_enabled
            and regime == "range_bound"
            and strength >= host._offensive_range_bound_min_strength
        )
        # 信号质量门槛强化：进攻开单还需市场状态置信度达标（够确定才开单）
        regime_conf = safe_float(
            (perception.get("market_regime") or {}).get("confidence"), 0.0)
        confident = regime_conf >= host._offensive_min_regime_confidence
        # 开单时机校准：趋势确认周期——市场状态需持续 ≥ trend_confirmation_cycles 个周期
        confirmed_streak = (
            (host._trend_confirmed_streak + 1)
            if regime == host._trend_confirmed_regime else 1
        )
        regime_confirmed = (
            host._trend_confirmation_cycles <= 0
            or confirmed_streak >= host._trend_confirmation_cycles
        )
        if offense_allowed and (trend_offense or range_offense) and confident and regime_confirmed:
            eq = safe_float(perception.get("equity"), 0.0)
            if eq > 0 and host._risk_appetite() >= host._adaptive_risk_min_appetite:
                gs = host._update_goal_planning_state(eq, perception.get("total_capital"))
                if gs["drawdown"] <= host._offensive_max_drawdown_pct:
                    _offensive_candidates_and_alert(
                        host, perception, regime, strength,
                        trend_offense, range_offense,
                        recovery_multiplier, recovery_gear_scale, alerts,
                    )


def _offensive_candidates_and_alert(host, perception, regime, strength,
                                    trend_offense, range_offense,
                                    recovery_multiplier, recovery_gear_scale, alerts):
    """进攻候选筛选（健康/质量/火力集中）+ 力度缩放 + offensive_opportunity 告警。"""
    contrib = _coerce_dict(perception.get("contribution"))
    strat_map = _coerce_dict(contrib.get("strategies"))
    # 信号共振过滤：进攻候选不仅健康度 A/B，还需趋势不衰退 + 累计盈利为正
    # 进攻质量分数（offense_quality_score）：开启后由加权分数替代 binary gate，
    # 分数 < min_quality_score 的策略不进入候选；关闭时回退 binary 共振过滤。
    healthy = []
    quality_scores: Dict[str, float] = {}
    for name, c in strat_map.items():
        if c.get("health_grade") not in ("A", "B"):
            continue
        if host._offensive_quality_score_enabled:
            # 多因子加权分数门控（替代 binary signal_resonance）
            qs = host._offense_quality_score(c)
            if qs < host._offensive_min_quality_score:
                continue
            quality_scores[str(name)] = qs
        elif host._signal_resonance_enabled:
            if c.get("trend") == "declining":
                continue
            if safe_float(c.get("total_pnl"), 0.0) <= 0:
                continue
        healthy.append(name)
    # 震荡市只进攻震荡策略（grid/oscillation_harvest），趋势市进攻所有 A/B 策略
    is_range = bool(range_offense and not trend_offense)
    if is_range:
        healthy = [
            n for n in healthy
            if n in host._offensive_range_bound_strategies
        ]
    # 进攻火力集中：按质量分数（开启）/ 健康度（关闭）降序取前 N 个，
    # 集中优势火力到质量最高的策略，避免撒网过宽。
    # 震荡市独立火力集中上限（range_bound_max_offensive_strategies）
    # ——震荡市「快进快出、机会转瞬即逝」更应集中到更少最优策略，趋势市可略分散。
    max_offensive = (
        host._offensive_range_bound_max_offensive_strategies if is_range
        else host._offensive_max_offensive_strategies
    )
    if host._offensive_quality_score_enabled:
        healthy = sorted(
            healthy,
            key=lambda n: quality_scores.get(str(n), 0.0),
            reverse=True,
        )[: max_offensive]
    else:
        healthy = sorted(
            healthy,
            key=lambda n: safe_float(
                (strat_map.get(n) or {}).get("health_score"), 0.0),
            reverse=True,
        )[: max_offensive]
    # 震荡市冷启动试探（r262）：真实健康候选未占满名额时，从感知的震荡策略候选中
    # 补位「已充分评估 + 区间质量达标」的冷启动策略（不挤占真实健康候选）。
    cold_start: List[str] = []
    if is_range and len(healthy) < max_offensive:
        cold_start = select_cold_start_candidates(
            host, perception, healthy, quality_scores,
            limit=max_offensive - len(healthy))
        healthy = healthy + cold_start
    # r283: 低数据期代理反馈冷启动——health N/A 且无真实候选时，用代理分数
    # 放行已启用策略的缩量试探（受 cold_start_scale、冷却、max_target 与下游风控约束）
    proxy_cold_start: List[str] = []
    proxy = _coerce_dict(perception.get("proxy_feedback"))
    if (bool(getattr(host, "_offensive_proxy_cold_start_enabled", True))
            and isinstance(proxy, dict) and proxy.get("available")
            and len(healthy) < max_offensive):
        proxy_score = safe_float(proxy.get("score"), 0.0)
        min_proxy = safe_float(
            getattr(host, "_offensive_proxy_cold_start_min_score", 0.5), 0.5)
        if proxy_score >= min_proxy:
            activity = _coerce_dict(perception.get("strategy_activity"))
            act_strats = _coerce_dict(activity.get("strategies"))
            range_set = set(
                getattr(host, "_offensive_range_bound_strategies", set()) or set())
            for sname, sinfo in act_strats.items():
                if len(healthy) >= max_offensive:
                    break
                name = str(sname)
                if name in healthy:
                    continue
                if not isinstance(sinfo, dict) or not bool(sinfo.get("enabled", False)):
                    continue
                if is_range and range_set and name not in range_set:
                    continue
                proxy_cold_start.append(name)
                healthy.append(name)
                quality_scores[name] = round(proxy_score, 4)
                cold_start.append(name)
            if proxy_cold_start:
                host._offensive_proxy_cold_start_snapshot = list(proxy_cold_start)
    # 刷新 quality_score 快照（仅保留当前周期通过门控的策略，供跨周期审计）
    if host._offensive_quality_score_enabled:
        host._offensive_quality_score_snapshot = {
            str(n): quality_scores.get(str(n), 0.0)
            for n in healthy
        }
    if healthy:
        mode_label = "震荡市高抛低吸" if is_range else "趋势确认"
        # 进攻力度动量缩放：按 regime strength 归一化后映射到 [min_mult, max_mult]
        raw_boost = (
            host._offensive_range_bound_boost_step if is_range
            else host._offensive_boost_step
        )
        if host._offensive_momentum_scaling_enabled:
            min_str = (
                host._offensive_range_bound_min_strength if is_range
                else host._offensive_min_regime_strength
            )
            norm = max(0.0, min(1.0,
                (strength - min_str) / max(0.01, 1.0 - min_str)))
            scaled_boost = raw_boost * (
                host._offensive_momentum_min_mult
                + (host._offensive_momentum_max_mult
                   - host._offensive_momentum_min_mult) * norm
            )
        else:
            scaled_boost = raw_boost
        # 恢复期渐进进攻：RECOVERY 模式按 position_multiplier 缩放进攻力度，
        # 恢复期乘数越低（刚脱离 EMERGENCY）进攻越保守，随恢复进度逐步放大。
        if recovery_multiplier is not None:
            scaled_boost *= recovery_multiplier
        # 恢复期多档渐进曲线：按 position_multiplier 分档缩放 boost_step
        # （recovery_gear_scale 默认 1.0，仅在 recovery_offense_gears 开启
        # 且处于恢复期时 <1.0；在此处应用，避免在 _offensive_allocation_actions
        # 中引用作用域外变量）。
        scaled_boost *= recovery_gear_scale
        msg = (
            f"{mode_label}({regime},强度{strength:.0%}) + 账户健康，"
            f"进攻性加仓 A/B 策略 {healthy}"
        )
        if cold_start:
            msg += f"（冷启动试探：{cold_start}）"
        if proxy_cold_start:
            msg += f"（代理冷启动：{proxy_cold_start}）"
        alerts.append({
            "level": "info",
            "type": "offensive_opportunity",
            "strategies": healthy,
            "mode": "range_bound" if is_range else "trend",
            "boost_step": scaled_boost,
            "quality_scores": dict(quality_scores) if healthy else {},
            "cold_start": cold_start,
            "proxy_cold_start": proxy_cold_start,
            "message": msg,
        })


def diagnose_execution_rejected(host, perception, equity, equity_status, mode, alerts):
    """决策执行结果反馈：上一周期动作被 fail-closed 拒绝（如 Kill Switch 熔断）→ 收敛告警。"""
    exec_result = host._last_execution_result
    if exec_result and safe_int(exec_result.get("rejected"), 0) > 0:
        alerts.append({
            "level": "warning",
            "type": "execution_rejected",
            "rejected": safe_int(exec_result.get("rejected"), 0),
            "message": (
                f"上一周期 {safe_int(exec_result.get('rejected'), 0)} 条动作被执行通道拒绝"
                f"（可能因 Kill Switch 熔断），建议收敛进攻"
            ),
        })


def diagnose_symbol_param_guard(host, perception, equity, equity_status, mode, alerts):
    """逐币种精细杠杆守卫（symbol_param_guard）：单币种浮亏超阈值 → 该币种单独下调杠杆。"""
    if host._symbol_param_guard_enabled:
        symbol_pnl = perception.get("symbol_pnl") or {}
        for symbol, upl in symbol_pnl.items():
            upl_f = safe_float(upl, 0.0)
            if upl_f < -host._symbol_loss_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "symbol_losing",
                    "symbol": symbol,
                    "upl": upl_f,
                    "message": (
                        f"币种 {symbol} 浮亏 {upl_f:.2f} 超过阈值 "
                        f"{host._symbol_loss_threshold:.2f}，精细下调该币种杠杆"
                    ),
                })


def diagnose_spot_hold_guard(host, perception, equity, equity_status, mode, alerts):
    """现货持有守卫（spot_hold_guard）：现货过度分散 / 现货累计盈亏达标 → 收敛或落袋。"""
    if host._spot_hold_guard_enabled:
        spot = perception.get("spot_holdings") or {}
        spot_count = safe_int(spot.get("count"), 0)
        if spot_count > host._spot_max_currencies:
            # r278: 现货策略不在本轮可执行计划时降级为 info 观测告警，避免每周期无效通知
            view = _coerce_dict(perception.get("orchestration_view"))
            enabled = set(view.get("enabled_strategies") or [])
            spot_actionable = bool(enabled & set(host._spot_strategies))
            alerts.append({
                "level": "warning" if spot_actionable else "info",
                "type": "spot_overweight",
                "spot_count": spot_count,
                "actionable": spot_actionable,
                "handoff": None if spot_actionable else "ops_spot_dust_cleanup",
                "message": (
                    f"现货持币种类 {spot_count} 超过上限 {host._spot_max_currencies}，"
                    + ("收敛现货敞口（现货不占用过多资金）" if spot_actionable
                       else "现货策略未纳入本轮可执行计划，仅观测（不生成动作）")
                ),
            })
        # 现货策略累计盈亏达阈值 → 止盈落袋（稳步增长）
        contrib = _coerce_dict(perception.get("contribution"))
        strategies = _coerce_dict(contrib.get("strategies"))
        spot_pnl = sum(
            safe_float(strategies.get(s, {}).get("total_pnl"), 0.0)
            for s in host._spot_strategies
        )
        equity = safe_float(perception.get("equity"), 0.0)
        if equity > 0 and spot_pnl / equity >= host._spot_profit_take_pct:
            alerts.append({
                "level": "info",
                "type": "spot_profit",
                "spot_pnl": spot_pnl,
                "message": (
                    f"现货策略累计盈亏 {spot_pnl:.2f} 占比达阈值 "
                    f"{host._spot_profit_take_pct:.1%}，止盈落袋锁定稳步增长"
                ),
            })
        # 现货策略累计亏损达阈值 → 止损回收（现货不占用资金、腾挪到合约），与 spot_profit 对称
        if equity > 0 and host._spot_loss_take_pct > 0 and spot_pnl / equity <= -host._spot_loss_take_pct:
            alerts.append({
                "level": "warning",
                "type": "spot_loss",
                "spot_pnl": spot_pnl,
                "message": (
                    f"现货策略累计亏损 {spot_pnl:.2f} 占比达阈值 "
                    f"{host._spot_loss_take_pct:.1%}，止损回收资金到合约（现货不占用资金）"
                ),
            })


def diagnose_hourly_pnl_guard(host, perception, equity, equity_status, mode, alerts):
    """每小时盈利效率守卫（hourly_pnl_guard）：活跃时长与交易量足够但每小时持续失血 → 收敛。"""
    if host._hourly_pnl_guard_enabled:
        contrib = _coerce_dict(perception.get("contribution"))
        strategies = _coerce_dict(contrib.get("strategies"))
        for name, s in strategies.items():
            active_h = safe_float(s.get("active_hours"), 0.0)
            trades = safe_int(s.get("total_trades"), 0)
            pph = safe_float(s.get("pnl_per_hour"), 0.0)
            if (active_h >= host._hourly_min_active_hours
                    and trades >= host._hourly_min_trades
                    and pph < -host._hourly_loss_threshold):
                alerts.append({
                    "level": "warning",
                    "type": "hourly_pnl_negative",
                    "strategy": name,
                    "pnl_per_hour": pph,
                    "active_hours": active_h,
                    "message": (
                        f"策略 {name} 每小时盈利 {pph:.2f} 低于 "
                        f"-{host._hourly_loss_threshold:.2f}"
                        f"（活跃 {active_h:.1f}h / {trades} 笔），时间价值持续流失，收敛资金权重"
                    ),
                })


def diagnose_trade_frequency_guard(host, perception, equity, equity_status, mode, alerts):
    """交易频率守卫（trade_frequency_guard）：活跃且每小时交易笔数过高 → 高频交易收敛。"""
    if host._trade_frequency_enabled:
        contrib = _coerce_dict(perception.get("contribution"))
        strategies = _coerce_dict(contrib.get("strategies"))
        for name, s in strategies.items():
            active_h = safe_float(s.get("active_hours"), 0.0)
            trades = safe_int(s.get("total_trades"), 0)
            if active_h <= 0 or trades < host._trade_frequency_min_trades:
                continue
            if active_h < host._trade_frequency_min_active_hours:
                continue
            tph = trades / active_h
            if tph >= host._trade_frequency_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "high_trade_frequency",
                    "strategy": name,
                    "trades_per_hour": tph,
                    "active_hours": active_h,
                    "total_trades": trades,
                    "message": (
                        f"策略 {name} 交易频率 {tph:.2f} 笔/小时 ≥ "
                        f"{host._trade_frequency_threshold:.2f}（{trades} 笔 / {active_h:.1f}h），"
                        f"高频刷单侵蚀利润，收敛资金权重"
                    ),
                })


def diagnose_net_exposure(host, perception, equity, equity_status, mode, alerts):
    """组合多空净敞口监控：净敞口占毛敞口比例过高 → 方向性失衡收敛。"""
    if host._net_exposure_enabled:
        ne = _coerce_dict(perception.get("net_exposure"))
        long_exp = safe_float(ne.get("long"), 0.0)
        short_exp = safe_float(ne.get("short"), 0.0)
        gross = long_exp + short_exp
        if gross >= host._net_exposure_min_gross:
            imbalance = abs(long_exp - short_exp) / gross
            if imbalance >= host._net_exposure_imbalance_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "directional_imbalance",
                    "long_exposure": long_exp,
                    "short_exposure": short_exp,
                    "imbalance_ratio": imbalance,
                    "message": (
                        f"组合净敞口方向性失衡（{'多' if long_exp > short_exp else '空'}头 "
                        f"{max(long_exp, short_exp):.2f} vs 反向 {min(long_exp, short_exp):.2f}，"
                        f"净占比 {imbalance:.0%} ≥ {host._net_exposure_imbalance_threshold:.0%}），收敛敞口"
                    ),
                })


def diagnose_decision_quality(host, perception, equity, equity_status, mode, alerts):
    """决策记忆质量评估：近期决策盈利周期占比过低 → 暂停进攻；持续触发后进入恢复试探。"""
    # 死锁自愈：持续触发 recovery_after_cycles 周期后，标记 recovery_mode=True，
    # 允许最小试探开单（recovery_boost_scale × boost_step），给系统恢复出口。
    if host._decision_quality_enabled:
        _cur_regime = (perception.get("market_regime") or {}).get("regime")
        score = host._decision_quality_score(_cur_regime)
        if (len(host._decision_memory) >= host._decision_quality_min_samples
                and score < host._decision_quality_threshold):
            host._decision_quality_lock_count += 1
            in_recovery = (
                host._decision_quality_lock_count >= host._decision_quality_recovery_cycles
            )
            alerts.append({
                "level": "warning",
                "type": "decision_quality_low",
                "score": score,
                "lock_count": host._decision_quality_lock_count,
                "recovery_mode": in_recovery,
                "message": (
                    f"近期决策质量过低（盈利周期占比 {score:.0%} < "
                    f"{host._decision_quality_threshold:.0%}），"
                    + ("已进入恢复试探" if in_recovery else "暂停进攻")
                ),
            })
        else:
            # 质量回升 → 重置锁计数
            host._decision_quality_lock_count = 0


def diagnose_stress_test(host, perception, equity, equity_status, mode, alerts):
    """组合压力测试：尾部场景下毛敞口压力损失占权益比例超预算 → 收敛敞口（分级告警）。"""
    if host._stress_guard_enabled:
        ne = _coerce_dict(perception.get("net_exposure"))
        gross = safe_float(ne.get("long"), 0.0) + safe_float(ne.get("short"), 0.0)
        equity = safe_float(perception.get("equity"), 0.0)
        if gross > 0 and equity > 0:
            stress_loss = gross * host._stress_scenario_pct
            if stress_loss / equity >= host._stress_loss_budget:
                alerts.append({
                    "level": "warning",
                    "type": "stress_test_failed",
                    "stress_loss": stress_loss,
                    "gross_exposure": gross,
                    "message": (
                        f"组合压力测试失败：尾部场景（-{host._stress_scenario_pct:.0%}）"
                        f"压力损失 {stress_loss:.2f} 占权益 {stress_loss/equity:.0%} ≥ "
                        f"预算 {host._stress_loss_budget:.0%}，收敛敞口"
                    ),
                })
            # 严重尾部场景（多样化）：更大幅度、更高预算，分级告警（critical）
            severe_loss = gross * host._stress_severe_scenario_pct
            if severe_loss / equity >= host._stress_severe_loss_budget:
                alerts.append({
                    "level": "critical",
                    "type": "severe_stress_test_failed",
                    "stress_loss": severe_loss,
                    "gross_exposure": gross,
                    "message": (
                        f"组合严重压力测试失败：严重尾部场景（-{host._stress_severe_scenario_pct:.0%}）"
                        f"压力损失 {severe_loss:.2f} 占权益 {severe_loss/equity:.0%} ≥ "
                        f"预算 {host._stress_severe_loss_budget:.0%}，紧急收敛敞口"
                    ),
                })


# 账户信号诊断注册表（顺序即执行顺序，与原内联顺序一致）
ACCOUNT_SIGNAL_PLUGINS = (
    diagnose_regime_shift,
    diagnose_profit_take,
    diagnose_goal_planning,
    diagnose_offensive_opportunity,
    diagnose_execution_rejected,
    diagnose_symbol_param_guard,
    diagnose_spot_hold_guard,
    diagnose_hourly_pnl_guard,
    diagnose_trade_frequency_guard,
    diagnose_net_exposure,
    diagnose_decision_quality,
    diagnose_stress_test,
)
