"""
生产级仪表板 V3.0 集成测试
================================
测试覆盖：
1. DashboardEngine 初始化与配置
2. 数据模型创建
3. 账户快照获取（模拟数据）
4. 权益曲线计算
5. 策略对比数据聚合
6. 持仓分布多维分析
7. 风险水位计算
8. 缓存机制
9. 策略推断
10. 快照持久化
11. 依赖注入
12. 一键全量获取
13. 边界条件
14. 热更新配置
15. 历史表现统计 (V3.0)
16. 资金效率指标 (V3.0)
17. 活跃告警检测 (V3.0)
18. 资金费率趋势 (V3.0)
19. 订单簿摘要 (V3.0)
20. 策略热力图 (V3.0)
21. 市场概览 (V3.0)
22. 全量数据包含V3.0模块 (V3.0)
"""

import os
import sys
import json
import time
import sqlite3
import threading
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch, PropertyMock

# 添加项目根目录到路径
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core.dashboard_engine import (
    DashboardEngine, AccountSnapshot, EquityCurvePoint,
    StrategyMetric, PositionItem, RiskMetrics,
    HistoricalPerformance, CapitalEfficiencyMetrics,
    ActiveAlert, FundingTrendItem, OrderbookSummary,
    StrategyHeatmapCell, MarketOverview,
)


class MockOKXClient:
    """模拟OKX客户端"""
    def fetch_account(self):
        return {
            "totalEq": "5000.00",
            "details": [{"ccy": "USDT", "availBal": "3000.00", "frozenBal": "100.00", "eq": "5000.00"}]
        }

    def fetch_positions(self):
        return [
            {"instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "0.1", "avgPx": "65000.0", "markPx": "66000.0",
             "liqPx": "55000.0", "margin": "2000.00", "upl": "100.00", "lever": "5", "maintMargin": "50.00",
             "notionalUsd": "6500.00", "fundingRate": "0.0001"},
            {"instId": "ETH-USDT-SWAP", "posSide": "short", "pos": "1.0", "avgPx": "3500.0", "markPx": "3400.0",
             "liqPx": "5000.0", "margin": "500.00", "upl": "100.00", "lever": "3", "maintMargin": "20.00",
             "notionalUsd": "3400.00", "fundingRate": "-0.00005"},
            {"instId": "SOL-USDT-SWAP", "posSide": "long", "pos": "0", "avgPx": "0", "markPx": "0",
             "liqPx": "0", "margin": "0", "upl": "0", "lever": "1", "maintMargin": "0",
             "notionalUsd": "0", "fundingRate": "0"},
        ]

    def fetch_ticker(self, symbol):
        if "BTC" in symbol:
            return {"last": "68000.00", "change24h": "2.5"}
        if "ETH" in symbol:
            return {"last": "3500.00", "change24h": "-1.5"}
        return {}

    def fetch_orderbook(self, symbol, depth=20):
        return {
            "bids": [["67990.0", "1.5"], ["67980.0", "2.0"], ["67970.0", "3.0"]],
            "asks": [["68010.0", "1.0"], ["68020.0", "1.5"], ["68030.0", "2.0"]],
        }


class MockStateManager:
    """模拟状态管理器"""
    def load_all_states(self):
        return {
            "grid_strategy": {"symbols": ["BTC", "ETH"], "coins": ["BTC", "ETH"]},
            "trend_strategy": {"symbol": "SOL"},
            "scalping_strategy": {"symbols": ["BTC"]},
        }


class MockCapitalManager:
    """模拟资金管理器"""
    def __init__(self):
        self.attrition_analyzer = None
        self._last_rebalance_date = "2024-01-01"


def create_test_db(db_path):
    """创建测试数据库"""
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS account_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            total_equity REAL DEFAULT 0,
            available_balance REAL DEFAULT 0,
            used_margin REAL DEFAULT 0,
            unrealized_pnl REAL DEFAULT 0,
            realized_pnl_today REAL DEFAULT 0,
            margin_utilization REAL DEFAULT 0,
            health_level TEXT DEFAULT 'normal'
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            strategy_name TEXT DEFAULT '',
            realized_pnl REAL DEFAULT 0
        )
    """)
    # 插入历史数据
    for i in range(30):
        ts = (datetime.now() - timedelta(days=i)).isoformat()
        conn.execute(
            "INSERT INTO account_history (timestamp, total_equity, available_balance, used_margin, unrealized_pnl) VALUES (?, ?, ?, ?, ?)",
            (ts, 5000 - i * 10, 3000 - i * 5, 2000 - i * 3, 100 - i * 2)
        )
    # 插入交易记录
    today = datetime.now().strftime("%Y-%m-%d")
    for i in range(5):
        conn.execute("INSERT INTO trades (timestamp, strategy_name, realized_pnl) VALUES (?, ?, ?)",
                     (today, "grid", 50.0))
        conn.execute("INSERT INTO trades (timestamp, strategy_name, realized_pnl) VALUES (?, ?, ?)",
                     (today, "grid", -20.0))
        conn.execute("INSERT INTO trades (timestamp, strategy_name, realized_pnl) VALUES (?, ?, ?)",
                     (today, "trend", 100.0))
        conn.execute("INSERT INTO trades (timestamp, strategy_name, realized_pnl) VALUES (?, ?, ?)",
                     (today, "trend", -30.0))
        conn.execute("INSERT INTO trades (timestamp, strategy_name, realized_pnl) VALUES (?, ?, ?)",
                     (today, "scalping", 15.0))
        conn.execute("INSERT INTO trades (timestamp, strategy_name, realized_pnl) VALUES (?, ?, ?)",
                     (today, "scalping", -5.0))
    conn.commit()
    conn.close()


# ═══════════════════════════════════════════════════════════════
# 测试用例
# ═══════════════════════════════════════════════════════════════

def test_01_engine_initialization():
    """测试1: DashboardEngine 初始化"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    assert engine is not None
    assert engine._db_path.endswith("data/test_dashboard_v3.db")
    assert engine.CACHE_TTL_SECONDS == 3.0
    print("  [PASS] test_01: DashboardEngine 初始化成功")


def test_02_data_models():
    """测试2: 数据模型创建"""
    # 原有模型
    snapshot = AccountSnapshot(total_equity=5000.0, health_level="normal")
    assert snapshot.total_equity == 5000.0

    point = EquityCurvePoint(equity=5000.0, drawdown=0.02)
    assert point.drawdown == 0.02

    metric = StrategyMetric(name="grid", profit_factor=1.5)
    assert metric.profit_factor == 1.5

    item = PositionItem(symbol_base="BTC", risk_level="caution")
    assert item.risk_level == "caution"

    # V3.0 新模型
    perf = HistoricalPerformance(period="30d", sharpe_ratio=1.5, total_return=500.0)
    assert perf.period == "30d"
    assert perf.sharpe_ratio == 1.5

    eff = CapitalEfficiencyMetrics(total_capital=5000.0, efficiency_ratio=0.6)
    assert eff.total_capital == 5000.0

    alert = ActiveAlert(type="margin", severity="critical", message="保证金不足")
    assert alert.severity == "critical"

    funding = FundingTrendItem(symbol="BTC", daily_cost=0.5, trend="rising")
    assert funding.trend == "rising"

    ob = OrderbookSummary(symbol="BTC", liquidity_score=85.0)
    assert ob.liquidity_score == 85.0

    cell = StrategyHeatmapCell(strategy="grid", status="profitable")
    assert cell.status == "profitable"

    market = MarketOverview(btc_price=68000.0, market_regime="bull")
    assert market.btc_price == 68000.0
    print("  [PASS] test_02: 所有数据模型创建成功")


def test_03_dependency_injection():
    """测试3: 依赖注入"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    mock_capital = MockCapitalManager()
    mock_state = MockStateManager()

    engine.set_dependencies(okx_client=mock_client, capital_manager=mock_capital, state_manager=mock_state)

    assert engine._okx_client is not None
    assert engine._capital_manager is not None
    assert engine._state_manager is not None
    assert len(engine._strategy_symbol_map) > 0
    print("  [PASS] test_03: 依赖注入成功")


def test_04_account_snapshot():
    """测试4: 账户快照获取（模拟数据）"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    engine.set_dependencies(okx_client=mock_client)

    snapshot = engine.get_account_snapshot(force_refresh=True)
    assert snapshot is not None
    assert snapshot.total_equity == 5000.0
    assert snapshot.available_balance == 3000.0
    assert snapshot.health_level in ("normal", "caution", "danger")
    print(f"  [PASS] test_04: 账户快照获取成功, equity={snapshot.total_equity}")


def test_05_position_distribution():
    """测试5: 持仓分布多维分析"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    mock_state = MockStateManager()
    engine.set_dependencies(okx_client=mock_client, state_manager=mock_state)

    result = engine.get_position_distribution(force_refresh=True)
    assert result is not None
    assert len(result["positions"]) == 2
    assert "by_symbol" in result["distribution"]
    assert "by_side" in result["distribution"]
    assert "by_leverage" in result["distribution"]
    assert "by_strategy" in result["distribution"]
    assert "by_risk_level" in result["distribution"]
    print(f"  [PASS] test_05: 持仓分布成功, {len(result['positions'])} 个持仓")


def test_06_risk_dashboard():
    """测试6: 风险水位计算"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    engine.set_dependencies(okx_client=mock_client)

    result = engine.get_risk_dashboard(force_refresh=True)
    assert "risk_metrics" in result
    assert "gauges" in result
    assert len(result["gauges"]) == 6
    print(f"  [PASS] test_06: 风险水位成功, 风险等级={result['risk_metrics']['risk_level']}")


def test_07_equity_curve():
    """测试7: 权益曲线"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    result = engine.get_equity_curve(days=30, force_refresh=True)
    assert len(result["points"]) > 0
    print(f"  [PASS] test_07: 权益曲线成功, {len(result['points'])} 个数据点")


def test_08_strategy_comparison():
    """测试8: 策略对比数据聚合"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    engine.set_dependencies(okx_client=mock_client)

    result = engine.get_strategy_comparison(force_refresh=True)
    assert "strategies" in result
    assert "summary" in result
    print(f"  [PASS] test_08: 策略对比成功, {len(result['strategies'])} 个策略")


def test_09_cache_mechanism():
    """测试9: 缓存机制"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    engine.set_dependencies(okx_client=mock_client)

    result1 = engine.get_position_distribution(force_refresh=True)
    t1 = time.time()
    result2 = engine.get_position_distribution()
    t2 = time.time()
    assert result1["summary"]["total_positions"] == result2["summary"]["total_positions"]
    print(f"  [PASS] test_09: 缓存机制成功 (缓存命中)")


def test_10_strategy_inference():
    """测试10: 策略推断"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_state = MockStateManager()
    engine.set_dependencies(state_manager=mock_state)

    name, display = engine._infer_position_strategy("BTC-USDT-SWAP", "BTC")
    assert name == "grid_strategy"
    assert display == "Grid"

    name, display = engine._infer_position_strategy("UNKNOWN-USDT-SWAP", "UNKNOWN")
    assert name == "unknown"
    print("  [PASS] test_10: 策略推断成功")


def test_11_full_dashboard():
    """测试11: 一键全量获取"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    mock_state = MockStateManager()
    engine.set_dependencies(okx_client=mock_client, state_manager=mock_state)

    result = engine.get_dashboard_full()
    assert "account" in result
    assert "equity_curve" in result
    assert "strategy_comparison" in result
    assert "position_distribution" in result
    assert "risk_dashboard" in result
    assert "timestamp" in result
    print("  [PASS] test_11: 一键全量获取成功")


def test_12_edge_cases():
    """测试12: 边界条件"""
    engine = DashboardEngine()
    assert engine.config == {}

    # 无注入 OKX 客户端时，_fetch_okx_account/_fetch_okx_positions 会回退到
    # dashboard_api.fetch_okx_account() 发起真实请求，若真实账户可达会污染
    # "空数据" 断言。这里隔离真实 API，保证边界条件测试的确定性。
    with patch("dashboard_api.fetch_okx_account", return_value={}), \
         patch("dashboard_api.fetch_okx_positions", return_value=[]), \
         patch("dashboard_api._okx_circuit_open", return_value=True):
        engine_no_db = DashboardEngine({"dashboard": {"db_path": "data/nonexistent_test.db"}})
        snapshot = engine_no_db.get_account_snapshot(force_refresh=True)
        assert snapshot.total_equity == 0.0

        result = engine_no_db.get_position_distribution(force_refresh=True)
        assert result["positions"] == []

        curve = engine_no_db.get_equity_curve(days=1, force_refresh=True)
        assert isinstance(curve["points"], list)

        comp = engine_no_db.get_strategy_comparison(force_refresh=True)
        assert comp["strategies"] == []
    print("  [PASS] test_12: 边界条件通过")


def test_13_config_hot_update():
    """测试13: 热更新配置"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    assert engine._db_path.endswith("data/test_dashboard_v3.db")
    engine.update_config({"dashboard": {"db_path": "data/new_test.db"}})
    assert engine._db_path.endswith("data/new_test.db")
    print("  [PASS] test_13: 热更新配置成功")


def test_14_snapshot_persistence():
    """测试14: 快照持久化"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    # engine 内部把相对路径解析为项目绝对路径，测试必须读同一份 DB，
    # 否则 CWD 下的同名旧文件（缺 account_history 表）会误报"表不存在"。
    db_path = engine._db_path
    mock_client = MockOKXClient()
    engine.set_dependencies(okx_client=mock_client)

    snapshot = engine.get_account_snapshot(force_refresh=True)
    engine._last_snapshot_persist = 0
    engine._maybe_persist_snapshot(snapshot)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) as cnt FROM account_history")
    row = cursor.fetchone()
    count = row["cnt"]
    conn.close()
    assert count > 0
    print(f"  [PASS] test_14: 快照持久化成功, DB中 {count} 条记录")


# ═══════════════════════════════════════════════════════════════
# V3.0 新增测试
# ═══════════════════════════════════════════════════════════════

def test_15_historical_performance():
    """测试15: 历史表现统计 (V3.0)"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    result = engine.get_historical_performance(days=30, force_refresh=True)
    assert result is not None
    assert "period" in result
    assert "sharpe_ratio" in result
    assert "calmar_ratio" in result
    assert "sortino_ratio" in result
    assert "win_rate" in result
    assert "profit_factor" in result
    assert "total_trades" in result
    assert "volatility_annual" in result
    print(f"  [PASS] test_15: 历史表现统计成功, 夏普={result.get('sharpe_ratio', 'N/A')}")


def test_16_capital_efficiency():
    """测试16: 资金效率指标 (V3.0)"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    engine.set_dependencies(okx_client=mock_client)

    result = engine.get_capital_efficiency(force_refresh=True)
    assert result is not None
    assert "total_capital" in result
    assert "deployed_capital" in result
    assert "idle_capital" in result
    assert "efficiency_ratio" in result
    assert "base_pool_usage" in result
    assert "idle_capital_cost" in result
    assert "rebalance_needed" in result
    print(f"  [PASS] test_16: 资金效率指标成功, 效率={result.get('efficiency_ratio', 'N/A')}")


def test_17_active_alerts():
    """测试17: 活跃告警检测 (V3.0)"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    engine.set_dependencies(okx_client=mock_client)

    result = engine.get_active_alerts(force_refresh=True)
    assert result is not None
    assert "alerts" in result
    assert "summary" in result
    assert "total" in result["summary"]
    assert "critical" in result["summary"]
    print(f"  [PASS] test_17: 活跃告警检测成功, 告警数={result['summary']['total']}")


def test_18_funding_trend():
    """测试18: 资金费率趋势 (V3.0)"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    engine.set_dependencies(okx_client=mock_client)

    result = engine.get_funding_trend(force_refresh=True)
    assert result is not None
    assert "items" in result
    assert "summary" in result
    assert "total_daily_cost" in result["summary"]
    assert "total_weekly_cost" in result["summary"]
    print(f"  [PASS] test_18: 资金费率趋势成功, 日费用={result['summary']['total_daily_cost']}")


def test_19_orderbook_summary():
    """测试19: 订单簿摘要 (V3.0)"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    engine.set_dependencies(okx_client=mock_client)

    result = engine.get_orderbook_summary(force_refresh=True)
    assert result is not None
    assert "items" in result
    assert "timestamp" in result
    print(f"  [PASS] test_19: 订单簿摘要成功, {len(result['items'])} 个币种")


def test_20_strategy_heatmap():
    """测试20: 策略热力图 (V3.0)"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    result = engine.get_strategy_heatmap(days=30, force_refresh=True)
    assert result is not None
    assert "cells" in result
    if result["cells"]:
        cell = result["cells"][0]
        assert "strategy" in cell
        assert "total_pnl" in cell
        assert "win_rate" in cell
        assert "status" in cell
    print(f"  [PASS] test_20: 策略热力图成功, {len(result['cells'])} 个单元")


def test_21_market_overview():
    """测试21: 市场概览 (V3.0)"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    engine.set_dependencies(okx_client=mock_client)

    result = engine.get_market_overview(force_refresh=True)
    assert result is not None
    assert "btc_price" in result
    assert "eth_price" in result
    assert "market_regime" in result
    print(f"  [PASS] test_21: 市场概览成功, BTC=${result.get('btc_price', 'N/A')}, 状态={result.get('market_regime', 'N/A')}")


def test_22_full_dashboard_v3():
    """测试22: 全量数据包含V3.0模块"""
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    mock_client = MockOKXClient()
    mock_state = MockStateManager()
    engine.set_dependencies(okx_client=mock_client, state_manager=mock_state)

    result = engine.get_dashboard_full()
    # V2.1 模块
    assert "account" in result
    assert "equity_curve" in result
    assert "strategy_comparison" in result
    assert "position_distribution" in result
    assert "risk_dashboard" in result
    # V3.0 模块
    assert "historical_performance" in result
    assert "capital_efficiency" in result
    assert "active_alerts" in result
    assert "funding_trend" in result
    assert "orderbook_summary" in result
    assert "strategy_heatmap" in result
    assert "market_overview" in result
    print("  [PASS] test_22: 全量V3.0数据获取成功")


def test_23_calc_position_risk():
    """测试23: 单仓位风险评分"""
    engine = DashboardEngine()
    score = engine._calc_position_risk(60000, 65000, 500, 5000, 100, 3)
    assert score < 35
    score = engine._calc_position_risk(63000, 65000, 2000, 5000, -500, 15)
    assert score >= 30
    print("  [PASS] test_23: 风险评分计算成功")


def test_24_data_model_to_dict():
    """测试24: 数据模型序列化"""
    engine = DashboardEngine()
    snapshot = AccountSnapshot(total_equity=5000.0, health_level="normal")
    d = engine._snapshot_to_dict(snapshot)
    assert d["total_equity"] == 5000.0
    assert d["health_level"] == "normal"
    print("  [PASS] test_24: 数据模型序列化成功")


def test_25_dashboard_context_delegation(tmp_path):
    """测试25: DashboardContext 状态提取后 dashboard_api 委托向后兼容 (Phase 3-1)"""
    import dashboard_api
    from dashboard.context import get_dashboard_context, DashboardContext
    ctx = get_dashboard_context()
    # 单例语义 + import 时已完成 config/auth 初始化（时序等价原模块级）
    assert ctx is get_dashboard_context()
    assert isinstance(ctx, DashboardContext)
    assert ctx.config is not None
    assert ctx.sms_sender is not None and ctx.session_manager is not None
    assert ctx.verification_store is not None
    # 模块属性访问委托（import dashboard_api 模式）
    assert dashboard_api.config is ctx.config
    assert dashboard_api.sms_sender is ctx.sms_sender
    assert dashboard_api.session_manager is ctx.session_manager
    assert dashboard_api._okx_cache is ctx.okx_cache
    assert dashboard_api._rate_limit_store is ctx.rate_limit_store
    assert dashboard_api._account_hashes is ctx.account_hashes
    # from dashboard_api import X 模式（路由文件全部为此形态）
    from dashboard_api import (
        config, check_rate_limit, get_db_connection, load_config,
        get_cached_okx, set_cached_okx, set_cached_okx_fail,
        _okx_circuit_open, _open_okx_circuit, _get_okx_session,
        _get_sqlite_storage, _get_redis_cache, get_auth_token,
        get_data_analysis_engine, get_report_generator,
        get_intelligent_analysis_agent, get_market_data_manager,
        get_system_health_summary, session_manager,
    )
    assert config is ctx.config
    assert session_manager is ctx.session_manager
    assert check_rate_limit == ctx.check_rate_limit
    assert get_market_data_manager() is None  # market_data 包已移除的降级语义
    # #211：委托有效的证据＝连接走的是 ctx.db_path 这条线，但实盘账本在测试会话里不许打开
    assert get_db_connection == ctx.get_db_connection
    live_db = ctx.db_path
    stand = str(tmp_path / "trading.db")
    sqlite3.connect(stand).close()
    ctx.db_path = stand
    try:
        conn = get_db_connection()  # db_path 委托后仍可连接
        assert conn.row_factory is sqlite3.Row  # 证明经的是 context.get_db_connection
        conn.close()
    finally:
        ctx.db_path = live_db
    print("  [PASS] test_25: DashboardContext 委托兼容成功")


def test_26_dashboard_context_state_semantics():
    """测试26: DashboardContext 限流/缓存/熔断语义与提取前一致"""
    from dashboard.context import DashboardContext
    ctx = DashboardContext()  # 独立实例，不污染全局单例
    # 限流：窗口内达到上限即拒绝
    assert ctx.check_rate_limit("1.2.3.4", per_minute=2, window=60) is True
    assert ctx.check_rate_limit("1.2.3.4", per_minute=2, window=60) is True
    assert ctx.check_rate_limit("1.2.3.4", per_minute=2, window=60) is False
    assert ctx.check_rate_limit("5.6.7.8", per_minute=2, window=60) is True  # 其他IP不受影响
    # OKX 缓存：命中/失败缓存语义
    assert ctx.get_cached_okx("k") is None
    ctx.set_cached_okx("k", {"a": 1})
    assert ctx.get_cached_okx("k") == {"a": 1}
    ctx.set_cached_okx_fail("f")
    assert ctx.get_cached_okx("f") is None  # 失败缓存返回 None 且不重试
    # 熔断：open 后 circuit_open=True
    assert ctx.okx_circuit_open() is False
    ctx.open_okx_circuit()
    assert ctx.okx_circuit_open() is True
    print("  [PASS] test_26: 限流/缓存/熔断语义一致")


def test_27_dashboard_context_patch_compat():
    """测试27: patch(\"dashboard_api._okx_circuit_open\") 旧测试形态兼容"""
    import dashboard_api
    from dashboard.context import get_dashboard_context
    ctx = get_dashboard_context()
    # 隔离：前置测试的真实 OKX 请求失败会打开全局单例熔断 60s，本测试只验证 patch 语义
    ctx.okx_circuit_open_until = 0.0
    with patch("dashboard_api._okx_circuit_open", return_value=True):
        from dashboard_api import _okx_circuit_open  # 延迟 import 命中 mock
        assert _okx_circuit_open() is True
    # patch 恢复后委托仍正常（delattr 回到 __getattr__ 路径）
    assert ctx.okx_circuit_open() is False
    from dashboard_api import _okx_circuit_open as restored
    assert restored == ctx.okx_circuit_open
    # 未定义属性仍抛 AttributeError（不吞 typo）
    try:
        dashboard_api.__getattr__("__nonexistent_state__")
        assert False, "should raise AttributeError"
    except AttributeError:
        pass
    print("  [PASS] test_27: patch 兼容与 AttributeError 语义正确")


def test_28_drawdown_baseline_uses_effective_peak(monkeypatch):
    """测试28: 当前回撤只以风控 effective_peak 为基准，缺失时不产出（避免 stale 峰值）"""
    import pytest
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    monkeypatch.setattr(engine, "get_account_snapshot", lambda: AccountSnapshot(total_equity=5000.0))
    monkeypatch.setattr(engine, "get_equity_curve", lambda days=30, **kw: {"points": []})
    monkeypatch.setattr(engine, "get_position_distribution", lambda: {"positions": [], "summary": {}})
    monkeypatch.setattr(engine, "_fetch_daily_series", lambda days=30: {
        "equities": [("2026-11-10", 10000.0), ("2026-11-11", 5000.0)], "flow_days": set()})

    # 风控引擎可用：effective_peak=5500 → (5500-5000)/5500 ≈ 9.09%
    monkeypatch.setattr(DashboardEngine, "_read_risk_baseline", staticmethod(lambda *a, **k: (5500.0, 5000.0)))
    r1 = engine.get_risk_dashboard(force_refresh=True)
    assert r1["risk_metrics"]["current_drawdown"] == pytest.approx(0.0909, rel=1e-3)
    assert r1["risk_metrics"]["max_drawdown"] == pytest.approx(0.5, rel=1e-6)  # 历史最大回撤仍按日线

    # 风控引擎不可用：不回落日线峰值（10000），当前回撤保持 0 且不产出告警指标
    monkeypatch.setattr(DashboardEngine, "_read_risk_baseline", staticmethod(lambda *a, **k: (0.0, 0.0)))
    r2 = engine.get_risk_dashboard(force_refresh=True)
    assert r2["risk_metrics"]["current_drawdown"] == 0.0
    print("  [PASS] test_28: 回撤基准仅取 effective_peak，缺失时不产出")


def test_29_read_risk_baseline(monkeypatch, tmp_path):
    """测试29: risk_status.json 的 effective_peak 读取（新鲜/过期/缺失/损坏）"""
    monkeypatch.chdir(tmp_path)
    assert DashboardEngine._read_risk_baseline() == (0.0, 0.0)

    (tmp_path / "data").mkdir()
    p = tmp_path / "data" / "risk_status.json"
    p.write_text(json.dumps({"effective_peak": 100.0, "current_equity": 90.0,
                             "last_update": datetime.now().isoformat()}), encoding="utf-8")
    assert DashboardEngine._read_risk_baseline() == (100.0, 90.0)

    p.write_text(json.dumps({"effective_peak": 100.0, "current_equity": 90.0,
                             "last_update": (datetime.now() - timedelta(minutes=5)).isoformat()}),
                 encoding="utf-8")
    assert DashboardEngine._read_risk_baseline() == (0.0, 0.0)  # 过期 ⇒ 回退

    p.write_text("{bad json", encoding="utf-8")
    assert DashboardEngine._read_risk_baseline() == (0.0, 0.0)  # 损坏 ⇒ fail-closed
    print("  [PASS] test_29: effective_peak 读取的新鲜度与容错正确")


# ═══════════════════════════════════════════════════════════════
# 现货持币并入持仓分布（#67）
# ═══════════════════════════════════════════════════════════════
# 根因：/api/v5/account/positions 只返回衍生品，现货持币只出现在 /account/balance 的
# details 里。看板把持仓口径全部建立在 positions 上，于是现货腿（spot_grid/现货套利的
# 真实敞口）在界面上等于不存在——账户里躺着币，面板显示 0 持仓。

class MockClientWithSpot(MockOKXClient):
    """合约 + 现货并存的账户：现货腿只在 balance.details 里可见。"""

    def __init__(self, total_eq="5000.00", spot=None, swaps=None):
        self._total_eq = total_eq
        self._spot = spot if spot is not None else [
            {"ccy": "ETH", "cashBal": "0.05", "eqUsd": "170.0", "availBal": "0.05"},
            {"ccy": "TRX", "cashBal": "0.0000000329", "eqUsd": "0.0000000103",
             "availBal": "0.0000000329"},
        ]
        self._swaps = swaps

    def fetch_account(self):
        return {
            "totalEq": self._total_eq,
            "details": [{"ccy": "USDT", "cashBal": "3000.00", "eqUsd": "3000.00",
                         "availBal": "3000.00", "eq": "5000.00"}] + self._spot,
        }

    def fetch_positions(self):
        if self._swaps is not None:
            return self._swaps
        return MockOKXClient.fetch_positions(self)


def _distribution(mock_client):
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    engine.set_dependencies(okx_client=mock_client, state_manager=MockStateManager())
    return engine.get_position_distribution(force_refresh=True)


def test_30_spot_holdings_join_position_distribution():
    """现货持币与合约一起出现在持仓明细里，且数量/标记价/市值口径正确。"""
    result = _distribution(MockClientWithSpot())
    by_symbol = {p["symbol"]: p for p in result["positions"]}

    assert "BTC-USDT-SWAP" in by_symbol and "ETH-USDT-SWAP" in by_symbol
    assert "ETH-USDT" in by_symbol, "现货 ETH 没进面板——只看 /account/positions 的老口径"
    spot = by_symbol["ETH-USDT"]
    assert spot["inst_type"] == "SPOT" and spot["symbol_base"] == "ETH"
    assert spot["side"] == "long" and spot["leverage"] == 1
    assert spot["quantity"] == 0.05
    assert abs(spot["mark_price"] - 170.0 / 0.05) < 1e-6   # 标记价由估值/数量反推
    assert abs(spot["margin"] - 170.0) < 1e-6              # 现货全额占用，无杠杆

    # 碎币与现金币种不进面板
    assert "TRX-USDT" not in by_symbol and "USDT-USDT" not in by_symbol
    # 同一币种的合约与现货在分布图里合并成一个敞口键
    assert result["distribution"]["by_symbol"]["ETH"]["count"] == 2
    assert result["summary"]["total_positions"] == 3       # 2 合约 + 1 现货
    assert result["summary"]["spot_positions"] == 1
    assert result["summary"]["spot_notional"] == 170.0
    print("  [PASS] test_30: 现货持币已并入持仓分布")


def test_31_spot_only_exposure_is_not_invisible():
    # 用户报的现象：合约清零后面板显示"暂无持仓"，但账户里确实还持有现货
    """只要还持有现货，面板就不许显示 0 持仓。"""
    result = _distribution(MockClientWithSpot(swaps=[]))

    assert [p["symbol"] for p in result["positions"]] == ["ETH-USDT"]
    assert result["summary"]["total_positions"] == 1
    assert result["summary"]["long_count"] == 1
    assert result["distribution"]["by_symbol"]["ETH"]["notional"] == 170.0
    print("  [PASS] test_31: 纯现货敞口不再显示为空")


def test_32_spot_dust_floor_scales_with_equity():
    """门槛取 max(1 USDT, 0.5% 权益)：小账户不被碎币淹没，大账户的相对噪音同样过滤。"""
    small = _distribution(MockClientWithSpot(total_eq="100.00", spot=[
        {"ccy": "ARB", "cashBal": "5.0", "eqUsd": "5.0", "availBal": "5.0"}]))
    big = _distribution(MockClientWithSpot(total_eq="100000.00", spot=[
        {"ccy": "ARB", "cashBal": "5.0", "eqUsd": "100.0", "availBal": "5.0"}]))

    assert [p["symbol"] for p in small["positions"] if p["inst_type"] == "SPOT"] == ["ARB-USDT"]
    assert not [p for p in big["positions"] if p["inst_type"] == "SPOT"], \
        "10 USDT 级相对噪音在 10 万权益账户里仍被列出"
    print("  [PASS] test_32: 现货碎币门槛随权益缩放")


def test_33_spot_rows_do_not_fabricate_cost_or_pnl():
    """余额口径给不出现货均价与浮盈，就必须留空（前端渲染 '--'），不许伪造成 0 收益。"""
    result = _distribution(MockClientWithSpot())
    spot = [p for p in result["positions"] if p["inst_type"] == "SPOT"][0]

    assert spot["entry_price"] == 0 and spot["liq_price"] == 0
    assert spot["unrealized_pnl"] == 0 and spot["pnl_pct"] == 0.0
    # 合约行的既有口径不受影响
    swap = [p for p in result["positions"] if p["symbol"] == "BTC-USDT-SWAP"][0]
    assert swap["entry_price"] == 65000.0 and swap["unrealized_pnl"] == 100.0
    print("  [PASS] test_33: 现货行不伪造均价/浮盈，合约口径不变")


def test_34_spot_core_leg_stays_out_of_risk_semantics():
    # 长线持仓深化策略会主动囤现货底仓；若底仓被报成"集中度异常/危险持仓"，
    # 告警会长期指向一个有意为之的敞口，真正的爆仓风险反而被淹掉。
    """现货底仓计入敞口，但不得改写集中度/保证金/杠杆/清算这些合约口径。"""
    core = {"ccy": "BTC", "cashBal": "0.06", "eqUsd": "3000.0", "availBal": "0.06"}  # 60% 权益
    with_spot = _distribution(MockClientWithSpot(spot=[core]))
    swap_only = _distribution(MockClientWithSpot(spot=[]))

    assert with_spot["summary"]["spot_notional"] == 3000.0
    for key in ("concentration_ratio", "total_margin", "avg_leverage",
                "danger_positions", "warning_positions"):
        assert with_spot["summary"][key] == swap_only["summary"][key], key
    assert with_spot["summary"]["avg_leverage"] == 4.0, "现货 1x 掺进了平均杠杆"

    spot_row = [p for p in with_spot["positions"] if p["inst_type"] == "SPOT"][0]
    assert spot_row["risk_score"] == 0 and spot_row["risk_level"] == "safe"

    # 币种分布图含现货（同一币种一个键），但杠杆/方向/策略/风险等级四维仍是合约口径
    dist = with_spot["distribution"]
    assert dist["by_symbol"]["BTC"]["count"] == 2
    assert "1x" not in dist["by_leverage"]
    assert dist["by_side"] == {"long": 2000.0, "short": 500.0}
    for bucket in ("by_leverage", "by_strategy", "by_risk_level"):
        assert sum(v["margin"] for v in dist[bucket].values()) == 2500.0, bucket

    # 现货摊薄分母会让清算面板低估爆仓风险
    engine = DashboardEngine({"dashboard": {"db_path": "data/test_dashboard_v3.db"}})
    swap_rows = [p for p in with_spot["positions"] if p["inst_type"] != "SPOT"]
    assert engine._calc_liquidation_risk(with_spot) == \
        engine._calc_liquidation_risk({"positions": swap_rows})
    print("  [PASS] test_34: 现货底仓不改写风险口径")


def test_35_alert_metrics_count_only_leveraged_legs():
    """多空比告警只数合约腿：持有几个现货币不该报「多空持仓比例失衡」。"""
    from types import SimpleNamespace

    from eval.alert_evaluator import _collect_account_metrics

    def _swap(inst_id, side, lever):
        return {"instId": inst_id, "posSide": side, "pos": "1", "avgPx": "100", "markPx": "100",
                "liqPx": "50", "margin": "10", "upl": "0", "lever": str(lever),
                "maintMargin": "1", "notionalUsd": "100", "fundingRate": "0"}

    swaps = [_swap(f"C{i}-USDT-SWAP", "long", 5) for i in range(3)]
    swaps += [_swap("D-USDT-SWAP", "short", 3)]
    spot = [{"ccy": f"S{i}", "cashBal": "1", "eqUsd": "50.0", "availBal": "1"} for i in range(2)]
    result = _distribution(MockClientWithSpot(spot=spot, swaps=swaps))

    # 面板侧仍然要看得见现货，否则又回到"持仓显示不全"的老问题
    assert sum(1 for p in result["positions"] if p["inst_type"] == "SPOT") == 2

    class _StubEngine:
        def __init__(self, dist): self._dist = dist
        def get_account_snapshot(self):
            return SimpleNamespace(total_equity=5000.0, margin_ratio=0.2, realized_pnl_today=0.0)
        def get_position_distribution(self): return self._dist
        def get_risk_dashboard(self): return {}

    metrics = _collect_account_metrics(_StubEngine(result))
    assert metrics["long_short_ratio"] == 3.0, "现货多头被当成杠杆多头计入多空比"
    assert metrics["leverage"] == 5.0
    print("  [PASS] test_35: 告警指标只算合约腿")


# ═══════════════════════════════════════════════════════════════
# 主入口
# ═══════════════════════════════════════════════════════════════

def main():
    print("=" * 60)
    print("  生产级仪表板 V3.0 集成测试")
    print("=" * 60)

    test_db = "data/test_dashboard_v3.db"
    create_test_db(test_db)
    print(f"\n[INFO] 测试数据库已创建: {test_db}")

    tests = [
        test_01_engine_initialization,
        test_02_data_models,
        test_03_dependency_injection,
        test_04_account_snapshot,
        test_05_position_distribution,
        test_06_risk_dashboard,
        test_07_equity_curve,
        test_08_strategy_comparison,
        test_09_cache_mechanism,
        test_10_strategy_inference,
        test_11_full_dashboard,
        test_12_edge_cases,
        test_13_config_hot_update,
        test_14_snapshot_persistence,
        test_15_historical_performance,
        test_16_capital_efficiency,
        test_17_active_alerts,
        test_18_funding_trend,
        test_19_orderbook_summary,
        test_20_strategy_heatmap,
        test_21_market_overview,
        test_22_full_dashboard_v3,
        test_23_calc_position_risk,
        test_24_data_model_to_dict,
        test_30_spot_holdings_join_position_distribution,
        test_31_spot_only_exposure_is_not_invisible,
        test_32_spot_dust_floor_scales_with_equity,
        test_33_spot_rows_do_not_fabricate_cost_or_pnl,
        test_34_spot_core_leg_stays_out_of_risk_semantics,
        test_35_alert_metrics_count_only_leveraged_legs,
    ]

    passed = 0
    failed = 0

    print()
    for test in tests:
        try:
            test()
            passed += 1
        except Exception as e:
            failed += 1
            print(f"  [FAIL] {test.__name__}: {e}")
            import traceback
            traceback.print_exc()

    print(f"\n{'='*60}")
    print(f"  结果: {passed}/{len(tests)} 通过, {failed} 失败")
    print(f"{'='*60}")

    # 清理测试数据库
    try:
        if os.path.exists(test_db):
            os.remove(test_db)
        if os.path.exists(test_db + "-journal"):
            os.remove(test_db + "-journal")
        print("[INFO] 测试数据库已清理")
    except Exception:
        pass

    return failed == 0


if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1)