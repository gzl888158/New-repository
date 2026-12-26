"""
AgentSignalChecksMixin（从 core/intelligent_agent.py 提取）
仅依赖 self.* 状态（主类 __init__ 初始化），不单独实例化。
"""
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple
from loguru import logger
from core._agent_shared import (
    AgentDecision,
    MarketRegime,
    _safe_float,
    _MIN_PROFIT_TARGET_PCT,
    _MIN_PROFIT_FEE_MULTIPLIER,
)


class AgentSignalChecksMixin:

    @staticmethod
    def _is_scalping_strategy(strategy_name: str) -> bool:
        """deep4: 剥头皮策略跳过 reduce 检查（快进快出，方向/波动降仓反损手续费覆盖）。"""
        return "scalping" in strategy_name.lower()

    @staticmethod
    def _compute_smoothing_alpha(confidence: float, is_emergency: bool) -> float:
        """平滑 alpha（old 占比）：紧急0.1；conf≥0.8→0.15；≥0.6→0.30；否则0.45（高置信快切、低置信抗噪、紧急去风险）。"""
        if is_emergency:
            return 0.1
        return 0.15 if confidence >= 0.8 else 0.30 if confidence >= 0.6 else 0.45

    def _ensure_emergency_alert_state(self) -> None:
        """#232: 惰性初始化紧急告警边沿状态（不改 __init__，参数可配）。"""
        if hasattr(self, "_emergency_alert_state"):
            return
        cfg = getattr(self, "_config", None) or {}
        self._emergency_alert_state: Dict[str, Dict[str, object]] = {}
        self._emergency_alert_heartbeat_sec = _safe_float(
            cfg.get("emergency_alert_heartbeat_sec", 3600.0), 3600.0)
        self._emergency_pos_probe_sec = _safe_float(
            cfg.get("emergency_pos_probe_sec", 300.0), 300.0)
        self._emergency_pos_snapshot_stale_sec = _safe_float(
            cfg.get("emergency_pos_snapshot_stale_sec", 180.0), 180.0)

    def _emergency_has_open_position(self, symbol: str) -> Optional[bool]:
        """#232: 读在管持仓快照判断该 symbol 是否有仓。

        True=有仓（需人工处置）/ False=快照新鲜且确认无仓 / None=快照缺失、读不出或已过期
        （调用方按"有仓"处理，绝不因探测失败而弱化告警）。
        仅在告警决策点被调用，且有 _emergency_pos_probe_sec 节流，不在每诊断周期落 I/O。
        """
        try:
            path = Path(self._state_path).parent / "position_state.json"
            if not path.exists():
                return None
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
            stamp = datetime.fromisoformat(str(state.get("timestamp", "")))
            if (datetime.now() - stamp).total_seconds() > self._emergency_pos_snapshot_stale_sec:
                return None
            for pos in (state.get("positions") or {}).values():
                if not isinstance(pos, dict) or pos.get("symbol") != symbol:
                    continue
                if str(pos.get("status", "")).lower() == "closed":
                    continue
                if _safe_float(pos.get("quantity"), 0.0) != 0:
                    return True
            return False
        except Exception as e:
            logger.debug(f"#232: 在管持仓快照读取失败 {symbol}: {e}")
            return None

    def _emergency_position_state(self, symbol: str) -> Optional[bool]:
        """#232: 带节流的持仓探测——复用已有边沿状态里的缓存，超过探测窗才重新落 I/O。"""
        self._ensure_emergency_alert_state()
        state = self._emergency_alert_state.get(symbol)
        now = time.time()
        if state is not None and (now - float(state.get("probe_ts", 0.0))) < self._emergency_pos_probe_sec:
            return state.get("has_pos")
        has_pos = self._emergency_has_open_position(symbol)
        if state is not None:
            state["probe_ts"] = now
            state["has_pos"] = has_pos
        return has_pos

    def _log_emergency_switch(self, symbol: str, regime_str: str) -> None:
        """deep3→#232: 紧急 regime 告警改边沿触发＋持仓前提。

        原实现每诊断周期（实盘 p50=11s）发一条 CRITICAL，11-22 单日 7982 条＝当日 CRITICAL 总量
        的 95.5%，且发射标的 BTC-USDT-SWAP 全史 0 笔成交、0 在管持仓——"立即检查已有持仓"无前提。
        现在：同一 (regime, 是否有在管持仓) 状态只在进入时发一条；持续期按 _emergency_alert_heartbeat_sec
        发一条带抑制计数的重复提醒（有仓=CRITICAL，无仓=INFO）；无仓的首条降为 WARNING，
        因为无仓可减，人工介入建议不成立。快照读不到时按有仓处理。
        闸门行为（grid/trend 停用、SCALPING ONLY 权重、恢复窗口）与本函数无关，一字未改。
        """
        now = time.time()
        self._ensure_emergency_alert_state()
        state = self._emergency_alert_state.get(symbol)
        has_pos = self._emergency_position_state(symbol) if state else self._emergency_has_open_position(symbol)
        actionable = has_pos is not False
        key = (regime_str, actionable)
        if state and state.get("key") == key:
            state["suppressed"] = int(state.get("suppressed", 0)) + 1
            if now - float(state.get("last_ts", 0.0)) >= self._emergency_alert_heartbeat_sec:
                state["last_ts"] = now
                state["emitted"] = int(state.get("emitted", 1)) + 1
                text = (
                    f"EMERGENCY REGIME 持续 symbol={symbol} regime={regime_str} -> SCALPING ONLY. "
                    f"已进入紧急状态 {(now - float(state.get('since_ts', now))) / 3600.0:.1f}h，"
                    f"第{state['emitted']}条提醒，此前抑制 {state['suppressed']} 条重复"
                    f"（持仓前提={'有在管持仓，建议人工减仓' if actionable else '无在管持仓'}）"
                )
                if actionable:
                    logger.critical(text)
                else:
                    logger.info(text)
                state["suppressed"] = 0
            return
        self._emergency_alert_state[symbol] = {
            "key": key, "since_ts": now, "last_ts": now,
            "suppressed": 0, "emitted": 1, "probe_ts": now, "has_pos": has_pos,
        }
        if actionable:
            logger.critical(
                f"EMERGENCY REGIME DETECTED symbol={symbol} regime={regime_str} -> SCALPING ONLY. "
                f"建议立即检查 {symbol} 已有持仓并评估人工减仓。"
            )
        else:
            logger.warning(
                f"EMERGENCY REGIME DETECTED symbol={symbol} regime={regime_str} -> SCALPING ONLY. "
                f"{symbol} 当前无在管持仓，无需人工减仓；仅策略闸门生效。"
            )

    def _attach_emergency_close_advisory(self, decision: AgentDecision, symbol: str) -> None:
        """debt3: 紧急 regime 平仓附加 WARNING 减仓建议（in-place，不改 action、不阻断平仓链路）。"""
        fused = self._get_fused_regime_data(symbol)
        regime_str = fused.get("regime_str", "") if fused else ""
        if regime_str in self._EMERGENCY_REGIMES:
            logger.warning(f"EMERGENCY CLOSE ADVISORY symbol={symbol} regime={regime_str}: 紧急行情平仓，建议立即全平/加速减仓并暂停逆势加仓")
            decision.details = decision.details or {}
            decision.details["emergency_close_advisory"] = {"regime": regime_str, "action_hint": "full_exit_now"}

    def _apply_emergency_recovery(
        self, symbol: str, now: datetime, is_emergency: bool,
        active: Dict[str, bool],
    ) -> None:
        """deep5: 紧急退出后 60s 恢复窗口——trend 保持 False 避免边界抖动。"""
        if is_emergency:
            self._emergency_exit_time_by_symbol.pop(symbol, None)
            return
        _pa = self._strategy_active_by_symbol.get(symbol, {})
        was_emergency = _pa.get("grid", True) is False and _pa.get("trend", True) is False
        exit_time = self._emergency_exit_time_by_symbol.get(symbol)
        if exit_time is None and was_emergency:
            self._emergency_exit_time_by_symbol[symbol] = now
            exit_time = now
        if exit_time is None:
            return
        elapsed = (now - exit_time).total_seconds()
        if elapsed < self._EMERGENCY_RECOVERY_WINDOW:
            # r267: 恢复窗口同时暂停新策略中的趋势/突破/震荡类，避免紧急退出后立即回补
            for key in ("trend", "ema_trend", "donchian_breakout", "oscillation_harvest"):
                if active.get(key):
                    active[key] = False
                    logger.info(
                        f"P32: Emergency recovery {symbol}: {key} suspended "
                        f"({int(elapsed)}s/{self._EMERGENCY_RECOVERY_WINDOW}s)"
                    )
        else:
            self._emergency_exit_time_by_symbol.pop(symbol, None)

    def _check_per_symbol_active(self, symbol: str, strategy_name: str) -> Tuple[bool, str]:
        """deep5b: 检查 per-symbol 策略是否激活（恢复窗口拦截信号层）。"""
        sym_active = self._strategy_active_by_symbol.get(symbol)
        if sym_active is None:
            return True, "无 per-symbol 状态，放行"
        _sn = strategy_name.lower()
        # r267: 新策略在激活视图中存在独立键时，优先按精确键判定；旧策略/旧测试无键时回退子串口径
        if _sn in sym_active and not sym_active.get(_sn, True):
            return False, f"{symbol} {_sn} 策略未激活（恢复窗口）"
        if _sn not in sym_active:
            if "grid" in _sn and not sym_active.get("grid", True):
                return False, f"{symbol} grid 策略未激活（恢复窗口）"
            if "trend" in _sn and not sym_active.get("trend", True):
                return False, f"{symbol} trend 策略未激活（恢复窗口）"
        return True, "OK"

    def _check_regime_compatibility(
        self, strategy_name: str, regime: MarketRegime, direction: str,
        symbol: str = "",
        trend_emergency_allowance: bool = False,
        signal_confidence: Optional[float] = None,
    ) -> Tuple[bool, str]:
        """检查策略与市场状态的兼容性

        P2-fix-2026-10-12: 对齐 RegimeGate range_bound_trend_allow_high_confidence 口径，
        SIDEWAYS/LOW_VOLATILITY 下趋势策略高置信度（>=0.60）放行，避免一刀切禁用。
        grid + STRONG_TREND/HIGH_VOL 硬拒不放松（SOL 18.83U 亏损安全约束）。
        P2-fix-2026-10-12-deep: UNKNOWN regime fail-closed——不放行 grid/trend 激进敞口，
        剥头皮/套利小仓位可放行（高风险可控）。
        P2-fix-2026-10-12-deep3: 紧急 regime 映射到 HIGH_VOL 后 trend 硬拒（普通 HIGH_VOL 不硬拒，reduce only）。
        r115: 携带签字豁免戳（regime_trend_allowance ∈ HIGH_RISK，由 r112/r113 政策盖戳）
        的趋势单在紧急 regime 放行，与 L0 services.regime_gate 高风险政策对齐；
        无戳信号保持 fail-closed，仓位仍由 _apply_dynamic_sizing 按 regime 矩阵缩量。
        """
        strategy_lower = strategy_name.lower()

        # P2-fix-2026-10-12-deep: UNKNOWN regime fail-closed 兜底
        if regime == MarketRegime.UNKNOWN:
            if "grid" in strategy_lower or "trend" in strategy_lower or "donchian" in strategy_lower:
                # r191：reversal/breakout/breakdown 无本地枚举（映射 UNKNOWN）但并非无数据；
                # 上游 RegimeGate 已按反转概率/方向/信号置信度裁决放行，此处不得再以 UNKNOWN 硬拒。
                fused = self._get_fused_regime_data(symbol) if symbol else None
                fused_str = str((fused or {}).get("regime_str") or "").strip().lower()
                if fused_str in ("reversal", "breakout", "breakdown"):
                    return True, f"上游 regime_gate 已裁决 {fused_str}（r191 尊重上游放行）"
                return False, f"未知 regime 不放行 {strategy_name}（fail-closed）"
            if "oscillation" in strategy_lower:
                return False, f"未知 regime 不放行 {strategy_name}（fail-closed）"
            # 剥头皮/套利小仓位可放行
            return True, "未知 regime 允许低风险策略"

        if "grid" in strategy_lower:
            if regime in (MarketRegime.STRONG_TREND_UP, MarketRegime.STRONG_TREND_DOWN):
                return False, f"网格策略不适用于强趋势市场 ({regime.value})"
            if regime == MarketRegime.HIGH_VOLATILITY:
                return False, f"网格策略不适用于高波动市场"

        if "trend" in strategy_lower:
            # deep3: 紧急 regime 硬拒 trend（极端行情不开趋势仓；普通 HIGH_VOL 不硬拒，reduce only）
            if regime == MarketRegime.HIGH_VOLATILITY:
                fused = self._get_fused_regime_data(symbol) if symbol else None
                if fused and fused.get("regime_str", "") in self._EMERGENCY_REGIMES:
                    if trend_emergency_allowance:
                        # r115: 签字豁免戳（r112/r113）生效，与 L0 regime_gate 高风险政策对齐。
                        # 只解除审计硬拒；仓位缩量、成本门、置信度门等其余维度不变。
                        logger.info(
                            f"r115: 紧急 regime ({fused['regime_str']}) 趋势签字放行 "
                            f"{strategy_name} {symbol}"
                        )
                        return True, f"紧急 regime ({fused['regime_str']}) 趋势签字放行（r115）"
                    return False, f"紧急 regime ({fused['regime_str']}) 不放行趋势策略（fail-closed）"
            # SIDEWAYS/LOW_VOLATILITY 统一高置信度放行（r191：与 RegimeGate RANGE 分支同口径，
            # 同一信号 confidence 优先；缺省回退融合 regime confidence 兼容旧调用）
            if regime in (MarketRegime.SIDEWAYS, MarketRegime.LOW_VOLATILITY):
                return self._check_range_bound_trend(symbol, direction, signal_confidence)

        # r267: 新策略 regime 兼容性（此前未命中任何分支，震荡/突破策略在相反 regime 被放行）
        if "oscillation" in strategy_lower:
            if regime in (MarketRegime.STRONG_TREND_UP, MarketRegime.STRONG_TREND_DOWN):
                return False, f"震荡收割不适用于强趋势市场 ({regime.value})"
            if regime == MarketRegime.HIGH_VOLATILITY:
                return False, "震荡收割不适用于高波动市场"
        if "donchian" in strategy_lower:
            if regime in (MarketRegime.SIDEWAYS, MarketRegime.LOW_VOLATILITY):
                return False, f"突破策略不适用于震荡市场 ({regime.value})"
            if regime == MarketRegime.HIGH_VOLATILITY:
                fused = self._get_fused_regime_data(symbol) if symbol else None
                if fused and fused.get("regime_str", "") in self._EMERGENCY_REGIMES:
                    if not trend_emergency_allowance:
                        return False, f"紧急 regime ({fused['regime_str']}) 不放行突破策略（fail-closed）"

        if "scalping" in strategy_lower:
            if regime == MarketRegime.LOW_VOLATILITY:
                return False, f"剥头皮策略在低波动市场利润不足"

        if "arbitrage" in strategy_lower:
            if regime == MarketRegime.HIGH_VOLATILITY:
                return False, f"套利策略在高波动市场风险过大"

        return True, "OK"

    def _symbol_native_trend(self, symbol: str) -> Tuple[str, float]:
        """r191：读取币种原生 regime（与 RegimeGate RANGE 分支同源：engine.get_symbol_regime）。"""
        engine = getattr(self, "_regime_engine", None)
        if engine is None or not symbol:
            return "unknown", 0.0
        try:
            sd = engine.get_symbol_regime(symbol) or {}
        except Exception:
            return "unknown", 0.0
        if not isinstance(sd, dict):
            return "unknown", 0.0
        return str(sd.get("regime") or "unknown").strip().lower(), _safe_float(sd.get("strength"), 0.0)

    def _check_range_bound_trend(
        self, symbol: str, direction: str, signal_confidence: Optional[float] = None
    ) -> Tuple[bool, str]:
        """r191：range_bound 下趋势策略的放行口径，与 services/regime_gate.py RANGE 分支逐条对齐。

        1) 方向对齐的币种原生趋势（trend_bearish+short / trend_bullish+long 且强度≥阈值）→ 放行；
        2) 高置信度：优先用与上游同一信号的 signal_confidence（缺省回退融合 regime confidence）
           >= range_bound_trend_confidence_threshold → 放行；
        3) 否则拒绝（保留 conf>=X.XX 原因文本）。
        """
        cfg = getattr(self, "_config", None) or {}
        min_conf = _safe_float(cfg.get("range_bound_trend_confidence_threshold", 0.60), 0.60)
        min_strength = _safe_float(cfg.get("trend_counter_direction_strength", 0.60), 0.60)
        dir_key = str(direction or "").strip().lower()
        sym_regime, sym_strength = self._symbol_native_trend(symbol)
        if sym_strength >= min_strength and (
            (sym_regime == "trend_bearish" and dir_key == "short")
            or (sym_regime == "trend_bullish" and dir_key == "long")
        ):
            return True, f"方向对齐趋势放行 (sym={sym_regime}@{sym_strength:.2f})"
        if signal_confidence is not None:
            conf = _safe_float(signal_confidence, 0.0)
            src = "signal"
        else:
            fused = self._get_fused_regime_data(symbol) if symbol else None
            conf = _safe_float(fused.get("confidence", 0.0), 0.0) if fused else 0.0
            src = "fused"
        if conf >= min_conf:
            return True, f"趋势高置信度放行 (conf={conf:.2f}, src={src})"
        return False, f"{dir_key} range_bound 趋势需 conf>={min_conf:.2f} (now {conf:.2f}, src={src})"

    def _check_minimum_profit_threshold(
        self, symbol: str, strategy_name: str, price: float,
        quantity: float, direction: str
    ) -> bool:
        """P30: 检查交易预期利润是否足以覆盖手续费。

        规则：
        - 估算手续费 = price * quantity * 0.001 (双边0.1%，taker费率)
        - 预期利润 = price * quantity * 目标止盈比例（按策略最小止盈档位）
        - 若预期利润 < max(手续费 * 覆盖倍数, 绝对利润下限) 则拒绝，保护资金。

        Returns:
            True if expected profit is sufficient, False otherwise
        """
        try:
            if price <= 0 or quantity <= 0:
                return True  # 无效输入不拦截，交由下游 min_notional 处理

            # 估算交易名义价值与双边手续费 (taker: 0.05% * 2 = 0.1%)
            notional = price * quantity
            estimated_fee = notional * 0.001

            # 根据策略类型匹配最小止盈目标比例与手续费覆盖倍数
            strategy_lower = strategy_name.lower()
            matched = next(
                (k for k in _MIN_PROFIT_TARGET_PCT if k in strategy_lower),
                None,
            )
            target_pct = _MIN_PROFIT_TARGET_PCT.get(matched, 0.005)
            min_multiplier = _MIN_PROFIT_FEE_MULTIPLIER.get(matched, 3.0)

            min_expected_profit = estimated_fee * min_multiplier
            # 绝对利润下限：极小名义价值交易费用趋近 0 但仍无实际意义
            MIN_ABSOLUTE_PROFIT = 0.0001  # 最低绝对利润 0.0001 USDT
            min_expected_profit = max(min_expected_profit, MIN_ABSOLUTE_PROFIT)

            expected_profit = notional * target_pct
            ok = expected_profit >= min_expected_profit

            if not ok:
                logger.warning(
                    f"P30: Min profit REJECT {symbol} {strategy_name} "
                    f"notional={notional:.4f} expected_profit={expected_profit:.6f} "
                    f"min_required={min_expected_profit:.6f} "
                    f"(fee={estimated_fee:.6f} x{min_multiplier:.0f})"
                )
            else:
                logger.debug(
                    f"P30: Min profit ok {symbol} {strategy_name} "
                    f"notional={notional:.4f} expected_profit={expected_profit:.6f} "
                    f"min_required={min_expected_profit:.6f} "
                    f"(fee={estimated_fee:.6f} x{min_multiplier:.0f})"
                )
            return ok

        except Exception as e:
            logger.debug(f"P30: Min profit check error for {symbol}: {e}")
            return True  # 出错时放行，避免误杀

    def _check_wear_type_trade(
        self, symbol: str, strategy_name: str, price: float, quantity: float
    ) -> Tuple[bool, str]:
        """P32: 检测磨损型交易 - 无法盈利但持续消耗手续费的交易

        检测条件：
        1. 该币种该策略历史平均净PnL < 0 → 拒绝
        2. 该币种最近10笔交易全部亏损 → 拒绝
        3. 该币种该策略净PnL为负且交易>5笔 → 拒绝

        Returns:
            (is_wear_type: bool, reason: str)
        """
        try:
            import sqlite3
            db_path = os.path.join("data", "trading.db")
            if not os.path.exists(db_path):
                return False, ""

            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row

            # 检查1: 该币种该策略历史平均净PnL（trades.pnl_usdt 已为扣除手续费后的净盈亏）
            row = conn.execute(
                "SELECT AVG(pnl_usdt) as avg_net, COUNT(*) as cnt, "
                "SUM(pnl_usdt) as total_net "
                "FROM trades WHERE symbol = ? AND strategy_name = ? "
                "AND replace(exit_time, 'T', ' ') > datetime('now', 'localtime', '-7 days')",
                (symbol, strategy_name)
            ).fetchone()

            if row and row['cnt'] >= 5 and (row['avg_net'] or 0) < 0 and (row['total_net'] or 0) < 0:
                # P32 恢复感知：近7天整体亏损，但若最近几笔已转盈利（恢复中），
                # 降级放行，避免7天聚合窗口的滞后把刚恢复的策略继续误杀。
                recovery = conn.execute(
                    "SELECT SUM(pnl_usdt) as recent_net, COUNT(*) as recent_cnt "
                    "FROM trades WHERE symbol = ? AND strategy_name = ? "
                    "ORDER BY exit_time DESC LIMIT 5",
                    (symbol, strategy_name)
                ).fetchone()
                if recovery and recovery['recent_cnt'] >= 3 and (recovery['recent_net'] or 0) > 0:
                    conn.close()
                    logger.info(
                        f"P32: WTI 恢复感知放行 {symbol} {strategy_name} "
                        f"近7天总净PnL={row['total_net']:.4f} 但最近{recovery['recent_cnt']}笔净PnL={recovery['recent_net']:.4f}>0，降级放行"
                    )
                    return False, ""
                conn.close()
                return True, (
                    f"{symbol} {strategy_name} 近7天平均净PnL={row['avg_net']:.6f} "
                    f"(共{row['cnt']}笔，总净PnL={row['total_net']:.4f})，持续磨损资金"
                )

            # 检查2: 最近10笔交易全部亏损
            recent = conn.execute(
                "SELECT pnl_usdt FROM trades "
                "WHERE symbol = ? AND strategy_name = ? "
                "ORDER BY exit_time DESC LIMIT 10",
                (symbol, strategy_name)
            ).fetchall()

            if len(recent) >= 5:
                all_losing = all((r['pnl_usdt'] or 0) < 0 for r in recent)
                if all_losing:
                    conn.close()
                    return True, (
                        f"{symbol} {strategy_name} 最近{len(recent)}笔全部亏损，"
                        f"疑似磨损型交易模式"
                    )

            # 检查3: 该币种近期净PnL为负且交易量大
            recent_net = conn.execute(
                "SELECT SUM(pnl_usdt) as net, COUNT(*) as cnt "
                "FROM trades WHERE symbol = ? "
                "AND replace(exit_time, 'T', ' ') > datetime('now', 'localtime', '-24 hours')",
                (symbol,)
            ).fetchone()

            if recent_net and recent_net['cnt'] >= 8 and (recent_net['net'] or 0) < -0.02:
                conn.close()
                return True, (
                    f"{symbol} 近24h净PnL={recent_net['net']:.4f} "
                    f"(共{recent_net['cnt']}笔)，持续产生磨损亏损"
                )

            conn.close()
            return False, ""

        except Exception as e:
            logger.debug(f"P32: WTI check error for {symbol}: {e}")
            return False, ""

    def _check_multi_timeframe(
        self, symbol: str, strategy_name: str, signal_type: str, direction: str, price: float
    ) -> Tuple[bool, str]:
        """P32: 多时间框架确认 - 验证信号方向与更大时间框架趋势一致

        策略规则：
        - 网格：短周期(1M)信号 + 中周期(5M)趋势过滤
        - 趋势：长周期(1H)趋势确认 + 中周期(15M)入场
        - 剥头皮：短周期(1M)微观结构 + 中周期(5M)动量

        Returns:
            (confirmed: bool, reason: str)
        """
        try:
            snapshots = self._market_snapshots.get(symbol)
            if not snapshots or len(snapshots) < 3:
                return True, "insufficient data"  # 数据不足时放行

            # 卫生层-2: 过滤过期快照，防止陈旧数据污染 MTF 确认
            _snap_ttl = getattr(self, "_snapshot_ttl_sec", 300)
            _now_dt = datetime.now()
            snap_list = [s for s in snapshots if (_now_dt - s.timestamp).total_seconds() <= _snap_ttl]
            if len(snap_list) < 3:
                return True, "all snapshots stale"
            strategy_lower = strategy_name.lower()

            if "grid" in strategy_lower:
                # 网格策略：检查短期价格趋势是否与信号方向一致
                recent_snaps = snap_list[-5:]
                if len(recent_snaps) < 3:
                    return True, "insufficient grid data"

                # 短期价格方向
                first_price = recent_snaps[0].price
                last_price = recent_snaps[-1].price
                if first_price > 0:
                    short_trend = (last_price - first_price) / first_price
                else:
                    short_trend = 0

                # 网格策略在强趋势中逆势开仓风险高
                if direction == "long" and short_trend < -0.005:
                    return False, f"网格做多信号与短期下跌趋势({short_trend:.3%})冲突"
                if direction == "short" and short_trend > 0.005:
                    return False, f"网格做空信号与短期上涨趋势({short_trend:.3%})冲突"

                return True, "grid confirmed"

            elif "trend" in strategy_lower:
                # 趋势策略：需要中长期趋势确认
                if len(snap_list) < 10:
                    return True, "insufficient trend data"

                mid_snaps = snap_list[-10:]
                mid_start = sum(s.price for s in mid_snaps[:5]) / 5
                mid_end = sum(s.price for s in mid_snaps[-5:]) / 5
                if mid_start > 0:
                    mid_trend = (mid_end - mid_start) / mid_start
                else:
                    mid_trend = 0

                if direction == "long" and mid_trend < -0.003:
                    return False, f"趋势做多信号与中期下跌({mid_trend:.3%})冲突"
                if direction == "short" and mid_trend > 0.003:
                    return False, f"趋势做空信号与中期上涨({mid_trend:.3%})冲突"

                return True, "trend confirmed"

            elif "scalping" in strategy_lower:
                # 剥头皮策略：检查微观动量
                # mean_reversion 是逆动量策略（超跌做多/超涨做空），其 long 信号
                # 往往出现在短期动量向下（超跌）时，顺动量方向检查会系统性误杀。
                # 豁免动量方向检查，交由信号层自身的均值回归判定。
                if signal_type and "mean_reversion" in str(signal_type).lower():
                    return True, "mean_reversion exempt (contrarian)"
                if len(snap_list) < 3:
                    return True, "insufficient scalping data"

                recent_3 = snap_list[-3:]
                momentum = sum(
                    (recent_3[i+1].price - recent_3[i].price) / recent_3[i].price
                    for i in range(len(recent_3)-1) if recent_3[i].price > 0
                )

                if direction == "long" and momentum < -0.002:
                    return False, f"剥头皮做多信号与微观动量({momentum:.3%})冲突"
                if direction == "short" and momentum > 0.002:
                    return False, f"剥头皮做空信号与微观动量({momentum:.3%})冲突"

                return True, "scalping confirmed"

            return True, "unknown strategy"

        except Exception as e:
            logger.debug(f"P32: MTF check error for {symbol}: {e}")
            return True, f"error: {e}"  # 出错时放行

    def _get_adaptive_confidence_threshold(self, strategy_name: str) -> float:
        """根据策略历史表现动态调整置信度阈值

        胜率越低，阈值越高（更严格）
        胜率越高，阈值越低（更宽松）
        """
        perf = self._strategy_performance.get(strategy_name, {})
        total = perf.get("total_trades", 0)
        if total < 10:
            return self.min_confidence_threshold

        win_rate = perf.get("wins", 0) / total if total > 0 else 0

        # 胜率映射到阈值: 0%胜率→0.65, 50%胜率→0.45, 100%胜率→0.30
        if win_rate < 0.1:
            base_threshold = 0.65  # 极低胜率，严格过滤
        elif win_rate < 0.3:
            base_threshold = 0.55
        elif win_rate < 0.5:
            base_threshold = 0.45
        elif win_rate < 0.7:
            base_threshold = 0.38
        else:
            base_threshold = 0.30
        # 企业级：阈值封顶，防止低胜率策略把阈值推高到 0.65 形成拒单死亡螺旋
        base_threshold = min(base_threshold, self._adaptive_conf_cap)

        # 学习参数双向 clamp 到 [min_confidence_threshold, cap]，允许下调而非只升不降
        learned = self._learned_params.get(f"{strategy_name}_min_confidence_threshold")
        if learned is not None:
            return min(max(_safe_float(learned, base_threshold), self.min_confidence_threshold), self._adaptive_conf_cap)
        return base_threshold

    def _get_hour_risk_level(self) -> str:
        """获取当前时段的风险等级

        基于历史数据分析：
        - 高风险时段 (UTC): 4, 8, 11, 13, 17, 20, 22
        - 中风险时段 (UTC): 0, 1, 2, 15, 16, 21
        - 低风险时段 (UTC): 其余
        """
        current_hour = datetime.now(timezone.utc).hour
        if current_hour in self._high_risk_hours:
            return "high"
        elif current_hour in self._medium_risk_hours:
            return "medium"
        return "low"

    def get_hour_risk_multiplier(self) -> float:
        """获取当前时段仓位乘数（用于外部调用）"""
        risk = self._get_hour_risk_level()
        if risk == "high":
            return 0.4
        elif risk == "medium":
            return 0.7
        return 1.0

    # ========== 防抖动引擎辅助方法 ==========

    def _get_volatility_for_symbol(self, symbol: str) -> float:
        """获取当前品种的波动率（用于 AntiDebounceEngine 自适应冷却）。"""
        try:
            if self._regime_engine is not None:
                regime = self._regime_engine.get_symbol_regime(symbol)
                if isinstance(regime, dict):
                    factor_scores = regime.get("factor_scores", {})
                    if not isinstance(factor_scores, dict):
                        factor_scores = {}
                    vol_score = regime.get(
                        "volatility_percentile",
                        factor_scores.get("volatility", regime.get("volatility", 0.0)),
                    )
                    return max(0.0, min(_safe_float(vol_score, 0.0), 1.0))
        except Exception:
            pass
        return 0.0

    def _get_current_drawdown(self) -> float:
        """获取当前总回撤（用于 AntiDebounceEngine 自适应冷却）。"""
        try:
            perf = self._strategy_performance
            if perf:
                drawdowns = [p.get("max_drawdown", 0.0) for p in perf.values()]
                if drawdowns:
                    return max(0.0, max(drawdowns))
        except Exception:
            pass
        return 0.0

    def _get_account_tier_for_debounce(self) -> str:
        """获取当前账户档位（用于 AntiDebounceEngine 自适应冷却）。"""
        try:
            eq = self._config.get("total_capital", 100.0)
            if eq < 50:
                return "nano"
            elif eq < 100:
                return "micro"
            elif eq < 500:
                return "small"
            elif eq < 2000:
                return "medium"
            elif eq < 10000:
                return "large"
            return "xlarge"
        except Exception:
            pass
        return "small"
