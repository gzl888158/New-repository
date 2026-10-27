"""Event bus 工厂和 DI 集成测试"""
import pytest
from core import get_event_bus, EventType, Event
from core.di_container import get_container, register_core_services


class TestEventBusFactory:
    """Event bus 工厂函数测试"""
    
    def test_get_event_bus_returns_singleton(self):
        """get_event_bus 返回单例"""
        bus1 = get_event_bus()
        bus2 = get_event_bus()
        
        assert bus1 is bus2
    
    def test_get_event_bus_with_config(self):
        """首次调用可传入配置"""
        # 重置全局状态
        import core.unified_layer as ul
        ul._unified_layer = None
        
        bus = get_event_bus({})
        assert bus is not None
    
    def test_event_bus_can_subscribe_and_publish(self):
        """事件总线可以订阅和发布"""
        bus = get_event_bus()
        received = []
        
        def handler(event):
            received.append(event)
        
        bus.subscribe(EventType.ORDER_PLACED, handler)
        
        event = Event(EventType.ORDER_PLACED, {"order_id": "test123"})
        bus.publish_sync(event)
        
        assert len(received) == 1
        assert received[0].event_type == EventType.ORDER_PLACED
        
        # 清理
        bus.unsubscribe(EventType.ORDER_PLACED, handler)


class TestEventBusDIIntegration:
    """Event bus DI 容器集成测试"""
    
    def setup_method(self):
        """每个测试前重置容器"""
        container = get_container()
        container.reset()
    
    def test_event_bus_registered_in_container(self):
        """事件总线注册到容器"""
        container = get_container()
        register_core_services(container)
        
        assert container.is_registered("event_bus")
    
    def test_container_resolves_event_bus(self):
        """容器可以解析事件总线"""
        container = get_container()
        register_core_services(container)
        
        bus = container.resolve("event_bus")
        assert bus is not None
    
    def test_container_returns_same_event_bus_instance(self):
        """容器返回相同的事件总线实例"""
        container = get_container()
        register_core_services(container)
        
        bus1 = container.resolve("event_bus")
        bus2 = container.resolve("event_bus")
        
        assert bus1 is bus2
    
    def test_container_event_bus_matches_factory(self):
        """容器解析的事件总线与工厂函数返回相同"""
        container = get_container()
        register_core_services(container)
        
        bus_from_container = container.resolve("event_bus")
        bus_from_factory = get_event_bus()
        
        assert bus_from_container is bus_from_factory
    
    def test_event_bus_in_dependency_graph(self):
        """事件总线在依赖图中"""
        container = get_container()
        register_core_services(container)
        
        graph = container.get_dependency_graph()
        assert "event_bus" in graph


class TestCoreFactoriesDIIntegration:
    """核心工厂 DI 集成测试"""
    
    def setup_method(self):
        """每个测试前重置容器"""
        container = get_container()
        container.reset()
    
    def test_indicator_engine_registered(self):
        """指标引擎注册到容器"""
        container = get_container()
        register_core_services(container)
        
        assert container.is_registered("indicator_engine")
    
    def test_strategy_engine_registered_with_dependencies(self):
        """策略引擎注册并声明依赖"""
        container = get_container()
        register_core_services(container)
        
        assert container.is_registered("strategy_engine")
        graph = container.get_dependency_graph()
        assert "indicator_engine" in graph["strategy_engine"]
    
    def test_capital_manager_registered(self):
        """资金管理器注册"""
        container = get_container()
        register_core_services(container)
        
        assert container.is_registered("capital_manager")
    
    def test_risk_gate_registered_with_dependencies(self):
        """风控门注册并声明依赖"""
        container = get_container()
        register_core_services(container)
        
        assert container.is_registered("risk_gate")
        graph = container.get_dependency_graph()
        assert "capital_manager" in graph["risk_gate"]
    
    def test_all_core_services_in_dependency_graph(self):
        """所有核心服务在依赖图中"""
        container = get_container()
        register_core_services(container)

        graph = container.get_dependency_graph()
        expected_services = {"event_bus", "indicator_engine", "strategy_engine", "capital_manager", "risk_gate"}
        assert expected_services.issubset(set(graph.keys()))


class TestCoreServiceTableRegistration:
    """_CORE_SERVICE_TABLE 全量注册测试（Phase 3-2：31 个 get_* 工厂迁移 DI 容器）"""

    def setup_method(self):
        container = get_container()
        container.reset()

    def test_service_table_entries_resolvable(self):
        """注册表每行 (模块, 工厂) 均真实存在，防止表腐烂"""
        import importlib
        from core.di_container import _CORE_SERVICE_TABLE

        assert len(_CORE_SERVICE_TABLE) >= 36  # 5 原有 + 31 迁移
        for name, module_path, factory_name, deps in _CORE_SERVICE_TABLE:
            module = importlib.import_module(module_path)
            assert callable(getattr(module, factory_name)), f"{name}: {module_path}.{factory_name} 不可调用"
            assert isinstance(deps, list)

    def test_all_table_services_registered(self):
        """注册后表中全部服务名均可查询且依赖图包含"""
        from core.di_container import _CORE_SERVICE_TABLE

        container = get_container()
        register_core_services(container)

        registered = set(container.get_registered_services())
        table_names = {row[0] for row in _CORE_SERVICE_TABLE}
        assert table_names.issubset(registered)
        assert table_names.issubset(set(container.get_dependency_graph().keys()))

    @pytest.mark.parametrize("service_name,factory_path", [
        ("event_bus", "core.unified_layer.get_event_bus"),
        ("health_checker", "core.health_checker.get_health_checker"),
        ("alert_registry", "core.alert_registry.get_alert_registry"),
        ("strategy_audit_logger", "core.strategy_audit.get_strategy_audit_logger"),
        ("log_redactor", "core.log_redactor.get_log_redactor"),
    ])
    def test_container_resolve_matches_factory_identity(self, service_name, factory_path):
        """容器解析与直接调用 get_* 工厂返回同一实例（兼容 shim 语义）"""
        import importlib

        container = get_container()
        register_core_services(container)

        module_path, factory_name = factory_path.rsplit(".", 1)
        factory = getattr(importlib.import_module(module_path), factory_name)
        assert container.resolve(service_name) is factory()

    def test_reregister_is_idempotent(self):
        """重复注册不抛错且实例不变"""
        container = get_container()
        register_core_services(container)
        first = container.resolve("event_bus")
        register_core_services(container)
        assert container.resolve("event_bus") is first


class TestEventBusBackwardCompatibility:
    """Event bus 向后兼容性测试"""
    
    def test_unified_layer_still_provides_event_bus(self):
        """UnifiedAbstractionLayer 仍然提供事件总线"""
        from core import get_unified_layer
        
        layer = get_unified_layer()
        bus = layer.event_bus
        
        assert bus is not None
        assert bus is get_event_bus()
    
    def test_setter_injection_still_works(self):
        """setter 注入仍然有效"""
        from core import get_unified_layer
        
        class MockComponent:
            def __init__(self):
                self._event_bus = None
            
            def set_event_bus(self, bus):
                self._event_bus = bus
        
        component = MockComponent()
        bus = get_unified_layer().event_bus
        component.set_event_bus(bus)
        
        assert component._event_bus is bus
