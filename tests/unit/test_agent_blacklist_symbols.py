"""#12 IntelligentTradingAgent.get_active_blacklist_symbols 单元测试。

验证聚焦递补所用的黑名单视图：全局键与 币×策略 复合键都要出现，
已到期条目必须排除（递补恢复依赖它）。
"""
from datetime import datetime, timedelta

from core.intelligent_agent import IntelligentTradingAgent


def _make_agent(blacklist: dict):
    agent = object.__new__(IntelligentTradingAgent)
    agent._symbol_blacklist = blacklist
    return agent


def test_returns_global_and_strategy_scoped_symbols():
    now = datetime.now()
    agent = _make_agent({
        "ARB-USDT-SWAP": {"until": now + timedelta(hours=2)},
        "DOGE-USDT-SWAP|grid": {"until": now + timedelta(hours=6)},
    })
    assert agent.get_active_blacklist_symbols() == {
        "ARB-USDT-SWAP", "DOGE-USDT-SWAP",
    }


def test_excludes_expired_entries():
    now = datetime.now()
    agent = _make_agent({
        "ARB-USDT-SWAP": {"until": now - timedelta(minutes=1)},
        "SOL-USDT-SWAP|grid": {"until": now + timedelta(hours=1)},
    })
    assert agent.get_active_blacklist_symbols() == {"SOL-USDT-SWAP"}


def test_empty_blacklist():
    assert _make_agent({}).get_active_blacklist_symbols() == set()


def test_missing_until_field_treated_inactive():
    """缺 until 的脏数据不返回（now 默认比较使其失效），不抛异常。"""
    agent = _make_agent({"ARB-USDT-SWAP": {"reason": "dirty"}})
    assert agent.get_active_blacklist_symbols() == set()
