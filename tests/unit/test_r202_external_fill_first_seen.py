"""r202：外部成交归属按首次观测定案，旧引擎条件单成交不得被重新判成 external。

实盘 pid7492：13:16 SUI 20x 空单由交易所条件SL/TP平仓，clOrdId 为空；轮询期间
品种在 engine_book_symbols＋宽限尾内，成交归 engine；180s 后同一批旧成交仍在
/trade/fills 最近页里，ExternalTradeTracker 当时只按“当前book”重新分类，把
引擎自己的2笔成交累计成 external -0.3805，15:38又把16笔累计成 -0.5798，
engine_equity 被虚增、真实账户亏损被隔离。修复：tracker记住所有已观测 fillId
（不只 external），每笔只归属一次；归属引擎的旧成交永不重判。
"""
import time
from types import SimpleNamespace

from execution.order_executor import OrderExecutor
from kernel.external_trade_flow import ExternalTradeTracker


class _StubClient:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = 0

    def get_fills(self, limit=100):
        self.calls += 1
        return self.pages.pop(0) if self.pages else []


def _fill(bill, *, pnl="-0.18", fee="-0.024", inst="SUI-USDT-SWAP", ts=1000.0):
    return {"instId": inst, "clOrdId": "", "fillPnl": pnl, "fee": fee,
            "ts": str(int(ts * 1000)), "billId": bill, "tradeId": f"T-{bill}"}


def test_engine_fill_seen_with_owned_book_is_never_reclassified_after_book_empty():
    boot = time.time() - 3600.0
    engine_fill = _fill("engine-cond-close-1", ts=boot - 30)
    client = _StubClient([[engine_fill], [engine_fill], [engine_fill]])
    books = iter([{"SUI-USDT-SWAP"}, set(), set()])
    tracker = ExternalTradeTracker(
        client, boot_ts=boot - 60.0, book_provider=lambda: next(books), poll_interval=20.0)
    assert tracker.maybe_poll(now=1000.0) == 0        # 引擎自己的条件单成交
    assert tracker.external_realized_since_boot() == 0.0
    assert tracker.maybe_poll(now=1030.0) == 0        # 宽限尾已过，同一旧成交仍在最近页
    assert tracker.maybe_poll(now=1060.0) == 0
    assert tracker.external_realized_since_boot() == 0.0
    assert "engine-cond-close-1" in tracker._observed_fill_ids


def test_new_genuine_external_fill_after_engine_fill_is_still_isolated():
    boot = time.time() - 3600.0
    engine_fill = _fill("eng-1", ts=boot - 20)
    ext_fill = _fill("copy-1", pnl="2.0", fee="-0.2", inst="DOGE-USDT-SWAP", ts=boot + 10)
    pages = [[engine_fill], [engine_fill], [engine_fill, ext_fill], [engine_fill, ext_fill]]
    books = iter([{"SUI-USDT-SWAP"}, set(), set(), set()])
    tracker = ExternalTradeTracker(
        client=_StubClient(pages), boot_ts=boot, book_provider=lambda: next(books),
        poll_interval=20.0)
    assert tracker.maybe_poll(now=1000.0) == 0
    assert tracker.maybe_poll(now=1030.0) == 0
    assert tracker.maybe_poll(now=1060.0) == 1
    assert tracker.external_realized_since_boot() == 1.8
    assert tracker.maybe_poll(now=1090.0) == 0        # 新页重复不再累加
    assert tracker.external_realized_since_boot() == 1.8
    assert tracker.diagnostics()["fills_since_boot"] == 1


def test_first_seen_external_still_counted_once_across_repeated_pages():
    boot = time.time() - 3600.0
    ext = _fill("copy-only-1", pnl="1.5", fee="-0.1", inst="DOGE-USDT-SWAP", ts=boot + 10)
    tracker = ExternalTradeTracker(
        _StubClient([[ext], [ext], [ext]]), boot_ts=boot,
        book_provider=lambda: set(), poll_interval=20.0)
    assert tracker.maybe_poll(now=1000.0) == 1
    assert tracker.maybe_poll(now=1030.0) == 0
    assert tracker.maybe_poll(now=1060.0) == 0
    assert tracker.external_realized_since_boot() == 1.4
    assert tracker.diagnostics()["fills_since_boot"] == 1


def test_unreadable_book_first_observation_is_frozen_as_engine_fail_safe():
    boot = time.time() - 3600.0
    f = _fill("ambiguous-1", ts=boot + 10)
    books = iter([None, set()])
    tracker = ExternalTradeTracker(
        _StubClient([[f], [f]]), boot_ts=boot, book_provider=lambda: next(books),
        poll_interval=20.0)
    assert tracker.maybe_poll(now=1000.0) == 0   # book None → fail-safe 不隔离
    assert tracker.maybe_poll(now=1030.0) == 0   # 不因后来可读而追溯重判；宁可当引擎
    assert tracker.external_realized_since_boot() == 0.0
    assert tracker.last_error is None


def test_tradeid_fallback_and_observed_set_is_bounded():
    boot = time.time() - 3600.0

    def fill_with_trade_only(i):
        f = _fill(f"bill-{i}", inst="DOGE-USDT-SWAP", ts=boot + 10)
        if i == 0:
            f.pop("billId")   # 无 billId 时用 tradeId 定案，不能每轮重复
        return f

    page = [fill_with_trade_only(i) for i in range(105)]
    tracker = ExternalTradeTracker(
        _StubClient([page, page]), boot_ts=boot, book_provider=lambda: set(),
        poll_interval=20.0, max_observed_ids=100)
    assert tracker.maybe_poll(now=1000.0) == 105
    assert tracker.maybe_poll(now=1030.0) == 0
    assert len(tracker._observed_fill_ids) <= 100
    assert len(tracker._observed_order) <= 100
    # 被逐出观测窗的旧 external 仍由 ExternalTradeLedger._seen 去重，不会二次计入。
    assert tracker.diagnostics()["fills_since_boot"] == 105


def test_order_executor_grace_default_extended_to_600s_for_poll_outage_resilience():
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._active_orders = {}
    ex._trade_journal = SimpleNamespace(_open_positions={
        "SUI-USDT-SWAP": SimpleNamespace(strategy_name="high_leverage_scalp")})
    ex._engine_ownership_recent = {}
    assert ex.engine_ownership_symbols(now=1000.0) == {"SUI-USDT-SWAP"}
    ex._trade_journal._open_positions.clear()
    assert ex.engine_ownership_symbols(now=1599.0) == {"SUI-USDT-SWAP"}
    assert ex.engine_ownership_symbols(now=1600.1) == set()
