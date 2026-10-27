"""DI 容器单元测试"""
import pytest
from core.di_container import DIContainer, Lifecycle, get_container, ScopeContext


class TestDIContainer:
    """DI 容器基础测试"""
    
    def setup_method(self):
        """每个测试前重置容器"""
        container = get_container()
        container.reset()
    
    def test_singleton_lifecycle(self):
        """单例生命周期：多次解析返回同一实例"""
        container = get_container()
        call_count = 0
        
        def factory():
            nonlocal call_count
            call_count += 1
            return {"id": call_count}
        
        container.register_singleton("service", factory)
        
        instance1 = container.resolve("service")
        instance2 = container.resolve("service")
        
        assert instance1 is instance2
        assert call_count == 1  # 工厂只调用一次
    
    def test_transient_lifecycle(self):
        """瞬态生命周期：每次解析创建新实例"""
        container = get_container()
        call_count = 0
        
        def factory():
            nonlocal call_count
            call_count += 1
            return {"id": call_count}
        
        container.register_transient("service", factory)
        
        instance1 = container.resolve("service")
        instance2 = container.resolve("service")
        
        assert instance1 is not instance2
        assert instance1["id"] == 1
        assert instance2["id"] == 2
        assert call_count == 2
    
    def test_scoped_lifecycle(self):
        """作用域生命周期：同一作用域内返回同一实例"""
        container = get_container()
        call_count = 0
        
        def factory():
            nonlocal call_count
            call_count += 1
            return {"id": call_count}
        
        container.register_scoped("service", factory)
        
        # 作用域 1
        with container.begin_scope("scope1"):
            instance1 = container.resolve("service")
            instance2 = container.resolve("service")
            assert instance1 is instance2
            assert call_count == 1
        
        # 作用域 2
        with container.begin_scope("scope2"):
            instance3 = container.resolve("service")
            assert instance3 is not instance1
            assert call_count == 2
    
    def test_scoped_outside_scope_raises(self):
        """作用域服务在作用域外解析应抛出异常"""
        container = get_container()
        container.register_scoped("service", lambda: "instance")
        
        with pytest.raises(RuntimeError, match="outside of scope"):
            container.resolve("service")
    
    def test_unregistered_service_raises(self):
        """解析未注册服务应抛出 KeyError"""
        container = get_container()
        
        with pytest.raises(KeyError, match="not registered"):
            container.resolve("nonexistent")
    
    def test_circular_dependency_detection(self):
        """循环依赖检测"""
        container = get_container()
        
        # 创建循环依赖：A -> B -> A
        def factory_a():
            return container.resolve("b")
        
        def factory_b():
            return container.resolve("a")
        
        container.register_singleton("a", factory_a, dependencies=["b"])
        container.register_singleton("b", factory_b, dependencies=["a"])
        
        with pytest.raises(RuntimeError, match="Circular dependency"):
            container.resolve("a")
    
    def test_dependency_graph(self):
        """依赖图可视化"""
        container = get_container()
        
        container.register_singleton("a", lambda: "a", dependencies=["b", "c"])
        container.register_singleton("b", lambda: "b", dependencies=["c"])
        container.register_singleton("c", lambda: "c", dependencies=[])
        
        graph = container.get_dependency_graph()
        
        assert graph["a"] == ["b", "c"]
        assert graph["b"] == ["c"]
        assert graph["c"] == []
    
    def test_is_registered(self):
        """检查服务是否已注册"""
        container = get_container()
        
        assert not container.is_registered("service")
        
        container.register_singleton("service", lambda: "instance")
        
        assert container.is_registered("service")
    
    def test_get_registered_services(self):
        """获取已注册服务列表"""
        container = get_container()
        
        container.register_singleton("a", lambda: "a")
        container.register_singleton("b", lambda: "b")
        container.register_singleton("c", lambda: "c")
        
        services = container.get_registered_services()
        
        assert set(services) == {"a", "b", "c"}
    
    def test_nested_scopes(self):
        """嵌套作用域"""
        container = get_container()
        call_count = 0
        
        def factory():
            nonlocal call_count
            call_count += 1
            return {"id": call_count}
        
        container.register_scoped("service", factory)
        
        with container.begin_scope("outer"):
            instance1 = container.resolve("service")
            
            with container.begin_scope("inner"):
                instance2 = container.resolve("service")
                assert instance2 is not instance1  # 不同作用域，不同实例
            
            instance3 = container.resolve("service")
            assert instance3 is instance1  # 回到外层作用域，同一实例
    
    def test_singleton_with_dependencies(self):
        """带依赖的单例服务"""
        container = get_container()
        
        container.register_singleton("dep", lambda: "dependency")
        container.register_singleton(
            "service",
            lambda: f"service with {container.resolve('dep')}",
            dependencies=["dep"]
        )
        
        result = container.resolve("service")
        assert result == "service with dependency"
    
    def test_reset_clears_all_state(self):
        """重置应清除所有状态"""
        container = get_container()
        
        container.register_singleton("service", lambda: "instance")
        container.resolve("service")
        
        container.reset()
        
        assert not container.is_registered("service")
        assert container.get_registered_services() == []


class TestScopeContext:
    """作用域上下文管理器测试"""
    
    def setup_method(self):
        container = get_container()
        container.reset()
    
    def test_scope_context_manager(self):
        """作用域上下文管理器正确设置和清理"""
        container = get_container()
        container.register_scoped("service", lambda: "instance")
        
        assert container._current_scope is None
        
        with container.begin_scope("test_scope"):
            assert container._current_scope == "test_scope"
            container.resolve("service")
        
        assert container._current_scope is None
        assert "test_scope" not in container._scoped_instances
    
    def test_nested_scope_context(self):
        """嵌套作用域上下文"""
        container = get_container()
        container.register_scoped("service", lambda: "instance")
        
        with container.begin_scope("outer"):
            assert container._current_scope == "outer"
            
            with container.begin_scope("inner"):
                assert container._current_scope == "inner"
            
            assert container._current_scope == "outer"
        
        assert container._current_scope is None


class TestDIContainerSingleton:
    """容器单例模式测试"""
    
    def test_container_is_singleton(self):
        """容器本身是单例"""
        container1 = get_container()
        container2 = get_container()
        
        assert container1 is container2
    
    def test_container_thread_safety(self):
        """容器线程安全"""
        import threading
        
        container = get_container()
        container.reset()
        
        results = []
        errors = []
        
        def register_and_resolve(service_id):
            try:
                container.register_singleton(
                    f"service_{service_id}",
                    lambda: f"instance_{service_id}"
                )
                instance = container.resolve(f"service_{service_id}")
                results.append(instance)
            except Exception as e:
                errors.append(e)
        
        threads = [
            threading.Thread(target=register_and_resolve, args=(i,))
            for i in range(10)
        ]
        
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        
        assert len(errors) == 0
        assert len(results) == 10
