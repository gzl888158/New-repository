"""#r153/L4 签字件：风控/账户单次快照（r133 §2.3）——订单热路径每笔至多一次 account REST。

实盘因果（`docs/ops/_r133_b2_execution_chain.md:59`，B 段 113 笔 p50 19.87s）：
  `update_status` 尾部 650s＝无埋点静默段。订单热路径上 account REST 被付三次：
  ① `handle_signal` sizing（`_signal_handling.py:123`，to_thread 直查）
  ② `_get_min_notional`（`_dependency_setup.py:325`，私有 2s 缓存常态 miss）
  ③ `_check_margin_sufficient`（`_capital_checks.py:210`，无缓存）
  网络劣化时每次至多 15s 超时 ⇒ 单笔最坏 45s+。

签字口径：
  ① account 收敛到唯一快照入口 `_get_account_info_cached`（TTL 5s；REST 失败时
     60s 宽限复用旧快照＝既有卫生层-5；失败后 1 个 TTL 窗内不再重试＝负缓存，
     否则一笔订单内三个消费点各付一次 15s 超时）；sizing/min_notional/margin/
     首单划转/诊断五类消费者一律改读快照，阈值与判据一字未动；
  ② positions 快照 `_get_positions_checked` TTL 2.0→5.0（成交后 invalidate 不变），
     同一笔订单的 precheck/ghost 复检共用一份持仓快照；
  ③ 无快照可用（冷缓存+断网或快照超龄 60s）→ 返回 None，既有 fail-closed 不变；
  ④ 裁决链（`RiskAdjudicator.adjudicate`→`RiskGate.validate`）零 REST：L1/L2/L3/L5
     输入由 `_sync_risk_gate_account_status/_sync_risk_gate_positions` 5s 循环注入
     （与快照 TTL 同频），本批不触碰 `core/risk_gate.py`（复杂度冻结）。
"""
import asyncio
import inspect
import time

from execution.order_executor._capital_checks import CapitalChecksMixin
from execution.order_executor._dependency_setup import DependencySetupMixin
from execution.order_executor._position_eviction import PositionEvictionMixin

ACCOUNT = {"totalEq": "1000", "details": [{"ccy": "USDT", "availBal": "1000", "eq": "1000"}]}
SYMBOL = "ETH-USDT-SWAP"
PRICE = 1701.74
QTY = 0.01  # required_margin≈1.70 < min_margin 0.5 之上、avail 1000 之内


class _Client:
    """account REST 计数器；fail=True 时模拟网络不可达。"""

    def __init__(self, fail=False, positions=None):
        self._fail = fail
        self._positions = [] if positions is None else positions
        self.account_calls = 0
        self.position_calls = 0

    def get_account_info(self):
        self.account_calls += 1
        if self._fail:
            raise RuntimeError("rest down")
        return ACCOUNT

    def get_positions_checked(self):
        self.position_calls += 1
        return list(self._positions)

    def get_instrument_info(self, symbol):
        return {}

    def transfer_to_trading(self, ccy, amount):
        return False


class _Host(PositionEvictionMixin, CapitalChecksMixin, DependencySetupMixin):
    """真实 mixin 拼装的 partial host（不跑重量级 OrderExecutor.__init__）。"""


def _host(fail=False):
    h = _Host()
    h.okx_client = _Client(fail=fail)
    h.config = {"trading": {}}
    # r153 共享快照字段
    h._account_info_cache = None
    h._account_info_cache_ts = 0
    h._account_info_cache_ttl = 5.0
    h._account_info_cache_max_stale_sec = 60.0
    # 父提交 `_get_min_notional` 专用私有缓存（改造后应无引用；此处补上以证红）
    h._account_equity_cache = None
    h._account_equity_cache_ttl = 2.0
    h._positions_cache = None
    h._positions_cache_time = 0.0
    h._positions_cache_ttl = 5.0
    h._funds_transferred = False
    h._ensure_balance_timeout = 8.0
    return h


# ─────────────────────── ① 三种消费者共用一次 REST ───────────────────────


def test_one_order_one_account_fetch_across_stages():
    """min_notional → margin 两站：父提交各付一次 REST，快照后合计一次。"""
    h = _host()
    h._get_min_notional(SYMBOL, PRICE, "spot_grid")
    assert h._check_margin_sufficient(SYMBOL, QTY, PRICE, 10) is True
    assert h.okx_client.account_calls == 1


def test_fresh_snapshot_serves_without_rest_and_keeps_same_object():
    h = _host()
    assert h._get_account_info_cached() is ACCOUNT
    assert h._get_account_info_cached() is ACCOUNT
    assert h.okx_client.account_calls == 1


# ─────────────────────── ② 断网降级：宽限复用 + 负缓存 ───────────────────────


def test_margin_check_survives_rest_outage_within_stale_grace():
    """快照 30s 龄（过 TTL、在 60s 宽限内）+ REST 断：保证金预检用旧快照放行。

    父提交 margin 预检直查 REST，异常即 fail-closed=False——网络一抖就误杀订单。
    """
    h = _host(fail=True)
    h._account_info_cache = dict(ACCOUNT)
    h._account_info_cache_ts = time.time() - 30
    assert h._check_margin_sufficient(SYMBOL, QTY, PRICE, 10) is True
    assert h.okx_client.account_calls == 1


def test_rest_outage_one_attempt_per_ttl_window():
    """负缓存：断网后 1 个 TTL 窗内，多个消费点只允许一次 REST 尝试。

    父提交每个消费点各试一次（1 次 getter + 再 1 次 getter + margin 1 次 = 3 次），
    一笔订单三个消费点各付一次 15s 超时＝650s 尾巴的直接来源。
    """
    h = _host(fail=True)
    h._account_info_cache = dict(ACCOUNT)
    h._account_info_cache_ts = time.time() - 30
    first = h._get_account_info_cached()
    second = h._get_account_info_cached()
    margin = h._check_margin_sufficient(SYMBOL, QTY, PRICE, 10)
    assert first == ACCOUNT and second == ACCOUNT and margin is True
    assert h.okx_client.account_calls == 1


def test_snapshot_fail_closed_beyond_60s_grace():
    """快照 61s 龄 + 断网 → None；margin 预检 fail-closed（与父提交一致，不得放松）。"""
    h = _host(fail=True)
    h._account_info_cache = dict(ACCOUNT)
    h._account_info_cache_ts = time.time() - 61
    assert h._get_account_info_cached() is None
    assert h._check_margin_sufficient(SYMBOL, QTY, PRICE, 10) is False


# ─────────────────────── ③ 首单划转也读同一快照 ───────────────────────


def test_first_order_balance_transfer_shares_snapshot():
    """margin 预检已取快照后，首单 _ensure_trading_balance 不得再付一次 REST。"""
    h = _host()
    assert h._check_margin_sufficient(SYMBOL, QTY, PRICE, 10) is True
    assert asyncio.run(h._ensure_trading_balance(1.0)) is True
    assert h.okx_client.account_calls == 1


# ─────────────────────── ④ positions 快照 TTL=5s ───────────────────────


def test_positions_snapshot_ttl_defaults_to_5s():
    from execution.order_executor import _executor
    src = inspect.getsource(_executor.OrderExecutor.__init__)
    assert 'get("positions_cache_ttl", 5.0)' in src, (
        "positions 快照 TTL 必须与 account 快照同为 5s（r133 §2.3 口径）")


def test_positions_snapshot_reused_within_5s():
    """3 秒前的持仓快照仍在 TTL 内：第二次查询不得再打 REST。"""
    h = _host()
    h._get_positions_checked()
    h._positions_cache_time = time.perf_counter() - 3.0
    h._get_positions_checked()
    assert h.okx_client.position_calls == 1


# ─────────────────────── ⑤ 五类消费者源码签名（防绕开快照） ───────────────────────


def test_all_account_consumers_read_the_shared_snapshot():
    from execution.order_executor import (_capital_checks, _dependency_setup,
                                          _order_persistence_mixin, _signal_handling)
    checks = inspect.getsource(_capital_checks)
    assert "self._get_account_info_cached()" in checks
    assert "self.okx_client.get_account_info" not in checks, (
        "margin/balance 仍有绕开快照的裸 REST")
    assert "okx_client.get_account_info" not in inspect.getsource(_dependency_setup), (
        "_get_min_notional 仍有绕开快照的裸 REST")
    sizing = inspect.getsource(_signal_handling)
    assert ("to_thread(self._get_account_info_cached)" in sizing
            or "critical_to_thread(self, self._get_account_info_cached)" in sizing), (
        "handle_signal sizing 必须走 to_thread 消费快照")
    assert "okx_client.get_account_info" not in sizing
    diag = inspect.getsource(_order_persistence_mixin)
    assert "to_thread(self._get_account_info_cached)" in diag
    assert "get_account_info_async" not in diag


# ─────────────────────── ⑥ 裁决链零 REST（口径见证，父提交已成立） ───────────────────────


def test_adjudication_chain_takes_no_account_rest():
    from core import risk_adjudicator
    from core.risk_gate import RiskGate

    assert "okx_client" not in inspect.getsource(risk_adjudicator)
    validate_src = inspect.getsource(RiskGate.validate)
    assert "get_account_info" not in validate_src
    assert "get_active_position_count" not in validate_src
