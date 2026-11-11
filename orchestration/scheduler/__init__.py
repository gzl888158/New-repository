"""
Core Scheduler Package — TradingScheduler decomposition.

TradingScheduler is split into mixin classes for maintainability:
  _scheduler.py       — __init__, start, shutdown + class assembly
  _task_infra.py      — task registration, CPU binding, loop intervals
  _emergency.py       — emergency close-all / stop strategies
  _risk_monitor.py    — position risk, trailing TP, profit lock, freeze
  _risk_gate_sync.py  — risk gate sync, position reconciliation, overrides
  _monitoring.py      — health scoring, auto-recovery, compliance, observability
  _analysis.py        — analysis, optimization, contribution, param opt loops
  _decision_loops.py  — decision engine, coordinator, rule/ml/rl maintenance
  _agi_orchestrator.py — AGI orchestrator, deployers, kill switch, feedback
  _signal_pipeline.py — signal handling, daily review/report, risk events
"""

from orchestration.scheduler._scheduler import TradingScheduler

scheduler = None

__all__ = ["TradingScheduler", "scheduler"]
