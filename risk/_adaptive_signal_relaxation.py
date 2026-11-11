"""
AdaptiveSignalRelaxationMixin（从 risk/adaptive_controller.py 提取）
仅依赖 self.* 状态（AdaptiveController.__init__ 初始化），不单独实例化。
"""
import math
from datetime import datetime
from typing import Dict, List
from loguru import logger


class AdaptiveSignalRelaxationMixin:

    def _apply_adaptive_signal_quality(
        self, strategy_name: str, quality: float, reason: str
    ) -> bool:
        """将自适应信号阈值同步到配置和运行实例，只应用实际变化。"""
        if "min_signal_quality" in getattr(self, "_locked_params", {}).get(strategy_name, set()):
            return False

        if isinstance(quality, bool):
            raise ValueError(f"Invalid min_signal_quality for {strategy_name}: {quality!r}")
        try:
            quality = float(quality)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Invalid min_signal_quality for {strategy_name}: {quality!r}"
            ) from exc
        if not math.isfinite(quality) or not 0.0 <= quality <= 1.0:
            raise ValueError(
                f"min_signal_quality for {strategy_name} must be finite and within [0, 1]"
            )

        strategies_config = self.config.get("strategies", {})
        strategy_config = strategies_config.get(strategy_name)
        if not isinstance(strategy_config, dict):
            return False

        current_config_value = strategy_config.get("min_signal_quality")
        if self._blocked_by_tuning_closed_loop(strategy_name, current_config_value, quality):
            return False
        config_changed = current_config_value != quality
        if config_changed:
            strategy_config["min_signal_quality"] = quality

        optimizer = self._strategy_optimizer
        instances = getattr(optimizer, "_strategy_instances", {}) if optimizer else {}
        instance = instances.get(strategy_name)
        instance_changed = False
        if instance and hasattr(instance, "apply_param_update"):
            current_instance_value = getattr(instance, "_min_signal_quality", None)
            instance_changed = (
                current_instance_value is not None
                and current_instance_value != quality
            )
            if config_changed or instance_changed:
                instance.apply_param_update({"min_signal_quality": quality})

        changed = config_changed or instance_changed
        if changed:
            logger.info(
                "Adaptive strategy parameter applied: strategy={} "
                "parameter=min_signal_quality value={:.4f} config_changed={} "
                "runtime_changed={} reason={}",
                strategy_name, quality, config_changed, instance_changed, reason,
            )
            self._track_signal_relaxation_experiment(strategy_name, current_config_value, quality, reason)
        return changed

    def _apply_signal_threshold_relaxation(self, severity: float):
        """根据严重程度降低信号质量阈值（受 locked_params 约束）"""
        try:
            relaxation = severity * 0.15  # 最多降低15%

            for strategy_name in self._get_enabled_strategy_names():
                if not self._signal_threshold_relaxation_is_safe(strategy_name):
                    self._restore_strategy_signal_quality(strategy_name)
                    continue
                # 以初始阈值为基准，避免阈值累积漂移
                base_quality = self._initial_signal_quality.get(strategy_name, 0.25)
                floor = self._signal_quality_floor.get(strategy_name, 0.10)
                relaxed_quality = max(floor, base_quality - relaxation)
                self._apply_adaptive_signal_quality(
                    strategy_name, relaxed_quality, "idle_cash_severity"
                )
        except Exception as e:
            logger.warning(f"Signal threshold relaxation error: {e}")

    def _apply_engine_signal_relaxation(self, relaxation: float):
        """应用企业级引擎的信号阈值放松量（relaxation 可为负表示收紧）。

        以 _initial_signal_quality 为基准，避免阈值累积漂移。
        relaxation > 0 → 降低阈值（放松）；relaxation < 0 → 提高阈值（收紧）。
        """
        try:
            if abs(relaxation) < 1e-6:
                # 无放松需求，恢复到初始阈值
                self._restore_initial_signal_quality()
                return

            for strategy_name in self._get_enabled_strategy_names():
                if relaxation > 0 and not self._signal_threshold_relaxation_is_safe(
                    strategy_name
                ):
                    self._restore_strategy_signal_quality(strategy_name)
                    continue
                base_quality = self._initial_signal_quality.get(strategy_name, 0.25)
                # relaxation > 0 → base - relaxation（降低）；relaxation < 0 → base + |relaxation|（提高）
                adjusted_quality = base_quality - relaxation
                floor = self._signal_quality_floor.get(strategy_name, 0.10)
                adjusted_quality = max(floor, min(0.80, adjusted_quality))
                self._apply_adaptive_signal_quality(
                    strategy_name, adjusted_quality, "capital_utilization_engine"
                )
        except Exception as e:
            logger.warning(f"Engine signal relaxation error: {e}")

    def set_signal_rejection_snapshot_provider(self, provider) -> None:
        """Inject the process-local signal-flow snapshot provider."""
        self._signal_rejection_snapshot_provider = provider

    def _signal_threshold_relaxation_is_safe(self, strategy_name: str) -> bool:
        """Allow lower quality thresholds only when quality is the proven bottleneck.

        Lowering a quality threshold cannot remedy execution, cost, liquidity, stale-data,
        or risk rejections. In those cases the controller restores its baseline threshold
        rather than converting idle capital into weaker candidates.
        """
        if not isinstance(getattr(self, "_capital_utilization", None), dict):
            self._capital_utilization = {}
        decision = {
            "allowed": False,
            "reason": "signal_rejection_stats_unavailable",
            "strategy": strategy_name,
            "evidence_scope": "none",
            "quality_rejections": 0,
            "non_relaxable_rejections": 0,
            "total_rejections": 0,
            "timestamp": datetime.now().isoformat(),
        }
        try:
            provider = getattr(self, "_signal_rejection_snapshot_provider", None)
            if provider is None:
                from kernel.signal_flow_stats import get_signal_flow_stats

                provider = get_signal_flow_stats
            snapshot = provider()
            rejections = snapshot.get("rejections") if isinstance(snapshot, dict) else None
            by_reason = None
            if isinstance(rejections, dict):
                strategy_reasons = rejections.get("by_strategy_reason")
                if isinstance(strategy_reasons, dict):
                    candidate = strategy_reasons.get(strategy_name)
                    if isinstance(candidate, dict):
                        by_reason = candidate
                        decision["evidence_scope"] = "strategy"
                if by_reason is None:
                    enabled_strategies = list(self._get_enabled_strategy_names())
                    global_reasons = rejections.get("by_reason")
                    if len(enabled_strategies) == 1 and isinstance(global_reasons, dict):
                        by_reason = global_reasons
                        decision["evidence_scope"] = "global_single_strategy"
            if not isinstance(by_reason, dict):
                raise ValueError(
                    "signal rejection snapshot has no strategy-scoped reason counters"
                )

            quality_rejections = 0
            non_relaxable_rejections = 0
            total_rejections = 0
            for raw_reason, raw_count in by_reason.items():
                try:
                    count = int(raw_count)
                except (TypeError, ValueError):
                    continue
                if count <= 0:
                    continue
                reason = str(raw_reason).lower()
                total_rejections += count
                if "signal_quality" in reason or "quality_low" in reason:
                    quality_rejections += count
                if any(
                    token in reason
                    for token in (
                        "slippage",
                        "liquidity",
                        "spread",
                        "cost",
                        "stale",
                        "trading_gate",
                        "patrol",
                        "drawdown",
                        "risk",
                        "capacity",
                        "correlation",
                        "bear_case",
                        "focus",
                    )
                ):
                    non_relaxable_rejections += count

            decision.update(
                quality_rejections=quality_rejections,
                non_relaxable_rejections=non_relaxable_rejections,
                total_rejections=total_rejections,
            )
            if total_rejections < getattr(self, "_signal_relaxation_min_samples", 3):
                decision["reason"] = "signal_rejection_samples_insufficient"
            elif quality_rejections > non_relaxable_rejections and (
                quality_rejections * 2 > total_rejections
            ):
                decision.update(allowed=True, reason="quality_rejections_dominant")
            elif non_relaxable_rejections:
                decision["reason"] = "non_relaxable_rejections_dominant"
            else:
                decision["reason"] = "quality_rejections_not_dominant"
        except Exception as exc:
            logger.warning(
                "Signal-threshold adaptation blocked because rejection statistics "
                "could not be evaluated: {}",
                exc,
            )

        decisions = self._capital_utilization.setdefault(
            "signal_threshold_adaptation", {}
        )
        if not isinstance(decisions, dict):
            decisions = {}
            self._capital_utilization["signal_threshold_adaptation"] = decisions
        decisions[strategy_name] = decision
        if not decision["allowed"]:
            logger.info(
                "Signal-threshold relaxation skipped: strategy={} reason={} quality={} "
                "non_relaxable={} total={} evidence_scope={}",
                strategy_name,
                decision["reason"],
                decision["quality_rejections"],
                decision["non_relaxable_rejections"],
                decision["total_rejections"],
                decision["evidence_scope"],
            )
        return bool(decision["allowed"])

    def _restore_initial_signal_quality(self):
        """恢复到初始信号质量阈值"""
        try:
            for strategy_name in self._get_enabled_strategy_names():
                self._restore_strategy_signal_quality(strategy_name)
        except Exception as e:
            logger.warning(f"Restore initial signal quality error: {e}")

    def _restore_strategy_signal_quality(self, strategy_name: str) -> None:
        initial_quality = self._initial_signal_quality.get(strategy_name, 0.25)
        self._apply_adaptive_signal_quality(
            strategy_name, initial_quality, "restore_initial_threshold"
        )

    def _apply_position_size_boost(self, severity: float, utilization: float):
        """利用率低时提高仓位乘数

        P24: 根据账户规模动态限制最大boost倍数，防止小账户过度放大仓位
        - < 50 USDT: max 1.5x
        - 50-100 USDT: max 2.0x
        - 100-500 USDT: max 3.0x
        - > 500 USDT: max 5.0x
        """
        try:
            # 获取当前账户权益
            equity = self._capital_utilization.get("equity", 0)
            if equity <= 0:
                try:
                    equity = self._capital_utilization.get("total_equity", 0)
                except Exception:
                    pass

            # P24: 根据账户规模限制最大boost
            if equity < 50:
                max_boost = 1.5
            elif equity < 100:
                max_boost = 2.0
            elif equity < 500:
                max_boost = 3.0
            else:
                max_boost = 5.0

            # 计算目标仓位乘数：利用率越低，乘数越大
            idle_ratio = 1.0 - utilization
            raw_boost = 1.0 + min(4.0, idle_ratio * severity * 5)
            boost_factor = min(raw_boost, max_boost)

            self._idle_cash_position_boost = boost_factor
            self._capital_utilization["position_boost"] = boost_factor

            if severity >= 0.3:
                logger.info(
                    f"Position size boost: x{boost_factor:.2f} (raw={raw_boost:.2f}, "
                    f"max={max_boost:.1f}, equity={equity:.1f}, utilization={utilization:.1%})"
                )
        except Exception as e:
            logger.debug(f"Position size boost error: {e}")

    def get_position_boost(self) -> float:
        """获取空闲资金仓位乘数（供scheduler调用）"""
        return getattr(self, '_idle_cash_position_boost', 1.0)

    def get_signal_relaxation(self) -> float:
        """获取资金利用率引擎的信号质量放松量（正数=放松/降低门槛，负数=收紧/提高门槛）。

        供策略层（如 grid）在信号门槛计算处读取，把资本层意图传导到信号门；
        报告未生成时返回 0.0（不放松也不收紧）。
        """
        report = self._latest_utilization_report
        if report is None:
            return 0.0
        try:
            return float(report.signal_relaxation)
        except (TypeError, ValueError):
            return 0.0

    def _cap_position_boost_by_risk_budget(self, boost: float) -> float:
        """给 position_boost 加 risk_budget 封顶，防止风险预算耗尽时仍放大仓位。

        以 risk_budget.max_position_boost 为硬上限（默认 2.0），
        同时兜底不小于 0（紧急冻结时引擎已返回 0.0）。
        """
        try:
            rb_cfg = self.config.get("risk_budget", {}) or {}
            if not rb_cfg.get("enabled", True):
                return boost
            max_boost = float(rb_cfg.get("max_position_boost", 2.0) or 2.0)
            return max(0.0, min(float(boost), max_boost))
        except Exception as e:
            logger.debug(f"Cap position boost error: {e}")
            return boost

    def _apply_allocation_shift(self, shifts: Dict[str, float]):
        """将资金利用率引擎的 allocation_shift 应用到 _dynamic_allocations。

        以 risk_budget.reallocation.max_shift_ratio 作为单步偏移上限，
        应用后做归一化与单策略分配区间封顶，避免权重漂移/极端集中。
        """
        if not shifts:
            return
        try:
            rb_cfg = self.config.get("risk_budget", {}) or {}
            max_shift = float(rb_cfg.get("reallocation", {}).get("max_shift_ratio", 0.15) or 0.15)
            grace_sec = float(rb_cfg.get("reallocation", {}).get("new_strategy_grace_sec", 900) or 0)
            now_ts = datetime.now().timestamp()
            grace_until = getattr(self, "_allocation_grace_until", None)
            if grace_until is None:
                grace_until = self._allocation_grace_until = {}
            min_alloc = 0.02
            max_alloc = 0.60

            old = dict(self._dynamic_allocations)
            enabled_names = [
                s for s in self._dynamic_allocations
                if self._is_strategy_enabled(s)
            ]
            if not enabled_names:
                logger.info(
                    "Skipping allocation shift: no strategy is currently deployable; "
                    "preserving the last valid allocation"
                )
                return

            for sname, shift in shifts.items():
                # 过滤空字符串和无效策略名
                if not sname or not sname.strip():
                    continue
                if sname not in self._dynamic_allocations:
                    continue
                if not self._is_strategy_enabled(sname):
                    # disabled 策略（如现货 spot_grid/spot_martingale）不占用资金权重
                    self._dynamic_allocations[sname] = 0.0
                    continue
                clamped = max(-max_shift, min(max_shift, float(shift)))
                # 新建仓宽限期：分配刚恢复（首次参与分配）的策略不接受负向偏移，
                # 否则会形成「未成交→利用率0→扣权重→更难成交」的自强化循环
                if sname not in grace_until:
                    grace_until[sname] = now_ts + grace_sec
                if clamped < 0 and now_ts < grace_until[sname]:
                    logger.info(
                        f"Allocation shift suppressed for {sname} (grace {grace_sec:.0f}s): "
                        f"{clamped:+.4f}"
                    )
                    clamped = 0.0
                self._dynamic_allocations[sname] = max(
                    min_alloc,
                    min(max_alloc, self._dynamic_allocations[sname] + clamped),
                )
            # 仅对启用策略归一化，disabled 权重保持 0
            total = sum(self._dynamic_allocations[s] for s in enabled_names)
            if total > 0:
                for s in enabled_names:
                    self._dynamic_allocations[s] /= total
            # 宽限期策略权重钉回配置比例：否则会被其他策略的正向偏移+归一化稀释
            self._pin_graced_weights(self._dynamic_allocations, enabled_names)

            if old != self._dynamic_allocations:
                logger.info(f"Allocation shift applied: {old} -> {self._dynamic_allocations}")
                self._allocation_history.append({
                    "timestamp": datetime.now().isoformat(),
                    "old": old,
                    "new": dict(self._dynamic_allocations),
                    "reason": "capital_utilization_allocation_shift",
                })
        except Exception as e:
            logger.debug(f"Apply allocation shift error: {e}")

    def _pin_graced_weights(self, weights: Dict[str, float], enabled_names: List[str]) -> None:
        """宽限期内的策略权重钉回配置比例（就地修改）。

        仅抑制负向偏移不够：其他策略的正向偏移经归一化后仍会稀释宽限策略的权重。
        """
        grace_until = getattr(self, "_allocation_grace_until", None)
        if not grace_until:
            return
        now_ts = datetime.now().timestamp()
        graced = [s for s in enabled_names if s in grace_until and now_ts < grace_until[s]]
        if not graced:
            return
        others = [s for s in enabled_names if s not in graced]
        for s in graced:
            weights[s] = self._base_allocations.get(s, weights.get(s, 0.0))
        pinned = sum(weights[s] for s in graced)
        others_total = sum(weights[s] for s in others)
        if others_total > 0:
            for s in others:
                weights[s] = weights[s] / others_total * max(0.0, 1.0 - pinned)

    def _reset_idle_cash_optimizations(self):
        """利用率达标后恢复默认参数"""
        try:
            if hasattr(self, '_idle_cash_position_boost') and self._idle_cash_position_boost > 1.0:
                logger.info(f"Resetting idle cash optimizations (utilization target reached)")
                self._idle_cash_position_boost = 1.0
                self._capital_utilization["position_boost"] = 1.0

            for strategy_name in self._get_enabled_strategy_names():
                # 恢复到初始阈值，而非当前被放松的值
                initial_quality = self._initial_signal_quality.get(strategy_name, 0.25)
                self._apply_adaptive_signal_quality(
                    strategy_name, initial_quality, "idle_cash_target_reached"
                )
        except Exception as e:
            logger.warning(f"Reset idle cash optimizations error: {e}")
