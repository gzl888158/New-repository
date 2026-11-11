"""
轻量级依赖注入容器

设计目标：
1. 与现有 get_* 单例工厂模式兼容
2. 支持 singleton/scoped/transient 生命周期
3. 提供依赖图可视化
4. 循环依赖检测
5. 懒加载初始化

使用示例：
    container = DIContainer()
    container.register_singleton("indicator_engine", get_indicator_engine)
    container.register_singleton("strategy_engine", get_strategy_engine)
    
    engine = container.resolve("strategy_engine")
"""
from typing import Dict, Any, Callable, Optional, TypeVar, Set, List
from enum import Enum
from dataclasses import dataclass, field
import importlib
import threading
from loguru import logger


class Lifecycle(Enum):
    SINGLETON = "singleton"  # 全局单例
    SCOPED = "scoped"        # 作用域内单例（如每个请求）
    TRANSIENT = "transient"  # 每次创建新实例


@dataclass
class ServiceRegistration:
    """服务注册信息"""
    name: str
    factory: Callable
    lifecycle: Lifecycle
    dependencies: List[str] = field(default_factory=list)
    instance: Any = None
    initialized: bool = False


T = TypeVar('T')


class DIContainer:
    """依赖注入容器"""

    _instance: Optional["DIContainer"] = None
    _lock = threading.RLock()

    def __new__(cls) -> "DIContainer":
        """单例模式"""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self._registrations: Dict[str, ServiceRegistration] = {}
        self._scoped_instances: Dict[str, Dict[str, Any]] = {}  # scope_id -> {name -> instance}
        self._current_scope: Optional[str] = None
        self._resolution_stack: Set[str] = set()  # 循环依赖检测
        self._container_lock = threading.RLock()
        self._initialized = True

    def _register(
        self, name: str, factory: Callable, lifecycle: Lifecycle, dependencies: List[str] = None
    ) -> "DIContainer":
        with self._container_lock:
            self._registrations[name] = ServiceRegistration(
                name=name, factory=factory, lifecycle=lifecycle, dependencies=dependencies or []
            )
        return self

    def register_singleton(self, name: str, factory: Callable, dependencies: List[str] = None) -> "DIContainer":
        """注册单例服务"""
        return self._register(name, factory, Lifecycle.SINGLETON, dependencies)

    def register_scoped(self, name: str, factory: Callable, dependencies: List[str] = None) -> "DIContainer":
        """注册作用域服务"""
        return self._register(name, factory, Lifecycle.SCOPED, dependencies)

    def register_transient(self, name: str, factory: Callable, dependencies: List[str] = None) -> "DIContainer":
        """注册瞬态服务"""
        return self._register(name, factory, Lifecycle.TRANSIENT, dependencies)

    def resolve(self, name: str) -> Any:
        """解析服务实例"""
        with self._container_lock:
            if name not in self._registrations:
                raise KeyError(f"Service '{name}' not registered")

            reg = self._registrations[name]

            # 循环依赖检测
            if name in self._resolution_stack:
                cycle = " -> ".join(list(self._resolution_stack) + [name])
                raise RuntimeError(f"Circular dependency detected: {cycle}")

            # 根据生命周期返回实例
            if reg.lifecycle == Lifecycle.SINGLETON:
                if not reg.initialized:
                    self._resolution_stack.add(name)
                    try:
                        reg.instance = reg.factory()
                        reg.initialized = True
                    finally:
                        self._resolution_stack.discard(name)
                return reg.instance

            elif reg.lifecycle == Lifecycle.SCOPED:
                if self._current_scope is None:
                    raise RuntimeError("Scoped service resolved outside of scope")

                scope_key = self._current_scope
                if scope_key not in self._scoped_instances:
                    self._scoped_instances[scope_key] = {}

                scope = self._scoped_instances[scope_key]
                if name not in scope:
                    self._resolution_stack.add(name)
                    try:
                        scope[name] = reg.factory()
                    finally:
                        self._resolution_stack.discard(name)
                return scope[name]

            else:  # TRANSIENT
                self._resolution_stack.add(name)
                try:
                    return reg.factory()
                finally:
                    self._resolution_stack.discard(name)

    def begin_scope(self, scope_id: str) -> "ScopeContext":
        """开始作用域"""
        return ScopeContext(self, scope_id)

    def get_dependency_graph(self) -> Dict[str, List[str]]:
        """获取依赖图"""
        return {
            name: reg.dependencies
            for name, reg in self._registrations.items()
        }

    def get_registered_services(self) -> List[str]:
        """获取已注册服务列表"""
        return list(self._registrations.keys())

    def is_registered(self, name: str) -> bool:
        """检查服务是否已注册"""
        return name in self._registrations

    def reset(self):
        """重置容器（主要用于测试）"""
        with self._container_lock:
            self._registrations.clear()
            self._scoped_instances.clear()
            self._current_scope = None
            self._resolution_stack.clear()


class ScopeContext:
    """作用域上下文管理器"""

    def __init__(self, container: DIContainer, scope_id: str):
        self.container = container
        self.scope_id = scope_id
        self._previous_scope: Optional[str] = None

    def __enter__(self):
        self._previous_scope = self.container._current_scope
        self.container._current_scope = self.scope_id
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.container._current_scope = self._previous_scope
        # 清理作用域实例
        if self.scope_id in self.container._scoped_instances:
            del self.container._scoped_instances[self.scope_id]
        return False


# 全局容器实例
def get_container() -> DIContainer:
    """获取全局 DI 容器"""
    return DIContainer()


# 核心服务注册表：(服务名, 模块路径, 工厂函数名, 依赖列表)
# get_* 工厂保留为兼容 shim——容器经工厂解析，与直接调用工厂返回同一单例，调用点零改动。
# 依赖边仅声明已核实关系（informational，resolve 不做自动注入）。
_CORE_SERVICE_TABLE = [
    ("event_bus", "core.unified_layer", "get_event_bus", []),
    ("indicator_engine", "core.indicator_engine", "get_indicator_engine", []),
    ("strategy_engine", "core.strategy_engine", "get_strategy_engine", ["indicator_engine"]),
    ("capital_manager", "core.capital_manager", "get_capital_manager", []),
    ("risk_gate", "core.risk_gate", "get_risk_gate", ["capital_manager"]),
    ("unified_layer", "core.unified_layer", "get_unified_layer", ["event_bus"]),
    ("global_state", "core.state_manager", "get_global_state", []),
    ("signal_generator", "core.signal_generator", "get_signal_generator", []),
    ("strategy_loader", "core.strategy_loader", "get_strategy_loader", []),
    ("strategy_manager", "core.strategy_manager", "get_strategy_manager", []),
    ("strategy_container", "core.strategy_container", "get_strategy_container", []),
    ("strategy_audit_logger", "core.strategy_audit", "get_strategy_audit_logger", []),
    ("alert_registry", "core.alert_registry", "get_alert_registry", []),
    ("apm_monitor", "core.apm_monitor", "get_apm_monitor", []),
    ("pipeline_latency_tracker", "core.apm_monitor", "get_pipeline_latency_tracker", []),
    ("compliance_checker", "core.compliance_checker", "get_compliance_checker", []),
    ("compute_scheduler", "core.compute_scheduler", "get_compute_scheduler", []),
    ("sync_engine", "core.enterprise_sync", "get_sync_engine", []),
    ("grid_adaptive_engine", "core.grid_adaptive_utilization", "get_grid_adaptive_engine", []),
    ("health_checker", "core.health_checker", "get_health_checker", []),
    ("metrics_pipeline", "core.metrics_pipeline", "get_metrics_pipeline", []),
    ("mini_backtester", "core.mini_backtester", "get_mini_backtester", []),
    ("notification_dispatcher", "core.notification_dispatcher", "get_notification_dispatcher", []),
    ("paper_trading_bridge", "sandbox.paper_trading_bridge", "get_paper_trading_bridge", []),
    ("portfolio_optimizer", "core.portfolio_optimizer", "get_portfolio_optimizer", []),
    ("position_planner", "core.position_planner", "get_position_planner", []),
    ("log_redactor", "core.log_redactor", "get_log_redactor", []),
    ("metrics_collector", "monitoring.metrics_collector", "get_metrics_collector", []),
    ("contribution_analyzer", "analysis.contribution_analyzer", "get_contribution_analyzer", []),
    ("intelligent_decision_engine", "decision.intelligent_decision_engine", "get_intelligent_decision_engine", []),
    ("ml_decision_engine", "decision.ml_decision_engine", "get_ml_decision_engine", []),
    ("rl_agent", "decision.rl_agent", "get_rl_agent", []),
    ("diversification_optimizer", "risk.diversification_optimizer", "get_diversification_optimizer", []),
    ("dynamic_allocator", "risk.dynamic_allocator", "get_dynamic_allocator", []),
    ("risk_budget_engine", "risk.risk_budget_engine", "get_risk_budget_engine", []),
    ("sandbox_manager", "sandbox.sandbox_manager", "get_sandbox_manager", []),
]


def register_core_services(container: DIContainer = None):
    """注册核心服务到容器：全部 get_* 单例工厂经 _CORE_SERVICE_TABLE 批量注册。

    工厂保留为兼容 shim，容器解析与直接调用工厂返回同一实例；任一模块导入失败即抛出（fail-closed）。
    """
    if container is None:
        container = get_container()
    for name, module_path, factory_name, deps in _CORE_SERVICE_TABLE:
        factory = getattr(importlib.import_module(module_path), factory_name)
        container.register_singleton(name, factory, deps)
    logger.info(f"Core services registered to DI container: {len(_CORE_SERVICE_TABLE)} services")
    return container
