"""
AgentLearningMixin（从 core/intelligent_agent.py 提取）
仅依赖 self.* 状态（主类 __init__ 初始化），不单独实例化。
"""
from datetime import datetime, timedelta
from typing import Any, Dict, List
from loguru import logger
from risk.blacklist_policy import (
    graded_blacklist_days,
    small_account_loss_threshold,
)
from core._agent_shared import (
    AlertSeverity,
    _LEARNING_WINDOW_HOURS,
)
from kernel.contracts import PSEUDO_SOURCES


class AgentLearningMixin:

    # ========== 信号审核 ==========

    def _get_dynamic_consecutive_loss_threshold(self, strategy_name: str) -> int:
        """P20: 根据账户规模和策略类型动态计算连续亏损暂停阈值

        小账户(<100 USDT)需要更高容忍度，避免正常波动被误判。
        网格策略天然依赖价差获利，单笔胜率不代表策略有效性，给予额外容忍度。
        剥头皮策略高频交易，对连续亏损更敏感，降低阈值。
        """
        equity = self._config.get("total_capital", 100.0)

        # 账户规模分级
        if equity < 100.0:
            base_threshold = self._consecutive_loss_small_account  # 8
        elif equity < 500.0:
            base_threshold = self._consecutive_loss_medium_account  # 6
        else:
            base_threshold = self._consecutive_loss_large_account  # 5

        # 策略类型调整
        if "grid" in strategy_name.lower():
            base_threshold += self._consecutive_loss_grid_bonus  # +3
        elif "scalping" in strategy_name.lower() or "scalp" in strategy_name.lower():
            base_threshold += self._consecutive_loss_scalping_bonus  # -1

        return max(3, base_threshold)  # 绝对下限3

    # ========== 成长性学习 ==========

    def _clamp_learned_signal_quality(self) -> int:
        """纠正 learned_params 中各策略 min_signal_quality 跌破硬约束的坏值。

        历史事故：learned_params 曾残留 scalping=0.12 / grid=0.3，跌破硬约束
        （scalping≥0.18、grid≥0.35），导致信号质量阈值被错误压低。此方法在
        状态加载后与每次学习调整后调用，将跌破下界的值 clamp 回硬约束，避免回归。
        """
        corrected = 0
        for strategy, floor in self._signal_quality_floors.items():
            key = f"{strategy}_min_signal_quality"
            if key in self._learned_params:
                val = self._learned_params[key]
                if val is None or val < floor:
                    self._learned_params[key] = floor
                    corrected += 1
                    logger.warning( f"P0: 修正学习参数 {key} 跌破硬约束 {val} -> {floor}" )
        if corrected:
            self._record_metric("agent_param_clamp_total", float(corrected))
        return corrected

    def learn_from_history(self, trade_records: List[Dict]):
        """从历史交易中学习，调整参数

        P11增强：
        - P11-1: 符号级PnL统计与黑名单自动管理
        - P11-2: 策略自动暂停（连续亏损N次）
        - P11-3: 时段风险系数动态学习
        """
        self._learning_epoch += 1
        self._last_learning_time = datetime.now()

        if not trade_records:
            return {"epoch": self._learning_epoch, "learned": False, "reason": "无交易记录"}

        trade_records = self._filter_learning_window(trade_records)
        if not trade_records:
            return {"epoch": self._learning_epoch, "learned": False, "reason": "近24h无交易记录"}

        # 按策略/币种/币种×策略/时段分组统计
        strategy_stats, symbol_stats, symbol_strategy_stats, hour_stats = \
            self._aggregate_learning_stats(trade_records)

        # P11-1: 币种×策略黑名单自动更新（复合维度）
        blacklist_updates = self._learn_blacklist_updates(symbol_strategy_stats)

        # 更新符号级详细统计（保留原 symbol 维度展示）
        for symbol, stats in symbol_stats.items():
            self._symbol_detailed_stats[symbol] = stats

        # P11-2: 策略自动暂停/恢复/退出 + 学习参数调整
        pause_updates, exit_updates = self._learn_strategy_adjustments(strategy_stats)

        # P11-3: 时段风险系数动态学习
        hour_learned = self._learn_hour_risk(hour_stats)

        # P0: 学习调整后统一 clamp，防止 min_signal_quality 跌破硬约束
        self._clamp_learned_signal_quality()

        # P12: 学习完成后持久化状态
        self._save_state()

        # 埋点：学习质量外发到 MetricsPipeline
        self._record_metric("agent_learning_epoch", float(self._learning_epoch))
        self._record_metric("agent_learned_params_count", float(len(self._learned_params)))
        self._record_metric("agent_paused_strategies_count", float(len(self.get_paused_strategies())))
        self._record_metric("agent_blacklist_count", float(len(self.get_blacklist())))

        return {
            "epoch": self._learning_epoch,
            "learned": True,
            "strategy_stats": strategy_stats,
            "symbol_stats": symbol_stats,
            "learned_params": dict(self._learned_params),
            "blacklist_updates": blacklist_updates,
            "pause_updates": pause_updates,
            "exit_updates": exit_updates,
            "hour_risk_updates": hour_learned,
            "blacklist": self.get_blacklist(),
            "paused_strategies": self.get_paused_strategies(),
            "regime_distribution": self._get_regime_distribution(),
        }

    def _filter_learning_window(self, trade_records: List[Dict]) -> List[Dict]:
        """仅统计近 _LEARNING_WINDOW_HOURS 小时内的成交（按平仓时间 exit_time 过滤），
        避免全历史亏损永久触发负期望退出/黑名单误判。无 exit_time 的记录保留以向后兼容。"""
        _window_cutoff = datetime.now() - timedelta(hours=_LEARNING_WINDOW_HOURS)
        _windowed_records = []
        for _trade in trade_records:
            _exit_ts = _trade.get("exit_time")
            _keep = True
            if _exit_ts:
                try:
                    _exit_dt = (_exit_ts if isinstance(_exit_ts, datetime)
                                else datetime.fromisoformat(str(_exit_ts)))
                    _keep = _exit_dt >= _window_cutoff
                except (ValueError, TypeError):
                    _keep = True
            if _keep:
                _windowed_records.append(_trade)
        return _windowed_records

    def _aggregate_learning_stats(self, trade_records: List[Dict]):
        """按策略/币种/币种×策略/时段分组统计。"""
        # 按策略分组统计
        strategy_stats = {}
        # P11-1: 按币种分组统计
        symbol_stats: Dict[str, Dict] = {}
        # P11-1: 按 币种×策略 分组统计（复合维度黑名单）
        symbol_strategy_stats: Dict[str, Dict] = {}
        # P11-3: 按时段分组统计
        hour_stats: Dict[int, Dict] = {}

        for trade in trade_records:
            strategy = trade.get("strategy_name", "unknown")
            stats = strategy_stats.setdefault(strategy, {
                "wins": 0, "losses": 0, "total_pnl": 0.0, "count": 0,
                "gross_profit": 0.0, "gross_loss": 0.0,
            })
            stats["count"] += 1
            pnl = trade.get("pnl_usdt", 0)
            stats["total_pnl"] += pnl
            if pnl > 0:
                stats["wins"] += 1
                stats["gross_profit"] += pnl
            else:
                stats["losses"] += 1
                stats["gross_loss"] += abs(pnl)

            # P11-1: 符号级统计
            symbol = trade.get("symbol", "unknown")
            if symbol not in symbol_stats:
                symbol_stats[symbol] = {"wins": 0, "losses": 0, "total_pnl": 0.0, "count": 0}
            sym_stats = symbol_stats[symbol]
            sym_stats["count"] += 1
            sym_stats["total_pnl"] += pnl
            if pnl > 0:
                sym_stats["wins"] += 1
            else:
                sym_stats["losses"] += 1

            # P11-1: 币种×策略复合统计
            if symbol != "unknown" and strategy != "unknown":
                skey = self._make_blacklist_key(symbol, strategy)
                if skey not in symbol_strategy_stats:
                    symbol_strategy_stats[skey] = {"wins": 0, "losses": 0, "total_pnl": 0.0, "count": 0}
                ss = symbol_strategy_stats[skey]
                ss["count"] += 1
                ss["total_pnl"] += pnl
                if pnl > 0:
                    ss["wins"] += 1
                else:
                    ss["losses"] += 1

            # P11-3: 时段统计
            try:
                ts = trade.get("timestamp", "")
                if ts:
                    if isinstance(ts, str):
                        hour = int(ts[11:13]) if len(ts) >= 13 else -1
                    else:
                        hour = ts.hour if hasattr(ts, "hour") else -1
                    if hour >= 0:
                        if hour not in hour_stats:
                            hour_stats[hour] = {"count": 0, "total_pnl": 0.0}
                        hour_stats[hour]["count"] += 1
                        hour_stats[hour]["total_pnl"] += pnl
            except (ValueError, IndexError):
                pass

        return strategy_stats, symbol_stats, symbol_strategy_stats, hour_stats

    def _learn_blacklist_updates(self, symbol_strategy_stats: Dict[str, Dict]) -> List[Dict]:
        """P11-1: 币种×策略黑名单自动更新（复合维度）。"""
        blacklist_updates = []

        # P29: 账户规模判断——用 total_capital 精确判定（<100 微账户 / <500 小账户）
        # P0: 原 total_abs_pnl<10 启发式会被单笔大额亏损（如 AVAX|scalping -12.88）误导，改用账户权益
        equity = self._config.get("total_capital", 100.0)
        if equity < 500.0:
            is_small_account = True
            # #12: 阈值改按权益比例（默认-2%，旧-0.03/-0.30U 在小账户=发丝扳机），异常回退大账户阈值
            pnl_threshold = small_account_loss_threshold(
                equity, self._symbol_blacklist_small_loss_pct) or self._symbol_blacklist_threshold
            min_trade_count = self._symbol_blacklist_min_trades  # #12 样本 5→20，低胜率网格需更大样本
        else:
            is_small_account = False
            pnl_threshold = self._symbol_blacklist_threshold
            min_trade_count = 20

        for skey, stats in symbol_strategy_stats.items():
            symbol, strategy = self._parse_blacklist_key(skey)
            # 排除非交易类策略（如 sync 持仓同步）
            if strategy in ("sync", "unknown"):
                continue
            if stats["count"] >= min_trade_count:
                win_rate = stats["wins"] / stats["count"] if stats["count"] > 0 else 0
                # P31: 账户规模分档阈值（微账户 -0.03 / 小账户 -0.30 / 其余默认 -100）
                effective_threshold = pnl_threshold

                # 条件1: 累计亏损超过阈值
                if stats["total_pnl"] < effective_threshold:
                    if skey not in self._symbol_blacklist:
                        # #12: 小账户分级 2h/6h/24h，避免轻微统计噪声封一天；大账户保留 1/2/3 天
                        days = self._resolve_blacklist_days(
                            stats["total_pnl"], effective_threshold, is_small_account)
                        self.add_symbol_to_blacklist(
                            symbol,
                            f"累计亏损 {stats['total_pnl']:.4f} USDT ({stats['count']}笔, 胜率{win_rate:.1%})",
                            days=days,
                            strategy_name=strategy,
                        )
                        blacklist_updates.append({
                            "symbol": symbol, "strategy": strategy, "action": "added",
                            "total_pnl": stats["total_pnl"],
                            "count": stats["count"], "days": days,
                        })
                # P31/#12: 条件1b - 小账户低胜率+亏损：样本提到 min_trade_count、金额对齐比例阈值、时长分级
                elif (is_small_account and win_rate < 0.20
                      and stats["count"] >= self._symbol_blacklist_min_trades
                      and stats["total_pnl"] < pnl_threshold):
                    if skey not in self._symbol_blacklist:
                        self.add_symbol_to_blacklist(
                            symbol,
                            f"小账户低胜率+亏损 {win_rate:.1%} ({stats['count']}笔, PnL={stats['total_pnl']:.4f})",
                            days=graded_blacklist_days(stats["total_pnl"], pnl_threshold, self._symbol_blacklist_tier_hours),
                            strategy_name=strategy,
                        )
                        blacklist_updates.append({
                            "symbol": symbol, "strategy": strategy, "action": "added_low_wr_small",
                            "win_rate": win_rate, "count": stats["count"],
                            "total_pnl": stats["total_pnl"],
                        })
                # 条件2: 胜率低于10%且交易超过50笔
                elif win_rate < 0.1 and stats["count"] >= 50:
                    if skey not in self._symbol_blacklist:
                        self.add_symbol_to_blacklist(
                            symbol,
                            f"极低胜率 {win_rate:.1%} ({stats['count']}笔)",
                            days=2,
                            strategy_name=strategy,
                        )
                        blacklist_updates.append({
                            "symbol": symbol, "strategy": strategy, "action": "added_low_wr",
                            "win_rate": win_rate, "count": stats["count"],
                        })
                # P29/#12: 条件2.5 - 胜率<20%且30+笔且累计亏损达比例阈值（旧 -0.01U 绝对额无意义）
                elif (win_rate < 0.20 and stats["count"] >= 30
                      and stats["total_pnl"] < pnl_threshold):
                    if skey not in self._symbol_blacklist:
                        _graded = graded_blacklist_days(
                            stats["total_pnl"], pnl_threshold, self._symbol_blacklist_tier_hours)
                        self.add_symbol_to_blacklist(
                            symbol,
                            f"小账户低胜率 {win_rate:.1%} ({stats['count']}笔, PnL={stats['total_pnl']:.4f})",
                            days=_graded if is_small_account else 1,
                            strategy_name=strategy,
                        )
                        blacklist_updates.append({
                            "symbol": symbol, "strategy": strategy, "action": "added_low_wr_small_acct",
                            "win_rate": win_rate, "count": stats["count"],
                            "total_pnl": stats["total_pnl"],
                        })
                # 条件3: 盈利恢复自动解除该币种×策略黑名单
                elif stats["total_pnl"] > 0 and skey in self._symbol_blacklist:
                    self.remove_symbol_from_blacklist(symbol, strategy_name=strategy)
                    blacklist_updates.append({
                        "symbol": symbol, "strategy": strategy, "action": "removed_profitable",
                        "total_pnl": stats["total_pnl"],
                    })

        return blacklist_updates

    def _learn_strategy_adjustments(self, strategy_stats: Dict[str, Dict]):
        """P11-2/P2-12: 策略自动暂停/恢复/退出 + 原有学习参数调整。"""
        pause_updates = []
        exit_updates = []
        # P3-1: 先扫描已退出策略做自动恢复（独立遍历 _strategy_exit，覆盖无近期统计的策略）
        for exited_name in list(self._strategy_exit.keys()):
            self._maybe_auto_reinstate(exited_name)
        for strategy, stats in strategy_stats.items():
            # 对账回填的归因标签(bill_backfill/sync)不是策略：暂停/热更新它们只会打 ERROR
            if strategy in PSEUDO_SOURCES or stats["count"] < 10:
                continue

            win_rate = stats["wins"] / stats["count"] if stats["count"] > 0 else 0
            avg_pnl = stats["total_pnl"] / stats["count"] if stats["count"] > 0 else 0

            # 连续亏损检查: 通过performance追踪
            perf = self._strategy_performance.get(strategy, {})
            consecutive_losses = perf.get("consecutive_losses", 0)

            # P20: 连续亏损动态阈值
            dynamic_threshold = self._get_dynamic_consecutive_loss_threshold(strategy)

            # 胜率低于5%且交易超过50笔 → 自动暂停24小时
            if win_rate < 0.05 and stats["count"] >= 50 and strategy not in self._strategy_pause:
                self.pause_strategy(
                    strategy,
                    f"胜率极低 {win_rate:.1%} ({stats['count']}笔, 总PnL={stats['total_pnl']:.2f})",
                    hours=24,
                )
                pause_updates.append({
                    "strategy": strategy, "action": "paused_24h",
                    "win_rate": win_rate, "total_pnl": stats["total_pnl"],
                })

            # P20: 连续亏损达到动态阈值 → 自动暂停
            elif consecutive_losses >= dynamic_threshold and strategy not in self._strategy_pause:
                # P20: 根据账户规模动态调整暂停时长
                equity = self._config.get("total_capital", 100.0)
                if equity < 100.0:
                    pause_hours = max(1, self._auto_pause_hours // 2)  # 小账户减半暂停时间
                else:
                    pause_hours = self._auto_pause_hours
                self.pause_strategy(
                    strategy,
                    f"连续亏损 {consecutive_losses} 次(阈值={dynamic_threshold})",
                    hours=pause_hours,
                )
                pause_updates.append({
                    "strategy": strategy, "action": "paused_consecutive",
                    "consecutive_losses": consecutive_losses,
                    "dynamic_threshold": dynamic_threshold,
                })

            # 胜率恢复 → 自动解除暂停
            elif win_rate > 0.4 and strategy in self._strategy_pause:
                self.resume_strategy(strategy)
                # P2-12: 记录恢复尝试
                self.record_recovery_attempt(strategy)
                pause_updates.append({
                    "strategy": strategy, "action": "resumed",
                    "win_rate": win_rate,
                })

            # P2-12: 检查策略退出条件（恢复观察期内跳过判定，避免 reinstate 后立即再退出）
            if strategy not in self._strategy_exit and not self.is_in_reinstate_grace(strategy):
                cumulative_pnl = stats.get("total_pnl", 0.0)
                trade_count = stats.get("count", 0)
                gross_profit = stats.get("gross_profit", 0.0)
                gross_loss = stats.get("gross_loss", 0.0)
                profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else None
                if self.check_exit_conditions(
                    strategy, win_rate, cumulative_pnl, trade_count,
                    profit_factor=profit_factor,
                ):
                    exit_updates.append({
                        "strategy": strategy, "action": "exited",
                        "win_rate": win_rate, "cumulative_pnl": cumulative_pnl,
                        "trade_count": trade_count,
                    })
                    # 跳过已退出策略的后续学习调整
                    continue

            # 原有学习调整
            learned = {}

            if win_rate < 0.4:
                learned["min_signal_quality"] = min(0.5, self._learned_params.get(
                    f"{strategy}_min_signal_quality", 0.3) + 0.05)
                learned["min_confidence_threshold"] = min(self._adaptive_conf_cap, self._learned_params.get(
                    f"{strategy}_min_confidence_threshold", 0.35) + 0.05)
                if "reason" not in learned:
                    learned["reason"] = f"胜率过低 {win_rate:.1%}，提高信号质量阈值"

            if avg_pnl < 0:
                learned["position_multiplier"] = max(0.3, self._learned_params.get(
                    f"{strategy}_position_multiplier", 1.0) - 0.1)
                if "reason" not in learned:
                    learned["reason"] = f"平均亏损 {avg_pnl:.4f}，减少仓位"

            if win_rate > 0.6 and avg_pnl < 0.01:
                learned["take_profit_multiplier"] = self._learned_params.get(
                    f"{strategy}_take_profit_multiplier", 1.0) + 0.1
                if "reason" not in learned:
                    learned["reason"] = f"高胜率低盈亏，放宽止盈"

            self._learned_params.update({f"{strategy}_{k}": v for k, v in learned.items()
                                        if k not in ("reason",)})

            logger.info(
                f"Agent learning [{self._learning_epoch}]: {strategy} "
                f"win_rate={win_rate:.1%} avg_pnl={avg_pnl:.4f} "
                f"learned={learned}"
            )

        return pause_updates, exit_updates

    def _learn_hour_risk(self, hour_stats: Dict[int, Dict]) -> List[Dict]:
        """P11-3: 时段风险系数动态学习。"""
        hour_learned = []
        for hour, stats in hour_stats.items():
            if stats["count"] >= 10:
                avg_hour_pnl = stats["total_pnl"] / stats["count"]
                # 按小时平均亏损幅度调整风险等级
                if avg_hour_pnl < -2.0:
                    if hour not in self._high_risk_hours:
                        self._high_risk_hours.add(hour)
                        hour_learned.append({"hour": hour, "level": "high", "avg_pnl": avg_hour_pnl})
                elif avg_hour_pnl < -0.5:
                    if hour not in self._medium_risk_hours and hour not in self._high_risk_hours:
                        self._medium_risk_hours.add(hour)
                        hour_learned.append({"hour": hour, "level": "medium", "avg_pnl": avg_hour_pnl})
                elif avg_hour_pnl > 0.5:
                    # 盈利时段，从风险集合中移除
                    if hour in self._high_risk_hours:
                        self._high_risk_hours.discard(hour)
                        hour_learned.append({"hour": hour, "level": "removed_high", "avg_pnl": avg_hour_pnl})
                    if hour in self._medium_risk_hours:
                        self._medium_risk_hours.discard(hour)
                        hour_learned.append({"hour": hour, "level": "removed_medium", "avg_pnl": avg_hour_pnl})

        if hour_learned:
            logger.info(f"P11-3: Hour risk updated: {hour_learned}")
        return hour_learned

    def _get_regime_distribution(self) -> Dict[str, int]:
        """从 MarketRegimeEngine 拉取当前各币种 regime 分布（用于学习循环输出市场结构）。"""
        engine = self._regime_engine
        if engine is None or not hasattr(engine, "get_all_symbol_regimes"):
            return {}
        try:
            all_regimes = engine.get_all_symbol_regimes()
        except Exception as e:
            logger.debug(f"Regime distribution unavailable: {e}")
            return {}
        dist: Dict[str, int] = {}
        for sym_data in all_regimes.values():
            if isinstance(sym_data, dict):
                regime_str = sym_data.get("regime", "unknown")
                dist[regime_str] = dist.get(regime_str, 0) + 1
        return dist

    def get_learned_param(self, strategy_name: str, param_name: str, default: Any = None) -> Any:
        """获取学习到的参数"""
        return self._learned_params.get(f"{strategy_name}_{param_name}", default)

    # ========== 性能追踪 ==========

    def record_trade_result(self, strategy_name: str, symbol: str, pnl: float, is_win: bool):
        """记录交易结果"""
        if strategy_name not in self._strategy_performance:
            self._strategy_performance[strategy_name] = {
                "total_trades": 0, "wins": 0, "losses": 0,
                "total_pnl": 0.0, "consecutive_losses": 0, "consecutive_wins": 0,
            }
        perf = self._strategy_performance[strategy_name]
        perf["total_trades"] += 1
        perf["total_pnl"] += pnl
        if is_win:
            perf["wins"] += 1
            perf["consecutive_wins"] += 1
            perf["consecutive_losses"] = 0
        else:
            perf["losses"] += 1
            perf["consecutive_losses"] += 1
            perf["consecutive_wins"] = 0

            # P20: 连续亏损达到动态阈值立即触发策略自动暂停
            dynamic_threshold = self._get_dynamic_consecutive_loss_threshold(strategy_name)
            if perf["consecutive_losses"] >= dynamic_threshold:
                if strategy_name not in self._strategy_pause:
                    # P20: 根据账户规模动态调整暂停时长
                    equity = self._config.get("total_capital", 100.0)
                    if equity < 100.0:
                        pause_hours = max(1, self._auto_pause_hours // 2)  # 小账户减半暂停时间
                    else:
                        pause_hours = self._auto_pause_hours
                    self.pause_strategy(
                        strategy_name,
                        f"连续亏损 {perf['consecutive_losses']} 次(阈值={dynamic_threshold}) (总PnL={perf['total_pnl']:.2f})",
                        hours=pause_hours,
                    )
                    self.raise_alert(
                        f"strategy_pause_{strategy_name}",
                        AlertSeverity.WARNING,
                        f"策略 {strategy_name} 连续亏损 {perf['consecutive_losses']} 次(阈值={dynamic_threshold})，自动暂停 {pause_hours} 小时",
                        details={"consecutive_losses": perf["consecutive_losses"], "total_pnl": perf["total_pnl"], "dynamic_threshold": dynamic_threshold},
                    )

        if symbol not in self._symbol_performance:
            self._symbol_performance[symbol] = {"trades_last_hour": 0, "last_trade_time": None}
        sym_perf = self._symbol_performance[symbol]
        now = datetime.now()
        if sym_perf["last_trade_time"] and (now - sym_perf["last_trade_time"]).seconds < 3600:
            sym_perf["trades_last_hour"] += 1
        else:
            sym_perf["trades_last_hour"] = 1
        sym_perf["last_trade_time"] = now

    def should_learn(self) -> bool:
        """判断是否应该执行学习"""
        if self._last_learning_time == datetime.min:
            return True
        return (datetime.now() - self._last_learning_time).total_seconds() >= self.learning_interval_hours * 3600

    def get_performance_summary(self) -> Dict[str, Any]:
        """获取性能摘要（含P11增强信息）"""
        return {
            "strategies": dict(self._strategy_performance),
            "learned_params": dict(self._learned_params),
            "learning_epoch": self._learning_epoch,
            "active_alerts": len(self._active_alerts),
            "market_regimes": {k: v.value for k, v in self._market_regimes.items()},
            # P11-1: 黑名单状态
            "blacklist": self.get_blacklist(),
            "blacklisted_symbols": [s for s in self._symbol_blacklist if self.is_symbol_blacklisted(s)],
            "symbol_detailed_stats": dict(self._symbol_detailed_stats),
            # P11-2: 策略暂停状态
            "paused_strategies": self.get_paused_strategies(),
            "paused_strategy_names": [s for s in self._strategy_pause if self.is_strategy_paused(s)],
            # P11-3: 时段风险
            "current_hour_risk": self._get_hour_risk_level(),
            "current_hour_multiplier": self.get_hour_risk_multiplier(),
            "high_risk_hours": sorted(list(self._high_risk_hours)),
            "medium_risk_hours": sorted(list(self._medium_risk_hours)),
        }
