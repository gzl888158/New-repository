"""AGI 守卫配置的 pydantic schema（P2-1：替代 _config_init.py 两处手写装配）。

语义与 utils.helpers.safe_float 严格对齐：
- LenientFloat/LenientInt：None/NaN/Inf/非法值回退字段默认值（PydanticUseDefault）
- LenientBool：保留 Python 真值语义（字符串 "false" 仍为 True，与 bool() 一致）
- 组值为 falsy 时按空 dict 处理（复刻原 `cfg.get(key) or {}`）
钳制与兄弟默认值回退按原始代码行号排序，在顶层组的 after-validator 中执行；
apply_to 将校验结果平铺回编排器的 `_` 前缀属性。
"""

import os
from typing import Annotated, Any, Optional

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)
from pydantic_core import PydanticUseDefault

def _lenient_float(v: Any) -> float:
    """safe_float 语义：None/NaN/Inf/非法值回退默认值。"""
    if v is None:
        raise PydanticUseDefault()
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise PydanticUseDefault()
    if f != f or f in (float("inf"), float("-inf")):
        raise PydanticUseDefault()
    return f

def _lenient_int(v: Any) -> int:
    """int(safe_float(...)) 语义：先 lenient float 再截断取整。"""
    return int(_lenient_float(v))

def _lenient_bool(v: Any) -> bool:
    """保留 Python 真值语义（与原 bool(cfg.get(...)) 一致）。"""
    return bool(v)

def _falsy_dict(v: Any) -> Any:
    """复刻 `cfg.get(key) or {}`：falsy 组值按空 dict 处理。"""
    return v if v else {}

LenientFloat = Annotated[float, BeforeValidator(_lenient_float)]
LenientInt = Annotated[int, BeforeValidator(_lenient_int)]
LenientBool = Annotated[bool, BeforeValidator(_lenient_bool)]
LenientFloatOpt = Annotated[Optional[float], BeforeValidator(_lenient_float)]
LenientIntOpt = Annotated[Optional[int], BeforeValidator(_lenient_int)]

def _falsy_lineage_path(v: Any) -> Any:
    """复刻 `cfg.get("path") or os.path.join("data", "agi_decision_lineage.json")`。"""
    return v if v else os.path.join("data", "agi_decision_lineage.json")


class _GroupBase(BaseModel):
    """所有配置组模型的基类：忽略未知键，支持平铺写回。"""

    model_config = ConfigDict(extra="ignore")

    def apply_to(self, obj: Any) -> None:
        """把校验后的配置平铺写入 obj 的 `_` 前缀属性（嵌套组递归）。"""
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, _GroupBase):
                value.apply_to(obj)
            else:
                setattr(obj, "_" + name, value)


class OffensiveAllocationRecoveryOffenseGearsEmergencyResumeCfg(_GroupBase):
    """offensive_allocation/recovery_offense_gears/emergency_resume 配置子组。"""

    recovery_gear_emergency_threshold: LenientFloat = Field(0.5, alias="multiplier_threshold")
    recovery_gear_emergency_scale: LenientFloat = Field(0.2, alias="boost_scale")


class OffensiveAllocationRecoveryOffenseGearsRecoveryRampCfg(_GroupBase):
    """offensive_allocation/recovery_offense_gears/recovery_ramp 配置子组。"""

    recovery_gear_ramp_threshold: LenientFloat = Field(0.7, alias="multiplier_threshold")
    recovery_gear_ramp_scale: LenientFloat = Field(0.6, alias="boost_scale")


class OffensiveAllocationRecoveryOffenseGearsCfg(_GroupBase):
    """offensive_allocation/recovery_offense_gears 配置子组。"""

    emergency_resume: Annotated[OffensiveAllocationRecoveryOffenseGearsEmergencyResumeCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=OffensiveAllocationRecoveryOffenseGearsEmergencyResumeCfg)
    recovery_ramp: Annotated[OffensiveAllocationRecoveryOffenseGearsRecoveryRampCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=OffensiveAllocationRecoveryOffenseGearsRecoveryRampCfg)
    recovery_gear_full_threshold: LenientFloat = Field(0.9, alias="full_threshold")


class OffensiveAllocationProfitTakeCfg(_GroupBase):
    """offensive_allocation/profit_take 配置子组。"""

    offensive_profit_take_enabled: LenientBool = Field(False, alias="enabled")
    offensive_profit_take_pnl_threshold: LenientFloat = Field(5.0, alias="pnl_threshold")
    offensive_profit_take_revert_step: LenientFloatOpt = Field(None, alias="revert_step")
    offensive_profit_take_revert_max_mult: LenientFloat = Field(1.0, alias="revert_max_multiplier")
    offensive_profit_take_cooldown_cycles: LenientInt = Field(0, alias="cooldown_cycles")


class OffensiveAllocationStopLossCfg(_GroupBase):
    """offensive_allocation/stop_loss 配置子组。"""

    offensive_stop_loss_enabled: LenientBool = Field(False, alias="enabled")
    offensive_stop_loss_pnl_threshold: LenientFloat = Field(5.0, alias="pnl_threshold")
    offensive_stop_loss_revert_step: LenientFloatOpt = Field(None, alias="revert_step")
    offensive_stop_loss_revert_max_mult: LenientFloat = Field(1.0, alias="revert_max_multiplier")
    offensive_stop_loss_cooldown_cycles: LenientInt = Field(10, alias="cooldown_cycles")


class OffensiveAllocationOffenseQualityScoreCfg(_GroupBase):
    """offensive_allocation/offense_quality_score 配置子组。"""

    offensive_min_quality_score: LenientFloat = Field(0.0, alias="min_quality_score")
    offensive_quality_to_boost: LenientBool = Field(False, alias="quality_to_boost")
    offensive_quality_min_mult: LenientFloat = Field(0.5, alias="quality_min_multiplier")
    offensive_quality_max_mult: LenientFloat = Field(1.5, alias="quality_max_multiplier")
    offensive_quality_w_health: LenientFloat = Field(0.4, alias="weight_health")
    offensive_quality_w_win_rate: LenientFloat = Field(0.2, alias="weight_win_rate")
    offensive_quality_w_sharpe: LenientFloat = Field(0.2, alias="weight_sharpe")
    offensive_quality_w_capital: LenientFloat = Field(0.2, alias="weight_capital_return")
    offensive_quality_sharpe_scale: LenientFloat = Field(2.0, alias="sharpe_scale")
    offensive_quality_capital_scale: LenientFloat = Field(10.0, alias="capital_return_scale")


class ProfitTakeCfg(_GroupBase):
    """账户级收益检测自动平仓（profit_take）"""

    profit_take_enabled: LenientBool = Field(False, alias="enabled")
    profit_take_activation_pct: LenientFloat = Field(0.03, alias="activation_pct")
    profit_take_max_pct: LenientFloat = Field(0.10, alias="max_pct")
    profit_take_max_close_ratio: LenientFloat = Field(0.5, alias="max_close_ratio")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ProfitTakeCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.profit_take_activation_pct = max(self.profit_take_activation_pct, 0.005)
        self.profit_take_max_pct = max(self.profit_take_max_pct, self.profit_take_activation_pct)
        self.profit_take_max_close_ratio = max(0.05, min(0.9, self.profit_take_max_close_ratio))
        return self


class RiskResponseCfg(_GroupBase):
    """主动风控响应（risk_response）"""

    risk_response_enabled: LenientBool = Field(False, alias="enabled")
    risk_response_reduce_target: LenientFloat = Field(0.0, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "RiskResponseCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.risk_response_reduce_target = max(0.0, min(1.0, self.risk_response_reduce_target))
        return self


class RegimeAdaptiveCfg(_GroupBase):
    """市场状态自适应（regime_adaptive）"""

    regime_adaptive_enabled: LenientBool = Field(False, alias="enabled")
    trend_profit_take_mult: LenientFloat = Field(1.3, alias="trend_multiplier")
    range_profit_take_mult: LenientFloat = Field(0.8, alias="range_multiplier")


class LearningCfg(_GroupBase):
    """跨周期学习记忆（learning）"""

    learning_enabled: LenientBool = Field(False, alias="enabled")
    learning_memory_size: LenientInt = Field(10, alias="memory_size")
    learning_max_adjust_pct: LenientFloat = Field(0.4, alias="max_adjust_pct")
    learning_memory_decay_alpha: LenientFloat = Field(1.0, alias="memory_decay_alpha")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "LearningCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.learning_memory_size = max(3, min(50, self.learning_memory_size))
        self.learning_max_adjust_pct = max(0.0, min(0.6, self.learning_max_adjust_pct))
        self.learning_memory_decay_alpha = max(0.5, min(1.0, self.learning_memory_decay_alpha))
        return self


class GoalPlanningCfg(_GroupBase):
    """目标导向规划（goal_planning）"""

    goal_planning_enabled: LenientBool = Field(False, alias="enabled")
    goal_daily_target_pct: LenientFloat = Field(0.02, alias="daily_target_return_pct")
    goal_max_drawdown_pct: LenientFloat = Field(0.08, alias="max_drawdown_pct")
    goal_near_drawdown_ratio: LenientFloat = Field(0.8, alias="near_drawdown_ratio")
    goal_reached_reduce_target: LenientFloat = Field(0.3, alias="goal_reached_reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "GoalPlanningCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.goal_reached_reduce_target = max(0.0, min(1.0, self.goal_reached_reduce_target))
        return self


class ParamAdaptationCfg(_GroupBase):
    """策略参数自适应（param_adaptation）"""

    param_adaptation_enabled: LenientBool = Field(False, alias="enabled")
    param_health_f_leverage: LenientFloat = Field(1.0, alias="health_f_leverage")
    param_declining_leverage: LenientFloat = Field(2.0, alias="declining_leverage")
    param_adapt_min_interval_cycles: LenientInt = Field(3, alias="min_interval_cycles")
    param_restore_enabled: LenientBool = Field(False, alias="restore_enabled")
    param_restore_leverage: LenientFloat = Field(3.0, alias="restore_leverage")
    param_restore_leverage_b: LenientFloat = Field(2.0, alias="restore_leverage_b")
    param_restore_min_interval_cycles: LenientInt = Field(5, alias="restore_min_interval_cycles")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ParamAdaptationCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.param_adapt_min_interval_cycles = max(0, min(100, self.param_adapt_min_interval_cycles))
        self.param_restore_leverage = max(0.0, self.param_restore_leverage)
        self.param_restore_leverage_b = max(0.0, self.param_restore_leverage_b)
        self.param_restore_min_interval_cycles = max(0, min(100, self.param_restore_min_interval_cycles))
        return self


class SymbolParamGuardCfg(_GroupBase):
    """逐币种精细杠杆守卫（symbol_param_guard）"""

    symbol_param_guard_enabled: LenientBool = Field(False, alias="enabled")
    symbol_loss_threshold: LenientFloat = Field(5.0, alias="loss_threshold")
    symbol_reduce_leverage_step: LenientFloat = Field(1.0, alias="reduce_leverage_step")
    symbol_min_leverage: LenientFloat = Field(1.0, alias="min_leverage")
    symbol_cooldown_cycles: LenientInt = Field(5, alias="cooldown_cycles")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "SymbolParamGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.symbol_loss_threshold = max(0.0, self.symbol_loss_threshold)
        self.symbol_reduce_leverage_step = max(0.0, self.symbol_reduce_leverage_step)
        self.symbol_min_leverage = max(0.0, self.symbol_min_leverage)
        self.symbol_cooldown_cycles = max(0, self.symbol_cooldown_cycles)
        return self


class SpotHoldGuardCfg(_GroupBase):
    """现货持有守卫（spot_hold_guard）"""

    spot_hold_guard_enabled: LenientBool = Field(False, alias="enabled")
    spot_max_currencies: LenientInt = Field(3, alias="max_spot_currencies")
    spot_profit_take_pct: LenientFloat = Field(0.02, alias="profit_take_pct")
    spot_loss_take_pct: LenientFloat = Field(0.02, alias="loss_take_pct")
    spot_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "SpotHoldGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.spot_max_currencies = max(1, self.spot_max_currencies)
        self.spot_profit_take_pct = max(0.0, self.spot_profit_take_pct)
        self.spot_loss_take_pct = max(0.0, self.spot_loss_take_pct)
        self.spot_reduce_target = max(0.0, min(1.0, self.spot_reduce_target))
        return self


class HourlyPnlGuardCfg(_GroupBase):
    """每小时盈利效率守卫（hourly_pnl_guard）"""

    hourly_pnl_guard_enabled: LenientBool = Field(False, alias="enabled")
    hourly_min_active_hours: LenientFloat = Field(24.0, alias="min_active_hours")
    hourly_min_trades: LenientInt = Field(3, alias="min_trades")
    hourly_loss_threshold: LenientFloat = Field(0.5, alias="hourly_loss_threshold")
    hourly_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "HourlyPnlGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.hourly_min_active_hours = max(0.0, self.hourly_min_active_hours)
        self.hourly_min_trades = max(1, self.hourly_min_trades)
        self.hourly_loss_threshold = max(0.0, self.hourly_loss_threshold)
        self.hourly_reduce_target = max(0.0, min(1.0, self.hourly_reduce_target))
        return self


class TradeFrequencyGuardCfg(_GroupBase):
    """交易频率守卫（trade_frequency_guard）"""

    trade_frequency_enabled: LenientBool = Field(False, alias="enabled")
    trade_frequency_min_active_hours: LenientFloat = Field(24.0, alias="min_active_hours")
    trade_frequency_min_trades: LenientInt = Field(10, alias="min_trades")
    trade_frequency_threshold: LenientFloat = Field(2.0, alias="frequency_threshold")
    trade_frequency_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "TradeFrequencyGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.trade_frequency_min_active_hours = max(0.0, self.trade_frequency_min_active_hours)
        self.trade_frequency_min_trades = max(1, self.trade_frequency_min_trades)
        self.trade_frequency_threshold = max(0.0, self.trade_frequency_threshold)
        self.trade_frequency_reduce_target = max(0.0, min(1.0, self.trade_frequency_reduce_target))
        return self


class RiskAdjustedContributionGuardCfg(_GroupBase):
    """风险调整后贡献守卫（risk_adjusted_contribution_guard）"""

    risk_adjusted_contribution_enabled: LenientBool = Field(False, alias="enabled")
    risk_adjusted_contribution_min_trades: LenientInt = Field(10, alias="min_trades")
    risk_adjusted_contribution_min_ratio: LenientFloat = Field(1.0, alias="min_risk_adjusted_ratio")
    risk_adjusted_contribution_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "RiskAdjustedContributionGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.risk_adjusted_contribution_min_trades = max(1, self.risk_adjusted_contribution_min_trades)
        self.risk_adjusted_contribution_min_ratio = max(0.0, self.risk_adjusted_contribution_min_ratio)
        self.risk_adjusted_contribution_leverage = max(0.0, self.risk_adjusted_contribution_leverage)
        return self


class SharpeRatioGuardCfg(_GroupBase):
    """夏普比率绝对阈值守卫（sharpe_ratio_guard）"""

    sharpe_ratio_enabled: LenientBool = Field(False, alias="enabled")
    sharpe_ratio_min_trades: LenientInt = Field(10, alias="min_trades")
    sharpe_ratio_min_ratio: LenientFloat = Field(0.0, alias="min_sharpe_ratio")
    sharpe_ratio_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "SharpeRatioGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.sharpe_ratio_min_trades = max(1, self.sharpe_ratio_min_trades)
        self.sharpe_ratio_leverage = max(0.0, self.sharpe_ratio_leverage)
        return self


class StrategyStalenessGuardCfg(_GroupBase):
    """策略休眠资金回收守卫（strategy_staleness_guard）"""

    strategy_staleness_enabled: LenientBool = Field(False, alias="enabled")
    strategy_staleness_reclaim_idle_hours: LenientFloat = Field(48.0, alias="reclaim_idle_hours")
    strategy_staleness_min_trades: LenientInt = Field(5, alias="min_trades")
    strategy_staleness_reclaim_target: LenientFloat = Field(0.05, alias="reclaim_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "StrategyStalenessGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.strategy_staleness_reclaim_idle_hours = max(0.0, self.strategy_staleness_reclaim_idle_hours)
        self.strategy_staleness_min_trades = max(1, self.strategy_staleness_min_trades)
        self.strategy_staleness_reclaim_target = max(0.0, min(1.0, self.strategy_staleness_reclaim_target))
        return self


class HealthCrashGuardCfg(_GroupBase):
    """健康度骤降守卫（health_crash_guard）"""

    health_crash_enabled: LenientBool = Field(False, alias="enabled")
    health_crash_threshold: LenientFloat = Field(20.0, alias="crash_threshold")
    health_crash_min_trades: LenientInt = Field(10, alias="min_trades")
    health_crash_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "HealthCrashGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.health_crash_threshold = max(0.0, self.health_crash_threshold)
        self.health_crash_min_trades = max(1, self.health_crash_min_trades)
        self.health_crash_leverage = max(0.0, self.health_crash_leverage)
        return self


class DecisionOscillationGuardCfg(_GroupBase):
    """决策震荡抑制（decision_oscillation_guard）"""

    oscillation_enabled: LenientBool = Field(False, alias="enabled")
    oscillation_cooldown_cycles: LenientInt = Field(3, alias="cooldown_cycles")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "DecisionOscillationGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.oscillation_cooldown_cycles = max(0, self.oscillation_cooldown_cycles)
        return self


class NetExposureGuardCfg(_GroupBase):
    """组合多空净敞口监控（net_exposure_guard）"""

    net_exposure_enabled: LenientBool = Field(False, alias="enabled")
    net_exposure_imbalance_threshold: LenientFloat = Field(0.6, alias="imbalance_ratio_threshold")
    net_exposure_min_gross: LenientFloat = Field(1.0, alias="min_gross_exposure")
    net_exposure_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "NetExposureGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.net_exposure_imbalance_threshold = max(0.0, min(1.0, self.net_exposure_imbalance_threshold))
        self.net_exposure_min_gross = max(0.0, self.net_exposure_min_gross)
        self.net_exposure_reduce_target = max(0.0, min(1.0, self.net_exposure_reduce_target))
        return self


class AccountLeverageGuardCfg(_GroupBase):
    """账户级杠杆守卫（account_leverage_guard）"""

    account_leverage_enabled: LenientBool = Field(False, alias="enabled")
    account_leverage_soft_ratio: LenientFloat = Field(0.8, alias="soft_threshold_ratio")
    account_leverage_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "AccountLeverageGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.account_leverage_soft_ratio = max(0.0, min(1.0, self.account_leverage_soft_ratio))
        self.account_leverage_reduce_target = max(0.0, min(1.0, self.account_leverage_reduce_target))
        return self


class PendingMarginGuardCfg(_GroupBase):
    """挂单保证金守卫（pending_margin_guard）"""

    pending_margin_enabled: LenientBool = Field(False, alias="enabled")
    pending_margin_ratio_threshold: LenientFloat = Field(0.15, alias="ratio_threshold")
    pending_margin_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PendingMarginGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.pending_margin_ratio_threshold = max(0.0, min(1.0, self.pending_margin_ratio_threshold))
        self.pending_margin_reduce_target = max(0.0, min(1.0, self.pending_margin_reduce_target))
        return self


class ConfidenceAdaptationCfg(_GroupBase):
    """决策置信度自适应（confidence_adaptation）"""

    confidence_adaptation_enabled: LenientBool = Field(False, alias="enabled")
    confidence_adapt_span: LenientFloat = Field(0.15, alias="adapt_span")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ConfidenceAdaptationCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.confidence_adapt_span = max(0.0, min(1.0, self.confidence_adapt_span))
        return self


class CostBudgetAdaptationCfg(_GroupBase):
    """成本预算自适应（cost_budget_adaptation）"""

    cost_budget_adaptation_enabled: LenientBool = Field(False, alias="enabled")
    cost_budget_adapt_span: LenientFloat = Field(0.15, alias="adapt_span")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "CostBudgetAdaptationCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.cost_budget_adapt_span = max(0.0, min(1.0, self.cost_budget_adapt_span))
        return self


class VolatilityBudgetGuardCfg(_GroupBase):
    """组合波动率预算守卫（volatility_budget_guard）"""

    volatility_budget_enabled: LenientBool = Field(False, alias="enabled")
    volatility_budget: LenientFloat = Field(50.0, alias="volatility_budget")
    volatility_budget_min_trades: LenientInt = Field(10, alias="min_trades")
    volatility_budget_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "VolatilityBudgetGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.volatility_budget = max(0.0, self.volatility_budget)
        self.volatility_budget_min_trades = max(1, self.volatility_budget_min_trades)
        self.volatility_budget_leverage = max(0.0, self.volatility_budget_leverage)
        return self


class DecisionQualityGuardCfg(_GroupBase):
    """决策记忆质量评估（decision_quality_guard）"""

    decision_quality_enabled: LenientBool = Field(False, alias="enabled")
    decision_quality_threshold: LenientFloat = Field(0.4, alias="quality_threshold")
    decision_quality_min_samples: LenientInt = Field(3, alias="min_samples")
    decision_quality_recovery_cycles: LenientInt = Field(8, alias="recovery_after_cycles")
    decision_quality_recovery_scale: LenientFloat = Field(0.5, alias="recovery_boost_scale")
    decision_quality_regime_conditioned: LenientBool = Field(False, alias="regime_conditioned")
    decision_quality_use_cycle_pnl: LenientBool = Field(True, alias="use_cycle_pnl_delta")
    decision_quality_ignore_zero_pnl: LenientBool = Field(True, alias="ignore_zero_cycle_pnl")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "DecisionQualityGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.decision_quality_threshold = max(0.0, min(1.0, self.decision_quality_threshold))
        self.decision_quality_min_samples = max(2, self.decision_quality_min_samples)
        self.decision_quality_recovery_cycles = max(1, self.decision_quality_recovery_cycles)
        self.decision_quality_recovery_scale = max(0.0, min(1.0, self.decision_quality_recovery_scale))
        return self


class PortfolioStressGuardCfg(_GroupBase):
    """组合压力测试守卫（portfolio_stress_guard）"""

    stress_guard_enabled: LenientBool = Field(False, alias="enabled")
    stress_scenario_pct: LenientFloat = Field(0.20, alias="stress_scenario_pct")
    stress_loss_budget: LenientFloat = Field(0.50, alias="stress_loss_budget")
    stress_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")
    stress_severe_scenario_pct: LenientFloat = Field(0.40, alias="severe_scenario_pct")
    stress_severe_loss_budget: LenientFloat = Field(0.80, alias="severe_loss_budget")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PortfolioStressGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.stress_scenario_pct = max(0.0, min(1.0, self.stress_scenario_pct))
        self.stress_loss_budget = max(0.0, min(1.0, self.stress_loss_budget))
        self.stress_reduce_target = max(0.0, min(1.0, self.stress_reduce_target))
        self.stress_severe_scenario_pct = max(0.0, min(1.0, self.stress_severe_scenario_pct))
        self.stress_severe_loss_budget = max(0.0, min(1.0, self.stress_severe_loss_budget))
        return self


class DecisionLineageCfg(_GroupBase):
    """决策溯源与可观测性（decision_lineage）"""

    lineage_enabled: LenientBool = Field(False, alias="enabled")
    lineage_max_entries: LenientInt = Field(400, alias="max_entries")
    lineage_path: Annotated[str, BeforeValidator(_falsy_lineage_path)] = Field(
        default=os.path.join("data", "agi_decision_lineage.json"), alias="path")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "DecisionLineageCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.lineage_max_entries = max(10, min(2000, self.lineage_max_entries))
        return self


class OffensiveAllocationCfg(_GroupBase):
    """自主进攻性资金分配（offensive_allocation）"""

    offensive_enabled: LenientBool = Field(False, alias="enabled")
    offensive_min_regime_strength: LenientFloat = Field(0.6, alias="min_regime_strength")
    offensive_max_regime_strength: LenientFloat = Field(1.0, alias="max_regime_strength")
    offensive_max_drawdown_pct: LenientFloat = Field(0.05, alias="max_drawdown_pct")
    offensive_boost_step: LenientFloat = Field(0.05, alias="boost_step")
    offensive_max_target: LenientFloat = Field(0.4, alias="max_target")
    offensive_min_regime_confidence: LenientFloat = Field(0.0, alias="min_regime_confidence")
    signal_resonance_enabled: LenientBool = Field(False, alias="signal_resonance")
    trend_confirmation_cycles: LenientInt = Field(0, alias="trend_confirmation_cycles")
    offensive_min_interval_cycles: LenientInt = Field(5, alias="min_interval_cycles")
    offensive_range_bound_enabled: LenientBool = Field(False, alias="range_bound_enabled")
    offensive_range_bound_min_strength: LenientFloat = Field(0.3, alias="range_bound_min_strength")
    offensive_range_bound_boost_step: LenientFloatOpt = Field(None, alias="range_bound_boost_step")
    offensive_range_bound_max_target: LenientFloatOpt = Field(None, alias="range_bound_max_target")
    offensive_range_bound_min_interval_cycles: LenientIntOpt = Field(None, alias="range_bound_min_interval_cycles")
    recovery_offense_enabled: LenientBool = Field(False, alias="recovery_offense_enabled")
    recovery_offense_min_multiplier: LenientFloat = Field(0.1, alias="recovery_offense_min_multiplier")
    recovery_offense_gears_enabled: LenientBool = Field(False, alias="recovery_offense_gears_enabled")
    recovery_offense_gears: Annotated[OffensiveAllocationRecoveryOffenseGearsCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=OffensiveAllocationRecoveryOffenseGearsCfg)
    offensive_max_offensive_strategies: LenientInt = Field(3, alias="max_offensive_strategies")
    offensive_range_bound_max_offensive_strategies: LenientIntOpt = Field(None, alias="range_bound_max_offensive_strategies")
    profit_take: Annotated[OffensiveAllocationProfitTakeCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=OffensiveAllocationProfitTakeCfg)
    stop_loss: Annotated[OffensiveAllocationStopLossCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=OffensiveAllocationStopLossCfg)
    offensive_momentum_scaling_enabled: LenientBool = Field(False, alias="momentum_scaling_enabled")
    offensive_momentum_min_mult: LenientFloat = Field(0.5, alias="momentum_scaling_min_multiplier")
    offensive_momentum_max_mult: LenientFloat = Field(1.5, alias="momentum_scaling_max_multiplier")
    offensive_max_total_allocation: LenientFloat = Field(1.0, alias="max_total_allocation")
    offensive_attribution_ttl_cycles: LenientInt = Field(0, alias="attribution_ttl_cycles")
    offensive_max_consecutive: LenientInt = Field(0, alias="max_consecutive_offenses")
    offensive_margin_check_enabled: LenientBool = Field(False, alias="available_margin_check_enabled")
    offensive_min_available_margin_ratio: LenientFloat = Field(0.1, alias="min_available_margin_ratio")
    offensive_min_boost_delta: LenientFloat = Field(0.0, alias="min_boost_delta")
    offensive_rl_feedback_enabled: LenientBool = Field(False, alias="rl_feedback_enabled")
    offensive_rl_adaptation_span: LenientFloat = Field(0.1, alias="rl_adaptation_span")
    offensive_rl_min_mult: LenientFloat = Field(0.5, alias="rl_min_multiplier")
    offensive_rl_max_mult: LenientFloat = Field(1.5, alias="rl_max_multiplier")
    offensive_rl_ema_alpha: LenientFloat = Field(0.3, alias="rl_ema_alpha")
    offensive_rl_warm_start: LenientBool = Field(True, alias="rl_warm_start_enabled")
    offensive_kelly_enabled: LenientBool = Field(False, alias="kelly_scaling_enabled")
    offensive_kelly_fraction: LenientFloat = Field(0.5, alias="kelly_fraction")
    offensive_kelly_min_mult: LenientFloat = Field(0.3, alias="kelly_min_multiplier")
    offensive_kelly_max_mult: LenientFloat = Field(2.0, alias="kelly_max_multiplier")
    offensive_kelly_floor_samples: LenientInt = Field(5, alias="kelly_floor_samples")
    offensive_natural_hedging_enabled: LenientBool = Field(False, alias="natural_hedging_enabled")
    offensive_natural_hedging_mult: LenientFloat = Field(1.3, alias="natural_hedging_mult")
    offensive_natural_hedging_threshold: LenientFloat = Field(0.2, alias="natural_hedging_threshold")
    offensive_range_buckets_enabled: LenientBool = Field(False, alias="range_bound_buckets_enabled")
    offensive_streak_enabled: LenientBool = Field(False, alias="streak_acceleration_enabled")
    offensive_streak_win_reduce: LenientInt = Field(1, alias="streak_win_reduce")
    offensive_streak_loss_extend: LenientInt = Field(2, alias="streak_loss_extend")
    offensive_streak_max_adj: LenientInt = Field(3, alias="streak_max_adjustment")
    offensive_entry_price_enabled: LenientBool = Field(False, alias="entry_price_snapshot_enabled")
    offensive_win_rate_scaling_enabled: LenientBool = Field(False, alias="win_rate_scaling_enabled")
    offensive_win_rate_min_mult: LenientFloat = Field(0.5, alias="win_rate_scaling_min_multiplier")
    offensive_win_rate_max_mult: LenientFloat = Field(1.5, alias="win_rate_scaling_max_multiplier")
    offensive_win_rate_floor: LenientFloat = Field(0.5, alias="win_rate_scaling_floor")
    offense_quality_score: Annotated[OffensiveAllocationOffenseQualityScoreCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=OffensiveAllocationOffenseQualityScoreCfg)
    offensive_quality_score_enabled: LenientBool = Field(False, alias="offense_quality_score_enabled")
    offensive_hard_gate_enabled: LenientBool = Field(False, alias="hard_gate_enabled")
    offensive_hard_gate_min_boost: LenientFloat = Field(0.005, alias="hard_gate_min_boost")
    offensive_sequence_learning_enabled: LenientBool = Field(False, alias="sequence_learning_enabled")
    offensive_sequence_ngram: LenientInt = Field(3, alias="sequence_learning_ngram")
    offensive_sequence_min_samples: LenientInt = Field(5, alias="sequence_learning_min_samples")
    offensive_sequence_boost_scale: LenientFloat = Field(0.3, alias="sequence_learning_boost_scale")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "OffensiveAllocationCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.offensive_max_regime_strength = max(0.0, min(1.0, self.offensive_max_regime_strength))
        self.offensive_boost_step = max(0.0, self.offensive_boost_step)
        self.offensive_max_target = max(0.0, min(1.0, self.offensive_max_target))
        self.offensive_min_regime_confidence = max(0.0, min(1.0, self.offensive_min_regime_confidence))
        self.trend_confirmation_cycles = max(0, self.trend_confirmation_cycles)
        self.offensive_min_interval_cycles = max(1, min(1000, self.offensive_min_interval_cycles))
        if self.offensive_range_bound_boost_step is None:
            self.offensive_range_bound_boost_step = self.offensive_boost_step
        if self.offensive_range_bound_max_target is None:
            self.offensive_range_bound_max_target = self.offensive_max_target
        if self.offensive_range_bound_min_interval_cycles is None:
            self.offensive_range_bound_min_interval_cycles = self.offensive_min_interval_cycles
        self.offensive_range_bound_boost_step = max(0.0, self.offensive_range_bound_boost_step)
        self.offensive_range_bound_max_target = max(0.0, min(1.0, self.offensive_range_bound_max_target))
        self.offensive_range_bound_min_interval_cycles = max(1, min(1000, self.offensive_range_bound_min_interval_cycles))
        self.recovery_offense_min_multiplier = max(0.0, self.recovery_offense_min_multiplier)
        self.recovery_offense_gears.emergency_resume.recovery_gear_emergency_threshold = max(0.0, min(1.0, self.recovery_offense_gears.emergency_resume.recovery_gear_emergency_threshold))
        self.recovery_offense_gears.emergency_resume.recovery_gear_emergency_scale = max(0.0, min(1.0, self.recovery_offense_gears.emergency_resume.recovery_gear_emergency_scale))
        self.recovery_offense_gears.recovery_ramp.recovery_gear_ramp_threshold = max(self.recovery_offense_gears.emergency_resume.recovery_gear_emergency_threshold, min(1.0, self.recovery_offense_gears.recovery_ramp.recovery_gear_ramp_threshold))
        self.recovery_offense_gears.recovery_ramp.recovery_gear_ramp_scale = max(0.0, min(1.0, self.recovery_offense_gears.recovery_ramp.recovery_gear_ramp_scale))
        self.recovery_offense_gears.recovery_gear_full_threshold = max(self.recovery_offense_gears.recovery_ramp.recovery_gear_ramp_threshold, min(1.0, self.recovery_offense_gears.recovery_gear_full_threshold))
        self.offensive_max_offensive_strategies = max(1, min(100, self.offensive_max_offensive_strategies))
        if self.offensive_range_bound_max_offensive_strategies is None:
            self.offensive_range_bound_max_offensive_strategies = self.offensive_max_offensive_strategies
        self.offensive_range_bound_max_offensive_strategies = max(1, min(100, self.offensive_range_bound_max_offensive_strategies))
        if self.profit_take.offensive_profit_take_revert_step is None:
            self.profit_take.offensive_profit_take_revert_step = self.offensive_boost_step
        self.profit_take.offensive_profit_take_pnl_threshold = max(0.0, self.profit_take.offensive_profit_take_pnl_threshold)
        self.profit_take.offensive_profit_take_revert_step = max(0.0, self.profit_take.offensive_profit_take_revert_step)
        self.profit_take.offensive_profit_take_revert_max_mult = max(1.0, self.profit_take.offensive_profit_take_revert_max_mult)
        self.profit_take.offensive_profit_take_cooldown_cycles = max(0, min(1000, self.profit_take.offensive_profit_take_cooldown_cycles))
        if self.stop_loss.offensive_stop_loss_revert_step is None:
            self.stop_loss.offensive_stop_loss_revert_step = self.offensive_boost_step
        self.stop_loss.offensive_stop_loss_pnl_threshold = max(0.0, self.stop_loss.offensive_stop_loss_pnl_threshold)
        self.stop_loss.offensive_stop_loss_revert_step = max(0.0, self.stop_loss.offensive_stop_loss_revert_step)
        self.stop_loss.offensive_stop_loss_revert_max_mult = max(1.0, self.stop_loss.offensive_stop_loss_revert_max_mult)
        self.stop_loss.offensive_stop_loss_cooldown_cycles = max(1, min(1000, self.stop_loss.offensive_stop_loss_cooldown_cycles))
        self.offensive_momentum_min_mult = max(0.0, self.offensive_momentum_min_mult)
        self.offensive_momentum_max_mult = max(self.offensive_momentum_min_mult, self.offensive_momentum_max_mult)
        self.offensive_max_total_allocation = max(0.0, min(10.0, self.offensive_max_total_allocation))
        self.offensive_attribution_ttl_cycles = max(0, min(10000, self.offensive_attribution_ttl_cycles))
        self.offensive_max_consecutive = max(0, min(1000, self.offensive_max_consecutive))
        self.offensive_min_available_margin_ratio = max(0.0, self.offensive_min_available_margin_ratio)
        self.offensive_min_boost_delta = max(0.0, self.offensive_min_boost_delta)
        self.offensive_rl_adaptation_span = max(0.0, min(1.0, self.offensive_rl_adaptation_span))
        self.offensive_rl_min_mult = max(0.0, self.offensive_rl_min_mult)
        self.offensive_rl_max_mult = max(self.offensive_rl_min_mult, self.offensive_rl_max_mult)
        self.offensive_rl_ema_alpha = max(0.01, min(1.0, self.offensive_rl_ema_alpha))
        self.offensive_kelly_fraction = max(0.01, min(1.0, self.offensive_kelly_fraction))
        self.offensive_kelly_min_mult = max(0.0, self.offensive_kelly_min_mult)
        self.offensive_kelly_max_mult = max(self.offensive_kelly_min_mult, self.offensive_kelly_max_mult)
        self.offensive_kelly_floor_samples = max(2, self.offensive_kelly_floor_samples)
        self.offensive_natural_hedging_mult = max(0.5, self.offensive_natural_hedging_mult)
        self.offensive_natural_hedging_threshold = max(0.0, min(1.0, self.offensive_natural_hedging_threshold))
        self.offensive_streak_win_reduce = max(0, self.offensive_streak_win_reduce)
        self.offensive_streak_loss_extend = max(0, self.offensive_streak_loss_extend)
        self.offensive_streak_max_adj = max(0, self.offensive_streak_max_adj)
        self.offensive_win_rate_min_mult = max(0.0, self.offensive_win_rate_min_mult)
        self.offensive_win_rate_max_mult = max(self.offensive_win_rate_min_mult, self.offensive_win_rate_max_mult)
        self.offensive_win_rate_floor = max(0.0, min(1.0, self.offensive_win_rate_floor))
        self.offense_quality_score.offensive_min_quality_score = max(0.0, min(1.0, self.offense_quality_score.offensive_min_quality_score))
        self.offense_quality_score.offensive_quality_min_mult = max(0.0, self.offense_quality_score.offensive_quality_min_mult)
        self.offense_quality_score.offensive_quality_max_mult = max(self.offense_quality_score.offensive_quality_min_mult, self.offense_quality_score.offensive_quality_max_mult)
        self.offense_quality_score.offensive_quality_sharpe_scale = max(0.01, self.offense_quality_score.offensive_quality_sharpe_scale)
        self.offense_quality_score.offensive_quality_capital_scale = max(0.01, self.offense_quality_score.offensive_quality_capital_scale)
        self.offensive_hard_gate_min_boost = max(0.0, self.offensive_hard_gate_min_boost)
        self.offensive_sequence_ngram = max(2, self.offensive_sequence_ngram)
        self.offensive_sequence_min_samples = max(1, self.offensive_sequence_min_samples)
        self.offensive_sequence_boost_scale = max(0.0, min(1.0, self.offensive_sequence_boost_scale))
        return self


class StrategyLifecycleCfg(_GroupBase):
    """自主策略生命周期管理（strategy_lifecycle）"""

    strategy_lifecycle_enabled: LenientBool = Field(False, alias="enabled")
    pause_permanently_frozen: LenientBool = Field(True, alias="pause_permanently_frozen")
    pause_dormant: LenientBool = Field(True, alias="pause_dormant")
    resume_recovered: LenientBool = Field(True, alias="resume_recovered")


class AdaptiveRiskCfg(_GroupBase):
    """自适应风险偏好（adaptive_risk）"""

    adaptive_risk_enabled: LenientBool = Field(False, alias="enabled")
    adaptive_risk_window: LenientInt = Field(5, alias="window")
    adaptive_risk_min_appetite: LenientFloat = Field(0.2, alias="min_appetite")
    adaptive_risk_min_boost_ratio: LenientFloat = Field(0.3, alias="min_boost_ratio")
    adaptive_risk_drawdown_aware: LenientBool = Field(True, alias="drawdown_aware")
    adaptive_risk_drawdown_scale: LenientFloat = Field(0.2, alias="drawdown_scale")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "AdaptiveRiskCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.adaptive_risk_window = max(3, min(50, self.adaptive_risk_window))
        self.adaptive_risk_min_appetite = max(0.0, min(1.0, self.adaptive_risk_min_appetite))
        self.adaptive_risk_min_boost_ratio = max(0.0, min(1.0, self.adaptive_risk_min_boost_ratio))
        self.adaptive_risk_drawdown_scale = max(0.01, min(1.0, self.adaptive_risk_drawdown_scale))
        return self


class ActionReconciliationCfg(_GroupBase):
    """动作冲突消解与优先级仲裁（action_reconciliation）"""

    reconciliation_enabled: LenientBool = Field(False, alias="enabled")
    min_confidence: LenientFloat = Field(0.5, alias="min_confidence")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ActionReconciliationCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.min_confidence = max(0.0, min(1.0, self.min_confidence))
        return self


class TimescaleCfg(_GroupBase):
    """多时间尺度分层自治（timescale）"""

    timescale_enabled: LenientBool = Field(False, alias="enabled")
    slow_cycle_interval: LenientInt = Field(10, alias="slow_cycle_interval")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "TimescaleCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.slow_cycle_interval = max(1, min(1000, self.slow_cycle_interval))
        return self


class DiversificationCfg(_GroupBase):
    """组合级分散化响应（diversification）"""

    diversification_enabled: LenientBool = Field(False, alias="enabled")
    diversification_reduce_target: LenientFloat = Field(0.2, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "DiversificationCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.diversification_reduce_target = max(0.0, min(1.0, self.diversification_reduce_target))
        return self


class CorrelationCfg(_GroupBase):
    """组合级相关性感知与响应（correlation）"""

    correlation_enabled: LenientBool = Field(False, alias="enabled")
    correlation_high_threshold: LenientFloat = Field(0.7, alias="high_corr_threshold")
    correlation_reduce_target: LenientFloat = Field(0.2, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "CorrelationCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.correlation_high_threshold = max(0.0, min(1.0, self.correlation_high_threshold))
        self.correlation_reduce_target = max(0.0, min(1.0, self.correlation_reduce_target))
        return self


class PortfolioEfficiencyGuardCfg(_GroupBase):
    """组合级资金效率响应（portfolio_efficiency_guard）"""

    portfolio_efficiency_enabled: LenientBool = Field(False, alias="enabled")
    portfolio_efficiency_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PortfolioEfficiencyGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.portfolio_efficiency_reduce_target = max(0.0, min(1.0, self.portfolio_efficiency_reduce_target))
        return self


class PortfolioEfficiencyTrendGuardCfg(_GroupBase):
    """组合级资金效率趋势外推（portfolio_efficiency_trend_guard）"""

    portfolio_efficiency_trend_enabled: LenientBool = Field(False, alias="enabled")
    portfolio_efficiency_trend_window: LenientInt = Field(3, alias="window")
    portfolio_efficiency_trend_min_sample: LenientInt = Field(10, alias="min_sample")
    portfolio_efficiency_trend_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PortfolioEfficiencyTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.portfolio_efficiency_trend_window = max(2, min(20, self.portfolio_efficiency_trend_window))
        self.portfolio_efficiency_trend_min_sample = max(1, min(10000, self.portfolio_efficiency_trend_min_sample))
        self.portfolio_efficiency_trend_reduce_target = max(0.0, min(1.0, self.portfolio_efficiency_trend_reduce_target))
        return self


class CostGuardCfg(_GroupBase):
    """成本意识调仓门控（cost_guard）"""

    cost_guard_enabled: LenientBool = Field(False, alias="enabled")
    cost_guard_min_delta: LenientFloat = Field(0.02, alias="min_delta")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "CostGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.cost_guard_min_delta = max(0.0, min(1.0, self.cost_guard_min_delta))
        return self


class AGIGuardConfigs(_GroupBase):
    """账户级与策略级阈值型守卫配置根（profit_take 至 cost_guard）"""

    profit_take: Annotated[ProfitTakeCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ProfitTakeCfg)
    risk_response: Annotated[RiskResponseCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=RiskResponseCfg)
    regime_adaptive: Annotated[RegimeAdaptiveCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=RegimeAdaptiveCfg)
    learning: Annotated[LearningCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=LearningCfg)
    goal_planning: Annotated[GoalPlanningCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=GoalPlanningCfg)
    param_adaptation: Annotated[ParamAdaptationCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ParamAdaptationCfg)
    symbol_param_guard: Annotated[SymbolParamGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=SymbolParamGuardCfg)
    spot_hold_guard: Annotated[SpotHoldGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=SpotHoldGuardCfg)
    hourly_pnl_guard: Annotated[HourlyPnlGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=HourlyPnlGuardCfg)
    trade_frequency_guard: Annotated[TradeFrequencyGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=TradeFrequencyGuardCfg)
    risk_adjusted_contribution_guard: Annotated[RiskAdjustedContributionGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=RiskAdjustedContributionGuardCfg)
    sharpe_ratio_guard: Annotated[SharpeRatioGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=SharpeRatioGuardCfg)
    strategy_staleness_guard: Annotated[StrategyStalenessGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=StrategyStalenessGuardCfg)
    health_crash_guard: Annotated[HealthCrashGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=HealthCrashGuardCfg)
    decision_oscillation_guard: Annotated[DecisionOscillationGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=DecisionOscillationGuardCfg)
    net_exposure_guard: Annotated[NetExposureGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=NetExposureGuardCfg)
    account_leverage_guard: Annotated[AccountLeverageGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=AccountLeverageGuardCfg)
    pending_margin_guard: Annotated[PendingMarginGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PendingMarginGuardCfg)
    confidence_adaptation: Annotated[ConfidenceAdaptationCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ConfidenceAdaptationCfg)
    cost_budget_adaptation: Annotated[CostBudgetAdaptationCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=CostBudgetAdaptationCfg)
    volatility_budget_guard: Annotated[VolatilityBudgetGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=VolatilityBudgetGuardCfg)
    decision_quality_guard: Annotated[DecisionQualityGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=DecisionQualityGuardCfg)
    portfolio_stress_guard: Annotated[PortfolioStressGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PortfolioStressGuardCfg)
    decision_lineage: Annotated[DecisionLineageCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=DecisionLineageCfg)
    offensive_allocation: Annotated[OffensiveAllocationCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=OffensiveAllocationCfg)
    strategy_lifecycle: Annotated[StrategyLifecycleCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=StrategyLifecycleCfg)
    adaptive_risk: Annotated[AdaptiveRiskCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=AdaptiveRiskCfg)
    action_reconciliation: Annotated[ActionReconciliationCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ActionReconciliationCfg)
    timescale: Annotated[TimescaleCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=TimescaleCfg)
    diversification: Annotated[DiversificationCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=DiversificationCfg)
    correlation: Annotated[CorrelationCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=CorrelationCfg)
    portfolio_efficiency_guard: Annotated[PortfolioEfficiencyGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PortfolioEfficiencyGuardCfg)
    portfolio_efficiency_trend_guard: Annotated[PortfolioEfficiencyTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PortfolioEfficiencyTrendGuardCfg)
    cost_guard: Annotated[CostGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=CostGuardCfg)

    @classmethod
    def from_agi_cfg(cls, agi_cfg: Any) -> "AGIGuardConfigs":
        """从 agi_cfg dict 装配（非 dict 按空配置处理）。"""
        return cls.model_validate(agi_cfg if isinstance(agi_cfg, dict) else {})


class HealthTrendGuardCfg(_GroupBase):
    """策略健康度趋势外推（health_trend_guard）"""

    health_trend_enabled: LenientBool = Field(False, alias="enabled")
    health_trend_window: LenientInt = Field(3, alias="window")
    health_trend_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "HealthTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.health_trend_window = max(2, min(20, self.health_trend_window))
        return self


class WinRateTrendGuardCfg(_GroupBase):
    """策略胜率趋势外推（win_rate_trend_guard）"""

    win_rate_trend_enabled: LenientBool = Field(False, alias="enabled")
    win_rate_trend_window: LenientInt = Field(3, alias="window")
    win_rate_trend_min_trades: LenientInt = Field(10, alias="min_trades")
    win_rate_trend_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "WinRateTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.win_rate_trend_window = max(2, min(20, self.win_rate_trend_window))
        self.win_rate_trend_min_trades = max(1, min(1000, self.win_rate_trend_min_trades))
        return self


class WinRateGuardCfg(_GroupBase):
    """策略胜率绝对值守卫（win_rate_guard）"""

    win_rate_guard_enabled: LenientBool = Field(False, alias="enabled")
    win_rate_guard_min_trades: LenientInt = Field(10, alias="min_trades")
    win_rate_guard_min_win_rate: LenientFloat = Field(0.35, alias="min_win_rate")
    win_rate_guard_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "WinRateGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.win_rate_guard_min_trades = max(1, self.win_rate_guard_min_trades)
        self.win_rate_guard_min_win_rate = max(0.0, min(1.0, self.win_rate_guard_min_win_rate))
        self.win_rate_guard_leverage = max(0.0, self.win_rate_guard_leverage)
        return self


class SharpeTrendGuardCfg(_GroupBase):
    """策略夏普比率趋势外推（sharpe_trend_guard）"""

    sharpe_trend_enabled: LenientBool = Field(False, alias="enabled")
    sharpe_trend_window: LenientInt = Field(3, alias="window")
    sharpe_trend_min_trades: LenientInt = Field(10, alias="min_trades")
    sharpe_trend_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "SharpeTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.sharpe_trend_window = max(2, min(20, self.sharpe_trend_window))
        self.sharpe_trend_min_trades = max(1, min(1000, self.sharpe_trend_min_trades))
        return self


class ConsecutiveLossesGuardCfg(_GroupBase):
    """策略级连续亏损收敛（consecutive_losses_guard）"""

    consecutive_losses_enabled: LenientBool = Field(False, alias="enabled")
    consecutive_losses_threshold: LenientInt = Field(3, alias="loss_threshold")
    consecutive_losses_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ConsecutiveLossesGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.consecutive_losses_threshold = max(1, min(100, self.consecutive_losses_threshold))
        return self


class StopLossFrequencyGuardCfg(_GroupBase):
    """策略级止损频率收敛（stop_loss_frequency_guard）"""

    stop_loss_frequency_enabled: LenientBool = Field(False, alias="enabled")
    stop_loss_frequency_ratio_threshold: LenientFloat = Field(0.5, alias="loss_ratio_threshold")
    stop_loss_frequency_min_trades: LenientInt = Field(10, alias="min_trades")
    stop_loss_frequency_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "StopLossFrequencyGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.stop_loss_frequency_ratio_threshold = max(0.0, min(1.0, self.stop_loss_frequency_ratio_threshold))
        self.stop_loss_frequency_min_trades = max(1, min(10000, self.stop_loss_frequency_min_trades))
        return self


class ProfitFactorTrendGuardCfg(_GroupBase):
    """策略盈亏比趋势外推（profit_factor_trend_guard）"""

    profit_factor_trend_enabled: LenientBool = Field(False, alias="enabled")
    profit_factor_trend_window: LenientInt = Field(3, alias="window")
    profit_factor_trend_min_trades: LenientInt = Field(10, alias="min_trades")
    profit_factor_trend_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ProfitFactorTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.profit_factor_trend_window = max(2, min(20, self.profit_factor_trend_window))
        self.profit_factor_trend_min_trades = max(1, min(1000, self.profit_factor_trend_min_trades))
        return self


class ProfitFactorGuardCfg(_GroupBase):
    """盈亏比绝对阈值守卫（profit_factor_guard）"""

    profit_factor_guard_enabled: LenientBool = Field(False, alias="enabled")
    profit_factor_guard_min_trades: LenientInt = Field(10, alias="min_trades")
    profit_factor_guard_min_ratio: LenientFloat = Field(1.0, alias="min_profit_factor")
    profit_factor_guard_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ProfitFactorGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.profit_factor_guard_min_trades = max(1, self.profit_factor_guard_min_trades)
        self.profit_factor_guard_leverage = max(0.0, self.profit_factor_guard_leverage)
        return self


class MaxDrawdownTrendGuardCfg(_GroupBase):
    """策略最大回撤趋势外推（max_drawdown_trend_guard）"""

    max_drawdown_trend_enabled: LenientBool = Field(False, alias="enabled")
    max_drawdown_trend_window: LenientInt = Field(3, alias="window")
    max_drawdown_trend_min_trades: LenientInt = Field(10, alias="min_trades")
    max_drawdown_trend_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "MaxDrawdownTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.max_drawdown_trend_window = max(2, min(20, self.max_drawdown_trend_window))
        self.max_drawdown_trend_min_trades = max(1, min(1000, self.max_drawdown_trend_min_trades))
        return self


class MaxDrawdownGuardCfg(_GroupBase):
    """策略最大回撤绝对值守卫（max_drawdown_guard）"""

    max_drawdown_guard_enabled: LenientBool = Field(False, alias="enabled")
    max_drawdown_guard_min_trades: LenientInt = Field(10, alias="min_trades")
    max_drawdown_guard_threshold: LenientFloat = Field(0.2, alias="max_drawdown_threshold")
    max_drawdown_guard_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "MaxDrawdownGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.max_drawdown_guard_min_trades = max(1, self.max_drawdown_guard_min_trades)
        self.max_drawdown_guard_threshold = max(0.0, min(1.0, self.max_drawdown_guard_threshold))
        self.max_drawdown_guard_leverage = max(0.0, self.max_drawdown_guard_leverage)
        return self


class DrawdownDurationTrendGuardCfg(_GroupBase):
    """策略回撤持续时间趋势外推（drawdown_duration_trend_guard）"""

    drawdown_duration_trend_enabled: LenientBool = Field(False, alias="enabled")
    drawdown_duration_trend_window: LenientInt = Field(3, alias="window")
    drawdown_duration_trend_min_trades: LenientInt = Field(10, alias="min_trades")
    drawdown_duration_trend_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "DrawdownDurationTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.drawdown_duration_trend_window = max(2, min(20, self.drawdown_duration_trend_window))
        self.drawdown_duration_trend_min_trades = max(1, min(1000, self.drawdown_duration_trend_min_trades))
        return self


class DrawdownDurationGuardCfg(_GroupBase):
    """策略回撤持续时间绝对阈值守卫（drawdown_duration_guard）"""

    drawdown_duration_guard_enabled: LenientBool = Field(False, alias="enabled")
    drawdown_duration_guard_min_trades: LenientInt = Field(10, alias="min_trades")
    drawdown_duration_guard_max_hours: LenientFloat = Field(168.0, alias="max_drawdown_hours")
    drawdown_duration_guard_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "DrawdownDurationGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.drawdown_duration_guard_min_trades = max(1, self.drawdown_duration_guard_min_trades)
        self.drawdown_duration_guard_leverage = max(0.0, self.drawdown_duration_guard_leverage)
        return self


class CapitalReturnTrendGuardCfg(_GroupBase):
    """资本回报率趋势外推（capital_return_trend_guard，第六子）"""

    capital_return_trend_enabled: LenientBool = Field(False, alias="enabled")
    capital_return_trend_window: LenientInt = Field(3, alias="window")
    capital_return_trend_min_trades: LenientInt = Field(10, alias="min_trades")
    capital_return_trend_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "CapitalReturnTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.capital_return_trend_window = max(2, min(20, self.capital_return_trend_window))
        self.capital_return_trend_min_trades = max(1, min(1000, self.capital_return_trend_min_trades))
        return self


class CapitalReturnGuardCfg(_GroupBase):
    """资本回报率阈值守卫（capital_return_guard，补足资本效率维度的「阈值层」）"""

    capital_return_guard_enabled: LenientBool = Field(False, alias="enabled")
    capital_return_threshold: LenientFloat = Field(-10.0, alias="capital_return_threshold")
    capital_return_min_trades: LenientInt = Field(10, alias="min_trades")
    capital_return_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "CapitalReturnGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.capital_return_min_trades = max(1, min(1000, self.capital_return_min_trades))
        self.capital_return_leverage = max(0.0, self.capital_return_leverage)
        return self


class VolatilityTrendGuardCfg(_GroupBase):
    """策略波动率趋势外推（volatility_trend_guard，第七子）"""

    volatility_trend_enabled: LenientBool = Field(False, alias="enabled")
    volatility_trend_window: LenientInt = Field(3, alias="window")
    volatility_trend_min_trades: LenientInt = Field(10, alias="min_trades")
    volatility_trend_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "VolatilityTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.volatility_trend_window = max(2, min(20, self.volatility_trend_window))
        self.volatility_trend_min_trades = max(1, min(1000, self.volatility_trend_min_trades))
        return self


class PnlMomentumTrendGuardCfg(_GroupBase):
    """策略级 PnL 动量趋势外推（pnl_momentum_trend_guard）"""

    pnl_momentum_trend_enabled: LenientBool = Field(False, alias="enabled")
    pnl_momentum_trend_window: LenientInt = Field(3, alias="window")
    pnl_momentum_trend_min_trades: LenientInt = Field(10, alias="min_trades")
    pnl_momentum_trend_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PnlMomentumTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.pnl_momentum_trend_window = max(2, min(20, self.pnl_momentum_trend_window))
        self.pnl_momentum_trend_min_trades = max(1, min(10000, self.pnl_momentum_trend_min_trades))
        return self


class PnlMomentumGuardCfg(_GroupBase):
    """策略级 PnL 动量绝对阈值守卫（pnl_momentum_guard）"""

    pnl_momentum_guard_enabled: LenientBool = Field(False, alias="enabled")
    pnl_momentum_guard_min_trades: LenientInt = Field(10, alias="min_trades")
    pnl_momentum_guard_min_ratio: LenientFloat = Field(0.7, alias="min_momentum_ratio")
    pnl_momentum_guard_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PnlMomentumGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.pnl_momentum_guard_min_trades = max(1, self.pnl_momentum_guard_min_trades)
        self.pnl_momentum_guard_leverage = max(0.0, self.pnl_momentum_guard_leverage)
        return self


class PnlPerTradeTrendGuardCfg(_GroupBase):
    """策略级单笔期望值趋势外推（pnl_per_trade_trend_guard）"""

    pnl_per_trade_trend_enabled: LenientBool = Field(False, alias="enabled")
    pnl_per_trade_trend_window: LenientInt = Field(3, alias="window")
    pnl_per_trade_trend_min_trades: LenientInt = Field(10, alias="min_trades")
    pnl_per_trade_trend_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PnlPerTradeTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.pnl_per_trade_trend_window = max(2, min(20, self.pnl_per_trade_trend_window))
        self.pnl_per_trade_trend_min_trades = max(1, min(10000, self.pnl_per_trade_trend_min_trades))
        return self


class PnlPerTradeGuardCfg(_GroupBase):
    """策略级单笔期望值绝对值守卫（pnl_per_trade_guard）"""

    pnl_per_trade_guard_enabled: LenientBool = Field(False, alias="enabled")
    pnl_per_trade_guard_min_trades: LenientInt = Field(10, alias="min_trades")
    pnl_per_trade_guard_min_value: LenientFloat = Field(0.0, alias="min_pnl_per_trade")
    pnl_per_trade_guard_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PnlPerTradeGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.pnl_per_trade_guard_min_trades = max(1, self.pnl_per_trade_guard_min_trades)
        self.pnl_per_trade_guard_leverage = max(0.0, self.pnl_per_trade_guard_leverage)
        return self


class PnlProjectionCfg(_GroupBase):
    """前瞻盈利推算与盈亏归因（pnl_projection）"""

    pnl_projection_enabled: LenientBool = Field(False, alias="enabled")
    projection_horizon: LenientInt = Field(5, alias="horizon_cycles")
    projection_accuracy_window: LenientInt = Field(20, alias="accuracy_window")
    projection_min_accuracy_samples: LenientInt = Field(5, alias="min_accuracy_samples")
    regime_correction_max_age_cycles: LenientInt = Field(100, alias="regime_correction_max_age_cycles")
    projection_min_correction: LenientFloat = Field(0.5, alias="min_correction")
    projection_max_correction: LenientFloat = Field(2.0, alias="max_correction")
    projection_trend_weight: LenientFloat = Field(0.3, alias="trend_weight")
    projection_max_trend_adj_ratio: LenientFloat = Field(0.5, alias="max_trend_adj_ratio")
    projection_confidence_level: LenientFloat = Field(0.95, alias="confidence_level")
    projection_adaptation_span: LenientFloat = Field(0.2, alias="projection_adaptation_span")
    projection_min_mult: LenientFloat = Field(0.5, alias="projection_min_mult")
    projection_max_mult: LenientFloat = Field(1.5, alias="projection_max_mult")
    projection_fail_closed_loss: LenientFloat = Field(0.05, alias="fail_closed_loss_threshold")
    offensive_projection_loss_threshold: LenientFloat = Field(0.0, alias="offensive_projection_loss_threshold")
    projection_unit_pnl: LenientFloat = Field(1.0, alias="projection_unit_pnl")
    projection_min_attribution_trades: LenientInt = Field(20, alias="min_attribution_trades")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PnlProjectionCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.projection_horizon = max(1, min(50, self.projection_horizon))
        self.projection_accuracy_window = max(1, self.projection_accuracy_window)
        self.projection_min_accuracy_samples = max(1, self.projection_min_accuracy_samples)
        self.regime_correction_max_age_cycles = max(1, self.regime_correction_max_age_cycles)
        self.projection_unit_pnl = max(0.0001, self.projection_unit_pnl)
        self.projection_min_attribution_trades = max(1, self.projection_min_attribution_trades)
        return self


class DeltaPnlTrendGuardCfg(_GroupBase):
    """策略级边际盈亏趋势外推（delta_pnl_trend_guard）"""

    delta_pnl_trend_enabled: LenientBool = Field(False, alias="enabled")
    delta_pnl_trend_window: LenientInt = Field(3, alias="window")
    delta_pnl_trend_min_trades: LenientInt = Field(10, alias="min_trades")
    delta_pnl_trend_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "DeltaPnlTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.delta_pnl_trend_window = max(2, min(20, self.delta_pnl_trend_window))
        self.delta_pnl_trend_min_trades = max(1, min(10000, self.delta_pnl_trend_min_trades))
        return self


class DeltaPnlGuardCfg(_GroupBase):
    """策略级单周期亏损急跌守卫（delta_pnl_guard）"""

    delta_pnl_guard_enabled: LenientBool = Field(False, alias="enabled")
    delta_pnl_guard_min_trades: LenientInt = Field(10, alias="min_trades")
    delta_pnl_guard_loss_threshold: LenientFloat = Field(0.02, alias="loss_threshold")
    delta_pnl_guard_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "DeltaPnlGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.delta_pnl_guard_min_trades = max(1, self.delta_pnl_guard_min_trades)
        self.delta_pnl_guard_loss_threshold = max(0.0, min(1.0, self.delta_pnl_guard_loss_threshold))
        self.delta_pnl_guard_leverage = max(0.0, self.delta_pnl_guard_leverage)
        return self


class UnrealizedProfitRatioGuardCfg(_GroupBase):
    """浮盈占比过高检测（unrealized_profit_ratio_guard）"""

    unrealized_profit_ratio_enabled: LenientBool = Field(False, alias="enabled")
    unrealized_profit_ratio_threshold: LenientFloat = Field(0.8, alias="ratio_threshold")
    unrealized_profit_ratio_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "UnrealizedProfitRatioGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.unrealized_profit_ratio_threshold = max(0.5, min(1.0, self.unrealized_profit_ratio_threshold))
        self.unrealized_profit_ratio_reduce_target = max(0.0, min(1.0, self.unrealized_profit_ratio_reduce_target))
        return self


class UnrealizedProfitRatioTrendGuardCfg(_GroupBase):
    """浮盈占比趋势外推（unrealized_profit_ratio_trend_guard）"""

    unrealized_profit_ratio_trend_enabled: LenientBool = Field(False, alias="enabled")
    unrealized_profit_ratio_trend_window: LenientInt = Field(3, alias="window")
    unrealized_profit_ratio_trend_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "UnrealizedProfitRatioTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.unrealized_profit_ratio_trend_window = max(2, min(20, self.unrealized_profit_ratio_trend_window))
        self.unrealized_profit_ratio_trend_reduce_target = max(0.0, min(1.0, self.unrealized_profit_ratio_trend_reduce_target))
        return self


class ResonanceGuardCfg(_GroupBase):
    """多守卫共振收敛（resonance_guard）"""

    resonance_enabled: LenientBool = Field(False, alias="enabled")
    resonance_threshold: LenientInt = Field(2, alias="resonance_threshold")
    resonance_leverage: LenientFloat = Field(0.5, alias="resonance_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ResonanceGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.resonance_threshold = max(2, min(11, self.resonance_threshold))
        return self


class RecoveryPurityGuardCfg(_GroupBase):
    """恢复纯度门控（recovery_purity_guard）"""

    recovery_purity_enabled: LenientBool = Field(False, alias="enabled")


class ProfitConcentrationGuardCfg(_GroupBase):
    """组合级盈利集中度收敛（profit_concentration_guard）"""

    profit_concentration_enabled: LenientBool = Field(False, alias="enabled")
    profit_concentration_threshold: LenientFloat = Field(0.8, alias="concentration_threshold")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ProfitConcentrationGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.profit_concentration_threshold = max(0.5, min(2.0, self.profit_concentration_threshold))
        return self


class TailRiskGuardCfg(_GroupBase):
    """组合级尾部风险收敛（tail_risk_guard，CVaR 代理）"""

    tail_risk_enabled: LenientBool = Field(False, alias="enabled")
    tail_risk_threshold: LenientFloat = Field(0.15, alias="tail_risk_threshold")
    tail_risk_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "TailRiskGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.tail_risk_threshold = max(0.05, min(1.0, self.tail_risk_threshold))
        self.tail_risk_reduce_target = max(0.0, min(1.0, self.tail_risk_reduce_target))
        return self


class SynergyGuardCfg(_GroupBase):
    """组合级协同度收敛（synergy_guard）"""

    synergy_enabled: LenientBool = Field(False, alias="enabled")
    synergy_threshold: LenientFloat = Field(0.3, alias="synergy_threshold")
    synergy_min_strategies: LenientInt = Field(2, alias="min_strategies")
    synergy_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "SynergyGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.synergy_threshold = max(0.0, min(1.0, self.synergy_threshold))
        self.synergy_min_strategies = max(2, min(50, self.synergy_min_strategies))
        self.synergy_reduce_target = max(0.0, min(1.0, self.synergy_reduce_target))
        return self


class SynergyTrendGuardCfg(_GroupBase):
    """组合级协同度趋势外推（synergy_trend_guard）"""

    synergy_trend_enabled: LenientBool = Field(False, alias="enabled")
    synergy_trend_window: LenientInt = Field(3, alias="window")
    synergy_trend_min_strategies: LenientInt = Field(2, alias="min_strategies")
    synergy_trend_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "SynergyTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.synergy_trend_window = max(2, min(20, self.synergy_trend_window))
        self.synergy_trend_min_strategies = max(2, min(50, self.synergy_trend_min_strategies))
        self.synergy_trend_reduce_target = max(0.0, min(1.0, self.synergy_trend_reduce_target))
        return self


class PortfolioRiskResonanceGuardCfg(_GroupBase):
    """组合级风险共振收敛（portfolio_risk_resonance_guard）"""

    portfolio_resonance_enabled: LenientBool = Field(False, alias="enabled")
    portfolio_resonance_threshold: LenientInt = Field(2, alias="resonance_threshold")
    portfolio_resonance_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PortfolioRiskResonanceGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.portfolio_resonance_threshold = max(2, min(4, self.portfolio_resonance_threshold))
        self.portfolio_resonance_reduce_target = max(0.0, min(1.0, self.portfolio_resonance_reduce_target))
        return self


class PortfolioHealthGuardCfg(_GroupBase):
    """组合级健康度收敛（portfolio_health_guard，阈值型）"""

    portfolio_health_enabled: LenientBool = Field(False, alias="enabled")
    portfolio_health_threshold: LenientFloat = Field(45.0, alias="health_threshold")
    portfolio_health_min_sample: LenientInt = Field(10, alias="min_sample")
    portfolio_health_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PortfolioHealthGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.portfolio_health_threshold = max(0.0, min(100.0, self.portfolio_health_threshold))
        self.portfolio_health_min_sample = max(1, min(1000, self.portfolio_health_min_sample))
        self.portfolio_health_reduce_target = max(0.0, min(1.0, self.portfolio_health_reduce_target))
        return self


class PortfolioHealthTrendGuardCfg(_GroupBase):
    """组合级健康度趋势外推（portfolio_health_trend_guard）"""

    portfolio_health_trend_enabled: LenientBool = Field(False, alias="enabled")
    portfolio_health_trend_window: LenientInt = Field(3, alias="window")
    portfolio_health_trend_min_sample: LenientInt = Field(10, alias="min_sample")
    portfolio_health_trend_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PortfolioHealthTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.portfolio_health_trend_window = max(2, min(20, self.portfolio_health_trend_window))
        self.portfolio_health_trend_min_sample = max(1, min(1000, self.portfolio_health_trend_min_sample))
        self.portfolio_health_trend_reduce_target = max(0.0, min(1.0, self.portfolio_health_trend_reduce_target))
        return self


class PortfolioConcentrationTrendGuardCfg(_GroupBase):
    """组合级集中度趋势外推（portfolio_concentration_trend_guard）"""

    portfolio_concentration_trend_enabled: LenientBool = Field(False, alias="enabled")
    portfolio_concentration_trend_window: LenientInt = Field(3, alias="window")
    portfolio_concentration_trend_reduce_target: LenientFloat = Field(0.2, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PortfolioConcentrationTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.portfolio_concentration_trend_window = max(2, min(20, self.portfolio_concentration_trend_window))
        self.portfolio_concentration_trend_reduce_target = max(0.0, min(1.0, self.portfolio_concentration_trend_reduce_target))
        return self


class PortfolioCorrelationTrendGuardCfg(_GroupBase):
    """组合级相关性趋势外推（portfolio_correlation_trend_guard）"""

    portfolio_correlation_trend_enabled: LenientBool = Field(False, alias="enabled")
    portfolio_correlation_trend_window: LenientInt = Field(3, alias="window")
    portfolio_correlation_trend_reduce_target: LenientFloat = Field(0.2, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PortfolioCorrelationTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.portfolio_correlation_trend_window = max(2, min(20, self.portfolio_correlation_trend_window))
        self.portfolio_correlation_trend_reduce_target = max(0.0, min(1.0, self.portfolio_correlation_trend_reduce_target))
        return self


class PortfolioTailRiskTrendGuardCfg(_GroupBase):
    """组合级尾部风险趋势外推（portfolio_tail_risk_trend_guard）"""

    portfolio_tail_risk_trend_enabled: LenientBool = Field(False, alias="enabled")
    portfolio_tail_risk_trend_window: LenientInt = Field(3, alias="window")
    portfolio_tail_risk_trend_reduce_target: LenientFloat = Field(0.2, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "PortfolioTailRiskTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.portfolio_tail_risk_trend_window = max(2, min(20, self.portfolio_tail_risk_trend_window))
        self.portfolio_tail_risk_trend_reduce_target = max(0.0, min(1.0, self.portfolio_tail_risk_trend_reduce_target))
        return self


class ProfitConcentrationTrendGuardCfg(_GroupBase):
    """组合级盈利集中度趋势外推（profit_concentration_trend_guard）"""

    profit_concentration_trend_enabled: LenientBool = Field(False, alias="enabled")
    profit_concentration_trend_window: LenientInt = Field(3, alias="window")
    profit_concentration_trend_reduce_target: LenientFloat = Field(0.2, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ProfitConcentrationTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.profit_concentration_trend_window = max(2, min(20, self.profit_concentration_trend_window))
        self.profit_concentration_trend_reduce_target = max(0.0, min(1.0, self.profit_concentration_trend_reduce_target))
        return self


class UtilizationTrendGuardCfg(_GroupBase):
    """资金利用率趋势外推（utilization_trend_guard）"""

    utilization_trend_enabled: LenientBool = Field(False, alias="enabled")
    utilization_trend_window: LenientInt = Field(3, alias="window")
    utilization_trend_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")
    # r278: 去噪门槛——绝对水平下限与单步最小增量，避免 0.4% 微波动触发"杠杆放大"误报
    utilization_trend_min_utilization: LenientFloat = Field(0.05, alias="min_utilization")
    utilization_trend_min_step: LenientFloat = Field(0.005, alias="min_step")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "UtilizationTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.utilization_trend_window = max(2, min(20, self.utilization_trend_window))
        self.utilization_trend_reduce_target = max(0.0, min(1.0, self.utilization_trend_reduce_target))
        self.utilization_trend_min_utilization = max(0.0, min(1.0, self.utilization_trend_min_utilization))
        self.utilization_trend_min_step = max(0.0, min(1.0, self.utilization_trend_min_step))
        return self


class RegimeShiftGuardCfg(_GroupBase):
    """市场状态突变进攻冷却（regime_shift_guard）"""

    regime_shift_guard_enabled: LenientBool = Field(False, alias="enabled")
    regime_shift_cooldown_cycles: LenientInt = Field(3, alias="cooldown_cycles")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "RegimeShiftGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.regime_shift_cooldown_cycles = max(1, min(100, self.regime_shift_cooldown_cycles))
        return self


class GiveBackGuardCfg(_GroupBase):
    """策略级利润回吐保护（give_back_guard）"""

    give_back_enabled: LenientBool = Field(False, alias="enabled")
    give_back_threshold: LenientFloat = Field(0.2, alias="give_back_threshold")
    give_back_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")
    give_back_severe_enabled: LenientBool = Field(False, alias="severe_enabled")
    give_back_severe_threshold: LenientFloat = Field(0.5, alias="severe_threshold")
    give_back_severe_reduce_target: LenientFloat = Field(0.02, alias="severe_reduce_target")
    give_back_critical_enabled: LenientBool = Field(False, alias="critical_enabled")
    give_back_critical_threshold: LenientFloat = Field(0.8, alias="critical_threshold")
    give_back_min_peak_pnl_usdt: LenientFloat = Field(0.5, alias="min_peak_pnl_usdt")
    give_back_min_give_back_pnl_usdt: LenientFloat = Field(0.1, alias="min_give_back_pnl_usdt")
    give_back_escalation_min_trades: LenientInt = Field(3, alias="escalation_min_trades")
    give_back_peak_reset_on_resume: LenientBool = Field(True, alias="peak_reset_on_resume")
    give_back_peak_reset_on_critical: LenientBool = Field(True, alias="peak_reset_on_critical")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "GiveBackGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.give_back_threshold = max(0.0, min(1.0, self.give_back_threshold))
        self.give_back_reduce_target = max(0.0, min(1.0, self.give_back_reduce_target))
        self.give_back_severe_threshold = max(self.give_back_threshold, min(1.0, self.give_back_severe_threshold))
        self.give_back_severe_reduce_target = max(0.0, min(1.0, self.give_back_severe_reduce_target))
        self.give_back_critical_threshold = max(self.give_back_severe_threshold, min(1.0, self.give_back_critical_threshold))
        self.give_back_min_peak_pnl_usdt = max(0.0, self.give_back_min_peak_pnl_usdt)
        self.give_back_min_give_back_pnl_usdt = max(0.0, self.give_back_min_give_back_pnl_usdt)
        self.give_back_escalation_min_trades = max(0, self.give_back_escalation_min_trades)
        return self


class CostAwarenessCfg(_GroupBase):
    """交易成本感知与响应（cost_awareness）"""

    cost_awareness_enabled: LenientBool = Field(False, alias="enabled")
    cost_awareness_threshold: LenientFloat = Field(0.3, alias="fee_ratio_threshold")
    cost_awareness_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "CostAwarenessCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.cost_awareness_threshold = max(0.0, min(1.0, self.cost_awareness_threshold))
        self.cost_awareness_reduce_target = max(0.0, min(1.0, self.cost_awareness_reduce_target))
        return self


class MomentumGuardCfg(_GroupBase):
    """追涨抑制（momentum_guard）"""

    momentum_guard_enabled: LenientBool = Field(False, alias="enabled")
    momentum_max_consecutive_up: LenientInt = Field(3, alias="max_consecutive_up")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "MomentumGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.momentum_max_consecutive_up = max(1, min(100, self.momentum_max_consecutive_up))
        return self


class UtilizationGuardCfg(_GroupBase):
    """资金利用率过高收敛（utilization_guard）"""

    utilization_guard_enabled: LenientBool = Field(False, alias="enabled")
    utilization_high_threshold: LenientFloat = Field(0.8, alias="high_utilization_threshold")
    utilization_reduce_target: LenientFloat = Field(0.15, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "UtilizationGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.utilization_high_threshold = max(0.0, min(1.0, self.utilization_high_threshold))
        self.utilization_reduce_target = max(0.0, min(1.0, self.utilization_reduce_target))
        return self


class UnrealizedLossGuardCfg(_GroupBase):
    """策略级浮亏止损（unrealized_loss_guard）"""

    unrealized_loss_enabled: LenientBool = Field(False, alias="enabled")
    unrealized_loss_threshold: LenientFloat = Field(0.03, alias="loss_threshold")
    unrealized_loss_reduce_target: LenientFloat = Field(0.0, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "UnrealizedLossGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.unrealized_loss_threshold = max(0.0, min(1.0, self.unrealized_loss_threshold))
        self.unrealized_loss_reduce_target = max(0.0, min(1.0, self.unrealized_loss_reduce_target))
        return self


class UnrealizedLossTrendGuardCfg(_GroupBase):
    """策略级浮亏加深趋势外推（unrealized_loss_trend_guard）"""

    unrealized_loss_trend_enabled: LenientBool = Field(False, alias="enabled")
    unrealized_loss_trend_window: LenientInt = Field(3, alias="window")
    unrealized_loss_trend_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "UnrealizedLossTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.unrealized_loss_trend_window = max(2, min(20, self.unrealized_loss_trend_window))
        self.unrealized_loss_trend_reduce_target = max(0.0, min(1.0, self.unrealized_loss_trend_reduce_target))
        return self


class RealizedLossGuardCfg(_GroupBase):
    """策略级已实现亏损守卫（realized_loss_guard）"""

    realized_loss_enabled: LenientBool = Field(False, alias="enabled")
    realized_loss_threshold: LenientFloat = Field(0.03, alias="loss_threshold")
    realized_loss_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "RealizedLossGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.realized_loss_threshold = max(0.0, min(1.0, self.realized_loss_threshold))
        self.realized_loss_reduce_target = max(0.0, min(1.0, self.realized_loss_reduce_target))
        return self


class StrategyFeeRatioGuardCfg(_GroupBase):
    """策略级手续费率守卫（strategy_fee_ratio_guard）"""

    strategy_fee_ratio_enabled: LenientBool = Field(False, alias="enabled")
    strategy_fee_ratio_threshold: LenientFloat = Field(0.3, alias="fee_ratio_threshold")
    strategy_fee_ratio_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "StrategyFeeRatioGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.strategy_fee_ratio_threshold = max(0.0, min(1.0, self.strategy_fee_ratio_threshold))
        self.strategy_fee_ratio_reduce_target = max(0.0, min(1.0, self.strategy_fee_ratio_reduce_target))
        return self


class StrategyFeeRatioTrendGuardCfg(_GroupBase):
    """策略级手续费率趋势外推（strategy_fee_ratio_trend_guard）"""

    strategy_fee_ratio_trend_enabled: LenientBool = Field(False, alias="enabled")
    strategy_fee_ratio_trend_window: LenientInt = Field(3, alias="window")
    strategy_fee_ratio_trend_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "StrategyFeeRatioTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.strategy_fee_ratio_trend_window = max(2, min(20, self.strategy_fee_ratio_trend_window))
        self.strategy_fee_ratio_trend_reduce_target = max(0.0, min(1.0, self.strategy_fee_ratio_trend_reduce_target))
        return self


class FundingCostGuardCfg(_GroupBase):
    """策略级资金费率守卫（funding_cost_guard）"""

    funding_cost_enabled: LenientBool = Field(False, alias="enabled")
    funding_cost_ratio_threshold: LenientFloat = Field(0.3, alias="funding_ratio_threshold")
    funding_cost_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "FundingCostGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.funding_cost_ratio_threshold = max(0.0, min(1.0, self.funding_cost_ratio_threshold))
        self.funding_cost_reduce_target = max(0.0, min(1.0, self.funding_cost_reduce_target))
        return self


class FundingCostTrendGuardCfg(_GroupBase):
    """策略级资金费率趋势外推（funding_cost_trend_guard）"""

    funding_cost_trend_enabled: LenientBool = Field(False, alias="enabled")
    funding_cost_trend_window: LenientInt = Field(3, alias="window")
    funding_cost_trend_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "FundingCostTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.funding_cost_trend_window = max(2, min(20, self.funding_cost_trend_window))
        self.funding_cost_trend_reduce_target = max(0.0, min(1.0, self.funding_cost_trend_reduce_target))
        return self


class LongShortImbalanceGuardCfg(_GroupBase):
    """策略级多空方向失衡守卫（long_short_imbalance_guard）"""

    long_short_imbalance_enabled: LenientBool = Field(False, alias="enabled")
    long_short_imbalance_min_trades: LenientInt = Field(10, alias="min_trades")
    long_short_imbalance_loss_ratio: LenientFloat = Field(0.3, alias="loss_ratio_threshold")
    long_short_imbalance_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "LongShortImbalanceGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.long_short_imbalance_min_trades = max(1, min(10000, self.long_short_imbalance_min_trades))
        self.long_short_imbalance_loss_ratio = max(0.0, min(1.0, self.long_short_imbalance_loss_ratio))
        return self


class StrategyDirectionBiasGuardCfg(_GroupBase):
    """策略方向偏好失衡守卫（strategy_direction_bias_guard）"""

    direction_bias_enabled: LenientBool = Field(False, alias="enabled")
    direction_bias_min_trades: LenientInt = Field(10, alias="min_trades")
    direction_bias_ratio_threshold: LenientFloat = Field(0.9, alias="bias_ratio_threshold")
    direction_bias_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "StrategyDirectionBiasGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.direction_bias_min_trades = max(2, min(10000, self.direction_bias_min_trades))
        self.direction_bias_ratio_threshold = max(0.5, min(1.0, self.direction_bias_ratio_threshold))
        return self


class TakeProfitRatioGuardCfg(_GroupBase):
    """策略级止盈止损比守卫（take_profit_ratio_guard）"""

    take_profit_ratio_enabled: LenientBool = Field(False, alias="enabled")
    take_profit_ratio_min_trades: LenientInt = Field(10, alias="min_trades")
    take_profit_ratio_min_ratio: LenientFloat = Field(0.5, alias="min_take_profit_ratio")
    take_profit_ratio_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "TakeProfitRatioGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.take_profit_ratio_min_trades = max(1, min(10000, self.take_profit_ratio_min_trades))
        self.take_profit_ratio_min_ratio = max(0.0, min(10.0, self.take_profit_ratio_min_ratio))
        return self


class WinLossRatioGuardCfg(_GroupBase):
    """策略级盈亏比守卫（win_loss_ratio_guard）"""

    win_loss_ratio_enabled: LenientBool = Field(False, alias="enabled")
    win_loss_ratio_min_trades: LenientInt = Field(10, alias="min_trades")
    win_loss_ratio_min_ratio: LenientFloat = Field(1.0, alias="min_win_loss_ratio")
    win_loss_ratio_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "WinLossRatioGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.win_loss_ratio_min_trades = max(1, min(10000, self.win_loss_ratio_min_trades))
        self.win_loss_ratio_min_ratio = max(0.0, min(10.0, self.win_loss_ratio_min_ratio))
        return self


class TakeProfitPnlRatioGuardCfg(_GroupBase):
    """策略级止盈止损盈亏金额比守卫（take_profit_pnl_ratio_guard）"""

    take_profit_pnl_ratio_enabled: LenientBool = Field(False, alias="enabled")
    take_profit_pnl_ratio_min_trades: LenientInt = Field(10, alias="min_trades")
    take_profit_pnl_ratio_min_ratio: LenientFloat = Field(1.0, alias="min_take_profit_pnl_ratio")
    take_profit_pnl_ratio_leverage: LenientFloat = Field(1.0, alias="deterioration_leverage")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "TakeProfitPnlRatioGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.take_profit_pnl_ratio_min_trades = max(1, min(10000, self.take_profit_pnl_ratio_min_trades))
        self.take_profit_pnl_ratio_min_ratio = max(0.0, min(10.0, self.take_profit_pnl_ratio_min_ratio))
        return self


class ExecutionCostGuardCfg(_GroupBase):
    """策略级执行质量成本守卫（execution_cost_guard）"""

    execution_cost_enabled: LenientBool = Field(False, alias="enabled")
    execution_cost_ratio_threshold: LenientFloat = Field(0.3, alias="cost_ratio_threshold")
    execution_cost_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ExecutionCostGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.execution_cost_ratio_threshold = max(0.0, min(1.0, self.execution_cost_ratio_threshold))
        self.execution_cost_reduce_target = max(0.0, min(1.0, self.execution_cost_reduce_target))
        return self


class ExecutionCostTrendGuardCfg(_GroupBase):
    """策略级执行成本趋势外推（execution_cost_trend_guard）"""

    execution_cost_trend_enabled: LenientBool = Field(False, alias="enabled")
    execution_cost_trend_window: LenientInt = Field(3, alias="window")
    execution_cost_trend_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "ExecutionCostTrendGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.execution_cost_trend_window = max(2, min(20, self.execution_cost_trend_window))
        self.execution_cost_trend_reduce_target = max(0.0, min(1.0, self.execution_cost_trend_reduce_target))
        return self


class DrawdownAccelerationGuardCfg(_GroupBase):
    """回撤加速预警（drawdown_acceleration_guard）"""

    drawdown_accel_enabled: LenientBool = Field(False, alias="enabled")
    drawdown_accel_window: LenientInt = Field(3, alias="window")
    drawdown_accel_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "DrawdownAccelerationGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.drawdown_accel_window = max(2, min(100, self.drawdown_accel_window))
        self.drawdown_accel_reduce_target = max(0.0, min(1.0, self.drawdown_accel_reduce_target))
        return self


class DownsideMomentumGuardCfg(_GroupBase):
    """连续下跌收敛（downside_momentum_guard，momentum_guard 的镜像）"""

    downside_momentum_enabled: LenientBool = Field(False, alias="enabled")
    downside_momentum_max_consecutive_down: LenientInt = Field(3, alias="max_consecutive_down")
    downside_momentum_reduce_target: LenientFloat = Field(0.1, alias="reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "DownsideMomentumGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.downside_momentum_max_consecutive_down = max(1, min(100, self.downside_momentum_max_consecutive_down))
        self.downside_momentum_reduce_target = max(0.0, min(1.0, self.downside_momentum_reduce_target))
        return self


class EquityModeGuardCfg(_GroupBase):
    """权益状态机主动收敛（equity_mode_guard）"""

    equity_mode_enabled: LenientBool = Field(False, alias="enabled")
    equity_mode_emergency_reduce_target: LenientFloat = Field(0.0, alias="emergency_reduce_target")
    equity_mode_decline_reduce_target: LenientFloat = Field(0.1, alias="decline_reduce_target")

    @model_validator(mode="after")
    def _apply_clamps(self) -> "EquityModeGuardCfg":
        """钳制与兄弟默认值回退（按原始代码行号排序）。"""
        self.equity_mode_emergency_reduce_target = max(0.0, min(1.0, self.equity_mode_emergency_reduce_target))
        self.equity_mode_decline_reduce_target = max(0.0, min(1.0, self.equity_mode_decline_reduce_target))
        return self


class AGITrendGuardConfigs(_GroupBase):
    """策略级趋势型守卫与高级守卫配置根（health_trend 至 equity_mode_guard）"""

    health_trend_guard: Annotated[HealthTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=HealthTrendGuardCfg)
    win_rate_trend_guard: Annotated[WinRateTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=WinRateTrendGuardCfg)
    win_rate_guard: Annotated[WinRateGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=WinRateGuardCfg)
    sharpe_trend_guard: Annotated[SharpeTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=SharpeTrendGuardCfg)
    consecutive_losses_guard: Annotated[ConsecutiveLossesGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ConsecutiveLossesGuardCfg)
    stop_loss_frequency_guard: Annotated[StopLossFrequencyGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=StopLossFrequencyGuardCfg)
    profit_factor_trend_guard: Annotated[ProfitFactorTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ProfitFactorTrendGuardCfg)
    profit_factor_guard: Annotated[ProfitFactorGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ProfitFactorGuardCfg)
    max_drawdown_trend_guard: Annotated[MaxDrawdownTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=MaxDrawdownTrendGuardCfg)
    max_drawdown_guard: Annotated[MaxDrawdownGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=MaxDrawdownGuardCfg)
    drawdown_duration_trend_guard: Annotated[DrawdownDurationTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=DrawdownDurationTrendGuardCfg)
    drawdown_duration_guard: Annotated[DrawdownDurationGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=DrawdownDurationGuardCfg)
    capital_return_trend_guard: Annotated[CapitalReturnTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=CapitalReturnTrendGuardCfg)
    capital_return_guard: Annotated[CapitalReturnGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=CapitalReturnGuardCfg)
    volatility_trend_guard: Annotated[VolatilityTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=VolatilityTrendGuardCfg)
    pnl_momentum_trend_guard: Annotated[PnlMomentumTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PnlMomentumTrendGuardCfg)
    pnl_momentum_guard: Annotated[PnlMomentumGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PnlMomentumGuardCfg)
    pnl_per_trade_trend_guard: Annotated[PnlPerTradeTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PnlPerTradeTrendGuardCfg)
    pnl_per_trade_guard: Annotated[PnlPerTradeGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PnlPerTradeGuardCfg)
    pnl_projection: Annotated[PnlProjectionCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PnlProjectionCfg)
    delta_pnl_trend_guard: Annotated[DeltaPnlTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=DeltaPnlTrendGuardCfg)
    delta_pnl_guard: Annotated[DeltaPnlGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=DeltaPnlGuardCfg)
    unrealized_profit_ratio_guard: Annotated[UnrealizedProfitRatioGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=UnrealizedProfitRatioGuardCfg)
    unrealized_profit_ratio_trend_guard: Annotated[UnrealizedProfitRatioTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=UnrealizedProfitRatioTrendGuardCfg)
    resonance_guard: Annotated[ResonanceGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ResonanceGuardCfg)
    recovery_purity_guard: Annotated[RecoveryPurityGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=RecoveryPurityGuardCfg)
    profit_concentration_guard: Annotated[ProfitConcentrationGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ProfitConcentrationGuardCfg)
    tail_risk_guard: Annotated[TailRiskGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=TailRiskGuardCfg)
    synergy_guard: Annotated[SynergyGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=SynergyGuardCfg)
    synergy_trend_guard: Annotated[SynergyTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=SynergyTrendGuardCfg)
    portfolio_risk_resonance_guard: Annotated[PortfolioRiskResonanceGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PortfolioRiskResonanceGuardCfg)
    portfolio_health_guard: Annotated[PortfolioHealthGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PortfolioHealthGuardCfg)
    portfolio_health_trend_guard: Annotated[PortfolioHealthTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PortfolioHealthTrendGuardCfg)
    portfolio_concentration_trend_guard: Annotated[PortfolioConcentrationTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PortfolioConcentrationTrendGuardCfg)
    portfolio_correlation_trend_guard: Annotated[PortfolioCorrelationTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PortfolioCorrelationTrendGuardCfg)
    portfolio_tail_risk_trend_guard: Annotated[PortfolioTailRiskTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=PortfolioTailRiskTrendGuardCfg)
    profit_concentration_trend_guard: Annotated[ProfitConcentrationTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ProfitConcentrationTrendGuardCfg)
    utilization_trend_guard: Annotated[UtilizationTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=UtilizationTrendGuardCfg)
    regime_shift_guard: Annotated[RegimeShiftGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=RegimeShiftGuardCfg)
    give_back_guard: Annotated[GiveBackGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=GiveBackGuardCfg)
    cost_awareness: Annotated[CostAwarenessCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=CostAwarenessCfg)
    momentum_guard: Annotated[MomentumGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=MomentumGuardCfg)
    utilization_guard: Annotated[UtilizationGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=UtilizationGuardCfg)
    unrealized_loss_guard: Annotated[UnrealizedLossGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=UnrealizedLossGuardCfg)
    unrealized_loss_trend_guard: Annotated[UnrealizedLossTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=UnrealizedLossTrendGuardCfg)
    realized_loss_guard: Annotated[RealizedLossGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=RealizedLossGuardCfg)
    strategy_fee_ratio_guard: Annotated[StrategyFeeRatioGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=StrategyFeeRatioGuardCfg)
    strategy_fee_ratio_trend_guard: Annotated[StrategyFeeRatioTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=StrategyFeeRatioTrendGuardCfg)
    funding_cost_guard: Annotated[FundingCostGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=FundingCostGuardCfg)
    funding_cost_trend_guard: Annotated[FundingCostTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=FundingCostTrendGuardCfg)
    long_short_imbalance_guard: Annotated[LongShortImbalanceGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=LongShortImbalanceGuardCfg)
    strategy_direction_bias_guard: Annotated[StrategyDirectionBiasGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=StrategyDirectionBiasGuardCfg)
    take_profit_ratio_guard: Annotated[TakeProfitRatioGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=TakeProfitRatioGuardCfg)
    win_loss_ratio_guard: Annotated[WinLossRatioGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=WinLossRatioGuardCfg)
    take_profit_pnl_ratio_guard: Annotated[TakeProfitPnlRatioGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=TakeProfitPnlRatioGuardCfg)
    execution_cost_guard: Annotated[ExecutionCostGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ExecutionCostGuardCfg)
    execution_cost_trend_guard: Annotated[ExecutionCostTrendGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=ExecutionCostTrendGuardCfg)
    drawdown_acceleration_guard: Annotated[DrawdownAccelerationGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=DrawdownAccelerationGuardCfg)
    downside_momentum_guard: Annotated[DownsideMomentumGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=DownsideMomentumGuardCfg)
    equity_mode_guard: Annotated[EquityModeGuardCfg, BeforeValidator(_falsy_dict)] = Field(
        default_factory=EquityModeGuardCfg)

    @classmethod
    def from_agi_cfg(cls, agi_cfg: Any) -> "AGITrendGuardConfigs":
        """从 agi_cfg dict 装配（非 dict 按空配置处理）。"""
        return cls.model_validate(agi_cfg if isinstance(agi_cfg, dict) else {})


