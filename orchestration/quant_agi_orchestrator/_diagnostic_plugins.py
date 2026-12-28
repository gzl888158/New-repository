"""AGI 诊断插件（从大型诊断函数逐批迁出）：plugin(host, contrib, alerts) 原地追加 alerts。"""
from collections import deque

from loguru import logger

from utils.helpers import safe_finite, safe_float, safe_int

from ._serialization import _coerce_dict, build_strategy_metrics

def diagnose_profit_concentration(host, contrib, alerts):
    """组合级盈利集中度（绝对值 + 趋势外推）。"""
    # 组合级盈利集中度：盈利来源是否过度依赖单一策略（单一支柱风险）。
    # 与 correlation（策略间收益相关性）和 diversification（资金配置 HHI）区分：
    # 本维度看「盈利来源的集中度」——即使资金分散（HHI 低）、策略不相关，
    # 若组合盈利过度依赖单一策略，一旦该支柱衰退，组合将无支撑快速转亏。
    if host._profit_concentration_enabled:
        strat_map = _coerce_dict(contrib.get("strategies"))
        total_pnl = safe_float(contrib.get("total_pnl"), 0.0)
        if total_pnl > 0:
            max_pnl = 0.0
            dominant = None
            for sname, sc in strat_map.items():
                if not isinstance(sc, dict):
                    continue
                pnl = safe_float(sc.get("total_pnl"), 0.0)
                if pnl > max_pnl:
                    max_pnl = pnl
                    dominant = sname
            if max_pnl > 0:
                concentration = max_pnl / total_pnl
                if concentration > host._profit_concentration_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "profit_concentration",
                        "strategy": dominant,
                        "concentration": concentration,
                        "message": (
                            f"组合盈利集中度 {concentration:.0%}，过度依赖策略 "
                            f"{dominant}，单一支柱风险"
                        ),
                    })

    # 组合级盈利集中度趋势外推：追踪 profit_concentration（max_pnl/total_pnl）时序，连续
    # 上升 → 单一盈利支柱风险加剧。与 profit_concentration_guard（阈值型，事后）区分：本守卫
    # 看「盈利来源集中度持续上升」轨迹（事前），尚未触及 threshold 即提前收敛。total_pnl<=0
    # 时 concentration 记为 0（盈利转负，集中度度量失效并重置趋势，避免陈旧高值污染）。
    if host._profit_concentration_trend_enabled:
        strat_map = _coerce_dict(contrib.get("strategies"))
        total_pnl = safe_float(contrib.get("total_pnl"), 0.0)
        concentration = 0.0
        dominant = None
        if total_pnl > 0:
            max_pnl = 0.0
            for sname, sc in strat_map.items():
                if not isinstance(sc, dict):
                    continue
                pnl = safe_float(sc.get("total_pnl"), 0.0)
                if pnl > max_pnl:
                    max_pnl = pnl
                    dominant = sname
            if max_pnl > 0:
                concentration = max_pnl / total_pnl
        host._portfolio_profit_concentration_history.append(concentration)
        if (
            len(host._portfolio_profit_concentration_history) == host._profit_concentration_trend_window
            and all(
                host._portfolio_profit_concentration_history[i] > host._portfolio_profit_concentration_history[i - 1]
                for i in range(1, len(host._portfolio_profit_concentration_history))
            )
        ):
            alerts.append({
                "level": "warning",
                "type": "profit_concentration_rising",
                "strategy": dominant,
                "concentration": concentration,
                "message": (
                    f"组合盈利来源集中度连续 {host._profit_concentration_trend_window} 周期上升"
                    f"（当前 {concentration:.0%}），单一盈利支柱风险加剧，收敛支柱敞口"
                ),
            })

def diagnose_tail_risk(host, contrib, alerts):
    """组合级尾部风险（CVaR 代理）：绝对水平 + 趋势外推。"""
    # 组合级尾部风险（CVaR 代理）：组合中最深策略回撤 max(max_drawdown_i) 作为尾部亏损的
    # 保守下界。与 max_drawdown_trend_guard（单策略回撤趋势）区分：本守卫看组合级回撤的
    # 绝对水平——即使各策略回撤未在加深，只要组合中存在一个高回撤策略，尾部风险就高。
    if host._tail_risk_enabled:
        strat_map = _coerce_dict(contrib.get("strategies"))
        max_dd = 0.0
        tail_strategy = None
        for sname, sc in strat_map.items():
            if not isinstance(sc, dict):
                continue
            dd = safe_float(sc.get("max_drawdown"), 0.0)
            if dd > max_dd:
                max_dd = dd
                tail_strategy = sname
        if max_dd > host._tail_risk_threshold:
            alerts.append({
                "level": "warning",
                "type": "high_tail_risk",
                "strategy": tail_strategy,
                "tail_risk": max_dd,
                "message": (
                    f"组合尾部风险偏高：策略 {tail_strategy} 最大回撤 {max_dd:.1%} "
                    f"超过阈值 {host._tail_risk_threshold:.1%}，需收敛尾部暴露"
                ),
            })

    # 组合级协同度收敛：synergy_score 低于阈值 → 策略组合协同劣化（相关地一起亏）。
    # 与 correlation（高相关）、diversification（权重集中）区分：本守卫看「协同质量」——
    # 综合相关性 + 盈亏同向性，捕捉策略「相关且一起亏」的相互拖累。仅策略数 ≥ min_strategies
    # 时评估（synergy 需多策略才有意义，无相关性数据时 synergy 默认 0.5 不会误触发）。
    if host._synergy_enabled:
        strat_map = _coerce_dict(contrib.get("strategies"))
        synergy = safe_float(contrib.get("synergy_score"), 0.5)
        if len(strat_map) >= host._synergy_min_strategies and synergy < host._synergy_threshold:
            alerts.append({
                "level": "warning",
                "type": "low_synergy",
                "synergy_score": synergy,
                "message": (
                    f"组合协同度 {synergy:.2f} 低于阈值 {host._synergy_threshold:.2f}"
                    f"，策略相关且一起亏（协同劣化），收敛组合敞口防相互拖累"
                ),
            })

    # 组合级协同度趋势外推：追踪 synergy_score 时序，连续下降 → 协同质量劣化预警。
    # 与 synergy_guard（阈值型：跌破阈值才收敛）区分：本守卫看「协同质量持续下降」轨迹
    # （事前），尚未跌破阈值即收敛。仅策略数 ≥ min_strategies 时追踪（无相关性数据时
    # synergy 默认 0.5 稳定不下降）。
    if host._synergy_trend_enabled:
        strat_map = _coerce_dict(contrib.get("strategies"))
        synergy = safe_float(contrib.get("synergy_score"), 0.5)
        if len(strat_map) >= host._synergy_trend_min_strategies:
            host._portfolio_synergy_history.append(synergy)
            if (
                len(host._portfolio_synergy_history) == host._synergy_trend_window
                and all(
                    host._portfolio_synergy_history[i] < host._portfolio_synergy_history[i - 1]
                    for i in range(1, len(host._portfolio_synergy_history))
                )
            ):
                alerts.append({
                    "level": "warning",
                    "type": "synergy_deteriorating",
                    "synergy_score": synergy,
                    "message": (
                        f"组合协同度连续 {host._synergy_trend_window} 周期下降"
                        f"（当前 {synergy:.2f}），协同质量劣化，收敛组合敞口防相互拖累"
                    ),
                })

    # 组合级资金效率趋势外推：追踪 efficiency_score 时序，连续下降 → 资金效率劣化预警。
    # 与 portfolio_efficiency_guard（阈值型：跌破阈值才收敛，事后）区分：本守卫看「资金
    # 效率持续下降」轨迹（事前），尚未跌破阈值即收敛；与 portfolio_health_trend（组合
    # 健康度下降，看收益/风险质量）区分：本守卫看资金利用效率（费率/资本回报/风险调整）。
    # 仅在成交数 ≥ min_sample 时追踪（无成交时 efficiency 恒 0 稳定不下降）。
    if host._portfolio_efficiency_trend_enabled:
        eff_total_trades = safe_int(contrib.get("total_trades"), 0)
        efficiency = safe_float(contrib.get("efficiency_score"), 0.0)
        if eff_total_trades >= host._portfolio_efficiency_trend_min_sample:
            host._portfolio_efficiency_history.append(efficiency)
            if (
                len(host._portfolio_efficiency_history) == host._portfolio_efficiency_trend_window
                and all(
                    host._portfolio_efficiency_history[i] < host._portfolio_efficiency_history[i - 1]
                    for i in range(1, len(host._portfolio_efficiency_history))
                )
            ):
                alerts.append({
                    "level": "warning",
                    "type": "efficiency_deteriorating",
                    "efficiency_score": efficiency,
                    "message": (
                        f"组合资金效率连续 {host._portfolio_efficiency_trend_window} 周期下降"
                        f"（当前 {efficiency:.0%}），资金利用效率劣化，收敛组合敞口释放低效占用"
                    ),
                })

    # 组合级尾部风险趋势外推：追踪 tail_risk（最深单策略回撤）时序，连续上升 → 尾部风险
    # 加深预警。与 tail_risk_guard（阈值型：max_dd 超阈值才收敛）区分：本守卫看「尾部风险
    # 持续加深」轨迹（事前），尚未触及阈值即收敛；与 max_drawdown_trend_guard（单策略回撤
    # 趋势）区分：本守卫看组合级最深回撤（尾部），后者看每个策略自身回撤。
    if host._portfolio_tail_risk_trend_enabled:
        strat_map = _coerce_dict(contrib.get("strategies"))
        max_dd = 0.0
        for sc in strat_map.values():
            if isinstance(sc, dict):
                max_dd = max(max_dd, safe_float(sc.get("max_drawdown"), 0.0))
        host._portfolio_tail_risk_history.append(max_dd)
        if (
            len(host._portfolio_tail_risk_history) == host._portfolio_tail_risk_trend_window
            and all(
                host._portfolio_tail_risk_history[i] > host._portfolio_tail_risk_history[i - 1]
                for i in range(1, len(host._portfolio_tail_risk_history))
            )
        ):
            alerts.append({
                "level": "warning",
                "type": "tail_risk_rising",
                "tail_risk": max_dd,
                "message": (
                    f"组合尾部风险连续 {host._portfolio_tail_risk_trend_window} 周期加深"
                    f"（当前最深回撤 {max_dd:.0%}），收敛敞口防尾部暴露"
                ),
            })

def diagnose_strategy_cost_guards(host, contrib, adaptive_funding_threshold,
                                  adaptive_exec_cost_threshold, alerts):
    """策略级成本守卫：手续费率 / 资金费率及其趋势 / 执行质量成本。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        # 策略级手续费率守卫：单策略手续费占毛利比例过高 → 过度交易侵蚀利润。
        # 与 cost_awareness（账户级：账户整体手续费侵蚀）区分：本守卫看单策略粒度，
        # 识别「哪个策略在过度交易」。阈值型守卫，无跨周期状态。仅在总盈亏为正时评估。
        if host._strategy_fee_ratio_enabled and total_pnl > 0:
            s_total_fees = safe_float(c.get("total_fees"), 0.0)
            gross = total_pnl + s_total_fees
            if s_total_fees > 0 and gross > 0:
                fee_ratio = s_total_fees / gross
                if fee_ratio >= host._strategy_fee_ratio_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "high_strategy_fee",
                        "strategy": name,
                        "fee_ratio": fee_ratio,
                        "total_fees": s_total_fees,
                        "message": (
                            f"策略 {name} 手续费侵蚀过高（{fee_ratio:.0%} ≥ "
                            f"{host._strategy_fee_ratio_threshold:.0%}），交易过频，建议降频"
                        ),
                    })

        # 策略级资金费率守卫：单策略资金费占毛利比例过高 → 持仓时间成本侵蚀。
        # 与 strategy_fee_ratio_guard（手续费 = 交易频率成本）区分：本守卫看「资金费率」——
        # 持仓过久（尤其隔夜单边持仓）被 funding 持续侵蚀，即使不交易也亏钱。阈值型守卫，
        # 无跨周期状态。仅在总盈亏为正且资金费为正（支付资金费）时评估。
        if host._funding_cost_enabled and total_pnl > 0:
            s_funding = safe_float(c.get("total_funding_cost"), 0.0)
            s_total_fees = safe_float(c.get("total_fees"), 0.0)
            gross = total_pnl + s_total_fees
            if s_funding > 0 and gross > 0:
                funding_ratio = s_funding / gross
                if funding_ratio >= adaptive_funding_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "high_funding_cost",
                        "strategy": name,
                        "funding_ratio": funding_ratio,
                        "total_funding_cost": s_funding,
                        "message": (
                            f"策略 {name} 资金费侵蚀过高（{funding_ratio:.0%} ≥ "
                            f"{adaptive_funding_threshold:.0%}），持仓过久，建议收敛敞口"
                        ),
                    })

        # 策略级资金费率趋势外推：追踪「资金费率」跨周期时序，连续 window 周期严格上升
        # （持仓时间成本相对盈利持续恶化）→ 事前收敛持仓。与 funding_cost_guard（阈值型：
        # funding_ratio 超 threshold 才收敛）区分：本守卫看「资金费率持续上升」轨迹（事前）。
        # 与 strategy_fee_ratio_trend_guard（手续费率趋势，看换手频率）区分：本守卫看持仓
        # 时间成本趋势。total_pnl<=0 或 funding<=0 时 funding_ratio 记为 0（重置趋势）。
        if host._funding_cost_trend_enabled and total_pnl > 0:
            s_funding = safe_float(c.get("total_funding_cost"), 0.0)
            s_total_fees = safe_float(c.get("total_fees"), 0.0)
            gross = total_pnl + s_total_fees
            funding_ratio = (s_funding / gross) if s_funding > 0 and gross > 0 else 0.0
            funding_hist = host._strategy_funding_cost_history.setdefault(
                str(name), deque(maxlen=host._funding_cost_trend_window)
            )
            funding_hist.append(funding_ratio)
            if (
                len(funding_hist) == host._funding_cost_trend_window
                and funding_ratio > 0
                and all(funding_hist[i] > funding_hist[i - 1] for i in range(1, len(funding_hist)))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "funding_cost_rising",
                    "strategy": name,
                    "funding_ratio": funding_ratio,
                    "message": (
                        f"策略 {name} 资金费率连续 {host._funding_cost_trend_window} 周期上升"
                        f"（当前 {funding_ratio:.0%}），持仓时间成本持续恶化，提前收敛持仓"
                    ),
                })

        # 策略级执行质量成本守卫：滑点 + 点差成本占毛利比例过高 → 执行质量差。
        # 与 strategy_fee_ratio_guard（手续费 = 交易频率成本）、funding_cost_guard（资金费 =
        # 持仓时间成本）区分：本守卫看「执行质量成本」（下单执行时点差/滑点损失），反映流动性、
        # 下单时机、市价 vs 限价的执行质量。阈值型守卫，无跨周期状态。仅在总盈亏为正时评估。
        if host._execution_cost_enabled and total_pnl > 0:
            s_slippage = safe_float(c.get("total_slippage_cost"), 0.0)
            s_spread = safe_float(c.get("total_spread_cost"), 0.0)
            s_total_fees = safe_float(c.get("total_fees"), 0.0)
            gross = total_pnl + s_total_fees
            exec_cost = s_slippage + s_spread
            if exec_cost > 0 and gross > 0:
                exec_ratio = exec_cost / gross
                if exec_ratio >= adaptive_exec_cost_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "high_execution_cost",
                        "strategy": name,
                        "execution_cost_ratio": exec_ratio,
                        "slippage_cost": s_slippage,
                        "spread_cost": s_spread,
                        "message": (
                            f"策略 {name} 执行成本侵蚀过高（{exec_ratio:.0%} ≥ "
                            f"{adaptive_exec_cost_threshold:.0%}），滑点/点差过大，"
                            f"建议改善下单执行质量"
                        ),
                    })

        # 策略级执行成本趋势外推：追踪「执行成本率」跨周期时序，连续 window 周期严格上升
        # （滑点/点差相对盈利持续加剧）→ 事前收敛。与 execution_cost_guard（阈值型：
        # exec_ratio 超 threshold 才收敛）区分：本守卫看「执行成本率持续上升」轨迹（事前）。
        # total_pnl<=0 或 exec_cost<=0 时 exec_ratio 记为 0（重置趋势）。
        if host._execution_cost_trend_enabled and total_pnl > 0:
            s_slippage = safe_float(c.get("total_slippage_cost"), 0.0)
            s_spread = safe_float(c.get("total_spread_cost"), 0.0)
            s_total_fees = safe_float(c.get("total_fees"), 0.0)
            gross = total_pnl + s_total_fees
            exec_cost = s_slippage + s_spread
            exec_ratio = (exec_cost / gross) if exec_cost > 0 and gross > 0 else 0.0
            exec_hist = host._strategy_execution_cost_history.setdefault(
                str(name), deque(maxlen=host._execution_cost_trend_window)
            )
            exec_hist.append(exec_ratio)
            if (
                len(exec_hist) == host._execution_cost_trend_window
                and exec_ratio > 0
                and all(exec_hist[i] > exec_hist[i - 1] for i in range(1, len(exec_hist)))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "execution_cost_rising",
                    "strategy": name,
                    "execution_cost_ratio": exec_ratio,
                    "message": (
                        f"策略 {name} 执行成本率连续 {host._execution_cost_trend_window} 周期上升"
                        f"（当前 {exec_ratio:.0%}），滑点/点差持续加剧，提前收敛敞口"
                    ),
                })

def diagnose_strategy_momentum_guards(host, perception, equity, contrib, alerts):
    """策略级动量/单笔期望守卫：PnL 动量趋势与绝对阈值、单笔期望趋势。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        # 策略级 PnL 动量趋势外推：追踪 trend_pnl_7d_vs_30d 时序，连续下降 → 盈利动量衰竭。
        # 与七子守卫（health/win_rate/sharpe/profit_factor/max_drawdown/capital_return/volatility）
        # 区分：本守卫看「PnL 动量」——近7天 vs 近30天平均 PnL 比率连续下降，意味着策略近期
        # 盈利动能相对中期持续衰竭（虽仍盈利但增长停滞），是七子守卫无法捕获的独立先行指标。
        # 仅在交易笔数达 min_trades 且比率>0（有数据）时追踪，避免无数据（恒0）误触发。
        if host._pnl_momentum_trend_enabled and trades >= host._pnl_momentum_trend_min_trades:
            mom = safe_float(c.get("trend_pnl_7d_vs_30d"), 0.0)
            if mom > 0:
                mom_hist = host._strategy_pnl_momentum_history.setdefault(
                    str(name), deque(maxlen=host._pnl_momentum_trend_window)
                )
                mom_hist.append(mom)
                if len(mom_hist) == host._pnl_momentum_trend_window and all(
                    mom_hist[i] < mom_hist[i - 1] for i in range(1, len(mom_hist))
                ):
                    alerts.append({
                        "level": "warning",
                        "type": "pnl_momentum_deteriorating",
                        "strategy": name,
                        "pnl_momentum": mom,
                        "message": (
                            f"策略 {name} PnL 动量连续 {host._pnl_momentum_trend_window} 周期下降"
                            f"（当前 {mom:.2f}），近期盈利动能衰竭，提前降杠杆"
                        ),
                    })

        # 策略级 PnL 动量绝对阈值守卫：动量 < min_momentum_ratio（近期动能相对中期明显减弱）→ 提前降杠杆。
        # 与 pnl_momentum_trend_guard（连续下降，趋势型）区分：本守卫看「绝对阈值」——动量已衰减到
        # 阈值以下但未连续下降（平坦低位）时趋势守卫不触发，但策略实际在「增长动能衰竭」。
        # 与 strategy_declining（需 grade D/F）区分：本守卫不看健康度，动量衰竭但健康度仍 A/B/C 也收敛。
        # 仅在交易笔数达 min_trades 且 0<动量<阈值（有数据且为正，排除无数据恒0）时评估。阈值型守卫。
        if (host._pnl_momentum_guard_enabled
                and trades >= host._pnl_momentum_guard_min_trades):
            mom = safe_float(c.get("trend_pnl_7d_vs_30d"), 0.0)
            if 0 < mom < host._pnl_momentum_guard_min_ratio:
                alerts.append({
                    "level": "warning",
                    "type": "pnl_momentum_faded",
                    "strategy": name,
                    "pnl_momentum": mom,
                    "message": (
                        f"策略 {name} PnL 动量衰竭（{mom:.2f} < "
                        f"{host._pnl_momentum_guard_min_ratio:.2f}），"
                        f"近期盈利动能相对中期明显减弱，提前降杠杆收敛"
                    ),
                })

        # 策略级单笔期望值趋势外推：追踪 pnl_per_trade 时序，连续下降 → 交易质量恶化。
        # 与九子守卫区分：本守卫看「单笔期望」——pnl_per_trade（每笔平均盈亏）连续下降意味着
        # 策略每笔交易价值持续萎缩（靠更多交易堆砌总利润，规模换质量），是独立先行指标。
        # 仅在交易笔数达 min_trades 时追踪，避免小样本噪声误触发。
        if host._pnl_per_trade_trend_enabled and trades >= host._pnl_per_trade_trend_min_trades:
            ppt = safe_float(c.get("pnl_per_trade"), 0.0)
            ppt_hist = host._strategy_pnl_per_trade_history.setdefault(
                str(name), deque(maxlen=host._pnl_per_trade_trend_window)
            )
            ppt_hist.append(ppt)
            if len(ppt_hist) == host._pnl_per_trade_trend_window and all(
                ppt_hist[i] < ppt_hist[i - 1] for i in range(1, len(ppt_hist))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "pnl_per_trade_deteriorating",
                    "strategy": name,
                    "pnl_per_trade": ppt,
                    "message": (
                        f"策略 {name} 单笔期望值连续 {host._pnl_per_trade_trend_window} 周期下降"
                        f"（当前 {ppt:.4f}），每笔交易价值持续萎缩，提前降杠杆"
                    ),
                })

        # 单笔期望值绝对值守卫：pnl_per_trade 已低于 min_pnl_per_trade（绝对阈值）但尚未连续
        # 下降时趋势守卫不触发，但策略实际在「每笔交易无正期望」状态（交易质量差，靠规模堆砌
        # 或亏损）。仅在交易笔数达 min_trades 时评估。阈值型守卫（非趋势型），无跨周期状态。
        if (host._pnl_per_trade_guard_enabled
                and trades >= host._pnl_per_trade_guard_min_trades):
            ppt = safe_float(c.get("pnl_per_trade"), 0.0)
            if ppt < host._pnl_per_trade_guard_min_value:
                alerts.append({
                    "level": "warning",
                    "type": "low_pnl_per_trade",
                    "strategy": name,
                    "pnl_per_trade": ppt,
                    "message": (
                        f"策略 {name} 单笔期望值 {ppt:.4f} 低于阈值 "
                        f"{host._pnl_per_trade_guard_min_value:.4f}，每笔交易无正期望，提前降杠杆收敛"
                    ),
                })

def diagnose_strategy_direction_guards(host, perception, equity, contrib, alerts):
    """策略级方向/交易质量守卫：多空方向失衡、手续费率趋势（及区间内同源守卫）。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        # 策略级多空方向失衡守卫：某一方向累计亏损且绝对亏损占比过高 → 方向判断错误。
        # 与连续亏损（consecutive_losses，看连败时序）区分：本守卫看「方向」——策略多空
        # 两个方向都有交易，但一个方向持续逆势开仓（该方向累计盈亏为负）。仅当两个方向
        # 交易笔数均达 min_trades 时评估。阈值型守卫，无跨周期状态。
        if host._long_short_imbalance_enabled:
            long_trades = safe_int(c.get("long_trades"), 0)
            short_trades = safe_int(c.get("short_trades"), 0)
            if (
                long_trades >= host._long_short_imbalance_min_trades
                and short_trades >= host._long_short_imbalance_min_trades
            ):
                long_pnl = safe_float(c.get("long_pnl"), 0.0)
                short_pnl = safe_float(c.get("short_pnl"), 0.0)
                gross_abs = abs(long_pnl) + abs(short_pnl)
                if gross_abs > 0:
                    # 多头方向亏损（空头盈利或至少多头亏损显著）
                    if long_pnl < 0:
                        loss_ratio = abs(long_pnl) / gross_abs
                        if loss_ratio >= host._long_short_imbalance_loss_ratio:
                            alerts.append({
                                "level": "warning",
                                "type": "long_side_losing",
                                "strategy": name,
                                "long_pnl": long_pnl,
                                "short_pnl": short_pnl,
                                "loss_ratio": loss_ratio,
                                "message": (
                                    f"策略 {name} 多头方向持续亏损（多头 {long_pnl:.2f}，"
                                    f"空头 {short_pnl:.2f}，多头亏损占比 {loss_ratio:.0%}），"
                                    f"逆势开多，提前降杠杆收敛"
                                ),
                            })
                    # 空头方向亏损（多头盈利或至少空头亏损显著）
                    if short_pnl < 0:
                        loss_ratio = abs(short_pnl) / gross_abs
                        if loss_ratio >= host._long_short_imbalance_loss_ratio:
                            alerts.append({
                                "level": "warning",
                                "type": "short_side_losing",
                                "strategy": name,
                                "long_pnl": long_pnl,
                                "short_pnl": short_pnl,
                                "loss_ratio": loss_ratio,
                                "message": (
                                    f"策略 {name} 空头方向持续亏损（多头 {long_pnl:.2f}，"
                                    f"空头 {short_pnl:.2f}，空头亏损占比 {loss_ratio:.0%}），"
                                    f"逆势开空，提前降杠杆收敛"
                                ),
                            })

        # 策略方向偏好失衡：多空总笔数达 min_trades 但单边笔数占比过高（几乎只做多/只做空）
        # → 方向过于单一、缺乏双向灵活性（追涨杀跌的结构性风险），提前降杠杆收敛。
        # 与 long_short_imbalance_guard（看方向盈亏，事后）区分：本守卫看方向笔数失衡（事前）。
        if host._direction_bias_enabled:
            long_trades = safe_int(c.get("long_trades"), 0)
            short_trades = safe_int(c.get("short_trades"), 0)
            total_dir_trades = long_trades + short_trades
            if total_dir_trades >= host._direction_bias_min_trades:
                bias_ratio = max(long_trades, short_trades) / total_dir_trades
                if bias_ratio >= host._direction_bias_ratio_threshold:
                    bias_side = "多" if long_trades >= short_trades else "空"
                    alerts.append({
                        "level": "warning",
                        "type": "direction_bias",
                        "strategy": name,
                        "long_trades": long_trades,
                        "short_trades": short_trades,
                        "bias_ratio": bias_ratio,
                        "message": (
                            f"策略 {name} 方向偏好失衡（{bias_side}头 {max(long_trades, short_trades)} 笔"
                            f" / 总 {total_dir_trades} 笔，单边占比 {bias_ratio:.0%} ≥ "
                            f"{host._direction_bias_ratio_threshold:.0%}），方向单一缺乏对冲，"
                            f"提前降杠杆收敛"
                        ),
                    })

def diagnose_strategy_fee_trend_guards(host, perception, equity, contrib, alerts):
    """策略级手续费率趋势守卫（从 direction 插件拆出，保持行为不变）。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        # 策略级手续费率趋势外推：追踪 fee_ratio 时序，连续上升 → 交易成本侵蚀加剧预警。
        # 与 strategy_fee_ratio_guard（阈值型：超 threshold 才收敛）区分：本守卫看「手续费率
        # 持续上升」轨迹（事前），尚未触及阈值即降频收敛。total_pnl<=0 时 fee_ratio 记为 0（重置趋势）。
        if host._strategy_fee_ratio_trend_enabled and total_pnl > 0:
            s_total_fees = safe_float(c.get("total_fees"), 0.0)
            gross = total_pnl + s_total_fees
            fee_ratio = (s_total_fees / gross) if s_total_fees > 0 and gross > 0 else 0.0
            fee_hist = host._strategy_fee_ratio_history.setdefault(
                str(name), deque(maxlen=host._strategy_fee_ratio_trend_window)
            )
            fee_hist.append(fee_ratio)
            if (
                len(fee_hist) == host._strategy_fee_ratio_trend_window
                and fee_ratio > 0
                and all(fee_hist[i] > fee_hist[i - 1] for i in range(1, len(fee_hist)))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "strategy_fee_ratio_rising",
                    "strategy": name,
                    "fee_ratio": fee_ratio,
                    "message": (
                        f"策略 {name} 手续费率连续 {host._strategy_fee_ratio_trend_window} 周期上升"
                        f"（当前 {fee_ratio:.0%}），交易成本侵蚀加剧，提前降频收敛"
                    ),
                })


def diagnose_strategy_quality_trend_guards(host, perception, equity, contrib, alerts):
    """策略级质量趋势守卫：健康度/胜率/夏普及胜率绝对阈值。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        # 健康度趋势外推：追踪 health_score 时序，连续下降 → 事前预警（降杠杆）
        if host._health_trend_enabled:
            hs = safe_float(c.get("health_score"), 0.0)
            hist = host._strategy_health_history.setdefault(
                str(name), deque(maxlen=host._health_trend_window)
            )
            hist.append(hs)
            if len(hist) == host._health_trend_window and all(
                hist[i] < hist[i - 1] for i in range(1, len(hist))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "health_deteriorating",
                    "strategy": name,
                    "health_score": hs,
                    "message": (
                        f"策略 {name} 健康度连续 {host._health_trend_window} 周期下降"
                        f"（当前 {hs:.0f}），提前降杠杆防恶化"
                    ),
                })

        # 胜率趋势外推：追踪 win_rate 时序，连续下降 → 事前预警（降杠杆）
        # 仅在交易笔数达 min_trades 时追踪，避免样本不足的噪声误触发
        if host._win_rate_trend_enabled and trades >= host._win_rate_trend_min_trades:
            wr = safe_float(c.get("win_rate"), 0.0)
            wr_hist = host._strategy_win_rate_history.setdefault(
                str(name), deque(maxlen=host._win_rate_trend_window)
            )
            wr_hist.append(wr)
            if len(wr_hist) == host._win_rate_trend_window and all(
                wr_hist[i] < wr_hist[i - 1] for i in range(1, len(wr_hist))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "win_rate_deteriorating",
                    "strategy": name,
                    "win_rate": wr,
                    "message": (
                        f"策略 {name} 胜率连续 {host._win_rate_trend_window} 周期下降"
                        f"（当前 {wr:.1%}），提前降杠杆防恶化"
                    ),
                })

        # 胜率绝对值守卫：胜率已低于 min_win_rate（绝对阈值）但尚未连续下降时趋势守卫不触发，
        # 但策略实际在「长期低胜率」状态（赢少输多，策略有效性存疑）。仅在交易笔数达 min_trades
        # 时评估（样本不足的胜率噪声大）。阈值型守卫（非趋势型），无跨周期状态。
        if (host._win_rate_guard_enabled
                and trades >= host._win_rate_guard_min_trades):
            wr = safe_float(c.get("win_rate"), 0.0)
            if wr < host._win_rate_guard_min_win_rate:
                alerts.append({
                    "level": "warning",
                    "type": "low_win_rate",
                    "strategy": name,
                    "win_rate": wr,
                    "message": (
                        f"策略 {name} 胜率 {wr:.1%} 低于阈值 "
                        f"{host._win_rate_guard_min_win_rate:.1%}，长期低胜率，提前降杠杆收敛"
                    ),
                })

        # 夏普趋势外推：追踪 sharpe_ratio 时序，连续下降 → 事前预警（降杠杆）
        # 夏普下降意味着策略在承担更多风险获取同等收益，是 PnL 转负前的先行指标
        # 仅在交易笔数达 min_trades 时追踪，避免样本不足的噪声误触发
        if host._sharpe_trend_enabled and trades >= host._sharpe_trend_min_trades:
            sr = safe_float(c.get("sharpe_ratio"), 0.0)
            sr_hist = host._strategy_sharpe_history.setdefault(
                str(name), deque(maxlen=host._sharpe_trend_window)
            )
            sr_hist.append(sr)
            if len(sr_hist) == host._sharpe_trend_window and all(
                sr_hist[i] < sr_hist[i - 1] for i in range(1, len(sr_hist))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "sharpe_deteriorating",
                    "strategy": name,
                    "sharpe_ratio": sr,
                    "message": (
                        f"策略 {name} 夏普比率连续 {host._sharpe_trend_window} 周期下降"
                        f"（当前 {sr:.2f}），风险调整后收益恶化，提前降杠杆"
                    ),
                })

        # 连续亏损收敛：consecutive_losses ≥ loss_threshold → 提前降杠杆（事前风控）
        # 阈值型守卫（非趋势型），直接读 contribution 实时数据，无需 AGI 追踪时序。
        # 填补「策略健康」与「硬冻结（consecutive_losses≥5）」之间的响应空白：
        # 在策略管理器级 FROZEN 之前，AGI 先降杠杆收敛敞口，避免亏损扩散。
        if host._consecutive_losses_enabled:
            cl = safe_int(c.get("consecutive_losses"), 0)
            if cl >= host._consecutive_losses_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "strategy_losing_streak",
                    "strategy": name,
                    "consecutive_losses": cl,
                    "message": (
                        f"策略 {name} 连续亏损 {cl} 笔（≥ "
                        f"{host._consecutive_losses_threshold}），提前降杠杆收敛"
                    ),
                })

        # 止损频率收敛：止损率（stop_loss_count/total_trades）过高 → 入场时机差预警。
        # 与 consecutive_losses（连续亏损笔数，看连败）区分：本守卫看「止损占比」——
        # 即使亏损不连续，止损交易占比过高也说明开仓位置不佳（追高开多/追低开空）。
        # 仅在交易笔数达 min_trades 时评估，避免样本不足噪声误触发。
        if host._stop_loss_frequency_enabled and trades >= host._stop_loss_frequency_min_trades:
            slc = safe_int(c.get("stop_loss_count"), 0)
            if slc > 0:
                slr = slc / trades
                if slr >= host._stop_loss_frequency_ratio_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "high_stop_loss_rate",
                        "strategy": name,
                        "stop_loss_count": slc,
                        "stop_loss_ratio": slr,
                        "message": (
                            f"策略 {name} 止损率过高（{slr:.0%} ≥ "
                            f"{host._stop_loss_frequency_ratio_threshold:.0%}），"
                            f"入场时机差，提前降杠杆收敛"
                        ),
                    })


def diagnose_strategy_loss_quality_guards(host, perception, equity, contrib, alerts):
    """策略级亏损与离场质量守卫：浮亏/已实现亏损及其趋势、止盈止损比、盈亏比。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        # 策略级浮亏止损：单策略浮亏（unrealized_pnl<0）占账户权益比例超阈值 → 止损
        if host._unrealized_loss_enabled:
            upl = safe_float(c.get("unrealized_pnl"), 0.0)
            eq = safe_float(equity, 0.0)
            if upl < 0 and eq > 0:
                loss_pct = -upl / eq
                if loss_pct >= host._unrealized_loss_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "strategy_floating_loss",
                        "strategy": name,
                        "unrealized_pnl": upl,
                        "loss_pct": loss_pct,
                        "message": (
                            f"策略 {name} 当前浮亏 {upl:.2f}（占权益 {loss_pct:.1%} ≥ "
                            f"{host._unrealized_loss_threshold:.1%}），建议止损减仓"
                        ),
                    })

        # 策略级已实现亏损守卫：已平仓交易累计为负（永久损失）占权益比例超阈值 → 收敛资金权重。
        # 与 unrealized_loss_guard（浮亏，可能回本）区分：本守卫看「已实现亏损」（不可逆、永久）。
        if host._realized_loss_enabled:
            rl = safe_float(c.get("realized_pnl"), 0.0)
            eq = safe_float(equity, 0.0)
            if rl < 0 and eq > 0:
                rloss_pct = -rl / eq
                if rloss_pct >= host._realized_loss_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "realized_loss",
                        "strategy": name,
                        "realized_pnl": rl,
                        "loss_pct": rloss_pct,
                        "message": (
                            f"策略 {name} 已实现亏损 {rl:.2f}（占权益 {rloss_pct:.1%} ≥ "
                            f"{host._realized_loss_threshold:.1%}），频繁交易累积永久损失，收敛资金权重"
                        ),
                    })

        # 策略级浮亏加深趋势外推：追踪 unrealized_pnl 时序，连续下降（浮亏加深）→ 事前预警。
        # 与 unrealized_loss_guard（阈值型：浮亏占权益超 loss_threshold 才清仓）区分：
        # 本守卫在浮亏触及阈值之前收敛敞口（事前），仅当当前处于浮亏（unrealized_pnl<0）
        # 且连续 window 周期下降时触发。与 give_back（浮盈回吐，收益侧）形成对称。
        if host._unrealized_loss_trend_enabled:
            upl = safe_float(c.get("unrealized_pnl"), 0.0)
            upl_hist = host._strategy_unrealized_loss_history.setdefault(
                str(name), deque(maxlen=host._unrealized_loss_trend_window)
            )
            upl_hist.append(upl)
            if (
                len(upl_hist) == host._unrealized_loss_trend_window
                and upl < 0  # 当前处于浮亏
                and all(upl_hist[i] < upl_hist[i - 1] for i in range(1, len(upl_hist)))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "unrealized_loss_deteriorating",
                    "strategy": name,
                    "unrealized_pnl": upl,
                    "message": (
                        f"策略 {name} 浮亏连续 {host._unrealized_loss_trend_window} 周期加深"
                        f"（当前 {upl:.2f}），提前收敛敞口止损"
                    ),
                })

        # 策略级止盈止损比守卫：止盈笔数相对止损笔数过少 → 离场质量差（善止损不善止盈）。
        # 与 stop_loss_frequency_guard（止损率过高，看入场时机差）区分：本守卫看「止盈/止损比」，
        # 赚的时候不落袋、亏的时候才离场，是「稳定资金增长」的另一隐患。仅在交易笔数达
        # min_trades 且有止损单（stop_loss_count>0）时评估。阈值型守卫，无跨周期状态。
        if host._take_profit_ratio_enabled and trades >= host._take_profit_ratio_min_trades:
            slc = safe_int(c.get("stop_loss_count"), 0)
            tpc = safe_int(c.get("take_profit_count"), 0)
            if slc > 0:
                tp_ratio = tpc / slc
                if tp_ratio < host._take_profit_ratio_min_ratio:
                    alerts.append({
                        "level": "warning",
                        "type": "low_take_profit_ratio",
                        "strategy": name,
                        "take_profit_count": tpc,
                        "stop_loss_count": slc,
                        "take_profit_ratio": tp_ratio,
                        "message": (
                            f"策略 {name} 止盈止损比过低（止盈 {tpc} / 止损 {slc} = "
                            f"{tp_ratio:.2f} < {host._take_profit_ratio_min_ratio:.2f}），"
                            f"善止损不善止盈，提前降杠杆收敛"
                        ),
                    })

        # 策略级盈亏比守卫：平均盈利/平均亏损过低 → 单笔盈亏结构差（小赚大亏）。
        # 与 take_profit_ratio_guard（止盈笔数/止损笔数，看「离场笔数」质量）区分：本守卫看
        # 「金额」——avg_win/avg_loss 低于阈值，赚的时候赚得少、亏的时候亏得多（追涨杀跌的
        # 典型盈亏结构）。与 profit_factor_trend_guard（累计盈亏比，被胜率稀释，看趋势）区分：
        # 本守卫看纯单笔金额结构。仅在交易笔数达 min_trades 且有盈亏单时评估。阈值型守卫。
        if host._win_loss_ratio_enabled and trades >= host._win_loss_ratio_min_trades:
            avg_win = safe_float(c.get("avg_win"), 0.0)
            avg_loss = safe_float(c.get("avg_loss"), 0.0)
            if avg_win > 0 and avg_loss > 0:
                wl_ratio = avg_win / avg_loss
                if wl_ratio < host._win_loss_ratio_min_ratio:
                    alerts.append({
                        "level": "warning",
                        "type": "low_win_loss_ratio",
                        "strategy": name,
                        "avg_win": avg_win,
                        "avg_loss": avg_loss,
                        "win_loss_ratio": wl_ratio,
                        "message": (
                            f"策略 {name} 盈亏比过低（平均盈利 {avg_win:.2f} / 平均亏损 "
                            f"{avg_loss:.2f} = {wl_ratio:.2f} < "
                            f"{host._win_loss_ratio_min_ratio:.2f}），小赚大亏，提前降杠杆收敛"
                        ),
                    })


def diagnose_strategy_risk_quality_guards(host, perception, equity, contrib, alerts):
    """策略级风险质量守卫：止盈止损金额比、风险调整后贡献、夏普绝对阈值。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        # 策略级止盈止损盈亏金额比守卫：止盈累计盈亏相对止损累计亏损过少 → 仓位管理失衡
        # （赚的时候轻仓、亏的时候重仓）。与 take_profit_ratio_guard（止盈/止损「笔数」比）
        # 和 win_loss_ratio_guard（平均「单笔」盈利/亏损比）区分：本守卫看「累计金额」——
        # 止盈单总赚的 vs 止损单总亏的，即使笔数比、单笔金额比都健康，若盈利单轻仓、亏损单
        # 重仓，止盈累计金额仍会低于止损累计亏损，是追涨杀跌的仓位管理特征。阈值型守卫。
        if host._take_profit_pnl_ratio_enabled and trades >= host._take_profit_pnl_ratio_min_trades:
            tp_pnl = safe_float(c.get("take_profit_pnl"), 0.0)
            sl_pnl = safe_float(c.get("stop_loss_pnl"), 0.0)
            if tp_pnl > 0 and sl_pnl < 0:
                pnl_ratio = tp_pnl / abs(sl_pnl)
                if pnl_ratio < host._take_profit_pnl_ratio_min_ratio:
                    alerts.append({
                        "level": "warning",
                        "type": "low_take_profit_pnl_ratio",
                        "strategy": name,
                        "take_profit_pnl": tp_pnl,
                        "stop_loss_pnl": sl_pnl,
                        "take_profit_pnl_ratio": pnl_ratio,
                        "message": (
                            f"策略 {name} 止盈止损盈亏金额比过低（止盈累计 {tp_pnl:.2f} / "
                            f"止损累计 |{sl_pnl:.2f}| = {pnl_ratio:.2f} < "
                            f"{host._take_profit_pnl_ratio_min_ratio:.2f}），"
                            f"赚的时候轻仓、亏的时候重仓，提前降杠杆收敛"
                        ),
                    })

        # 风险调整后贡献守卫：盈利但风险调整后贡献过低 → 小赚大扛（盈利/回撤比失衡）。
        # 与 max_drawdown_trend_guard（回撤深度趋势，事前）、tail_risk_guard（回撤绝对水平，
        # 阈值）区分：本守卫看「风险调整后贡献」（PnL / MaxDD）——一个策略 total_pnl>0
        # （仍盈利）但盈利相对所承受的回撤过少（赚的没扛的多），是「追涨杀跌、频繁交易」
        # 的风险收益比失衡特征。仅在交易笔数达 min_trades 且 total_pnl>0 时评估。阈值型守卫。
        if (host._risk_adjusted_contribution_enabled
                and trades >= host._risk_adjusted_contribution_min_trades
                and total_pnl > 0):
            rac = safe_float(c.get("risk_adjusted_contribution"), 0.0)
            if 0 < rac < host._risk_adjusted_contribution_min_ratio:
                alerts.append({
                    "level": "warning",
                    "type": "low_risk_adjusted_contribution",
                    "strategy": name,
                    "risk_adjusted_contribution": rac,
                    "max_drawdown": safe_float(c.get("max_drawdown"), 0.0),
                    "message": (
                        f"策略 {name} 风险调整后贡献过低（{rac:.2f} < "
                        f"{host._risk_adjusted_contribution_min_ratio:.2f}），"
                        f"盈利不足以覆盖所承受的回撤风险，提前降杠杆收敛"
                    ),
                })

        # 夏普比率绝对阈值守卫：负夏普（sharpe < min_sharpe_ratio）→ 提前降杠杆（事前风控）。
        # 与 sharpe_trend_guard（连续下降，趋势型）区分：本守卫看「绝对阈值」——策略夏普长期
        # 为负（风险调整后负收益）但未连续下降（平坦负值）时趋势守卫不触发，但策略实际在
        # 「承担风险却负收益」（单笔盈亏均值为负 = 平均每笔亏损），是纯亏损硬信号，应提前收敛。
        # 仅在交易笔数达 min_trades 时评估（样本不足时夏普噪声大）。阈值型守卫，无跨周期状态。
        if (host._sharpe_ratio_enabled
                and trades >= host._sharpe_ratio_min_trades):
            sr = safe_float(c.get("sharpe_ratio"), 0.0)
            if sr < host._sharpe_ratio_min_ratio:
                alerts.append({
                    "level": "warning",
                    "type": "negative_sharpe",
                    "strategy": name,
                    "sharpe_ratio": sr,
                    "message": (
                        f"策略 {name} 夏普比率为负（{sr:.2f} < "
                        f"{host._sharpe_ratio_min_ratio:.2f}），风险调整后负收益，"
                        f"提前降杠杆收敛"
                    ),
                })



def diagnose_strategy_dormant_guards(host, perception, equity, contrib, alerts):
    """策略级资金效率守卫：休眠资金回收、健康度骤降。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        # 策略休眠资金回收守卫：曾活跃但长时间未交易 → 回收闲置资金（激活 lifecycle_last_trade_age_hours）
        # 与 strategy_dormant（lifecycle=="dormant"，idle>72h → strategy_pause 停开新仓）区分：
        # 本守卫在更早的 reclaim_idle_hours（默认48h）回收资金（reallocate decrease），事前释放
        # 闲置资金到活跃策略；strategy_dormant 是事后停开新仓。二者互补：先回收资金、再停开新仓。
        # 仅在曾活跃（total_trades≥min_trades）时评估，避免误回收无数据策略。阈值型守卫。
        if (host._strategy_staleness_enabled
                and trades >= host._strategy_staleness_min_trades):
            idle_hours = safe_float(c.get("lifecycle_last_trade_age_hours"), 0.0)
            if idle_hours >= host._strategy_staleness_reclaim_idle_hours:
                alerts.append({
                    "level": "warning",
                    "type": "strategy_stale",
                    "strategy": name,
                    "idle_hours": idle_hours,
                    "message": (
                        f"策略 {name} 已闲置 {idle_hours:.1f}h（≥ "
                        f"{host._strategy_staleness_reclaim_idle_hours:.0f}h），"
                        f"回收闲置资金到活跃策略"
                    ),
                })

        # 健康度骤降守卫：单周期健康度骤降（突然恶化）→ 提前降杠杆（激活 delta_health）
        # 与 health_trend_guard（连续 window 周期渐降，事前慢信号）区分：本守卫看「单周期
        # 骤降」（急信号）——健康度在一个周期内暴跌 ≥ crash_threshold（默认20分），即使
        # 尚未连续下降也应收敛，是比渐降更即时的健康恶化信号。仅在交易笔数达 min_trades
        # 时评估（样本不足的 delta_health 噪声大）。阈值型守卫。
        if (host._health_crash_enabled
                and trades >= host._health_crash_min_trades):
            dh = safe_float(c.get("delta_health"), 0.0)
            if dh <= -host._health_crash_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "health_crash",
                    "strategy": name,
                    "delta_health": dh,
                    "message": (
                        f"策略 {name} 健康度单周期骤降 {dh:.1f} 分（≤ "
                        f"-{host._health_crash_threshold:.0f}），健康状态突然恶化，提前降杠杆收敛"
                    ),
                })



def diagnose_strategy_volatility_guards(host, perception, equity, contrib, alerts):
    """策略级波动率与回撤守卫：波动率预算、回撤持续时间等。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        # 组合波动率预算守卫：单策略单笔盈亏标准差超预算（绝对阈值）→ 提前降杠杆。
        # 与 volatility_trend_guard（波动率连续上升，趋势型）区分：本守卫看「绝对阈值」——
        # 单笔盈亏标准差 volatility > volatility_budget 即收敛，即使尚未连续上升，构成
        # 波动率维度的「阈值 + 趋势」双层。仅在交易笔数达 min_trades 时评估。阈值型守卫。
        if (host._volatility_budget_enabled
                and trades >= host._volatility_budget_min_trades):
            vol = safe_float(c.get("volatility"), 0.0)
            if vol > host._volatility_budget:
                alerts.append({
                    "level": "warning",
                    "type": "volatility_over_budget",
                    "strategy": name,
                    "volatility": vol,
                    "message": (
                        f"策略 {name} 单笔盈亏标准差 {vol:.2f} 超波动率预算 "
                        f"{host._volatility_budget:.2f}，波动过大，提前降杠杆收敛"
                    ),
                })

        # 盈亏比趋势外推：追踪 profit_factor 时序，连续下降 → 事前预警（降杠杆）
        # profit_factor 度量「赢的幅度 vs 输的幅度」，独立于胜率频率与夏普——
        # 一个策略可能胜率高但每笔赢小输大导致 profit_factor 持续下滑（盈亏比恶化）。
        # 仅在交易笔数达 min_trades 时追踪，避免样本不足的噪声误触发。
        if host._profit_factor_trend_enabled and trades >= host._profit_factor_trend_min_trades:
            pf = safe_float(c.get("profit_factor"), 1.0)
            pf_hist = host._strategy_profit_factor_history.setdefault(
                str(name), deque(maxlen=host._profit_factor_trend_window)
            )
            pf_hist.append(pf)
            if len(pf_hist) == host._profit_factor_trend_window and all(
                pf_hist[i] < pf_hist[i - 1] for i in range(1, len(pf_hist))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "profit_factor_deteriorating",
                    "strategy": name,
                    "profit_factor": pf,
                    "message": (
                        f"策略 {name} 盈亏比连续 {host._profit_factor_trend_window} 周期下降"
                        f"（当前 {pf:.2f}），赢亏幅度比恶化，提前降杠杆"
                    ),
                })

        # 盈亏比绝对阈值守卫：盈亏比 < min_profit_factor（总亏损>总盈利，已实现净亏损）→ 提前降杠杆。
        # 与 profit_factor_trend_guard（连续下降，趋势型）区分：本守卫看「绝对阈值」——策略盈亏比
        # 长期 <1（已实现净亏损）但未连续下降（平坦低位）时趋势守卫不触发，但策略实际在
        # 「总亏损超过总盈利」，是频繁交易消耗资金的直接体现（已实现口径），应提前收敛。
        # 仅在交易笔数达 min_trades 时评估（样本不足时盈亏比噪声大）。阈值型守卫，无跨周期状态。
        if (host._profit_factor_guard_enabled
                and trades >= host._profit_factor_guard_min_trades):
            pf = safe_float(c.get("profit_factor"), 0.0)
            if 0 < pf < host._profit_factor_guard_min_ratio:
                alerts.append({
                    "level": "warning",
                    "type": "low_profit_factor",
                    "strategy": name,
                    "profit_factor": pf,
                    "message": (
                        f"策略 {name} 盈亏比过低（{pf:.2f} < "
                        f"{host._profit_factor_guard_min_ratio:.2f}），总亏损超过总盈利"
                        f"（已实现净亏损），提前降杠杆收敛"
                    ),
                })

        # 最大回撤趋势外推：追踪 max_drawdown 时序，连续上升（加深）→ 事前预警（降杠杆）
        # max_drawdown 是纯风险维度的独立信号——策略可能收益好但回撤持续加深（承担更大风险）。
        # 与前四子守卫（收益质量维度）区分：本守卫看回撤深度轨迹（风险深度维度）。
        # 仅在交易笔数达 min_trades 时追踪，避免样本不足的噪声误触发。
        if host._max_drawdown_trend_enabled and trades >= host._max_drawdown_trend_min_trades:
            dd = safe_float(c.get("max_drawdown"), 0.0)
            dd_hist = host._strategy_max_drawdown_history.setdefault(
                str(name), deque(maxlen=host._max_drawdown_trend_window)
            )
            dd_hist.append(dd)
            if len(dd_hist) == host._max_drawdown_trend_window and all(
                dd_hist[i] > dd_hist[i - 1] for i in range(1, len(dd_hist))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "max_drawdown_deteriorating",
                    "strategy": name,
                    "max_drawdown": dd,
                    "message": (
                        f"策略 {name} 最大回撤连续 {host._max_drawdown_trend_window} 周期加深"
                        f"（当前 {dd:.2%}），风险深度扩大，提前降杠杆"
                    ),
                })

        # 最大回撤绝对值守卫：max_drawdown 已超过阈值（绝对深度）但尚未连续加深时趋势守卫不触发，
        # 但策略实际在「深度回撤」状态（风险敞口过大、抗风险能力弱）。仅在交易笔数达 min_trades
        # 时评估（样本不足的回撤统计不稳定）。阈值型守卫（非趋势型），无跨周期状态。
        if (host._max_drawdown_guard_enabled
                and trades >= host._max_drawdown_guard_min_trades):
            dd = safe_float(c.get("max_drawdown"), 0.0)
            if dd >= host._max_drawdown_guard_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "high_max_drawdown",
                    "strategy": name,
                    "max_drawdown": dd,
                    "message": (
                        f"策略 {name} 最大回撤 {dd:.2%} 超阈值 "
                        f"{host._max_drawdown_guard_threshold:.2%}，深度回撤，提前降杠杆收敛"
                    ),
                })

        # 回撤持续时间趋势外推：追踪 max_drawdown_duration_hours 时序，连续上升（拉长）→
        # 恢复能力下降预警。与 max_drawdown_trend（回撤「深度」加深）区分：本守卫看回撤
        # 「时长」拉长——策略可能回撤不深但长时间无法收复前高（阴跌、慢恢复），是独立于
        # 回撤深度的「资金时间价值」维度。仅在交易笔数达 min_trades 时追踪。
        if host._drawdown_duration_trend_enabled and trades >= host._drawdown_duration_trend_min_trades:
            ddh = safe_float(c.get("max_drawdown_duration_hours"), 0.0)
            ddh_hist = host._strategy_drawdown_duration_history.setdefault(
                str(name), deque(maxlen=host._drawdown_duration_trend_window)
            )
            ddh_hist.append(ddh)
            if len(ddh_hist) == host._drawdown_duration_trend_window and all(
                ddh_hist[i] > ddh_hist[i - 1] for i in range(1, len(ddh_hist))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "drawdown_duration_deteriorating",
                    "strategy": name,
                    "max_drawdown_duration_hours": ddh,
                    "message": (
                        f"策略 {name} 回撤持续时长连续 {host._drawdown_duration_trend_window} 周期拉长"
                        f"（当前 {ddh:.1f}h），恢复能力下降，提前降杠杆"
                    ),
                })


def diagnose_strategy_delta_pnl_guards(host, perception, equity, contrib, alerts):
    """策略级边际盈亏守卫：delta_pnl 持续为负预警。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        # 策略级边际盈亏趋势外推：追踪 delta_pnl 时序，连续为负 → 持续失血。
        # 与十子守卫区分：本守卫看「边际盈亏」——delta_pnl（本周期 vs 上一快照的盈亏增量）
        # 连续为负意味着策略最近持续失血（即使累计 total_pnl 仍为正，近期也在亏），是周期级
        # 先行指标。仅在交易笔数达 min_trades 时追踪，避免小样本噪声误触发。
        if host._delta_pnl_trend_enabled and trades >= host._delta_pnl_trend_min_trades:
            dp = safe_float(c.get("delta_pnl"), 0.0)
            dp_hist = host._strategy_delta_pnl_history.setdefault(
                str(name), deque(maxlen=host._delta_pnl_trend_window)
            )
            dp_hist.append(dp)
            if len(dp_hist) == host._delta_pnl_trend_window and all(x < 0 for x in dp_hist):
                alerts.append({
                    "level": "warning",
                    "type": "delta_pnl_deteriorating",
                    "strategy": name,
                    "delta_pnl": dp,
                    "message": (
                        f"策略 {name} 边际盈亏连续 {host._delta_pnl_trend_window} 周期为负"
                        f"（当前 {dp:.4f}），持续失血，提前降杠杆"
                    ),
                })

        # 单周期亏损急跌守卫：delta_pnl 单周期大额急跌（|delta_pnl|/equity ≥ loss_threshold）→ 提前降杠杆。
        # 与 delta_pnl_trend_guard（连续 N 周期为负，趋势型）区分：本守卫看「绝对阈值」——策略单周期
        # 突然大幅亏损（急跌尖峰）但未连续为负时趋势守卫不触发，但策略实际在「单周期急跌」（突发不利行情）。
        # 仅在交易笔数达 min_trades 且 delta_pnl<0 时评估（|delta_pnl|/equity 归一化，阈值型守卫）。
        if (host._delta_pnl_guard_enabled
                and trades >= host._delta_pnl_guard_min_trades):
            dp = safe_float(c.get("delta_pnl"), 0.0)
            eq = safe_float(equity, 0.0)
            if dp < 0 and eq > 0:
                loss_ratio = -dp / eq
                if loss_ratio >= host._delta_pnl_guard_loss_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "delta_pnl_spike",
                        "strategy": name,
                        "delta_pnl": dp,
                        "loss_ratio": loss_ratio,
                        "message": (
                            f"策略 {name} 单周期急跌 {dp:.4f}（占权益 {loss_ratio:.1%} ≥ "
                            f"{host._delta_pnl_guard_loss_threshold:.1%}），突发大幅亏损，提前降杠杆收敛"
                        ),
                    })

        # 利润回吐保护：追踪累计盈亏峰值，浮盈从峰值回吐超阈值 → 减仓锁利
        if host._give_back_enabled:
            # 峰值时间衰减：陈旧峰值每 peak_decay_cycles 周期衰减一次（×0.9），
            # 使回吐保护以近期峰值（而非历史最高点）为基准，避免旧高盈利峰值
            # 长期压制策略恢复（回吐基线永久虚高）。
            if host._give_back_peak_decay_cycles > 0:
                last_decay = host._give_back_peak_last_decay_cycle.get(str(name), 0)
                elapsed = host._cycle_count - last_decay
                if elapsed >= host._give_back_peak_decay_cycles:
                    host._strategy_pnl_peak[str(name)] = (
                        host._strategy_pnl_peak.get(str(name), 0.0)
                        * host._give_back_peak_decay_alpha
                    )
                    host._give_back_peak_last_decay_cycle[str(name)] = host._cycle_count
            peak = host._strategy_pnl_peak.get(str(name), 0.0)
            peak = max(peak, total_pnl)
            host._strategy_pnl_peak[str(name)] = peak
            from ._r287_risk_guards import give_back_guard_thresholds
            peak_floor, min_gb, esc_trades = give_back_guard_thresholds(host)
            give_back_amt = peak - total_pnl
            if (peak > 0 and peak >= peak_floor and give_back_amt >= min_gb
                    and total_pnl <= peak * (1.0 - host._give_back_threshold)):
                alerts.append({
                    "level": "warning",
                    "type": "pnl_give_back",
                    "strategy": name,
                    "peak_pnl": peak,
                    "current_pnl": total_pnl,
                    "message": (
                        f"策略 {name} 利润从峰值 {peak:.2f} 回吐至 {total_pnl:.2f}"
                        f"（超 {host._give_back_threshold:.0%}），建议减仓锁利"
                    ),
                })
                # 严重回吐：回吐超 severe_threshold → 更激进减仓
                if (host._give_back_severe_enabled
                        and trades >= esc_trades
                        and total_pnl <= peak * (1.0 - host._give_back_severe_threshold)):
                    alerts.append({
                        "level": "high",
                        "type": "pnl_give_back_severe",
                        "strategy": name,
                        "peak_pnl": peak,
                        "current_pnl": total_pnl,
                        "message": (
                            f"策略 {name} 利润严重回吐：峰值 {peak:.2f} → {total_pnl:.2f}"
                            f"（超 {host._give_back_severe_threshold:.0%}），"
                            f"建议大幅减仓"
                        ),
                    })
                # 危急回吐：回吐超 critical_threshold → 暂停策略开新仓
                if (host._give_back_critical_enabled
                        and trades >= esc_trades
                        and total_pnl <= peak * (1.0 - host._give_back_critical_threshold)):
                    alerts.append({
                        "level": "critical",
                        "type": "pnl_give_back_critical",
                        "strategy": name,
                        "peak_pnl": peak,
                        "current_pnl": total_pnl,
                        "message": (
                            f"策略 {name} 利润危急回吐：峰值 {peak:.2f} → {total_pnl:.2f}"
                            f"（超 {host._give_back_critical_threshold:.0%}），"
                            f"暂停开新仓止血"
                        ),
                    })


def diagnose_strategy_unrealized_profit_guards(host, perception, equity, contrib, alerts):
    """策略级浮盈质量守卫：浮盈占比过高及其趋势外推。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        # 浮盈占比过高检测：策略账面盈利主要靠未兑现浮盈支撑 → 盈利脆弱性预警。
        # 与 give_back（浮盈已回吐，事后/时序）区分：本守卫看「浮盈占比过高」（事前/
        # 结构），在回吐发生之前预警。阈值型守卫，无跨周期状态。
        if host._unrealized_profit_ratio_enabled and total_pnl > 0:
            upl = safe_float(c.get("unrealized_pnl"), 0.0)
            if upl > 0 and upl / total_pnl > host._unrealized_profit_ratio_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "unrealized_profit_concentration",
                    "strategy": name,
                    "unrealized_pnl": upl,
                    "total_pnl": total_pnl,
                    "message": (
                        f"策略 {name} 浮盈占比 {upl / total_pnl:.0%} 过高"
                        f"（浮盈 {upl:.2f}/{total_pnl:.2f}），盈利脆弱需锁定浮盈"
                    ),
                })

        # 浮盈占比趋势外推：追踪 unrealized_pnl/total_pnl 时序，连续上升 → 盈利质量劣化预警。
        # 与 unrealized_profit_ratio_guard（阈值型：超 ratio_threshold 才收敛）区分：本守卫看
        # 「浮盈占比持续上升」轨迹（事前），尚未触及阈值即锁定浮盈。与 unrealized_loss_trend
        # （浮亏连续加深，亏损侧）形成对称。total_pnl<=0 或 upl<=0 时 ratio 记为 0（重置趋势）。
        if host._unrealized_profit_ratio_trend_enabled and total_pnl > 0:
            upl = safe_float(c.get("unrealized_pnl"), 0.0)
            ratio = (upl / total_pnl) if upl > 0 else 0.0
            ratio_hist = host._strategy_unrealized_profit_ratio_history.setdefault(
                str(name), deque(maxlen=host._unrealized_profit_ratio_trend_window)
            )
            ratio_hist.append(ratio)
            if (
                len(ratio_hist) == host._unrealized_profit_ratio_trend_window
                and ratio > 0
                and all(ratio_hist[i] > ratio_hist[i - 1] for i in range(1, len(ratio_hist)))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "unrealized_profit_ratio_rising",
                    "strategy": name,
                    "unrealized_profit_ratio": ratio,
                    "message": (
                        f"策略 {name} 浮盈占比连续 {host._unrealized_profit_ratio_trend_window} 周期上升"
                        f"（当前 {ratio:.0%}），盈利质量劣化，提前锁定浮盈"
                    ),
                })

        if lifecycle == "dormant":
            alerts.append({
                "level": "info",
                "type": "strategy_dormant",
                "strategy": name,
                "message": f"策略 {name} 已休眠，建议回收资金",
            })
        # 样本不足（grade N/A 或成交数低于最小样本量）：数据不足以判定健康度，
        # 不应维持「因健康度差而暂停」的锁存状态，否则策略永远无法恢复交易。
        # 由 _strategy_resume_actions 监听本告警并恢复被 AGI 暂停的策略。
        if grade == "N/A" or trades < host.min_health_sample:
            alerts.append({
                "level": "info",
                "type": "strategy_health_insufficient",
                "strategy": name,
                "total_trades": trades,
                "min_health_sample": host.min_health_sample,
                "message": (
                    f"策略 {name} 健康度样本不足（{trades}/{host.min_health_sample} 笔），"
                    f"数据不足以判定健康度，恢复开仓观察"
                ),
            })
        health_sample_ready = trades >= host.min_health_sample
        if not health_sample_ready and (
            grade in ("D", "F") or trend == "declining"
        ):
            alerts.append({
                "level": "info",
                "type": "strategy_health_observing",
                "strategy": name,
                "total_trades": trades,
                "min_health_sample": host.min_health_sample,
                "message": (
                    f"策略 {name} 健康度样本不足（{trades}/{host.min_health_sample} 笔），"
                    "仅观察，不据此自动降配"
                ),
            })
        elif grade == "F":
            alerts.append({
                "level": "critical",
                "type": "strategy_health_critical",
                "strategy": name,
                "message": f"策略 {name} 健康度为 F，建议暂停审查",
            })
        elif trend == "declining" and grade in ("D", "F"):
            alerts.append({
                "level": "warning",
                "type": "strategy_declining",
                "strategy": name,
                "message": f"策略 {name} 趋势恶化且健康度 {grade}，需密切关注",
            })
        if trades > 0 and total_pnl < 0:
            alerts.append({
                "level": "warning",
                "type": "possible_consecutive_losses",
                "strategy": name,
                "message": f"策略 {name} 累计亏损 {total_pnl:.2f}（{trades} 笔），存在连续亏损风险",
            })

    # 被 AGI 暂停但无任何贡献度数据（0 笔成交）的策略：同样属于样本不足，
    # 不应维持暂停锁存。为其补发 strategy_health_insufficient 告警以触发恢复。
    contrib_names = set(_coerce_dict(contrib.get("strategies")).keys())
    for ps in getattr(host, "_paused_strategies", set()) or set():
        if ps in contrib_names:
            continue
        alerts.append({
            "level": "info",
            "type": "strategy_health_insufficient",
            "strategy": ps,
            "total_trades": 0,
            "min_health_sample": host.min_health_sample,
            "message": (
                f"策略 {ps} 无成交记录（0/{host.min_health_sample} 笔），"
                f"数据不足以判定健康度，恢复开仓观察"
            ),
        })


def diagnose_strategy_resonance_guards(host, perception, equity, contrib, alerts):
    """多守卫共振：同一策略多维度同时衰退 → 升级收敛（必须在所有守卫之后执行）。"""
    from ._orchestrator import _DECAY_ALERT_TYPES

    if not host._resonance_enabled:
        return
    # 多守卫共振：同一策略本周期触发 ≥ resonance_threshold 个趋势守卫 → 升级收敛。
    # 扫描本周期为该策略生成的趋势型衰退告警（health/win_rate/sharpe/profit_factor/
    # max_drawdown），多维度同时衰退比单维度严重得多，需要更大力度的降杠杆。
    for name in _coerce_dict(contrib.get("strategies")):
        decay_types = {
            a.get("type") for a in alerts
            if a.get("strategy") == name and a.get("type") in _DECAY_ALERT_TYPES
        }
        if len(decay_types) >= host._resonance_threshold:
            alerts.append({
                "level": "critical",
                "type": "multi_guard_resonance",
                "strategy": name,
                "decay_types": sorted(decay_types),
                "message": (
                    f"策略 {name} 多维度共振衰退（{len(decay_types)} 维："
                    f"{'、'.join(sorted(decay_types))}），升级降杠杆收敛"
                ),
            })



def diagnose_strategy_drawdown_guards(host, perception, equity, contrib, alerts):
    """策略级回撤/资本效率守卫：回撤持续时间、资本回报率趋势等。"""
    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        total_pnl = safe_float(c.get("total_pnl"), 0.0)

        # 回撤持续时间绝对阈值守卫：最长回撤持续 ≥ max_drawdown_hours（恢复能力差）→ 提前降杠杆。
        # 与 drawdown_duration_trend_guard（连续拉长，趋势型）区分：本守卫看「绝对阈值」——策略
        # 历史最长回撤持续已达阈值（资金被套牢过久、恢复能力差）但未连续拉长时趋势守卫不触发，
        # 但策略实际已证明「资金时间价值差」（回撤后迟迟无法收复前高），应提前收敛。
        # 仅在交易笔数达 min_trades 时评估（样本不足时回撤时长无意义）。阈值型守卫，无跨周期状态。
        if (host._drawdown_duration_guard_enabled
                and trades >= host._drawdown_duration_guard_min_trades):
            ddh = safe_float(c.get("max_drawdown_duration_hours"), 0.0)
            if ddh >= host._drawdown_duration_guard_max_hours:
                alerts.append({
                    "level": "warning",
                    "type": "long_drawdown_duration",
                    "strategy": name,
                    "max_drawdown_duration_hours": ddh,
                    "message": (
                        f"策略 {name} 最长回撤持续 {ddh:.1f}h ≥ "
                        f"{host._drawdown_duration_guard_max_hours:.0f}h，"
                        f"恢复能力差（资金被套牢过久），提前降杠杆收敛"
                    ),
                })

        # 资本回报率趋势外推：追踪 pnl_per_capital_pct 时序，连续下降 → 资本配置效率恶化预警。
        # 与前五子区分：本守卫看「单位资本产出」——策略可能 health_grade=A（盈利、低回撤），
        # 但配置过多资本导致单位资本产出持续递减（pnl_per_capital_pct 下降），这是资本配置
        # 效率恶化的独立先行指标。仅在交易笔数达 min_trades 时追踪，避免样本不足噪声误触发。
        if host._capital_return_trend_enabled and trades >= host._capital_return_trend_min_trades:
            cr = safe_float(c.get("pnl_per_capital_pct"), 0.0)
            cr_hist = host._strategy_capital_return_history.setdefault(
                str(name), deque(maxlen=host._capital_return_trend_window)
            )
            cr_hist.append(cr)
            if len(cr_hist) == host._capital_return_trend_window and all(
                cr_hist[i] < cr_hist[i - 1] for i in range(1, len(cr_hist))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "capital_return_deteriorating",
                    "strategy": name,
                    "pnl_per_capital_pct": cr,
                    "message": (
                        f"策略 {name} 资本回报率连续 {host._capital_return_trend_window} 周期下降"
                        f"（当前 {cr:.2f}%），资本配置效率恶化，提前降杠杆"
                    ),
                })

        # 资本回报率阈值守卫：单位资本产出低于绝对阈值（如 pnl_per_capital_pct < -10%）→ 收敛。
        # 与 capital_return_trend_guard（连续下降，趋势型）区分：本守卫看「绝对阈值」——资本
        # 回报率低于阈值即收敛，不必等待连续下降确认，构成资本效率维度「阈值 + 趋势」双层
        # （与 volatility_budget 补充 volatility_trend 对称）。仅在交易笔数达 min_trades 时评估。
        if (host._capital_return_guard_enabled
                and trades >= host._capital_return_min_trades):
            cr = safe_float(c.get("pnl_per_capital_pct"), 0.0)
            if cr < host._capital_return_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "capital_return_low",
                    "strategy": name,
                    "pnl_per_capital_pct": cr,
                    "message": (
                        f"策略 {name} 资本回报率 {cr:.2f}% 低于阈值 "
                        f"{host._capital_return_threshold:.2f}%，单位资本产出过低，收敛"
                    ),
                })

        # 波动率趋势外推：追踪 volatility（单笔盈亏标准差）时序，连续上升（波动放大）→ 事前预警。
        # volatility 是纯风险维度的独立信号——策略可能 PnL 正、胜率高、夏普高、盈亏比高，
        # 但波动率持续上升意味着单笔盈亏离散度扩大（承担更多不确定性），这是前六子守卫
        # （收益质量/风险深度/资本效率）无法捕获的独立衰退模式。仅在交易笔数达 min_trades 时追踪。
        if host._volatility_trend_enabled and trades >= host._volatility_trend_min_trades:
            vol = safe_float(c.get("volatility"), 0.0)
            vol_hist = host._strategy_volatility_history.setdefault(
                str(name), deque(maxlen=host._volatility_trend_window)
            )
            vol_hist.append(vol)
            if len(vol_hist) == host._volatility_trend_window and all(
                vol_hist[i] > vol_hist[i - 1] for i in range(1, len(vol_hist))
            ):
                alerts.append({
                    "level": "warning",
                    "type": "volatility_deteriorating",
                    "strategy": name,
                    "volatility": vol,
                    "message": (
                        f"策略 {name} 波动率连续 {host._volatility_trend_window} 周期上升"
                        f"（当前 {vol:.2f}），单笔盈亏离散度扩大，提前降杠杆"
                    ),
                })


def diagnose_strategy_recovery_guards(host, perception, equity, contrib, alerts):
    """恢复纯度门控：必须最后执行（依赖本周期全部趋势型衰退告警）。"""
    from ._orchestrator import _DECAY_ALERT_TYPES

    for name, c in _coerce_dict(contrib.get("strategies")).items():
        trades = safe_int(c.get("total_trades"), 0)
        total_pnl = safe_float(c.get("total_pnl"), 0.0)
        trend = c.get("trend")
        grade = c.get("health_grade")
        lifecycle = c.get("lifecycle")
        if trend == "improving" and grade in ("A", "B"):
            # 恢复纯度门控：仅当本周期无趋势型衰退告警时才判定「已恢复」，
            # 避免「健康度改善」与「健康度/胜率/夏普等趋势下降」矛盾信号共存，
            # 从而消除 pause/resume 震荡。
            if host._recovery_purity_enabled and any(
                a.get("strategy") == name and a.get("type") in _DECAY_ALERT_TYPES
                for a in alerts
            ):
                pass  # 存在衰退信号，抑制 recovered
            else:
                alerts.append({
                    "level": "info",
                    "type": "strategy_recovered",
                    "strategy": name,
                    "grade": grade,
                    "message": f"策略 {name} 健康度改善至 {grade}，可考虑恢复",
                })


# 注册表：新增插件只需加入这里（顺序即执行顺序）
STRATEGY_METRIC_PLUGINS = (
    diagnose_profit_concentration,
    diagnose_strategy_cost_guards,
    diagnose_strategy_direction_guards,
    diagnose_strategy_fee_trend_guards,
    diagnose_strategy_loss_quality_guards,
    diagnose_strategy_unrealized_profit_guards,
    diagnose_strategy_recovery_guards,
    diagnose_strategy_resonance_guards,
    diagnose_strategy_drawdown_guards,
    diagnose_strategy_delta_pnl_guards,
    diagnose_strategy_risk_quality_guards,
    diagnose_strategy_dormant_guards,
    diagnose_strategy_volatility_guards,
    diagnose_strategy_quality_trend_guards,
    diagnose_strategy_momentum_guards,
    diagnose_tail_risk,
)


def run_strategy_metric_plugins(host, contrib, alerts):
    """按注册顺序执行策略级诊断插件。"""
    for plugin in STRATEGY_METRIC_PLUGINS:
        plugin(host, contrib, alerts)
