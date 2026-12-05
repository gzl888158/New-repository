"""AGI 信号链生产装配，避免 Scheduler 巨型配置层继续扩张。"""
from decision.confidence_calibrator import ConfidenceCalibrator
from decision.signal_decision_context import validate_decision_context
from execution.agi_signal_guard import wire_agi_execution_guard
from services.agi_signal_context import AgiSignalContextService


def wire_agi_signal_chain(scheduler, copy_position_analysis=None) -> None:
    config = scheduler.config
    scheduler.copy_position_analysis = copy_position_analysis
    calibration = (config.get("agi_signal", {}) or {}).get("calibration", {}) or {}
    scheduler.direction_calibrator = ConfidenceCalibrator(
        {"confidence_calibrator": dict(calibration)})
    scheduler.trade_journal.set_direction_calibrator(scheduler.direction_calibrator)
    scheduler.agi_signal_context_service = AgiSignalContextService(
        config,
        regime_engine=scheduler.market_regime_engine,
        direction_calibrator=scheduler.direction_calibrator,
        copy_position_provider=copy_position_analysis,
    )
    scheduler.signal_processor._decision_context_service = scheduler.agi_signal_context_service
    wire_agi_execution_guard(scheduler.order_executor, validate_decision_context)
