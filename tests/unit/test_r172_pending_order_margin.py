"""r172 挂单保证金归属 — 单元测试。

实盘失败模式（2026-12-12 只读取证）：账户 `used_margin`=13.76U，其中 SUI 持仓
保证金 1.45U 已由账本解释、另有一笔 **12.00U 手动限价卖单**（SUI sell 1022 张
@0.5871、lever 50、clOrdId 为空）计入 frozenBal。挂单不在 `trade_records` 里，
旧口径对账 delta=-11.73U 超容差 → `skipping offensive optimization` 全天生效。
本组测试锁定：账户级挂单占用必须按 clOrdId 归属拆分，系统单进策略挂单桶、其它进
外部挂单桶；只有两者之和能把 delta 抹进容差时对账才通过；证据缺失继续 fail-closed。
"""

import pytest

from risk._adaptive_capital_utilization import AdaptiveCapitalUtilizationMixin
from risk._adaptive_orphan_positions import AdaptiveOrphanPositionMixin
from risk.margin_attribution import split_margin_attribution
from risk.pending_order_margin import (
    DEFAULT_SYSTEM_PREFIX,
    PendingMarginSplit,
    classify_pending_order_margins,
    is_system_cl_ord_id,
    pending_margin_note,
    system_cl_ord_prefix,
)

# 2026-12-12 实盘读数（纯只读快照）
LIVE_USED_MARGIN = 13.7629
LIVE_POSITION_MARGIN = 2.03      # 账本 SUI short qty=7 @0.5818
LIVE_PENDING_MARGIN = 12.000324  # 1022 × 0.5871 / 50，与账户 imr 完全一致


def _contracts_to_coins(symbol, contracts):
    """测试换算：1 张 = 1 币（面值问题另有 unknown 分支专门覆盖）。"""
    return contracts


def _order(**overrides):
    base = {
        "instId": "SUI-USDT-SWAP",
        "sz": "1022",
        "accFillSz": "0",
        "px": "0.5871",
        "lever": "50",
        "clOrdId": f"{DEFAULT_SYSTEM_PREFIX}-grid-1",
    }
    base.update(overrides)
    return base


class TestClOrdAttribution:
    def test_system_prefix(self):
        assert is_system_cl_ord_id("okxqt-grid-1", "okxqt")
        assert is_system_cl_ord_id("OKXQT-GRID-1", "okxqt")  # 大小写不敏感

    def test_empty_foreign_or_missing_is_external(self):
        assert not is_system_cl_ord_id("", "okxqt")
        assert not is_system_cl_ord_id(None, "okxqt")
        assert not is_system_cl_ord_id("manual-12u", "okxqt")
        assert not is_system_cl_ord_id("okxqt-grid-1", "")  # 无系统标识一律外部

    def test_prefix_from_config(self):
        cfg = {"execution": {"idempotency_prefix": " MySys "}}
        assert system_cl_ord_prefix(cfg) == "mysys"
        assert system_cl_ord_prefix({}) == DEFAULT_SYSTEM_PREFIX
        assert system_cl_ord_prefix(None) == DEFAULT_SYSTEM_PREFIX


class TestClassifyPendingOrders:
    def test_live_manual_order_is_external(self):
        # 实盘那笔手动单：clOrdId 为空 → 外部桶，估算值与账户 imr 一致
        split = classify_pending_order_margins(
            [_order(clOrdId="")], _contracts_to_coins)
        assert split.strategy_count == 0
        assert split.external_count == 1
        assert split.strategy_margin == pytest.approx(0.0)
        assert split.external_margin == pytest.approx(LIVE_PENDING_MARGIN, abs=1e-6)

    def test_system_order_is_strategy(self):
        split = classify_pending_order_margins(
            [_order()], _contracts_to_coins)
        assert split.strategy_count == 1
        assert split.external_count == 0
        assert split.strategy_margin == pytest.approx(LIVE_PENDING_MARGIN, abs=1e-6)

    def test_mixed_orders_split_by_prefix(self):
        split = classify_pending_order_margins(
            [_order(), _order(clOrdId="", sz="100", px="1.0", lever="10")],
            _contracts_to_coins)
        assert split.strategy_count == 1
        assert split.external_count == 1
        assert split.external_margin == pytest.approx(10.0)

    @pytest.mark.parametrize("field,value", [
        ("reduceOnly", "true"),
        ("isTpLimit", "true"),
        ("tdMode", "cash"),
    ])
    def test_non_margin_orders_skipped(self, field, value):
        split = classify_pending_order_margins(
            [_order(**{field: value})], _contracts_to_coins)
        assert split == PendingMarginSplit()  # 全部为 0

    def test_partial_fill_uses_remaining(self):
        # sz=100、已成交 40 → 剩余 60 张 × 1.0 / 2 = 30U
        split = classify_pending_order_margins(
            [_order(sz="100", accFillSz="40", px="1.0", lever="2")],
            _contracts_to_coins)
        assert split.strategy_margin == pytest.approx(30.0)

    def test_zero_remaining_skipped(self):
        split = classify_pending_order_margins(
            [_order(sz="100", accFillSz="100")], _contracts_to_coins)
        assert split.strategy_count == 0
        assert split.external_count == 0
        assert split.strategy_margin == 0.0
        assert split.external_margin == 0.0

    def test_missing_price_or_lever_is_unknown(self):
        split = classify_pending_order_margins(
            [_order(px="", avgPx="", fillPx=""),
             _order(lever="0"),
             _order(instId="")],
            _contracts_to_coins)
        assert split.unknown_count == 3
        assert split.strategy_margin == 0.0
        assert split.external_margin == 0.0

    def test_instrument_metadata_failure_is_unknown(self):
        def _raise(symbol, contracts):
            raise ValueError("instrument info unavailable")

        split = classify_pending_order_margins([_order()], _raise)
        assert split.unknown_count == 1
        assert split.strategy_margin == 0.0

    def test_non_dict_entries_ignored(self):
        split = classify_pending_order_margins(
            [None, "x", _order()], _contracts_to_coins)
        assert split.strategy_count == 1

    def test_note_is_falsifiable(self):
        split = classify_pending_order_margins(
            [_order(clOrdId="")], _contracts_to_coins)
        note = pending_margin_note(split)
        assert "external=1 order(s)" in note
        assert "unknown=0" in note
        assert pending_margin_note(None) == "pending snapshot=unavailable"


class TestReconciliationWithPending:
    def _records(self):
        return [{
            "symbol": "SUI-USDT-SWAP",
            "side": "short",
            "strategy_name": "grid",
            "quantity": 7.0,
            "filled_price": 0.5818,
            "margin": LIVE_POSITION_MARGIN,
        }]

    def test_manual_pending_order_unblocks_reconciliation(self):
        split = split_margin_attribution(
            self._records(), LIVE_USED_MARGIN,
            pending_strategy_margin=0.0,
            pending_external_margin=LIVE_PENDING_MARGIN,
        )
        assert split.strategy_used_margin == pytest.approx(LIVE_POSITION_MARGIN)
        assert split.external_pending_margin == pytest.approx(LIVE_PENDING_MARGIN)
        assert split.delta == pytest.approx(
            LIVE_POSITION_MARGIN + LIVE_PENDING_MARGIN - LIVE_USED_MARGIN, abs=1e-4)
        assert split.ok is True
        # 名义部署 = 7 × 0.5818
        assert split.strategy_notional == pytest.approx(7.0 * 0.5818)

    def test_without_pending_evidence_still_fail_closed(self):
        split = split_margin_attribution(self._records(), LIVE_USED_MARGIN)
        assert split.delta == pytest.approx(LIVE_POSITION_MARGIN - LIVE_USED_MARGIN)
        assert split.ok is False
        assert split.external_pending_margin == 0.0

    def test_system_pending_does_not_inflate_strategy_usage(self):
        split = split_margin_attribution(
            self._records(), LIVE_USED_MARGIN,
            pending_strategy_margin=LIVE_PENDING_MARGIN,
            pending_external_margin=0.0,
        )
        # 系统挂单只参与对账，不进已部署仓位口径
        assert split.strategy_used_margin == pytest.approx(LIVE_POSITION_MARGIN)
        assert split.strategy_pending_margin == pytest.approx(LIVE_PENDING_MARGIN)
        assert split.ok is True

    def test_placeholder_position_counts_external(self):
        records = [{
            "symbol": "XRP-USDT-SWAP",
            "side": "long",
            "strategy_name": "sync",
            "quantity": 100.0,
            "margin": 17.68608,
        }]
        split = split_margin_attribution(
            records, 17.7115, pending_external_margin=0.0)
        assert split.framework_external_margin == pytest.approx(17.68608)
        assert split.ok is True

    def test_spot_records_never_consume_margin(self):
        records = [{
            "symbol": "BTC-USDT",
            "side": "long",
            "strategy_name": "grid",
            "quantity": 0.001,
            "filled_price": 100000.0,
            "margin": 100.0,
        }]
        split = split_margin_attribution(records, 0.0)
        assert split.strategy_used_margin == 0.0
        assert split.strategy_notional == 0.0
        assert split.ok is True


class _FakeStorage:
    def __init__(self, records):
        self._records = records

    def get_trade_records_by_status(self, status):
        assert status == "open"
        return [dict(r) for r in self._records]


class _FakeClient:
    def __init__(self, orders, info=None, fail=False):
        self._orders = orders
        self._info = info if info is not None else {"ctVal": "1"}
        self._fail = fail

    def get_orders_checked(self, inst_type):
        assert inst_type == "SWAP"
        if self._fail:
            raise RuntimeError("orders endpoint down")
        return self._orders

    def get_instrument_info(self, symbol):
        return self._info


class _MixinHarness(AdaptiveOrphanPositionMixin, AdaptiveCapitalUtilizationMixin):
    def __init__(self, records, client):
        self.config = {"execution": {"idempotency_prefix": DEFAULT_SYSTEM_PREFIX}}
        self.sqlite_storage = _FakeStorage(records)
        self.okx_client = client
        self.account_manager = None
        self._pending_margin_split = None
        self._last_margin_split = None


class TestMixinWiring:
    def _records(self):
        return [{
            "symbol": "SUI-USDT-SWAP",
            "side": "short",
            "strategy_name": "grid",
            "quantity": 7.0,
            "filled_price": 0.5818,
            "margin": LIVE_POSITION_MARGIN,
        }]

    def test_pending_split_feeds_reconciliation(self):
        harness = _MixinHarness(
            self._records(), _FakeClient([_order(clOrdId="")]))
        harness._pending_margin_split = harness._fetch_pending_margin_split()
        assert harness._pending_margin_split.external_count == 1
        (usage, strategy_used, delta, ok, external) = (
            harness._compute_strategy_margin_usage(LIVE_USED_MARGIN))
        assert strategy_used == pytest.approx(LIVE_POSITION_MARGIN)
        assert external == 0.0
        assert ok is True
        assert delta == pytest.approx(
            LIVE_POSITION_MARGIN + LIVE_PENDING_MARGIN - LIVE_USED_MARGIN, abs=1e-4)
        assert harness._last_margin_split.external_pending_margin == pytest.approx(
            LIVE_PENDING_MARGIN, abs=1e-6)

    def test_orders_query_failure_stays_fail_closed(self):
        harness = _MixinHarness(
            self._records(), _FakeClient(None, fail=True))
        harness._pending_margin_split = harness._fetch_pending_margin_split()
        assert harness._pending_margin_split is None
        (_, _, _, ok, _) = harness._compute_strategy_margin_usage(LIVE_USED_MARGIN)
        assert ok is False

    def test_missing_instrument_metadata_is_unknown_not_guessed(self):
        harness = _MixinHarness(
            self._records(), _FakeClient([_order(clOrdId="")], info={}))
        harness._pending_margin_split = harness._fetch_pending_margin_split()
        assert harness._pending_margin_split.unknown_count == 1
        assert harness._pending_margin_split.external_margin == 0.0
        (_, _, _, ok, _) = harness._compute_strategy_margin_usage(LIVE_USED_MARGIN)
        assert ok is False
