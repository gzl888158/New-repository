"""r207：disabled策略不热更新；algo历史按已触发algoId精确查询（OKX要求state或algoId）。"""
import asyncio

from core.okx_client import OKXClient
from core.conditional_order_manager import ConditionalOrderManager
from orchestration.scheduler._decision_loops import DecisionLoopsMixin


class _Mgr:
    def __init__(self):
        self.calls = []

    def get_enabled_strategy_names(self):
        return ["trend"]

    async def hot_reload_config(self, name, params, **kwargs):
        self.calls.append((name, params, kwargs))
        return True


def test_r207_disabled_strategy_not_hot_reloaded():
    loops = DecisionLoopsMixin.__new__(DecisionLoopsMixin)
    loops.config = {"strategies": {"trend": {}, "high_leverage_scalp": {}}}
    loops.strategy_manager = _Mgr()
    asyncio.run(loops._apply_learned_params({
        "trend_min_confidence": 0.6,
        "high_leverage_scalp_min_signal_quality": 0.8,
    }))
    assert [c[0] for c in loops.strategy_manager.calls] == ["trend"]
    assert loops.strategy_manager.calls[0][1] == {"min_confidence": 0.6}


class _HistoryClient:
    def __init__(self):
        self.path = None

    def _make_request(self, method, path):
        self.path = path
        return {"code": "0", "data": []}


def test_r207_algo_history_passes_algo_id_not_bare_symbol():
    client = _HistoryClient()
    result = OKXClient.get_algo_order_history(
        client, symbol="XRP-USDT-SWAP", limit=100, algo_id="4207828405800644609")
    assert result == []
    assert "/api/v5/trade/orders-algo-history?" in client.path
    assert "algoId=4207828405800644609" in client.path
    assert "ordType=conditional" in client.path
    assert "state=" not in client.path


def test_r207_query_algo_state_uses_known_order_id():
    class _Client:
        def __init__(self):
            self.kwargs = None

        def get_algo_orders(self, symbol):
            return []

        def get_algo_order_history(self, symbol, **kwargs):
            self.kwargs = kwargs
            return [{"algoId": "A1", "state": "effective"}]

    manager = ConditionalOrderManager.__new__(ConditionalOrderManager)
    manager._okx_client = _Client()
    assert manager._query_algo_state("XRP-USDT-SWAP", "A1") == "settled"
    assert manager._okx_client.kwargs["algo_id"] == "A1"
