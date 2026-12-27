"""
AdaptiveSignalRelaxationMixin（从 risk/adaptive_controller.py 提取）
仅依赖 self.* 状态（AdaptiveController.__init__ 初始化），不单独实例化。
"""
import math
import os
import time
from datetime import datetime
from typing import Any, Dict, List
from loguru import logger


class AdaptiveSignalRelaxationMixin:

    # 运行实例下发回执（#252）：只有 applied/already_in_sync 才是「真到达实例」，
    # 其余三种都是「配置改了、实盘没改」，历史上它们被同一个 runtime_changed=False
    # 混在一起，无法区分。枚举必须保持字面量稳定——ops 探针按 dispatch= 取值分组。
    _DISPATCH_APPLIED = "applied"
    _DISPATCH_IN_SYNC = "already_in_sync"
    _DISPATCH_UNCHANGED = "unchanged"
    _DISPATCH_NO_INSTANCE = "no_instance"
    _DISPATCH_NO_API = "no_hot_update_api"
    _DISPATCH_KEY_IGNORED = "key_ignored"

    @staticmethod
    def _same_number(left: Any, right: Any) -> bool:
        try:
            return abs(float(left) - float(right)) <= 1e-9
        except (TypeError, ValueError):
            return False

    def _dispatch_signal_quality(
        self, strategy_name: str, instance: Any, quality: float, config_changed: bool
    ) -> Dict[str, Any]:
        """把阈值推给运行实例，并返回「到底发生了什么」的回执（#252）。

        下发条件与改前逐字相同：实例存在、有热更新 API，且（配置变了 或 实例值不同）。
        回执字段：instance_found / hot_update_api / attr_before / attr_after / outcome。
        与改前的两处差别，方向都是「少写」而不是「多写」：
        1) 单个实例抛异常不再中断同批次其余策略的下发与记账；
        2) 实例值与目标值差 <1e-9 视为已同步（改前用 `!=` 精确比较，会为 1e-10 的尾差
           再推一次）。阈值收紧/放松的实际步长在 1e-2 量级，不受该容差影响。
        """
        receipt: Dict[str, Any] = {
            "instance_found": instance is not None,
            "hot_update_api": hasattr(instance, "apply_param_update") if instance else False,
            "attr_before": getattr(instance, "_min_signal_quality", None) if instance else None,
            "attr_after": None,
            "outcome": self._DISPATCH_NO_INSTANCE,
        }
        if not instance:
            receipt["instance_changed"] = False
            return receipt
        if not receipt["hot_update_api"]:
            # ema_trend / donchian_breakout：读该属性，但没有热更新入口
            receipt["instance_changed"] = False
            receipt["outcome"] = self._DISPATCH_NO_API
            return receipt
        before = receipt["attr_before"]
        changed = before is not None and not self._same_number(before, quality)
        receipt["instance_changed"] = changed
        if not (config_changed or changed):
            receipt["outcome"] = self._DISPATCH_UNCHANGED
            return receipt
        try:
            instance.apply_param_update({"min_signal_quality": quality})
        except Exception as exc:
            # 单个实例抛异常不得吞掉同批次其余策略的下发与记账
            receipt["outcome"] = f"apply_failed:{type(exc).__name__}"
            logger.warning(
                "[TUNING-DISPATCH] apply_param_update 抛异常，运行实例未更新: "
                "strategy={} value={}: {}",
                strategy_name,
                quality,
                exc,
            )
            return receipt
        after = getattr(instance, "_min_signal_quality", None)
        receipt["attr_after"] = after
        if after is None:
            # spot_grid：API 在、但这个键它不认（调用了也不生效）
            receipt["outcome"] = self._DISPATCH_KEY_IGNORED
        elif self._same_number(after, quality):
            receipt["outcome"] = (
                self._DISPATCH_APPLIED if changed else self._DISPATCH_IN_SYNC
            )
        else:
            receipt["outcome"] = f"mismatch_after:{after!r}"
        return receipt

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
        dispatch = self._dispatch_signal_quality(
            strategy_name, instance, quality, config_changed
        )
        instance_changed = bool(dispatch.get("instance_changed"))

        changed = config_changed or instance_changed
        if changed:
            logger.info(
                "Adaptive strategy parameter applied: strategy={} "
                "parameter=min_signal_quality value={:.4f} config_changed={} "
                "runtime_changed={} dispatch={} runtime_before={} runtime_after={} reason={}",
                strategy_name, quality, config_changed, instance_changed,
                dispatch["outcome"],
                "none" if dispatch["attr_before"] is None else f"{dispatch['attr_before']:.4f}",
                "none" if dispatch["attr_after"] is None else f"{dispatch['attr_after']:.4f}",
                reason,
            )
            self._track_signal_relaxation_experiment(
                strategy_name, current_config_value, quality, reason, dispatch=dispatch
            )
            if dispatch["outcome"] not in (
                self._DISPATCH_APPLIED,
                self._DISPATCH_IN_SYNC,
                self._DISPATCH_UNCHANGED,
            ):
                # #252：以前这里只留一个 runtime_changed=False，看不出「改了个寂寞」的原因，
                # 也看不出收紧同样没落地。现在必须显式告警：配置≠实盘。
                logger.warning(
                    "[TUNING-DISPATCH] min_signal_quality 只改了配置、未到达运行实例: "
                    "strategy={} {}→{} dispatch={} reason={}",
                    strategy_name,
                    current_config_value,
                    quality,
                    dispatch["outcome"],
                    reason,
                )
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

        self._record_threshold_adaptation_decision(strategy_name, decision)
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

    def _record_threshold_adaptation_decision(
        self, strategy_name: str, decision: Dict[str, Any]
    ) -> None:
        """#252：决策除了进本周期字典（老消费口径不变），还进不被周期重建抹掉的容器与计数。

        机制性根因：`_check_capital_utilization` 每 30 s 用字面量整体重建
        `self._capital_utilization`，而 `_persist_utilization_state()` 发生在决策写入
        之前 ⇒ `capital_utilization_state.json` 里的 `signal_threshold_adaptation`
        结构性恒空（11-22+11-23 实盘：24318 条拒绝、快照 0 条）。
        """
        decisions = self._capital_utilization.setdefault(
            "signal_threshold_adaptation", {}
        )
        if not isinstance(decisions, dict):
            decisions = {}
            self._capital_utilization["signal_threshold_adaptation"] = decisions
        decisions[strategy_name] = decision

        durable = getattr(self, "_signal_threshold_adaptation", None)
        if not isinstance(durable, dict):
            durable = {}
            self._signal_threshold_adaptation = durable
        durable[strategy_name] = decision

        stats = getattr(self, "_signal_threshold_adaptation_stats", None)
        if not isinstance(stats, dict):
            stats = {
                "evaluated": 0,
                "allowed": 0,
                "blocked": 0,
                "by_reason": {},
                "pid": os.getpid(),
                "first_evaluated_at": decision.get("timestamp"),
            }
            self._signal_threshold_adaptation_stats = stats
        stats["evaluated"] = int(stats.get("evaluated", 0)) + 1
        stats["allowed" if decision.get("allowed") else "blocked"] = (
            int(stats.get("allowed" if decision.get("allowed") else "blocked", 0)) + 1
        )
        by_reason = stats.setdefault("by_reason", {})
        reason = str(decision.get("reason") or "<none>")
        by_reason[reason] = int(by_reason.get(reason, 0)) + 1
        stats["last_evaluated_at"] = decision.get("timestamp")

    def _signal_threshold_adaptation_snapshot(self) -> Dict[str, Any]:
        """落盘用快照：优先跨周期容器，空也必须自证「没评估过」而不是被抹掉。"""
        merged: Dict[str, Any] = {}
        cycle = self._capital_utilization.get("signal_threshold_adaptation")
        if isinstance(cycle, dict):
            merged.update({k: v for k, v in cycle.items() if isinstance(v, dict)})
        durable = getattr(self, "_signal_threshold_adaptation", None)
        if isinstance(durable, dict):
            merged.update({k: v for k, v in durable.items() if isinstance(v, dict)})
        if not merged:
            return {
                "_state": "never_evaluated",
                "pid": os.getpid(),
                "note": "本进程至今没有评估过一次阈值放松请求（不是被周期重建抹掉）",
            }
        return merged

    def _signal_threshold_adaptation_stats_snapshot(self) -> Dict[str, Any]:
        stats = getattr(self, "_signal_threshold_adaptation_stats", None)
        if isinstance(stats, dict):
            return dict(stats)
        return {
            "evaluated": 0,
            "allowed": 0,
            "blocked": 0,
            "by_reason": {},
            "pid": os.getpid(),
            "first_evaluated_at": None,
            "last_evaluated_at": None,
        }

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
            # #250：兜底路径（report is None）也必须经统一封顶，否则绕过「禁用放大」。
            # 封顶现恒返回 1.0，与引擎主路径一致；若日后恢复放大，两条写主同受其约束。
            boost_factor = self._cap_position_boost_by_risk_budget(boost_factor)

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

        #250 决策：禁用资金利用率放大，硬编码返回 1.0。
        理由：策略证伪（#239/#248/#249）揭示无选边技能，应限流开仓而非放大仓位。
        资金利用率 0% 不是问题——无持仓=无风险；放大仓位与「限流开仓」结论矛盾。
        """
        return 1.0

    def _apply_allocation_shift(self, shifts: Dict[str, float], force: bool = True):
        """将资金利用率引擎的 allocation_shift 应用到 _dynamic_allocations。

        以 risk_budget.reallocation.max_shift_ratio 作为单步偏移上限，
        应用后做归一化与单策略分配区间封顶，避免权重漂移/极端集中。
        r273: 利用率循环调用传 force=False，受 min_interval_sec 节流与 min_delta 死区约束，
        防止权重每 ~35s 大幅摆动；显式部署/调仓调用默认 force=True 不受节流。
        """
        if not shifts:
            return
        try:
            rb_cfg = self.config.get("risk_budget", {}) or {}
            realloc_cfg = rb_cfg.get("reallocation", {}) or {}
            max_shift = float(realloc_cfg.get("max_shift_ratio", 0.15) or 0.15)
            grace_sec = float(realloc_cfg.get("new_strategy_grace_sec", 900) or 0)
            min_interval = float(realloc_cfg.get("min_interval_sec", 0.0) or 0.0)
            min_delta = float(realloc_cfg.get("min_delta", 0.0) or 0.0)
            now_ts = datetime.now().timestamp()
            if not force and min_interval > 0:
                last_ts = float(getattr(self, "_last_allocation_shift_ts", 0.0) or 0.0)
                if last_ts > 0 and now_ts - last_ts < min_interval:
                    logger.debug(
                        f"Allocation shift skipped (min_interval {min_interval:.0f}s)")
                    return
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

            # r277: 宽限期只授予「真正新启用」的策略，不再把进程启动后的首次偏移当成新策略。
            # 旧逻辑在 _allocation_grace_until 为空时给首个被调仓的存量策略授宽限：首次减配
            # 被吞掉，随后 _pin_graced_weights 又把权重钉回 base（实测 12-27 重启后 AGI
            # reallocate grid decrease 0.4712→0.7368，方向相反且 900s 内无法再减）。
            known_enabled = getattr(self, "_allocation_known_enabled", None)
            if known_enabled is None:
                known_enabled = self._allocation_known_enabled = set(enabled_names)
            for known_name in list(known_enabled):
                if known_name not in enabled_names:
                    known_enabled.discard(known_name)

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
                raw_shift = float(shift)
                if abs(raw_shift) < min_delta:
                    continue
                clamped = max(-max_shift, min(max_shift, raw_shift))
                # 新建仓宽限期：分配刚恢复（新启用）的策略不接受负向偏移，
                # 否则会形成「未成交→利用率0→扣权重→更难成交」的自强化循环
                if sname not in known_enabled:
                    known_enabled.add(sname)
                    if grace_sec > 0:
                        grace_until[sname] = now_ts + grace_sec
                if clamped < 0 and now_ts < grace_until.get(sname, 0.0):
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
                self._last_allocation_shift_ts = now_ts
                logger.info(f"Allocation shift applied: {old} -> {self._dynamic_allocations}")
                self._allocation_history.append({
                    "timestamp": datetime.now().isoformat(),
                    "old": old,
                    "new": dict(self._dynamic_allocations),
                    "reason": "capital_utilization_allocation_shift",
                })
                persist = getattr(self, "_persist_dynamic_allocations", None)
                if callable(persist):
                    persist()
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

    # ── r278: AGI 目标权重持久化（防 DynamicAllocator 同步回拉）──
    def set_agi_allocation_target(self, strategy: str, target: float,
                                  ttl_seconds: float = 1800.0) -> Dict[str, Any]:
        """登记 AGI 调仓目标（带 TTL）；同步期间权重只能朝目标方向移动，不得回拉。"""
        try:
            tgt = max(0.0, min(1.0, float(target)))
            ttl = max(0.0, float(ttl_seconds))
            now_ts = time.time()
            targets = getattr(self, "_agi_allocation_targets", None)
            if not isinstance(targets, dict):
                targets = self._agi_allocation_targets = {}
            record = {
                "target": tgt,
                "set_ts": now_ts,
                "expires_ts": now_ts + ttl if ttl > 0 else now_ts,
                "source": "agi_reallocate",
            }
            if strategy:
                targets[str(strategy)] = record
            persist = getattr(self, "_persist_dynamic_allocations", None)
            if callable(persist):
                persist()
            return {"strategy": str(strategy), **record}
        except Exception as e:
            logger.debug(f"Set AGI allocation target error: {e}")
            return {"strategy": str(strategy), "target": None, "error": str(e)}

    def get_agi_allocation_targets(self) -> Dict[str, Dict[str, Any]]:
        """返回未过期的 AGI 目标权重覆盖（只读副本，顺带清理过期项）。"""
        targets = getattr(self, "_agi_allocation_targets", None)
        if not isinstance(targets, dict):
            return {}
        now_ts = time.time()
        active: Dict[str, Dict[str, Any]] = {}
        for s, rec in list(targets.items()):
            if not isinstance(rec, dict) or now_ts >= float(rec.get("expires_ts", 0.0) or 0.0):
                targets.pop(s, None)
                continue
            active[s] = dict(rec)
        return active

    def _apply_agi_allocation_ratchet(self, weights: Dict[str, float],
                                      enabled_names: List[str]) -> bool:
        """r278: 在 DynamicAllocator 同步结果上应用 AGI 目标棘轮。

        对每个未过期 AGI 目标：若目标低于同步前权重，则同步不得把权重拉高；
        若目标高于同步前权重，则同步不得把权重压低。被约束策略权重固定，
        差额按比例重分配给其余启用策略，避免归一化再次冲掉约束。
        """
        overrides = self.get_agi_allocation_targets()
        if not overrides:
            return False
        old = getattr(self, "_dynamic_allocations", {}) or {}
        pinned: Dict[str, float] = {}
        for s in enabled_names:
            rec = overrides.get(s)
            if not rec:
                continue
            target = float(rec.get("target", 0.0))
            cur = float(old.get(s, weights.get(s, 0.0)))
            w = float(weights.get(s, 0.0))
            if target < cur - 1e-9:
                bound = min(w, cur)
            elif target > cur + 1e-9:
                bound = max(w, cur)
            else:
                bound = w
            if abs(bound - w) > 1e-9:
                pinned[s] = max(0.0, min(1.0, bound))
        if not pinned:
            return False
        free = [s for s in enabled_names if s not in pinned]
        pinned_total = sum(pinned.values())
        if pinned_total >= 1.0:
            for s in pinned:
                pinned[s] = pinned[s] / pinned_total
            for s in free:
                weights[s] = 0.0
        elif free:
            remain = max(0.0, 1.0 - pinned_total)
            free_total = sum(float(weights.get(s, 0.0)) for s in free)
            if free_total > 0:
                for s in free:
                    weights[s] = float(weights.get(s, 0.0)) / free_total * remain
            else:
                for s in free:
                    weights[s] = remain / len(free)
        for s, v in pinned.items():
            weights[s] = v
        return True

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
