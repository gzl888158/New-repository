"""现货持币核验：三处 ghost_close 路径都不得把仍在钱包里的现货记录判死。

背景：/account/positions 只返回衍生品，现货 open 记录在该口径下天然"不存在"，
会被 health monitor（60s）、PnLReconciler（15min）、executor ghost cleanup 写成
ghost_close+pnl=0。趋势持仓/落袋链路都依赖现货账本不被摧毁。
"""
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from execution.order_executor._ghost_cleanup import GhostCleanupMixin
from kernel.spot_holdings import (
    SPOT_RECORD_GRACE_SECONDS,
    extract_spot_holdings,
    fetch_spot_holdings,
    filter_spot_ghost_groups,
    is_spot_ghost_key,
    is_spot_symbol,
    spot_base_currency,
    verify_spot_open_record,
)
from risk._adaptive_health_monitor import AdaptiveHealthMonitorMixin
from risk.pnl_reconciler import PnLReconciler

AGE = datetime.now() - timedelta(seconds=SPOT_RECORD_GRACE_SECONDS + 600)


def _record(symbol="ETH-USDT", quantity=10.0, side="buy", created=AGE):
    return {"id": "rec-1", "symbol": symbol, "side": side,
            "quantity": quantity, "create_time": created.isoformat()}


class _Client:
    """只暴露 get_account_info 的假客户端；account_info=None 模拟查询失败。"""

    def __init__(self, account_info=None, raise_exc=False):
        self.account_info = account_info
        self.raise_exc = raise_exc

    def get_account_info(self):
        if self.raise_exc:
            raise RuntimeError("proxy down")
        return self.account_info

    def get_orders(self):
        return []


def _balance(ccy, amount):
    return {"details": [{"ccy": ccy, "cashBal": str(amount), "eqUsd": "1000"}]}


# ── kernel 纯函数口径 ──────────────────────────────────────────────

def test_symbol_classification_only_matches_spot_pairs():
    assert is_spot_symbol("ETH-USDT") and is_spot_symbol("btc-usdc")
    assert not is_spot_symbol("ETH-USDT-SWAP")
    assert not is_spot_symbol("BTC-USDT-260925-OCT")
    assert not is_spot_symbol("")
    assert spot_base_currency("ETH-USDT") == "ETH"
    assert spot_base_currency("ETH-USDT-SWAP") is None
    assert is_spot_ghost_key("ETH-USDT:long") and not is_spot_ghost_key("ETH-USDT-SWAP:short")


def test_extract_spot_holdings_uses_cash_balance_and_survives_junk():
    holdings = extract_spot_holdings({
        "details": [
            {"ccy": "eth", "cashBal": "3.5"},
            {"ccy": "USDT", "cashBal": "500"},
            {"ccy": "SUI", "availBal": "12", "cashBal": None},
            {"ccy": "XRP", "cashBal": "0"},
            "junk",
        ]
    })
    assert holdings == {"ETH": 3.5, "USDT": 500.0, "SUI": 12.0}
    assert extract_spot_holdings(None) == {}
    assert extract_spot_holdings({"details": "not-a-list"}) == {}


def test_fetch_spot_holdings_distinguishes_empty_from_failed():
    assert fetch_spot_holdings(_Client(_balance("ETH", 4))) == {"ETH": 4.0}
    assert fetch_spot_holdings(_Client({"details": []})) == {}       # 真没持币
    assert fetch_spot_holdings(_Client(None)) is None                 # 查询失败
    assert fetch_spot_holdings(_Client(raise_exc=True)) is None       # 异常
    assert fetch_spot_holdings(object()) is None                       # 无该接口


@pytest.mark.parametrize("held,expected", [
    (10.0, True), (9.95, True), (9.0, False), (0.0, False),
])
def test_verify_reads_cash_balance_against_record_quantity(held, expected):
    assert verify_spot_open_record(_record(), {"ETH": held}) is expected


def test_verify_returns_none_whenever_it_cannot_judge():
    assert verify_spot_open_record(_record(), None) is None
    assert verify_spot_open_record(_record(quantity=0), {"ETH": 10}) is None
    assert verify_spot_open_record(_record(symbol="ETH-USDT-SWAP"), {"ETH": 10}) is None
    assert verify_spot_open_record(_record(created=datetime.now()), {"ETH": 10}) is None
    assert verify_spot_open_record({**_record(), "create_time": None}, {"ETH": 10}) is None
    assert verify_spot_open_record({**_record(), "create_time": "not-a-time"}, {"ETH": 10}) is None
    assert verify_spot_open_record(_record(quantity="abc"), {"ETH": 10}) is None


def test_missing_currency_in_verified_holdings_means_not_held():
    """余额查询成功但不含该币种 = 确实没持币（False），与查询失败（None）不是一回事。"""
    assert verify_spot_open_record(_record(), {"BTC": 1.0}) is False


# ── 幽灵分组过滤 ───────────────────────────────────────────────────

def test_filter_keeps_spot_group_while_cash_still_holds_it():
    groups = {"ETH-USDT:long": [_record()], "XRP-USDT-SWAP:short": [_record("XRP-USDT-SWAP")]}
    kept = filter_spot_ghost_groups(groups, {"ETH": 9.99})
    assert list(kept) == ["XRP-USDT-SWAP:short"]      # 衍生品分组不受影响，现货被救回


def test_filter_ghosts_spot_group_only_when_balance_really_missing():
    groups = {"ETH-USDT:long": [_record()]}
    assert list(filter_spot_ghost_groups(groups, {"ETH": 1.0})) == ["ETH-USDT:long"]
    assert filter_spot_ghost_groups(groups, None) == {}          # 余额查询失败 → 不判死


def test_filter_is_noop_without_spot_keys():
    groups = {"XRP-USDT-SWAP:long": [_record("XRP-USDT-SWAP")]}
    assert filter_spot_ghost_groups(groups, None) == groups


def test_filter_drops_only_the_unverified_records_inside_a_group():
    groups = {"ETH-USDT:long": [_record(quantity=10.0), _record(quantity=4.0, created=datetime.now())]}
    kept = filter_spot_ghost_groups(groups, {"ETH": 0.0})
    assert [r["quantity"] for r in kept["ETH-USDT:long"]] == [10.0]  # 宽限期内的新单不动


# ── PnLReconciler ─────────────────────────────────────────────────

def _reconciler(client):
    return PnLReconciler({}, client, Mock())


def test_reconciler_backs_spot_long_with_cash_balance():
    reconciler = _reconciler(_Client(_balance("ETH", 12)))
    okx_qty = {("XRP-USDT-SWAP", "short"): 100.0}
    holdings = fetch_spot_holdings(reconciler.okx_client)
    assert reconciler._exchange_side_quantity(("ETH-USDT", "long"), okx_qty, holdings) == 12.0
    assert reconciler._exchange_side_quantity(("XRP-USDT-SWAP", "short"), okx_qty, holdings) == 100.0
    assert reconciler._exchange_side_quantity(("XRP-USDT-SWAP", "long"), okx_qty, holdings) == 0.0


def test_reconciler_refuses_to_judge_spot_when_balance_unavailable_or_side_odd():
    reconciler = _reconciler(_Client(None))
    assert reconciler._exchange_side_quantity(("ETH-USDT", "long"), {}, None) is None
    assert reconciler._exchange_side_quantity(("ETH-USDT", "short"), {}, {"ETH": 5}) is None


@pytest.mark.asyncio
async def test_reconciler_skips_balance_call_when_no_spot_records():
    client = _Client(_balance("ETH", 12))
    client.get_account_info = Mock(side_effect=client.get_account_info)
    reconciler = _reconciler(client)
    assert await reconciler._spot_holdings_for({("XRP-USDT-SWAP", "short"): []}) is None
    client.get_account_info.assert_not_called()
    assert await reconciler._spot_holdings_for({("ETH-USDT", "long"): []}) == {"ETH": 12.0}


# ── 健康检查（最快的误杀路径） ─────────────────────────────────────

class _HealthHost(AdaptiveHealthMonitorMixin):
    def __init__(self, okx_client):
        self.okx_client = okx_client


@pytest.mark.asyncio
async def test_health_check_keeps_spot_record_open_when_wallet_still_holds_coins():
    host = _HealthHost(_Client(_balance("ETH", 10)))
    db_positions = {"ETH-USDT:long": _record(), "XRP-USDT-SWAP:short": _record("XRP-USDT-SWAP")}
    ghosts = await host._filter_spot_verified_ghosts(["ETH-USDT:long", "XRP-USDT-SWAP:short"],
                                                     db_positions)
    assert ghosts == ["XRP-USDT-SWAP:short"]


@pytest.mark.asyncio
async def test_health_check_ghosts_spot_record_when_coins_really_left_the_wallet():
    host = _HealthHost(_Client(_balance("ETH", 0.5)))
    ghosts = await host._filter_spot_verified_ghosts(["ETH-USDT:long"],
                                                     {"ETH-USDT:long": _record()})
    assert ghosts == ["ETH-USDT:long"]


@pytest.mark.asyncio
async def test_health_check_does_not_consult_balance_without_spot_candidates():
    client = Mock()
    host = _HealthHost(client)
    ghosts = await host._filter_spot_verified_ghosts(["BTC-USDT-SWAP:long"],
                                                     {"BTC-USDT-SWAP:long": _record("BTC-USDT-SWAP")})
    assert ghosts == ["BTC-USDT-SWAP:long"]
    client.get_account_info.assert_not_called()


# ── executor 幽灵清理 ─────────────────────────────────────────────

class _GhostHost(GhostCleanupMixin):
    def __init__(self, okx_client, records):
        self.okx_client = okx_client
        self._active_orders = set()
        storage = Mock()
        storage.get_trade_records_by_status = Mock(return_value=records)
        self.sqlite_storage = storage
        self.closed_groups = None

    def _get_positions_checked(self):
        return []

    async def _close_ghosts_with_bill_backfill(self, ghost_groups):
        self.closed_groups = ghost_groups
        return len(ghost_groups)


@pytest.mark.asyncio
async def test_ghost_cleanup_skips_spot_record_backed_by_cash_balance():
    host = _GhostHost(_Client(_balance("ETH", 10)), [_record()])
    # positions=[] + 二次确认返回 []：关掉两轮确认分支，单独观测现货余额这道闸
    await host._cleanup_ghost_positions([], set())
    assert host.closed_groups == {}


@pytest.mark.asyncio
async def test_ghost_cleanup_still_ghosts_spot_record_without_coins():
    host = _GhostHost(_Client(_balance("ETH", 0)), [_record()])
    await host._cleanup_ghost_positions([], set())
    assert list(host.closed_groups) == ["ETH-USDT:long"]
