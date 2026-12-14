"""r178 止损上移同步（engine→exchange）+ fail-closed 替换 — 红证先行单元测试。

覆盖矩阵：
  A. config.yaml 参数锚定：sl_sync enabled / min_step 0.15% / 节流 60s
  B. ConditionalOrderManager.tighten_stop_loss：只紧不松（long/short 双向）
  C. 守卫：立即触发跳过 / 无现存 SL 不新建（heartbeat 兜底）/ 交易所恢复兜底 / 受保护仓跳过
  D. fail-closed：新单挂失败保留旧单；先挂新后撤旧（调用顺序断言）；节流窗口
  E. place_stop_loss(replace_existing=True)：绕过「已存在即返回/撤旧」短路
  F. update_stop_loss：fail-closed 重写（旧实现 cancel-first 的红证）
  G. _adjust_tp_sl_after_partial_fill：SL 重挂改为先挂后撤、多旧单合并
"""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import yaml

from core.conditional_order_manager import ConditionalOrderManager

_ROOT = Path(__file__).resolve().parents[2]
SYM = "SUI-USDT-SWAP"


# ═══════════════════════════════════════════════════════════════
# A. config.yaml 参数锚定
# ═══════════════════════════════════════════════════════════════

class TestConfigPins:
    def test_sl_sync_pins(self):
        cfg = yaml.safe_load((_ROOT / "config.yaml").read_text(encoding="utf-8"))
        sync = cfg["sl_sync"]
        assert sync["enabled"] is True, "r178：默认启用（fail-closed + 节流兜底风险）"
        assert sync["min_step_pct"] == 0.0015, "最小收紧步长 0.15%（兼作防抖）"
        assert sync["min_interval_seconds"] == 60, "同一 symbol:direction 节流 60s"


# ═══════════════════════════════════════════════════════════════
# 夹具
# ═══════════════════════════════════════════════════════════════

def _base_cfg(sl_sync=None):
    cfg = {
        "conditional_order": {
            "sync_interval_sec": 15,
            "heartbeat_interval_sec": 15,
            "rate_limit_window_sec": 60,
            "rate_limit_max_per_window": 10,
        },
    }
    cfg["sl_sync"] = sl_sync if sl_sync is not None else {
        "enabled": True,
        "min_step_pct": 0.0015,
        "min_interval_seconds": 60,
    }
    return cfg


def _make_com(sl_sync=None, market_last="1.0", place_results=None, exchange_algos=None):
    """构造 CM：place/cancel 调用序列记录于 calls；place_results 逐次出队。"""
    calls = []
    okx = Mock()
    okx.get_algo_orders_async = AsyncMock(return_value=list(exchange_algos or []))
    okx.validate_conditional_price = Mock(return_value=0.9)
    okx.get_ticker = Mock(return_value={"last": market_last})
    okx.cancel_algo_order = Mock(
        side_effect=lambda symbol, oid: calls.append(("cancel", oid)) or True
    )

    results = list(place_results if place_results is not None else [{"algoId": "ALGO1"}])

    def _place(**kwargs):
        calls.append(("place", kwargs.get("stop_price")))
        if results:
            return results.pop(0)
        return None

    okx.place_order = Mock(side_effect=_place)

    with patch("core.conditional_order_manager.ConditionalOrderManager._load_active_orders"):
        com = ConditionalOrderManager(_base_cfg(sl_sync), okx, Mock())
    com._save_active_orders = Mock()
    com._validate_placement_async = AsyncMock()
    com._get_net_position_for_symbol = AsyncMock(return_value=10.0)
    return com, okx, calls


def _seed_sl(com, oid="OLD1", price=0.95, qty=9.0, side="long", lev=3):
    com._active_orders[oid] = {
        "symbol": SYM,
        "side": side,
        "type": "stop_loss",
        "price": price,
        "quantity": qty,
        "leverage": lev,
        "is_algo": True,
    }


# ═══════════════════════════════════════════════════════════════
# B. 只紧不松（long / short）
# ═══════════════════════════════════════════════════════════════

class TestOnlyTighten:
    def test_long_looser_rejected(self):
        com, okx, calls = _make_com()
        _seed_sl(com, price=0.95)
        rid = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.94, "breakeven"))
        assert rid is None
        assert okx.place_order.call_count == 0
        assert com._sl_sync_stats["skipped_step"] == 1
        assert "OLD1" in com._active_orders

    def test_long_insufficient_step_rejected(self):
        com, okx, calls = _make_com()
        _seed_sl(com, price=0.95)
        # 阈值 0.95*(1+0.0015)=0.951425，0.951 不足步长
        rid = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.951, "trailing"))
        assert rid is None
        assert okx.place_order.call_count == 0
        assert com._sl_sync_stats["skipped_step"] == 1

    def test_long_tighten_places_and_cancels_old(self):
        com, okx, calls = _make_com()
        _seed_sl(com, price=0.95)
        rid = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.96, "breakeven"))
        assert rid == "ALGO1"
        assert calls == [("place", 0.96), ("cancel", "OLD1")], "fail-closed：先挂新后撤旧"
        assert "ALGO1" in com._active_orders
        assert "OLD1" not in com._active_orders
        assert com._sl_sync_stats["placed"] == 1

    def test_short_looser_rejected(self):
        com, okx, calls = _make_com()
        _seed_sl(com, price=1.05, side="short")
        rid = asyncio.run(com.tighten_stop_loss(SYM, "short", 1.049, "breakeven"))
        assert rid is None, "short 止损上移=价格走低；1.049 是放宽"
        assert okx.place_order.call_count == 0
        assert com._sl_sync_stats["skipped_step"] == 1

    def test_short_tighten_places(self):
        com, okx, calls = _make_com()
        _seed_sl(com, price=1.05, side="short")
        rid = asyncio.run(com.tighten_stop_loss(SYM, "short", 1.048, "trailing"))
        assert rid == "ALGO1"
        assert calls[0][0] == "place" and calls[-1] == ("cancel", "OLD1")


# ═══════════════════════════════════════════════════════════════
# C. 守卫：立即触发 / 无 SL / 交易所恢复 / 受保护仓
# ═══════════════════════════════════════════════════════════════

class TestGuards:
    def test_immediate_trigger_skipped(self):
        com, okx, calls = _make_com(market_last="1.0")
        _seed_sl(com, price=0.95)
        # long 新 SL 1.01 >= 市价 1.0 → 立即触发
        rid = asyncio.run(com.tighten_stop_loss(SYM, "long", 1.01, "breakeven"))
        assert rid is None
        assert okx.place_order.call_count == 0
        assert com._sl_sync_stats["skipped_guard"] == 1
        assert "OLD1" in com._active_orders

    def test_no_active_sl_defers_to_heartbeat(self):
        com, okx, calls = _make_com(exchange_algos=[])
        rid = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.96, "breakeven"))
        assert rid is None, "无现存 SL 时不在此新建（heartbeat 兜底）"
        assert okx.place_order.call_count == 0
        assert com._sl_sync_stats["skipped_guard"] == 1

    def test_recovers_exchange_sl_before_tightening(self):
        algo = {
            "instId": SYM, "algoId": "EX1", "slTriggerPx": "0.95",
            "posSide": "net", "lever": "3", "state": "live",
        }
        com, okx, calls = _make_com(exchange_algos=[algo])
        rid = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.96, "breakeven"))
        assert rid == "ALGO1"
        # 恢复单 quantity=0 → 回退净仓（AsyncMock=10）
        assert calls == [("place", 0.96), ("cancel", "EX1")]

    def test_protected_symbol_never_touched(self):
        com, okx, calls = _make_com()
        _seed_sl(com, price=0.95)
        with patch("core.conditional_order_manager.is_protected_symbol", return_value=True), \
             patch("core.conditional_order_manager.guard_skip_receipt", Mock()):
            rid = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.96, "breakeven"))
        assert rid is None
        assert okx.place_order.call_count == 0
        assert "OLD1" in com._active_orders

    def test_disabled_by_config(self):
        com, okx, calls = _make_com(sl_sync={"enabled": False})
        _seed_sl(com, price=0.95)
        rid = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.96, "breakeven"))
        assert rid is None
        assert okx.place_order.call_count == 0


# ═══════════════════════════════════════════════════════════════
# D. fail-closed / 节流
# ═══════════════════════════════════════════════════════════════

class TestFailClosedAndThrottle:
    def test_place_failure_keeps_old_sl(self):
        com, okx, calls = _make_com(place_results=[None])
        _seed_sl(com, price=0.95)
        rid = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.96, "breakeven"))
        assert rid is None
        assert ("cancel", "OLD1") not in calls, "新单失败时绝不撤旧单"
        assert "OLD1" in com._active_orders
        assert com._sl_sync_stats["failed"] == 1

    def test_throttle_second_attempt_skipped(self):
        com, okx, calls = _make_com(place_results=[{"algoId": "ALGO1"}, {"algoId": "ALGO2"}])
        _seed_sl(com, price=0.95)
        first = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.96, "breakeven"))
        assert first == "ALGO1"
        second = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.97, "trailing"))
        assert second is None
        assert okx.place_order.call_count == 1
        assert com._sl_sync_stats["skipped_throttle"] == 1


# ═══════════════════════════════════════════════════════════════
# E. place_stop_loss(replace_existing=True) 绕过短路
# ═══════════════════════════════════════════════════════════════

class TestReplaceExistingParam:
    def test_default_path_returns_existing_without_placing(self):
        com, okx, calls = _make_com()
        _seed_sl(com, price=0.95)
        rid = asyncio.run(com.place_stop_loss(
            symbol=SYM, side="long", quantity=9.0,
            trigger_price=0.9505, leverage=3, is_new_position=False,
        ))
        assert rid == "OLD1", "默认路径：存在等价 SL → 返回现有单（幂等语义）"
        assert okx.place_order.call_count == 0

    def test_replace_existing_places_new_even_with_small_drift(self):
        com, okx, calls = _make_com()
        _seed_sl(com, price=0.95)
        rid = asyncio.run(com.place_stop_loss(
            symbol=SYM, side="long", quantity=9.0,
            trigger_price=0.9505, leverage=3, is_new_position=False,
            replace_existing=True,
        ))
        assert rid == "ALGO1", "replace_existing=True：绕过「已存在即返回」，真实挂新单"
        assert okx.place_order.call_count == 1
        assert "OLD1" in com._active_orders, "旧单由调用方在新单成功后撤销"


# ═══════════════════════════════════════════════════════════════
# F. update_stop_loss fail-closed 重写
# ═══════════════════════════════════════════════════════════════

class TestUpdateStopLossFailClosed:
    def test_success_places_before_cancel(self):
        com, okx, calls = _make_com(place_results=[{"algoId": "ALGO1"}])
        _seed_sl(com, price=0.95)
        rid = asyncio.run(com.update_stop_loss(SYM, "OLD1", 0.96, is_new_position=False))
        assert rid == "ALGO1"
        assert calls == [("place", 0.96), ("cancel", "OLD1")], "红证：旧实现 cancel 在前"

    def test_failure_keeps_old_sl(self):
        com, okx, calls = _make_com(place_results=[None])
        _seed_sl(com, price=0.95)
        rid = asyncio.run(com.update_stop_loss(SYM, "OLD1", 0.96, is_new_position=False))
        assert rid is None
        assert calls == [("place", 0.96)], "红证：旧实现会先 cancel 造成裸仓"
        assert "OLD1" in com._active_orders


# ═══════════════════════════════════════════════════════════════
# G. 部分成交后 SL 重挂：先挂后撤 + 多旧单合并
# ═══════════════════════════════════════════════════════════════

class TestPartialFillSlFailClosed:
    def _obj(self, com):
        from execution.order_executor._partial_fill import PartialFillMixin

        class _Fake(PartialFillMixin):
            pass

        obj = _Fake()
        obj._conditional_manager = com
        obj.okx_client = Mock()
        obj.okx_client.contracts_to_coins = Mock(return_value=2.0)
        return obj

    def test_sl_replaced_before_old_cancelled(self):
        com, okx, calls = _make_com(place_results=[{"algoId": "ALGO1"}])
        _seed_sl(com, oid="OLD1", price=0.95)
        _seed_sl(com, oid="OLD2", price=0.951)
        obj = self._obj(com)
        order_info = {"pos_side": "long", "direction": "buy", "leverage": 3}
        asyncio.run(obj._adjust_tp_sl_after_partial_fill(SYM, 5, order_info))
        assert calls[0][0] == "place", "红证：旧实现先 cancel"
        assert ("cancel", "OLD1") in calls and ("cancel", "OLD2") in calls, "多旧单合并为一张新单后全部撤销"
        assert "ALGO1" in com._active_orders

    def test_sl_place_failure_keeps_old(self):
        com, okx, calls = _make_com(place_results=[None])
        _seed_sl(com, oid="OLD1", price=0.95)
        obj = self._obj(com)
        order_info = {"pos_side": "long", "direction": "buy", "leverage": 3}
        asyncio.run(obj._adjust_tp_sl_after_partial_fill(SYM, 5, order_info))
        assert ("cancel", "OLD1") not in calls, "重挂失败时绝不撤旧单"
        assert "OLD1" in com._active_orders
