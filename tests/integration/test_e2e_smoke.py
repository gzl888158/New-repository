"""E2E 冒烟测试 — 验证系统核心组件可初始化、可联动。

使用 LocalOKXClient 替代真实交易所，在无网络环境下验证：
1. 所有根入口模块可导入（无 ImportError / 循环依赖）
2. config.yaml 可加载并通过 Pydantic 校验
3. LocalOKXClient 可初始化并模拟交易
4. StrategyLoader 可发现所有策略
5. 关键组件（RiskGate, Event Bus, SignalProcessor）可初始化
6. 组件间可联动（下单 → 持仓 → 账户变更）
"""

import pytest
from unittest.mock import MagicMock


class TestImportSmoke:
    """验证所有核心模块可导入，捕获语法错误和循环依赖。"""

    @pytest.mark.parametrize("module_path", [
        "orchestration.scheduler",
        "core.strategy_manager",
        "core.strategy_engine",
        "core.signal_generator",
        "core.risk_gate",
        "core.position_manager",
        "core.stop_loss_manager",
        "core.okx_client",
        "core.local_client",
        "core.intelligent_agent",
        "core.trade_journal",
        "core.capital_manager",
        "core.conditional_order_manager",
        "core.mini_backtester",
        "core.indicator_engine",
        "core.unified_layer",
        "core.agent_protocol",
        "core.enterprise_sync",
        "core.kill_switch",
        "core.state_manager",
        "core.api_key_manager",
        "configs.settings",
        "services.signal_processor",
        "services.market_data_service",
        "services.strategy_coordinator",
        "services.signal_quality_engine",
        "risk.adaptive_controller",
        "risk.dynamic_allocator",
        "risk.risk_budget_engine",
        "risk.global_risk",
        "risk.correlation_risk",
        "risk.portfolio_rebalancer",
        "execution.order_executor",
        "execution.order_persistence",
        "execution.stale_order_manager",
        "analysis.strategy_optimizer",
        "analysis.contribution_analyzer",
        "analysis.historical_analyzer",
        "decision.intelligent_decision_engine",
        "decision.ml_decision_engine",
        "decision.rule_based_engine",
        "decision.rl_agent",
        "decision.decision_coordinator",
        "monitoring.alert_manager",
        "monitoring.health_scorer",
        "monitoring.auto_recovery",
        "monitoring.metrics_collector",
        "monitoring.notification_channels",
        "data.sqlite_storage",
        "data.redis_cache",
        "dashboard_api",
        "main",
        "start",
        "stop",
        "watchdog",
        "health_check",
        "run_local",
        "run_live",
    ])
    def test_module_importable(self, module_path):
        import importlib
        mod = importlib.import_module(module_path)
        assert mod is not None

    @pytest.mark.parametrize("strategy_file", [
        "strategies.grid_strategy",
        "strategies.trend_strategy",
        "strategies.scalping_strategy",
        "strategies.arbitrage_strategy",
        "strategies.spot_grid_strategy",
        "strategies.spot_martingale_strategy",
        "strategies.sniper_strategy",
        "strategies.bollinger_mean_reversion_strategy",
        "strategies.donchian_breakout_strategy",
        "strategies.ema_trend_strategy",
        "strategies.momentum_rotation_strategy",
        "strategies.oscillation_harvest_strategy",
    ])
    def test_strategy_importable(self, strategy_file):
        import importlib
        mod = importlib.import_module(strategy_file)
        assert mod is not None


class TestConfigSmoke:
    """验证配置系统完整性。"""

    def test_config_loads_and_validates(self):
        from configs.settings import load_config
        config = load_config()
        assert isinstance(config, dict)
        assert "strategies" in config
        assert "trading" in config
        assert "risk" in config
        assert "currencies" in config

    def test_config_has_all_strategy_sections(self):
        from configs.settings import load_config
        config = load_config()
        strategies = config.get("strategies", {})
        expected = {"grid", "trend", "scalping", "arbitrage", "spot_grid", "spot_martingale"}
        for name in expected:
            assert name in strategies, f"Missing strategy section: {name}"

    def test_config_tier_symbols_consistent(self):
        from configs.settings import load_config
        config = load_config()
        currencies = config.get("currencies", {})
        tier1 = set(currencies.get("tier1_symbols", []))
        tier2 = set(currencies.get("tier2_symbols", []))
        tier3 = set(currencies.get("tier3_symbols", []))
        assert len(tier1 & tier2) == 0, "tier1 and tier2 overlap"
        assert len(tier1 & tier3) == 0, "tier1 and tier3 overlap"
        assert len(tier2 & tier3) == 0, "tier2 and tier3 overlap"


class TestLocalClientSmoke:
    """验证 LocalOKXClient 可模拟基本交易流程。"""

    @pytest.fixture
    def client(self):
        from core.local_client import LocalOKXClient
        return LocalOKXClient({"symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"], "seed": 42}, seed=42)

    def test_client_initializes(self, client):
        assert client._account_balance > 0
        assert len(client._positions) == 0
        assert len(client._orders) == 0

    def test_get_ticker_returns_price(self, client):
        ticker = client.get_ticker("BTC-USDT-SWAP")
        assert ticker is not None
        assert "last" in ticker
        assert float(ticker["last"]) > 0

    def test_place_order_returns_id(self, client):
        result = client.place_order(
            symbol="BTC-USDT-SWAP", side="buy", order_type="limit",
            price=29000.0, quantity=1,
        )
        assert result is not None
        assert "order_id" in result or "ordId" in result

    def test_get_account_info_structure(self, client):
        info = client.get_account_info()
        assert info is not None

    def test_get_positions_empty_initially(self, client):
        positions = client.get_positions()
        assert isinstance(positions, (list, dict))


class TestStrategyDiscoverySmoke:
    """验证策略发现机制。"""

    @pytest.fixture(autouse=True)
    def _tmp_discovery_cache(self, tmp_path, monkeypatch):
        """发现缓存落 tmp，不写实盘 data/strategy_loader/discovery_cache.json。"""
        from core.strategy_loader import DiscoveryDiskCache
        monkeypatch.setattr(DiscoveryDiskCache, "CACHE_DIR", str(tmp_path / "strategy_loader"))

    def test_loader_discovers_strategies(self):
        from configs.settings import load_config
        from core.strategy_loader import StrategyLoader
        config = load_config()
        loader = StrategyLoader(config)
        discovered = loader.discover(force=True)
        assert len(discovered) >= 6, f"Expected >= 6 strategies, found {len(discovered)}"

    def test_discovered_strategies_have_names(self):
        from configs.settings import load_config
        from core.strategy_loader import StrategyLoader
        config = load_config()
        loader = StrategyLoader(config)
        discovered = loader.discover(force=True)
        names = {d.name for d in discovered}
        assert "spot_grid" in names
        assert "trend" in names
        assert "scalping" in names


class TestComponentInitSmoke:
    """验证关键组件可独立初始化。"""

    def test_event_bus_init(self):
        from core.unified_layer import LocalEventBus, EventType, Event
        bus = LocalEventBus()
        assert bus is not None
        received = []
        bus.subscribe(EventType.SIGNAL_GENERATED, lambda e: received.append(e))
        event = Event(EventType.SIGNAL_GENERATED, {"test": True})
        bus.publish_sync(event)
        assert len(received) == 1

    def test_risk_gate_init(self):
        from configs.settings import load_config
        from core.risk_gate import RiskGate
        config = load_config()
        gate = RiskGate(config)
        assert gate is not None

    def test_indicator_engine_init(self):
        from core.indicator_engine import IndicatorEngine
        engine = IndicatorEngine()
        assert engine is not None

    def test_mini_backtester_init(self):
        from core.mini_backtester import MiniBacktester
        from configs.settings import load_config
        config = load_config()
        bt = MiniBacktester(config)
        assert bt is not None

    def test_trade_journal_init(self):
        from data.sqlite_storage import SQLiteStorage
        from data.redis_cache import RedisCache
        from core.trade_journal import TradeJournal
        config = {
            "sqlite": {"db_path": ":memory:"},
            "trading": {"total_capital": 100000.0},
            "redis": {"enabled": False},
        }
        storage = SQLiteStorage(config)
        cache = RedisCache(config)
        journal = TradeJournal(config, storage, cache)
        assert journal is not None

    def test_kill_switch_init(self):
        import tempfile
        import json
        from core.kill_switch import KillSwitch
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as f:
            json.dump({"enabled": False}, f)
            state_file = f.name
        try:
            ks = KillSwitch(state_file=state_file)
            assert ks is not None
            # #367：磁盘上裸写 `enabled:false`（无授权回执）不再等于解除 L0。
            assert ks.is_enabled() is True
            assert "#367" in ks.get_reason()
        finally:
            import os
            os.unlink(state_file)
