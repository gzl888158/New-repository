"""统一调参账本桥接：把 StrategyOptimizer 的参数优化收编进 AdaptiveTuningClosedLoop。

此前缺口：optimizer 直接改 config 并热重载，绕过统一账本——不遵守冷却期、
不登记实验、不回滚（仅依赖独立的 30 分钟 ParameterRollbackGuard），
与 auto_tune / signal_relaxation / execution_quality 三路调参互相不可见，
同一策略可能被两个来源同时调整而互相覆盖。

收编规则：
1. 冷却仲裁：控制器冷却期内或存在观察中实验 → 跳过本次 optimizer 调整；
2. 统一登记：实际生效的每个参数登记 _record_tuning(reason="optimizer:...")，
   进入统一观察窗（≥8 笔新平仓或 6h），胜率恶化自动回滚 + 6h 冷却；
3. 防震荡冻结：同一 (strategy, param) 在账本中被回滚 ≥2 次 → 冻结该参数，
   不再参与 optimizer 自动调整（人工修改 config 不受影响）。
"""
from typing import Any, Dict, Optional, Tuple

from loguru import logger

# 同一参数被回滚达到该次数后冻结，防止 optimizer 反复试探同一方向
FREEZE_AFTER_ROLLBACKS = 2


class OptimizerLedgerBridgeMixin:
    """StrategyOptimizer 与统一调参账本的桥接（MRO 覆写 _apply_strategy_changes）。"""

    def set_tuning_controller(self, controller) -> None:
        """注入自适应控制器（统一账本宿主）；未注入时行为与旧版一致（透传）。"""
        self._tuning_controller = controller

    def _ledger(self):
        return getattr(self, "_tuning_controller", None)

    def _ledger_param_frozen(self, strategy: str, param: str) -> bool:
        """该参数是否因反复回滚被冻结（仅统计非审计条目的回滚）。"""
        controller = self._ledger()
        if controller is None or not hasattr(controller, "_tuning_ledger_state"):
            return False
        try:
            rolled = sum(
                1
                for e in controller._tuning_ledger_state()
                if e.get("strategy") == strategy
                and e.get("param") == param
                and e.get("status") == "rolled_back"
                and e.get("source") != "execution_quality"
            )
        except Exception:
            return False
        return rolled >= FREEZE_AFTER_ROLLBACKS

    def _ledger_gate(self, strategy: str, changes: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, str]]:
        """返回 (允许的调整, 被拦截原因)。控制器缺失时全部放行。"""
        controller = self._ledger()
        if controller is None:
            return dict(changes), {}
        blocked: Dict[str, str] = {}
        if hasattr(controller, "_should_skip_tuning"):
            try:
                if controller._should_skip_tuning(strategy):
                    return {}, {k: "cooldown_or_observing" for k in changes}
            except Exception:
                pass
        allowed: Dict[str, Any] = {}
        for key, value in changes.items():
            if self._ledger_param_frozen(strategy, key):
                blocked[key] = "frozen_after_repeated_rollbacks"
            else:
                allowed[key] = value
        return allowed, blocked

    def _ledger_capture_old(self, strategy: str, changes: Dict[str, Any]) -> Dict[str, Any]:
        strategies_cfg = (self.config.get("strategies") or {}).get(strategy) or {}
        return {k: strategies_cfg.get(k) for k in changes}

    def _ledger_register_applied(
        self, strategy: str, old_values: Dict[str, Any], new_values: Dict[str, Any]
    ) -> None:
        """只对实际发生变化的策略参数登记实验；trading/分档全局键不入账。"""
        controller = self._ledger()
        if controller is None or not hasattr(controller, "_record_tuning"):
            return
        strategies_cfg = (self.config.get("strategies") or {}).get(strategy) or {}
        applied = {
            k: strategies_cfg.get(k)
            for k in new_values
            if k in strategies_cfg and strategies_cfg.get(k) != old_values.get(k)
        }
        if not applied:
            return
        try:
            perf = controller._analyze_strategy_performance(days=3).get(strategy, {})
        except Exception:
            perf = {}
        for key, new_val in applied.items():
            try:
                controller._record_tuning(
                    strategy, key, old_values.get(key), new_val, perf,
                    "optimizer:auto_optimize",
                )
            except Exception as e:
                logger.debug(f"[LEDGER-BRIDGE] record failed {strategy}.{key}: {e}")
        logger.info(
            f"[LEDGER-BRIDGE] registered {len(applied)} optimizer changes "
            f"for {strategy}: {sorted(applied)}"
        )

    async def _apply_strategy_changes(self, strategy: str, changes: Dict[str, Any]):
        """账本门禁 + 旧值捕获 + 统一登记（包裹原实现，零侵入）。"""
        allowed, blocked = self._ledger_gate(strategy, changes)
        for key, reason in blocked.items():
            logger.info(
                f"[LEDGER-BRIDGE] skip {strategy}.{key} "
                f"(value={changes.get(key)}, reason={reason})"
            )
        if not allowed:
            return
        old_values = self._ledger_capture_old(strategy, allowed)
        await self._apply_strategy_changes_impl(strategy, allowed)
        self._ledger_register_applied(strategy, old_values, allowed)
