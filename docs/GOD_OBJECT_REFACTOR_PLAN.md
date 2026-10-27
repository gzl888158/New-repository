# God Object Refactor Plan

## Status: PLANNED (Requires Dedicated Sessions)

These refactors are high-risk due to massive coupling and external dependencies. Each requires:
- Dedicated session with focused attention
- Comprehensive testing before/after
- Incremental extraction with API preservation
- Rollback plan at each step

---

## 1. scheduler.py (6,561 lines → core/scheduler/ package)

### Current Structure
- **Class**: `TradingScheduler`
- **Methods**: 100+
- **__init__**: 200+ lines, instantiates 50+ components
- **Responsibilities**: Component lifecycle, monitoring loops, signal routing, risk coordination, AGI orchestration

### Extraction Strategy

#### Phase 1: Extract Monitoring Loops → `scheduler/monitoring_loops.py`
Extract these self-contained async loops into a `MonitoringLoops` class:
- `_daily_review_loop`
- `_daily_report_loop`
- `_contract_risk_scan_loop`
- `_algo_orders_maintenance_loop`
- `_position_risk_monitor_loop`
- `_trailing_tp_monitor_loop`
- `_health_scoring_loop`
- `_monitoring_loop`
- `_compliance_check_loop`
- `_auto_recovery_loop`
- `_health_check`
- `_debounce_stats_export_loop`

**Dependencies to inject**: All component references (okx_client, alert_manager, risk_gate, etc.)
**Risk**: MEDIUM - loops access many instance vars but are logically isolated

#### Phase 2: Extract Signal Routing → `scheduler/signal_router.py`
Extract signal processing methods:
- `_setup_signal_routing`
- `_process_signal`
- `_handle_signal_receive`
- `_handle_signal_validation`
- `_handle_decision_making`
- `_handle_order_generation`
- `_handle_order_placement`
- `_handle_execution_monitoring`
- `_handle_settlement`
- `_on_strategy_signal`

**Dependencies**: signal_processor, strategy_coordinator, order_executor
**Risk**: HIGH - deeply coupled to signal flow

#### Phase 3: Extract AGI Orchestration → `scheduler/agi_orchestrator.py`
Extract AGI-related loops:
- `_agi_orchestrator_loop`
- `_ops_self_heal_loop`
- `_top_level_agi_loop`
- `_compute_feedback_loop`
- `_idle_cash_deployer`
- `_reallocate_deployer`
- `_close_position_deployer`
- `_param_adjust_deployer`
- `_strategy_pause_deployer`
- `_strategy_resume_deployer`

**Dependencies**: intelligent_agent, top_level_agi, allocation_agent
**Risk**: MEDIUM - logically cohesive

#### Phase 4: Extract Lifecycle → `scheduler/lifecycle.py`
Extract start/stop/shutdown:
- `start` (287 lines)
- `shutdown` (255 lines)
- `_cancel_all_tasks`
- `_emergency_close_all`
- `_emergency_stop_strategies`

**Dependencies**: All components
**Risk**: HIGH - critical path, must preserve exact behavior

#### Phase 5: Composition Root
Remaining `TradingScheduler` becomes a thin composition root:
- `__init__`: Component instantiation only
- Delegates loops to `MonitoringLoops`
- Delegates signal routing to `SignalRouter`
- Delegates AGI to `AGIOrchestrator`
- Delegates lifecycle to `Lifecycle`

**Target**: 6,561 lines → ~1,500 lines (composition) + 4 modules (~1,200 lines each)

---

## 2. order_executor.py (7,620 lines → execution/order_executor/ package)

### Current Structure
- **Class**: `OrderExecutor`
- **Methods**: 140
- **__init__**: 200+ lines, many injected dependencies
- **Responsibilities**: Order placement, fill handling, TP/SL management, leverage, reconciliation

### Extraction Strategy

#### Phase 1: Extract Order Submission → `order_executor/order_submitter.py`
Extract order placement methods:
- `handle_signal` (269 lines)
- `_execute_order_impl` (1,531 lines - largest method)
- `_place_order`
- `_submit_order`
- `_ensure_trading_balance`
- `_setup_leverage`

**Dependencies**: okx_client, risk_gate, capital_manager, slippage_optimizer
**Risk**: HIGH - core execution path

#### Phase 2: Extract Fill Handling → `order_executor/fill_handler.py`
Extract fill processing:
- `_handle_partial_fill` (161 lines)
- `_handle_fill`
- `_process_fill_event`
- `_track_active_orders` (813 lines)
- `_reconcile_pending_orders`

**Dependencies**: trade_journal, event_bus, fill_quality_tracker
**Risk**: MEDIUM - logically isolated

#### Phase 3: Extract TP/SL Management → `order_executor/tp_sl_manager.py`
Extract conditional order methods:
- `_place_conditional_orders` (175 lines)
- `_place_staged_take_profit` (158 lines)
- `_place_stop_loss`
- `_cancel_stop_loss_order`
- `_rebuild_stale_grid`
- `heartbeat_check`

**Dependencies**: conditional_order_manager, adaptive_tp_sl_engine, stop_loss_manager
**Risk**: MEDIUM - cohesive subsystem

#### Phase 4: Extract Leverage & Position Sizing → `order_executor/leverage_manager.py`
Extract leverage methods:
- `_compute_unified_position_size` (151 lines)
- `_setup_leverage`
- `_leverage_cache` management
- `_get_dynamic_leverage`

**Dependencies**: account_manager, config
**Risk**: LOW - mostly computational

#### Phase 5: Composition Root
Remaining `OrderExecutor` becomes thin coordinator:
- `__init__`: Dependency injection
- Delegates to 4 specialized managers
- Preserves external API

**Target**: 7,620 lines → ~1,500 lines (composition) + 4 modules (~1,500 lines each)

---

## 3. dashboard_api.py (13,689 lines → dashboard/ package)

### Current Structure
- **Module-level functions**: 100+ Flask route handlers
- **Responsibilities**: REST API, WebSocket, data aggregation, visualization

### Extraction Strategy

#### Phase 1: Extract Route Groups → `dashboard/routes/`
Group routes by domain:
- `routes/account.py` - Account info, equity, PnL
- `routes/positions.py` - Position management
- `routes/orders.py` - Order placement, cancellation
- `routes/strategies.py` - Strategy status, configuration
- `routes/risk.py` - Risk metrics, limits
- `routes/monitoring.py` - Health, alerts, metrics
- `routes/config.py` - Configuration management
- `routes/analysis.py` - Historical analysis, reports

**Risk**: LOW - routes are independent

#### Phase 2: Extract Data Aggregation → `dashboard/aggregators/`
Extract data fetching logic:
- `aggregators/account_aggregator.py`
- `aggregators/position_aggregator.py`
- `aggregators/metrics_aggregator.py`

**Risk**: LOW - pure functions

#### Phase 3: Extract WebSocket → `dashboard/websocket.py`
Extract WebSocket handlers:
- Connection management
- Event subscriptions
- Real-time updates

**Risk**: MEDIUM - stateful

#### Phase 4: Flask App Factory
Remaining `dashboard_api.py` becomes app factory:
- `create_app()` - Flask app initialization
- Route registration
- Middleware setup

**Target**: 13,689 lines → ~500 lines (app factory) + routes (~1,500 lines each)

---

## Execution Order

1. **dashboard_api.py** - Lowest risk, most modular
2. **order_executor.py** - Medium risk, clear subsystems
3. **scheduler.py** - Highest risk, most coupled

## Testing Strategy

For each refactor:
1. **Baseline**: Run full test suite, record coverage
2. **Extract**: Move code to new module, preserve API via re-exports
3. **Verify**: Run full test suite, ensure 100% pass + same coverage
4. **Iterate**: Repeat for next extraction
5. **Cleanup**: Remove re-exports, update all call sites

## Rollback Plan

- Git tag before each phase
- Feature flag for new module imports (if needed)
- Preserve old module as thin wrapper during transition

---

## Current Session Work

**Completed**:
- ✅ Task #1: Dead code cleanup
- ✅ Task #2: CI coverage gating
- ✅ Task #3: Strategy test gaps
- ✅ Task #6: ConfigManager unification

**Deferred** (this plan):
- ⏸ Task #4: dashboard_api.py split
- ⏸ Task #5: scheduler.py split
- ⏸ Task #7: order_executor.py split

**Recommendation**: Execute one phase per dedicated session with full testing between phases.
