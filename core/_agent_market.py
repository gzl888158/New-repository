"""
AgentMarketMixin（从 core/intelligent_agent.py 提取）
仅依赖 self.* 状态（主类 __init__ 初始化），不单独实例化。
"""
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from collections import deque
from loguru import logger
from core._agent_shared import (
    AgentDecision,
    DecisionLevel,
    MarketRegime,
    MarketSnapshot,
    _safe_float,
    _safe_finite,
    _normalize_weights,
)
from core._regime_twin import twin_breakout_evidence
from core._agent_market_regime import fused_regime_data
from kernel.strategy_switch_matrix import (
    EMERGENCY_REGIMES,
    EXTENDED_SWITCH_STRATEGIES,
    canonical_regime,
    extended_target_weights,
)
from kernel.regime_adaptation import apply_trend_phase_to_weights
from kernel.regime_performance_feedback import (
    apply_feedback_to_weights,
    resolve_feedback_stats,
)


class AgentMarketMixin:

    # ========== 市场状态感知 ==========

    def update_market_state(self, symbol: str, price: float, volume_24h: float,
                           change_24h: float, volatility_24h: float) -> MarketSnapshot:
        """更新市场状态"""
        # 判断市场状态（优先融合引擎，回退旧版 change_24h/volatility 分类）
        fused = self._get_fused_regime_data(symbol)
        if fused is not None:
            regime = fused["local_regime"]
        else:
            regime = self._classify_market_regime(change_24h, volatility_24h)

        # 趋势强度
        if fused is not None:
            trend_strength = min(1.0, abs(fused["trend_strength"]))
        else:
            trend_strength = min(1.0, abs(change_24h) / 0.1)  # 10%变化=满强度

        # 流动性评分
        liquidity_score = min(1.0, volume_24h / 10000000)  # 10M USDT=满流动性

        snapshot = MarketSnapshot(
            symbol=symbol,
            price=price,
            volume_24h=volume_24h,
            change_24h=change_24h,
            volatility_24h=volatility_24h,
            regime=regime,
            trend_strength=trend_strength,
            liquidity_score=liquidity_score,
            timestamp=datetime.now(),
        )

        if symbol not in self._market_snapshots:
            self._market_snapshots[symbol] = deque(maxlen=self.max_snapshots_per_symbol)
        self._market_snapshots[symbol].append(snapshot)
        self._market_regimes[symbol] = regime
        self._last_market_update = datetime.now()

        return snapshot

    def _classify_market_regime(self, change_24h: float, volatility_24h: float) -> MarketRegime:
        """分类市场状态"""
        if volatility_24h > 0.15:
            return MarketRegime.HIGH_VOLATILITY
        if volatility_24h < 0.02:
            return MarketRegime.LOW_VOLATILITY

        if change_24h > 0.05:
            return MarketRegime.STRONG_TREND_UP
        if change_24h > 0.02:
            return MarketRegime.WEAK_TREND_UP
        if change_24h < -0.05:
            return MarketRegime.STRONG_TREND_DOWN
        if change_24h < -0.02:
            return MarketRegime.WEAK_TREND_DOWN

        return MarketRegime.SIDEWAYS

    @staticmethod
    def _map_engine_regime_to_local(regime_str: str, trend_strength: float = 0.0) -> MarketRegime:
        """将 MarketRegimeEngine 的 regime 字符串映射到本地 MarketRegime 枚举。

        引擎 trend_strength 范围 -1..1（|值|>0.35 视为强趋势），据此区分强弱，
        避免把温和趋势一律判为 STRONG 而误杀网格策略。
        """
        if not regime_str:
            return MarketRegime.UNKNOWN
        regime_str = canonical_regime(regime_str)
        if regime_str == "trend_bullish":
            return MarketRegime.STRONG_TREND_UP if abs(trend_strength) > 0.35 else MarketRegime.WEAK_TREND_UP
        if regime_str == "trend_bearish":
            return MarketRegime.STRONG_TREND_DOWN if abs(trend_strength) > 0.35 else MarketRegime.WEAK_TREND_DOWN
        if regime_str == "range_bound":
            return MarketRegime.SIDEWAYS
        if regime_str in ("extreme_volatility", "funding_crush", "liquidity_crisis"):
            return MarketRegime.HIGH_VOLATILITY
        return MarketRegime.UNKNOWN

    def _get_fused_regime_data(self, symbol: str) -> Optional[Dict[str, Any]]:
        """获取融合后的市场状态数据（r176/T2.1：实现移至 core/_agent_market_regime）。"""
        return fused_regime_data(self, symbol)

    def get_market_regime(self, symbol: str) -> MarketRegime:
        """获取市场状态（优先融合引擎，回退旧版 change_24h/volatility 分类）"""
        fused = self._get_fused_regime_data(symbol)
        if fused is not None:
            return fused["local_regime"]
        return self._market_regimes.get(symbol, MarketRegime.UNKNOWN)

    def get_symbol_volatility_amplitude(self, symbol: str) -> Optional[float]:
        """返回币种真实 24h 振幅（(high24-low24)/last），不可靠时返回 None。

        区别于 _get_volatility_for_symbol（返回波动率得分 -1~1，用于防抖动冷却），
        本方法返回量纲为振幅百分比（0~0.5）的真实值，用于开仓前震荡磨损可行性校验。
        币种未被监控或缓存缺失时融合数据会回退为波动率得分，故此处只信任合理振幅区间。
        """
        fused = self._get_fused_regime_data(symbol)
        if fused is None:
            return None
        try:
            vol = _safe_float(fused.get("volatility"), 0.0)
            if 0.0 < vol <= 0.5:
                return vol
        except (TypeError, ValueError):
            pass
        return None

    def _select_active_strategies(self, symbol: str, atr: float = 0, adx: float = 0) -> Dict[str, float]:
        """基于市场状态动态选择策略权重（fail-closed 包装）。优先使用 MarketRegimeEngine 的
        多因子融合（regime + trend_strength），回退旧版 ADX/ATR；返回归一化权重，异常时保守回退。
        """
        try:
            return self._select_active_strategies_impl(symbol, atr=atr, adx=adx)
        except Exception as e:
            logger.exception(f"Strategy selection failed (fail-closed): {e}")
            return _normalize_weights(dict(self._strategy_weights))

    def _select_active_strategies_impl(self, symbol: str, atr: float = 0, adx: float = 0) -> Dict[str, float]:
        now = datetime.now()
        # deep2: 紧急 regime 绕过冷却——提前获取 fused 检测极端状态
        fused = self._get_fused_regime_data(symbol)
        if fused is not None:
            # r273: 先归一化别名，再判紧急/滞后/目标权重，防止 high_volatility/sideways 等别名绕过
            fused["regime_str"] = canonical_regime(fused.get("regime_str", ""))
        is_emergency = fused is not None and fused.get("regime_str", "") in self._EMERGENCY_REGIMES
        regime_str = ""
        abs_trend = 0.0
        confidence = 0.0

        if fused is not None:
            regime_str = fused["regime_str"]
            abs_trend = abs(fused["trend_strength"])
            # #21: regime 置信度门控——低置信度不切换策略权重（防噪声跳变）
            confidence = fused.get("confidence", 0.0)
            if confidence < getattr(self, "_confidence_gate", 0.5) and regime_str not in ("extreme_volatility", "funding_crush", "liquidity_crisis"):
                logger.debug(f"P32: Strategy switch skipped for {symbol} (confidence={confidence:.2f}<{getattr(self, '_confidence_gate', 0.5):.2f})")
                return _normalize_weights(dict(self._strategy_weights))
            # r268: 冷却期内仍推进 regime 滞后观察（只更新确认状态、不写权重），
            # 冷却结束即可按已确认 regime 切换，避免转换延迟被 cooldown + hysteresis 串联放大。
            regime_str = self._apply_regime_hysteresis(symbol, regime_str, is_emergency)

        # per-symbol 冷却，避免多 symbol 互相阻塞；紧急 regime 绕过
        last = self._last_strategy_switch_by_symbol.get(symbol, datetime.min)
        if not is_emergency and (now - last).total_seconds() < self._strategy_switch_cooldown:
            if symbol not in self._strategy_active_by_symbol:
                pass  # 冷启动强制刷新一次
            else:
                self._rebuild_strategy_active_global()
                return _normalize_weights(dict(self._strategy_weights))

        weights = {"grid": 0.35, "trend": 0.30, "scalping": 0.20, "arbitrage": 0.15}
        active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}

        if fused is not None:  # 多因子 regime 驱动（复用已获取的 fused）
            target = self._select_regime_target_weights(symbol, regime_str, abs_trend, fused, active)

            self._apply_emergency_recovery(symbol, now, is_emergency, active)

            # #22: 动态平滑 alpha（按置信度/紧急度）+ per-symbol old 隔离，消除跨币污染
            alpha = self._compute_smoothing_alpha(confidence, is_emergency)
            old = self._strategy_weights_by_symbol.get(symbol) or {}
            if old:
                # r269: 平滑覆盖 target∪old——新策略键从 0 淡入、目标归零/移除的键按 alpha 淡出
                # （旧逻辑只遍历 target：新策略首现直接跳到目标权重、旧键瞬时消失，切换缺过渡）。
                weights = {}
                for k in set(target) | set(old):
                    t_val = target.get(k, 0.0)
                    w = old.get(k, 0.0) * alpha + t_val * (1 - alpha)
                    if k not in target and w < 1e-4:
                        continue  # 已淡出至噪声量级，清理键避免永久残留
                    weights[k] = w
                if not weights:
                    weights = dict(target)
            else:
                weights = dict(target)  # 冷启动无 old：直接采用目标（保持旧行为）

            self._commit_strategy_weights(symbol, now, weights, active)
            # #25: regime 切换落库 order_attempts（confidence/phase 便于事后复盘）
            try:
                from execution.order_attempt_tracker import log_regime_switch
                from analysis.trend_context_provider import get_last_phase
                log_regime_switch(symbol, regime_str, confidence, get_last_phase(symbol),
                                  source=str(fused.get("regime_source") or "unknown"))
            except Exception:
                pass  # 观测不得影响交易
            return self._strategy_weights_by_symbol[symbol]

        # 回退：用调度侧传入的实值 ADX(0~100)/ATR(比例)；_market_snapshots 无生产写入方，不再作兜底
        adx_proxy = _safe_finite(adx, 0.0)
        atr_ratio = _safe_finite(atr, 0.0)

        if adx_proxy <= 0 and atr_ratio <= 0:
            # 无任何 regime 证据 → fail-closed：保持既有激活视图，且必须留痕（禁止静默 no-op）
            logger.info(f"P32: auto hold, no regime evidence for {symbol} (fail-closed, keep previous view)")
            self._rebuild_strategy_active_global()
            return _normalize_weights(weights)

        # 策略切换逻辑
        if adx_proxy > 25:
            # 趋势市场：趋势策略主导
            weights = {"grid": 0.15, "trend": 0.55, "scalping": 0.15, "arbitrage": 0.15}
            logger.info(f"P32: Strategy switch -> TREND mode for {symbol} (ADX={adx_proxy:.1f}, ATR_ratio={atr_ratio:.4f})")
        elif adx_proxy < 20:
            # 震荡市场：网格+剥头皮主导
            if atr_ratio > 0.03:
                # 高波动震荡：剥头皮为主
                weights = {"grid": 0.25, "trend": 0.05, "scalping": 0.55, "arbitrage": 0.15}
                active["trend"] = False
                logger.info(f"P32: Strategy switch -> SCALPING mode for {symbol} (high vol range, ADX={adx_proxy:.1f}, ATR_ratio={atr_ratio:.4f})")
            elif atr_ratio < 0.008:
                # 低波动：仅剥头皮，网格暂停
                weights = {"grid": 0.05, "trend": 0.05, "scalping": 0.75, "arbitrage": 0.15}
                active["grid"] = False
                active["trend"] = False
                logger.info(f"P32: Strategy switch -> SCALPING ONLY for {symbol} (low vol, ADX={adx_proxy:.1f}, ATR_ratio={atr_ratio:.4f})")
            else:
                # 正常震荡：网格为主
                weights = {"grid": 0.50, "trend": 0.10, "scalping": 0.25, "arbitrage": 0.15}
                logger.info(f"P32: Strategy switch -> GRID mode for {symbol} (range, ADX={adx_proxy:.1f}, ATR_ratio={atr_ratio:.4f})")
        else:
            # 过渡状态（ADX 20~25）：保持当前权重，但显式留痕
            logger.info(f"P32: Strategy switch -> HOLD for {symbol} (transition, ADX={adx_proxy:.1f})")

        self._commit_strategy_weights(symbol, now, weights, active)
        return self._strategy_weights_by_symbol[symbol]

    def _extended_switch_enabled(self) -> set:
        """r267: 读取配置中启用的新策略（无 config 时返回空集，保持旧测试/旧行为）。"""
        cfg = getattr(self, "_config", None) or {}
        strategies = cfg.get("strategies", {}) if isinstance(cfg, dict) else {}
        enabled = set()
        for name in EXTENDED_SWITCH_STRATEGIES:
            sec = (strategies.get(name) or {}) if isinstance(strategies, dict) else {}
            flag = sec.get("enabled", False) if isinstance(sec, dict) else False
            if flag is True or str(flag).lower() == "auto":
                enabled.add(name)
        return enabled

    def _seed_extended_strategy_vocab(self) -> None:
        """r269: 配置启用的新策略纳入初始词表（权重 0 / active False，fail-closed），
        冷启动首拍前全局视图与 fail-closed 聚合即可见，不再等首次 per-symbol commit。"""
        try:
            enabled = self._extended_switch_enabled()
        except Exception:
            enabled = set()
        for name in enabled:
            self._strategy_weights.setdefault(name, 0.0)
            self._strategy_active.setdefault(name, False)

    def _apply_regime_hysteresis(self, symbol: str, regime_str: str, is_emergency: bool) -> str:
        # r273: 别名归一化后再比较，避免 trend_up/trend_bullish 被当成两次 regime 切换
        regime_str = canonical_regime(regime_str)
        # AGI-Enh3: Regime 滞后稳定器——新 regime 需持续 3 分钟才确认切换，紧急 regime 绕过
        # r267(#405 修复): 首次见到 symbol 时播种已确认 regime；紧急状态同步确认并清提议，
        # 避免缺键默认值等于比较对象导致防抖永不生效。
        _regime_confirmed = getattr(self, '_regime_confirmed', None)
        if _regime_confirmed is None:
            _regime_confirmed = {}
            if hasattr(self, '_regime_confirmed'):
                self._regime_confirmed = _regime_confirmed
        _regime_proposed = getattr(self, '_regime_proposed', None) or {}
        _regime_proposed_since = getattr(self, '_regime_proposed_since', None) or {}
        if is_emergency:
            _regime_confirmed[symbol] = regime_str
            _regime_proposed.pop(symbol, None)
            _regime_proposed_since.pop(symbol, None)
            return regime_str
        if not is_emergency:
            _hysteresis_sec = getattr(self, '_regime_hysteresis_sec', 180)
            prev_regime = _regime_confirmed.get(symbol)
            if prev_regime is None:
                _regime_confirmed[symbol] = regime_str
                _regime_proposed.pop(symbol, None)
                _regime_proposed_since.pop(symbol, None)
                return regime_str
            if prev_regime in EMERGENCY_REGIMES and regime_str not in EMERGENCY_REGIMES:
                # r268: 离开紧急 regime 立即确认（进入紧急已即时确认；恢复期由 60s 恢复窗口保护），
                # 避免滞回把 emergency 目标权重（grid/trend 停用）再保持 180s。
                _regime_confirmed[symbol] = regime_str
                _regime_proposed.pop(symbol, None)
                _regime_proposed_since.pop(symbol, None)
                if hasattr(self, '_regime_confirmed'):
                    self._regime_confirmed = _regime_confirmed
                if hasattr(self, '_regime_proposed'):
                    self._regime_proposed = _regime_proposed
                    self._regime_proposed_since = _regime_proposed_since
                logger.info(f"AGI-Enh3: Regime emergency exit confirmed for {symbol}: {prev_regime} -> {regime_str}")
                return regime_str
            if regime_str != prev_regime:
                # 新 regime 不同于已确认的——记录提议时间
                if _regime_proposed.get(symbol) != regime_str:
                    _regime_proposed[symbol] = regime_str
                    _regime_proposed_since[symbol] = time.time()
                    if hasattr(self, '_regime_proposed'):
                        self._regime_proposed = _regime_proposed
                        self._regime_proposed_since = _regime_proposed_since
                # 检查是否已持续足够长时间
                proposed_since = _regime_proposed_since.get(symbol, 0)
                if time.time() - proposed_since < _hysteresis_sec:
                    logger.debug(
                        f"AGI-Enh3: Regime hysteresis for {symbol}: proposed={regime_str} "
                        f"confirmed={prev_regime} wait={_hysteresis_sec - (time.time() - proposed_since):.0f}s"
                    )
                    # 使用已确认的 regime 而非新的——保持策略权重稳定
                    regime_str = prev_regime
                else:
                    # 新 regime 已持续足够久——确认切换
                    _regime_confirmed[symbol] = regime_str
                    if hasattr(self, '_regime_confirmed'):
                        self._regime_confirmed = _regime_confirmed
                    logger.info(f"AGI-Enh3: Regime confirmed for {symbol}: {prev_regime} -> {regime_str}")
            else:
                # regime 与已确认的一致——清理提议状态
                _regime_proposed.pop(symbol, None)
                _regime_proposed_since.pop(symbol, None)
                if hasattr(self, '_regime_proposed'):
                    self._regime_proposed = _regime_proposed
                    self._regime_proposed_since = _regime_proposed_since
        return regime_str

    def _select_regime_target_weights(self, symbol: str, regime_str: str, abs_trend: float, fused, active) -> Dict[str, float]:
        regime_str = canonical_regime(regime_str)
        if regime_str in ("extreme_volatility", "funding_crush", "liquidity_crisis"):
            # 极端状态：仅剥头皮快进快出，暂停网格/趋势
            target = {"grid": 0.10, "trend": 0.05, "scalping": 0.70, "arbitrage": 0.15}
            active["grid"] = False
            active["trend"] = False
            # r268: 退出计时统一由 _apply_emergency_recovery(is_emergency=True) 清理，
            # 避免滞回保持 emergency 的周期里每拍 pop 重置 60s 恢复窗口。
            self._log_emergency_switch(symbol, regime_str)  # deep3: CRITICAL 提示人工介入
        elif regime_str in ("breakout", "breakdown", "reversal"):
            # 突破/破位/反转：均值回归（网格/剥头皮）显式停用（对齐 RegimeGate BREAKOUT_REGIMES）
            target = {"grid": 0.10, "trend": 0.55, "scalping": 0.10, "arbitrage": 0.25}
            active["grid"] = False
            active["scalping"] = False
            logger.info(f"P32: Strategy switch -> {regime_str} for {symbol} (grid/scalping off, trend-led)")
        elif abs_trend > 0.35:
            # 强趋势：趋势策略主导
            target = {"grid": 0.15, "trend": 0.55, "scalping": 0.15, "arbitrage": 0.15}
            logger.info(f"P32: Strategy switch -> TREND mode for {symbol} (trend_strength={fused['trend_strength']:.2f})")
        elif abs_trend < 0.1:
            # 纯震荡：网格为主，但加"趋势萌芽 bypass"——若 momentum 或 trend_strength 已在酝酿趋势，
            # 给 trend 提权避免 regime 与信号长期矛盾（生产实据：ARB |trend|=0.00，但 ema_trend 有 15m 信号）。
            momentum = abs(float(fused.get("momentum", 0.0) or 0.0)) if fused else 0.0
            trend_factor = float(fused.get("trend_strength", -1.0) or -1.0) if fused else -1.0
            if momentum > 0.20 or trend_factor > -0.05:
                target = {"grid": 0.40, "trend": 0.25, "scalping": 0.20, "arbitrage": 0.15}
                logger.info(
                    f"P32: GRID-BUZZY for {symbol} ({regime_str}, |trend|={abs_trend:.2f}, "
                    f"momentum={momentum:.2f}, trend_factor={trend_factor:+.2f}) -> trend=0.25"
                )
            else:
                target = {"grid": 0.50, "trend": 0.10, "scalping": 0.25, "arbitrage": 0.15}
                logger.info(f"P32: Strategy switch -> GRID mode for {symbol} ({regime_str}, |trend|={abs_trend:.2f})")
        else:
            # 温和震荡：网格 + 剥头皮均衡
            target = {"grid": 0.40, "trend": 0.10, "scalping": 0.35, "arbitrage": 0.15}
            logger.info(f"P32: Strategy switch -> GRID+SCALP for {symbol} (|trend|={abs_trend:.2f})")
        # r274: 趋势阶段（加速/衰竭）调整目标权重——衰竭趋势降趋势跟随、提均值回归
        phase = str(fused.get("trend_phase") or "") if fused else ""
        if phase:
            apply_trend_phase_to_weights(target, phase, regime_str)
        # r267: 新策略（ema_trend/oscillation_harvest/donchian_breakout）纳入目标权重/激活位
        enabled_ext = self._extended_switch_enabled()
        if enabled_ext:
            # r268: 传入 momentum/trend_strength，与 legacy GRID-BUZZY 同口径做趋势萌芽 bypass
            momentum = abs(float(fused.get("momentum", 0.0) or 0.0)) if fused else 0.0
            trend_factor = float(fused.get("trend_strength", -1.0) or -1.0) if fused else -1.0
            ext = extended_target_weights(
                regime_str, abs_trend, enabled_ext,
                momentum=momentum, trend_factor=trend_factor, trend_phase=phase,
            )
            target.update({k: v for k, v in ext["weights"].items() if v > 0})
            active.update(ext["active"])
        # r275: 闭环——regime×策略历史表现反馈应用到 P32 目标权重（与控制器/聚焦同口径）
        return self._apply_regime_performance_to_target(symbol, regime_str, target)

    def _apply_regime_performance_to_target(self, symbol: str, regime_str: str,
                                            target: Dict[str, float]) -> Dict[str, float]:
        """r275: scale P32 target weights by regime-conditional performance multiplier."""
        try:
            canon = canonical_regime(regime_str)
            if not isinstance(target, dict) or not target:
                return target
            if canon in ("", "unknown") or canon in EMERGENCY_REGIMES:
                return target
            cfg = (getattr(self, "_config", None) or {}).get("adaptive_strategy", {}) or {}
            stats = resolve_feedback_stats(getattr(self, "_regime_performance_provider", None), cfg)
            if not stats:
                return target
            adjusted = apply_feedback_to_weights(target, stats, canon)
            changed = {s: round(adjusted.get(s, 0.0) / target[s], 4)
                       for s in target if target[s] and adjusted.get(s) != target[s]}
            if changed:
                logger.debug(f"r275 P32 feedback applied {symbol} {canon}: {changed}")
            return adjusted
        except Exception:
            return target

    def _commit_strategy_weights(self, symbol: str, now, weights, active) -> None:
        active["spot_grid"] = bool(active.get("grid", False))  # #391 A案：镜像 grid 判定，硬开的 spot_grid 自此有仲裁通道
        self._strategy_weights = _normalize_weights(weights)
        self._strategy_active = active
        self._last_strategy_switch = now
        # P2-fix-2026-10-12-deep: per-symbol 状态隔离 + 聚合全局视图
        self._strategy_weights_by_symbol[symbol] = _normalize_weights(weights)
        self._strategy_active_by_symbol[symbol] = dict(active)
        self._last_strategy_switch_by_symbol[symbol] = now
        self._rebuild_strategy_active_global()

    def _rebuild_strategy_active_global(self) -> None:
        """聚合 per-symbol 到全局视图（任一 symbol 启用即 True；无数据 fail-closed False；per-symbol 开单由 audit_signal 把关）。"""
        if not self._strategy_active_by_symbol:
            # 无 per-symbol 数据时保持初值全 False（fail-closed）
            for k in self._strategy_active:
                self._strategy_active[k] = False
            return
        for s in self._strategy_active:
            self._strategy_active[s] = any(
                active.get(s, False)
                for active in self._strategy_active_by_symbol.values()
            )
        # 全局权重取所有启用 symbol 的均值（粗略聚合，仅用于监控/日志）
        if self._strategy_weights_by_symbol:
            keys = set(self._strategy_weights.keys())
            for sw in self._strategy_weights_by_symbol.values():
                keys.update(sw.keys())
            n = len(self._strategy_weights_by_symbol)
            for k in keys:
                total = sum(sw.get(k, 0.0) for sw in self._strategy_weights_by_symbol.values())
                self._strategy_weights[k] = total / n if n > 0 else 0.0
            self._strategy_weights = _normalize_weights(self._strategy_weights)

    def is_spot_grid_regime_blocked(self, symbol: str = None) -> bool:
        """#391 A案谓词：现货网格在**当前 regime 读数**下是否应停手（数据源更正见 §16.8／#405）。

        尺子＝agent 已注入的 `MarketRegimeEngine`，回退链：币种级读数须 `symbol_specific and not data_stale`
        才算该币的证据；现货对无读数时先查同名 `-SWAP` 孪生（#410／#406，只加拦截），仍无才退全局；
        词表与归一化取自同模块 `BREAKOUT_REGIMES`／`REGIME_ALIASES`＝一把尺。**有意不读 `_regime_confirmed`**：
        r267 已修复 #405 的滞后播种，但该 dict 仍带 180s 确认延迟，本闸按引擎即时读数拦截（只加拦截）；
        任何一环异常一律 False＝改动前行为。
        """
        try:
            from services.regime_gate import BREAKOUT_REGIMES, REGIME_ALIASES
            engine = getattr(self, "_regime_engine", None)
            if engine is None:
                return False
            info = {}
            if symbol:
                try:
                    cand = engine.get_symbol_regime(symbol) or {}
                    info = cand if cand.get("symbol_specific") and not cand.get("data_stale") else {}
                except Exception as e:
                    logger.debug(f"is_spot_grid_regime_blocked({symbol}): per-symbol read failed: {e}")
            info = info or twin_breakout_evidence(engine, symbol, BREAKOUT_REGIMES, REGIME_ALIASES)  # #410：只加拦截（纯收紧）
            info = info or engine.get_regime() or {}   # 币种级不可用（未跟踪/陈旧）⇒ 退全局，与 RegimeGate 同向
            if info.get("data_stale"):
                return False                           # 陈旧读数不算证据：与币种级同一口径，宁可退回改动前行为
            raw = str(info.get("regime") or "").strip().lower()
            return REGIME_ALIASES.get(raw, raw) in BREAKOUT_REGIMES
        except Exception as e:  # 词表/尺子任何一环失败都不得影响交易面
            logger.debug(f"is_spot_grid_regime_blocked: regime ruler unavailable: {e}")
            return False

    def get_active_strategies(self) -> Dict[str, bool]:
        """获取当前活跃策略（全局聚合视图）"""
        return dict(self._strategy_active)

    def get_active_strategies_for_symbol(self, symbol: str) -> Dict[str, bool]:
        """per-symbol 策略激活视图；symbol 未刷新（无 regime 证据）时 fail-closed，不回退全局聚合。

        回退全局会让未取证 symbol 继承其他 symbol 的激活结果（分配侧判开/策略侧判关分裂）。
        """
        per_symbol = self._strategy_active_by_symbol.get(symbol)
        if per_symbol is None:
            return {k: False for k in self._strategy_active}
        return dict(per_symbol)

    def get_strategy_weights(self) -> Dict[str, float]:
        """获取当前策略权重（归一化，JSON 安全）。"""
        return _normalize_weights(dict(self._strategy_weights))

    def refresh_strategy_weights(self, symbol: str, atr: float = 0, adx: float = 0) -> Dict[str, float]:
        """供调度器周期性调用，驱动策略切换引擎（优先融合真实多因子 regime）。"""
        return self._select_active_strategies(symbol, atr=atr, adx=adx)

    def get_trend_strength(self, symbol: str) -> float:
        """获取趋势强度（卫生层-2: 过期快照不参与，返回 0.0 防止陈旧数据污染）"""
        snapshots = self._market_snapshots.get(symbol)
        if not snapshots:
            return 0.0
        latest = snapshots[-1]
        ttl = getattr(self, "_snapshot_ttl_sec", 300)
        age_sec = (datetime.now() - latest.timestamp).total_seconds()
        if age_sec > ttl:
            logger.debug(
                f"Hygiene-2: get_trend_strength({symbol}) rejected — "
                f"snapshot age={age_sec:.0f}s > ttl={ttl:.0f}s"
            )
            return 0.0
        return latest.trend_strength

    # ========== 分层协调 ==========

    def coordinate_strategies(
        self, active_signals: List[Dict]
    ) -> List[AgentDecision]:
        """协调多个策略的信号，避免冲突"""
        decisions = []

        # 按symbol分组
        by_symbol: Dict[str, List[Dict]] = {}
        for signal in active_signals:
            symbol = signal.get("symbol", "")
            if symbol not in by_symbol:
                by_symbol[symbol] = []
            by_symbol[symbol].append(signal)

        for symbol, signals in by_symbol.items():
            if len(signals) <= 1:
                continue

            # 检查是否有冲突方向
            directions = set(s.get("direction", "") for s in signals)
            if len(directions) > 1:
                # 同一symbol有冲突信号，按优先级选
                {s.get("strategy_name", ""): s.get("priority", 0) for s in signals}
                best = max(signals, key=lambda s: s.get("priority", 0))

                for s in signals:
                    if s != best:
                        decisions.append(AgentDecision(
                            decision_id=f"coord_{int(time.time()*1000)}_{symbol}",
                            timestamp=datetime.now(),
                            level=DecisionLevel.SYMBOL,
                            action="reject",
                            reason=f"方向冲突：{best['strategy_name']}优先",
                            confidence=0.9,
                            source="coordination",
                        ))

        return decisions
