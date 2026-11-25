"""
Dashboard API Package — Modular Flask routes for trading system dashboard.

Extracted from monolithic dashboard_api.py (13.7K lines) to improve maintainability.
Each module contains a cohesive group of routes with a `register_routes(app)` function.
"""
from .sandbox_routes import register_routes as register_sandbox_routes
from .portfolio_routes import register_routes as register_portfolio_routes
from .algo_orders_routes import register_routes as register_algo_orders_routes
from .dashboard_routes import register_routes as register_dashboard_routes
from .risk_budget_routes import register_routes as register_risk_budget_routes
from .rule_engine_routes import register_routes as register_rule_engine_routes
from .ml_routes import register_routes as register_ml_routes
from .rl_routes import register_routes as register_rl_routes
from .param_opt_routes import register_routes as register_param_opt_routes
from .strategy_manager_routes import register_routes as register_strategy_manager_routes
from .learning_routes import register_routes as register_learning_routes
from .coordinator_routes import register_routes as register_coordinator_routes
from .loader_routes import register_routes as register_loader_routes
from .review_routes import register_routes as register_review_routes
from .market_data_routes import register_routes as register_market_data_routes
from .events_routes import register_routes as register_events_routes
from .intervention_routes import register_routes as register_intervention_routes
from .allocation_routes import register_routes as register_allocation_routes
from .auth_routes import register_routes as register_auth_routes
from .core_data_routes import register_routes as register_core_data_routes
from .system_routes import register_routes as register_system_routes
from .alignment_routes import register_routes as register_alignment_routes
from .execution_routes import register_routes as register_execution_routes
from .report_routes import register_routes as register_report_routes
from .risk_routes import register_routes as register_risk_routes
from .ops_routes import register_routes as register_ops_routes
from .tp_sl_routes import register_routes as register_tp_sl_routes
from .dashboard_routes import inject_dashboard_dependencies, get_dashboard_engine

__all__ = [
    "register_sandbox_routes",
    "register_portfolio_routes",
    "register_algo_orders_routes",
    "register_dashboard_routes",
    "register_risk_budget_routes",
    "register_rule_engine_routes",
    "register_ml_routes",
    "register_rl_routes",
    "register_param_opt_routes",
    "register_strategy_manager_routes",
    "register_learning_routes",
    "register_coordinator_routes",
    "register_loader_routes",
    "register_review_routes",
    "register_market_data_routes",
    "register_events_routes",
    "register_intervention_routes",
    "register_allocation_routes",
    "register_auth_routes",
    "register_core_data_routes",
    "register_system_routes",
    "register_alignment_routes",
    "register_execution_routes",
    "register_report_routes",
    "register_risk_routes",
    "register_ops_routes",
    "register_tp_sl_routes",
    "inject_dashboard_dependencies",
    "get_dashboard_engine",
]
