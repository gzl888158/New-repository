"""r178.1 策略层止损档位上报告 + TP 部分成交重挂 fail-closed + 止盈后 SL 口径统一 — 红证先行。

覆盖矩阵：
  A. CM 守卫与口径：tighten_stop_loss 影子窗口跳过 / source 独立节流窗口 / 审计 source
  B. 替换语义 clOrdId：replace_existing=True 追加一次性 nonce，避免与在挂旧单 51068 碰撞
  C. place_take_profit(replace_existing=True)：绕过同价防重短路 + 新 clOrdId；默认路径不变
  D. _adjust_tp_sl_after_partial_fill TP 段：先挂新后撤旧 / 失败保留旧单 / 多档逐张替换
  E. update_stop_loss_after_tp：数量继承 bot 覆盖量（XRP 0.06 手动 never_touch 口径）/
     小 drift 仍真实替换 / 先挂后撤 / 失败保旧 / 受保护仓与影子跳过 / 交易所恢复回退净仓 / side 过滤
  F. 策略→执行层档位上报口径：_sl_uplink 舍入与 source / fail-open；
     scalping 保本/动态 trailing/ATR trailing/TP3/波动率自适应；trend trailing；donchian/sniper trailing；
     策略注入链（ScalpingConfigMixin / TrendStrategyBase / StrategyManager）
"""

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
import yaml

from core.conditional_order_manager import ConditionalOrderManager
from execution.shadow_mirror import ShadowMirror
from strategies._sl_uplink import report_stop_to_exchange
from utils.helpers import (
    adjust_stop_loss_for_volatility,
    calculate_trailing_stop,
    get_price_precision,
)

_ROOT = Path(__file__).resolve().parents[2]
SYM = "SUI-USDT-SWAP"


# ═══════════════════════════════════════════════════════════════
# 夹具
# ═══════════════════════════════════════════════════════════════

def _base_cfg(sl_sync=None, extra=None):
    cfg = {
        "conditional_order": {
            "sync_interval_sec": 15,
            "heartbeat_interval_sec": 15,
            "rate_limit_window_sec": 60,
            "rate_limit_max_per_window": 10,
        },
        "sl_sync": sl_sync if sl_sync is not None else {
            "enabled": True,
            "min_step_pct": 0.0015,
            "min_interval_seconds": 60,
        },
    }
    if extra:
        cfg.update(extra)
    return cfg


def _make_com(sl_sync=None, market_last="1.0", place_results=None,
              exchange_algos=None, extra_cfg=None):
    """构造 CM：place/cancel 调用序列记录于 calls；place kwargs 记录于 placed。"""
    calls = []
    placed = []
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
        placed.append(dict(kwargs))
        if results:
            return results.pop(0)
        return None

    okx.place_order = Mock(side_effect=_place)

    with patch("core.conditional_order_manager.ConditionalOrderManager._load_active_orders"):
        com = ConditionalOrderManager(_base_cfg(sl_sync, extra_cfg), okx, Mock())
    com._save_active_orders = Mock()
    com._validate_placement_async = AsyncMock()
    com._get_net_position_for_symbol = AsyncMock(return_value=10.0)
    return com, okx, calls, placed


def _seed_sl(com, oid="OLD1", price=0.95, qty=9.0, side="long", lev=3, symbol=SYM):
    com._active_orders[oid] = {
        "symbol": symbol,
        "side": side,
        "type": "stop_loss",
        "price": price,
        "quantity": qty,
        "leverage": lev,
        "is_algo": True,
    }


def _seed_tp(com, oid="OLDTP", price=1.10, qty=5.0, side="long", lev=3, symbol=SYM):
    com._active_orders[oid] = {
        "symbol": symbol,
        "side": side,
        "type": "take_profit",
        "price": price,
        "quantity": qty,
        "leverage": lev,
        "is_algo": True,
    }


def _set_positions(okx, positions, coins_scale=1.0):
    okx.get_positions = Mock(return_value=list(positions))
    okx.get_positions_checked = Mock(return_value=list(positions))  # r179 批外②：COM 改调 checked
    okx.contracts_to_coins = Mock(side_effect=lambda symbol, qty: qty * coins_scale)


# ═══════════════════════════════════════════════════════════════
# A. CM：影子守卫 / source 独立节流
# ═══════════════════════════════════════════════════════════════

class TestTightenGuardSource:
    def test_shadow_mode_skips_tighten(self):
        com, okx, calls, placed = _make_com(
            extra_cfg={"execution": {"shadow_mirror": {"mode": "shadow"}}}
        )
        _seed_sl(com, price=0.95)
        rid = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.96, "breakeven"))
        assert rid is None
        assert placed == [], "影子窗口下不允许任何条件单写入"
        assert com._sl_sync_stats["skipped_shadow"] == 1
        assert "OLD1" in com._active_orders

    def test_shadow_attr_override_skips_tighten(self):
        com, okx, calls, placed = _make_com()
        com._shadow_mirror = ShadowMirror(path="unused.jsonl", mode="shadow")
        _seed_sl(com, price=0.95)
        rid = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.96, "trailing"))
        assert rid is None and placed == []

    def test_engine_and_strategy_have_independent_throttle_windows(self):
        com, okx, calls, placed = _make_com(
            place_results=[{"algoId": "A1"}, {"algoId": "A2"}]
        )
        _seed_sl(com, oid="OLD1", price=0.95)
        first = asyncio.run(com.tighten_stop_loss(SYM, "long", 0.96, "breakeven"))
        assert first == "A1"
        second = asyncio.run(com.tighten_stop_loss(
            SYM, "long", 0.97, "trailing", source="strategy"
        ))
        assert second == "A2", "策略侧上报不应被引擎 5s tick 占满的节流窗口饿死"
        assert com._sl_sync_stats["skipped_throttle"] == 0
        assert calls == [("place", 0.96), ("cancel", "OLD1"), ("place", 0.97), ("cancel", "A1")]
        assert f"{SYM}:long:engine" in com._sl_sync_last
        assert f"{SYM}:long:strategy" in com._sl_sync_last

    def test_strategy_source_throttled_on_second_call(self):
        com, okx, calls, placed = _make_com()
        _seed_sl(com, oid="OLD1", price=0.95)
        first = asyncio.run(com.tighten_stop_loss(
            SYM, "long", 0.96, "breakeven", source="strategy"
        ))
        assert first == "ALGO1"
        second = asyncio.run(com.tighten_stop_loss(
            SYM, "long", 0.97, "trailing", source="strategy"
        ))
        assert second is None
        assert com._sl_sync_stats["skipped_throttle"] == 1
        assert len(placed) == 1

    def test_audit_entry_carries_source(self):
        com, okx, calls, placed = _make_com()
        _seed_sl(com, oid="OLD1", price=0.95)
        asyncio.run(com.tighten_stop_loss(SYM, "long", 0.96, "breakeven", source="strategy"))
        audits = [a for a in com._audit_log if a.get("action") == "tighten_stop_loss"]
        assert audits and audits[-1]["details"].get("source") == "strategy"


# ═══════════════════════════════════════════════════════════════
# B. 替换语义 clOrdId：不得与在挂旧单碰撞
# ═══════════════════════════════════════════════════════════════

class TestReplaceClOrdId:
    def test_replace_calls_use_fresh_clordid(self):
        com, okx, calls, placed = _make_com(
            place_results=[{"algoId": "A1"}, {"algoId": "A2"}]
        )
        _seed_sl(com, price=0.95)
        for _ in range(2):
            asyncio.run(com.place_stop_loss(
                symbol=SYM, side="long", quantity=9.0, trigger_price=0.95,
                leverage=3, is_new_position=False, replace_existing=True,
            ))
        assert len(placed) == 2
        assert placed[0]["clOrdId"] != placed[1]["clOrdId"], (
            "红证：旧实现 replace 复用确定性 clOrdId，与在挂旧单同价即 51068"
        )
        assert placed[0]["clOrdId"] != com._gen_algo_cl_ord_id(SYM, "long", "stop_loss", 0.95)

    def test_replace_same_price_not_blocked_by_51068_duplicate(self):
        com, okx, calls, placed = _make_com()
        _seed_sl(com, oid="OLD1", price=0.95)
        live_ids = {com._gen_algo_cl_ord_id(SYM, "long", "stop_loss", 0.95)}

        def _place(**kw):
            placed.append(dict(kw))
            if kw.get("clOrdId") in live_ids:
                return {"_failed": True, "sCode": "51068", "sMsg": "duplicate clOrdId"}
            return {"algoId": "NEW1"}

        okx.place_order = Mock(side_effect=_place)
        com._sync_with_exchange = AsyncMock()
        rid = asyncio.run(com.place_stop_loss(
            symbol=SYM, side="long", quantity=9.0, trigger_price=0.95,
            leverage=3, is_new_position=False, replace_existing=True,
        ))
        assert rid == "NEW1", "红证：旧实现返回伪成功 duplicate_handled"
        assert "NEW1" in com._active_orders

    def test_default_path_keeps_deterministic_clordid(self):
        com, okx, calls, placed = _make_com()
        asyncio.run(com.place_stop_loss(
            symbol=SYM, side="long", quantity=9.0, trigger_price=0.95,
            leverage=3, is_new_position=True,
        ))
        assert placed[0]["clOrdId"] == com._gen_algo_cl_ord_id(SYM, "long", "stop_loss", 0.95)


# ═══════════════════════════════════════════════════════════════
# C. place_take_profit(replace_existing=True)
# ═══════════════════════════════════════════════════════════════

class TestPlaceTakeProfitReplace:
    def test_default_blocks_same_price_existing(self):
        com, okx, calls, placed = _make_com()
        _seed_tp(com, price=1.10, qty=5.0)
        res = asyncio.run(com.place_take_profit(SYM, "long", 2.0, 1.10, 3))
        assert res is None
        assert placed == []

    def test_replace_existing_places_new_with_fresh_clordid(self):
        com, okx, calls, placed = _make_com(place_results=[{"algoId": "TPNEW"}])
        _seed_tp(com, price=1.10, qty=5.0)
        res = asyncio.run(com.place_take_profit(
            SYM, "long", 2.0, 1.10, 3, replace_existing=True
        ))
        assert res == "TPNEW"
        assert len(placed) == 1
        assert placed[0]["clOrdId"] != com._gen_algo_cl_ord_id(SYM, "long", "take_profit", 1.10)
        assert "OLDTP" in com._active_orders, "旧单由调用方在新单成功后撤销"


# ═══════════════════════════════════════════════════════════════
# D. 部分成交后 TP 重挂：先挂新后撤旧（fail-closed）
# ═══════════════════════════════════════════════════════════════

class TestPartialFillTpFailClosed:
    def _obj(self, com):
        from execution.order_executor._partial_fill import PartialFillMixin

        class _Fake(PartialFillMixin):
            pass

        obj = _Fake()
        obj._conditional_manager = com
        obj.okx_client = Mock()
        obj.okx_client.contracts_to_coins = Mock(return_value=2.0)
        return obj

    def _info(self):
        return {"pos_side": "long", "direction": "buy", "leverage": 3}

    def test_tp_replaced_before_old_cancelled(self):
        com, okx, calls, placed = _make_com(place_results=[{"algoId": "NEWTP"}])
        _seed_tp(com, oid="OLDTP", price=1.10, qty=5.0)
        obj = self._obj(com)
        asyncio.run(obj._adjust_tp_sl_after_partial_fill(SYM, 5, self._info()))
        assert calls[0][0] == "place", "红证：旧实现先 cancel 后 place（裸 TP 窗口）"
        assert calls == [("place", 1.10), ("cancel", "OLDTP")]
        assert "NEWTP" in com._active_orders
        assert "OLDTP" not in com._active_orders
        assert placed[0]["quantity"] == pytest.approx(2.0)

    def test_tp_place_failure_keeps_old(self):
        com, okx, calls, placed = _make_com(place_results=[None])
        _seed_tp(com, oid="OLDTP", price=1.10, qty=5.0)
        obj = self._obj(com)
        asyncio.run(obj._adjust_tp_sl_after_partial_fill(SYM, 5, self._info()))
        assert calls == [("place", 1.10)], "重挂失败时绝不撤旧 TP"
        assert "OLDTP" in com._active_orders

    def test_multi_tier_tp_all_replaced_then_cancelled(self):
        com, okx, calls, placed = _make_com(
            place_results=[{"algoId": "N1"}, {"algoId": "N2"}]
        )
        _seed_tp(com, oid="TP1", price=1.10, qty=3.0)
        _seed_tp(com, oid="TP2", price=1.20, qty=2.0)
        obj = self._obj(com)
        asyncio.run(obj._adjust_tp_sl_after_partial_fill(SYM, 5, self._info()))
        assert calls == [
            ("place", 1.10), ("cancel", "TP1"),
            ("place", 1.20), ("cancel", "TP2"),
        ]
        assert {"N1", "N2"} <= set(com._active_orders)
        assert "TP1" not in com._active_orders and "TP2" not in com._active_orders

    def test_multi_tier_second_failure_keeps_unreplaced_old(self):
        com, okx, calls, placed = _make_com(place_results=[{"algoId": "N1"}, None])
        _seed_tp(com, oid="TP1", price=1.10, qty=3.0)
        _seed_tp(com, oid="TP2", price=1.20, qty=2.0)
        obj = self._obj(com)
        asyncio.run(obj._adjust_tp_sl_after_partial_fill(SYM, 5, self._info()))
        assert calls == [("place", 1.10), ("cancel", "TP1"), ("place", 1.20)]
        assert "N1" in com._active_orders and "N1" not in ("TP2",)
        assert "TP2" in com._active_orders, "第二档挂新失败保留其旧单"


# ═══════════════════════════════════════════════════════════════
# E. update_stop_loss_after_tp：覆盖量口径 + fail-closed 替换
# ═══════════════════════════════════════════════════════════════

XP = "XRP-USDT-SWAP"


class TestUpdateStopLossAfterTp:
    def _xrp_fixture(self, place_results=None, exchange_algos=None,
                     market_last="0.79", pos_override=None):
        com, okx, calls, placed = _make_com(
            market_last=market_last,
            place_results=place_results,
            exchange_algos=exchange_algos,
        )
        pos = pos_override if pos_override is not None else [{
            "instId": XP, "posSide": "long", "pos": "14",
            "avgPx": "0.7849", "markPx": "0.80", "lever": "5",
        }]
        _set_positions(okx, pos, coins_scale=0.01)  # 14 张 → 0.14 币
        return com, okx, calls, placed

    def test_after_tp_inherits_bot_sl_coverage_not_net(self):
        com, okx, calls, placed = self._xrp_fixture()
        # XRP 0.14 = grid bot 0.08 (覆盖 0.01+0.07) + 手动 0.06 never_touch
        _seed_sl(com, oid="OLD1", price=0.7953, qty=0.01, side="long", lev=5, symbol=XP)
        _seed_sl(com, oid="OLD2", price=0.7938, qty=0.07, side="long", lev=5, symbol=XP)
        rid = asyncio.run(com.update_stop_loss_after_tp(XP, "tp1"))
        assert rid == "ALGO1"
        expected_sl = round(0.7849 * 1.0015, 4)
        assert placed[0]["quantity"] == pytest.approx(0.07), (
            "红证：旧实现按全净仓 0.14 重挂，把手动 0.06 并入 SL"
        )
        assert calls == [("place", expected_sl), ("cancel", "OLD1"), ("cancel", "OLD2")]

    def test_after_tp_small_drift_places_new_before_cancel(self):
        com, okx, calls, placed = self._xrp_fixture(market_last="1.05", pos_override=[{
            "instId": SYM, "posSide": "long", "pos": "10",
            "avgPx": "1.00", "markPx": "1.05", "lever": "5",
        }])
        _seed_sl(com, oid="OLD1", price=1.0010, qty=5.0, side="long", lev=5)
        rid = asyncio.run(com.update_stop_loss_after_tp(SYM, "tp1"))
        assert rid == "ALGO1", "红证：旧实现 drift≤1% 走 place_stop_loss 短路返回旧单（假成功无上移）"
        assert calls == [("place", 1.0015), ("cancel", "OLD1")]
        assert placed[0]["quantity"] == pytest.approx(5.0)

    def test_after_tp_failure_keeps_old_sl(self):
        com, okx, calls, placed = self._xrp_fixture(
            place_results=[None],
            market_last="1.05",
            pos_override=[{
                "instId": SYM, "posSide": "long", "pos": "10",
                "avgPx": "1.00", "markPx": "1.05", "lever": "5",
            }],
        )
        _seed_sl(com, oid="OLD1", price=0.77, qty=5.0, side="long", lev=5)
        rid = asyncio.run(com.update_stop_loss_after_tp(SYM, "tp1"))
        assert rid is None
        assert calls == [("place", 1.0015)], "红证：旧实现 drift>1% cancel-first 先撤旧单"
        assert "OLD1" in com._active_orders

    def test_after_tp_protected_symbol_skipped(self):
        com, okx, calls, placed = self._xrp_fixture()
        _seed_sl(com, oid="OLD1", price=0.7938, qty=0.07, side="long", lev=5, symbol=XP)
        with patch("core.conditional_order_manager.is_protected_symbol", return_value=True), \
             patch("core.conditional_order_manager.guard_skip_receipt", Mock()):
            rid = asyncio.run(com.update_stop_loss_after_tp(XP, "tp1"))
        assert rid is None and placed == []
        assert "OLD1" in com._active_orders

    def test_after_tp_shadow_mode_skipped(self):
        com, okx, calls, placed = self._xrp_fixture()
        com._shadow_mirror = ShadowMirror(path="unused.jsonl", mode="shadow")
        _seed_sl(com, oid="OLD1", price=0.7938, qty=0.07, side="long", lev=5, symbol=XP)
        rid = asyncio.run(com.update_stop_loss_after_tp(XP, "tp1"))
        assert rid is None and placed == []
        assert "OLD1" in com._active_orders

    def test_after_tp_exchange_recovery_falls_back_to_net_qty(self):
        algo = {
            "instId": XP, "algoId": "EX1", "slTriggerPx": "0.7938",
            "posSide": "net", "lever": "5", "state": "live",
        }
        com, okx, calls, placed = self._xrp_fixture(exchange_algos=[algo])
        com._get_net_position_for_symbol = AsyncMock(return_value=0.14)
        rid = asyncio.run(com.update_stop_loss_after_tp(XP, "tp1"))
        assert rid == "ALGO1"
        assert placed[0]["quantity"] == pytest.approx(0.14)
        assert calls == [("place", round(0.7849 * 1.0015, 4)), ("cancel", "EX1")]

    def test_after_tp_side_filter_excludes_opposite_sl(self):
        com, okx, calls, placed = self._xrp_fixture()
        _seed_sl(com, oid="SHORTSL", price=0.82, qty=0.07, side="short", lev=5, symbol=XP)
        rid = asyncio.run(com.update_stop_loss_after_tp(XP, "tp1"))
        assert rid is None and placed == []
        assert "SHORTSL" in com._active_orders, "反向 SL 不属于该持仓，不得被替换/撤销"

    def test_after_tp_tp2_long_moves_to_tp1_estimate(self):
        com, okx, calls, placed = self._xrp_fixture(
            market_last="1.08",
            pos_override=[{
                "instId": SYM, "posSide": "long", "pos": "10",
                "avgPx": "1.00", "markPx": "1.10", "lever": "5",
            }],
        )
        _seed_sl(com, oid="OLD1", price=0.95, qty=5.0, side="long", lev=5)
        rid = asyncio.run(com.update_stop_loss_after_tp(SYM, "tp2"))
        assert rid == "ALGO1"
        assert calls == [("place", 1.06), ("cancel", "OLD1")]

    def test_after_tp_no_sl_defers(self):
        com, okx, calls, placed = self._xrp_fixture()
        rid = asyncio.run(com.update_stop_loss_after_tp(XP, "tp1"))
        assert rid is None and placed == []


# ═══════════════════════════════════════════════════════════════
# F. 策略→执行层档位上报口径（_sl_uplink + scalping/trend/donchian/sniper）
# ═══════════════════════════════════════════════════════════════

def _fake_cm():
    cm = Mock()
    cm.tighten_stop_loss = AsyncMock(return_value=None)
    return cm


class TestUplinkHelper:
    def test_rounds_price_and_forwards_strategy_source(self):
        cm = _fake_cm()
        obj = Mock()
        obj._conditional_order_manager = cm
        asyncio.run(report_stop_to_exchange(obj, SYM, "long", 0.95123456, "trailing"))
        args, kwargs = cm.tighten_stop_loss.await_args
        assert args[0] == SYM and args[1] == "long"
        assert args[2] == round(0.95123456, get_price_precision(SYM))
        assert kwargs == {"stop_type": "trailing", "source": "strategy"}

    def test_no_manager_is_silent_noop(self):
        obj = Mock()
        obj._conditional_order_manager = None
        asyncio.run(report_stop_to_exchange(obj, SYM, "long", 0.95, "trailing"))

    def test_cm_exception_fails_open(self):
        cm = _fake_cm()
        cm.tighten_stop_loss = AsyncMock(side_effect=RuntimeError("boom"))
        obj = Mock()
        obj._conditional_order_manager = cm
        asyncio.run(report_stop_to_exchange(obj, SYM, "long", 0.95, "trailing"))

    def test_invalid_direction_or_price_skipped(self):
        cm = _fake_cm()
        obj = Mock()
        obj._conditional_order_manager = cm
        asyncio.run(report_stop_to_exchange(obj, SYM, "net", 0.95, "trailing"))
        asyncio.run(report_stop_to_exchange(obj, SYM, "long", 0.0, "trailing"))
        assert cm.tighten_stop_loss.await_count == 0


class TestScalpingUplink:
    def _obj(self, cm):
        from strategies.scalping_strategy import ScalpingStrategy
        s = object.__new__(ScalpingStrategy)
        s._positions = {}
        s._conditional_order_manager = cm
        return s

    def test_breakeven_reports_tightened_stop(self):
        cm = _fake_cm()
        s = self._obj(cm)
        s._breakeven_trigger_pct = 0.01
        s._breakeven_stop_pct = 0.002
        state = {"direction": "long", "entry_price": 100.0, "stop_loss": 98.0,
                 "current_profit": 0.02}
        s._positions[SYM] = state
        asyncio.run(s._check_breakeven_stop(SYM, 102.0))
        expected = round(100.0 * 1.002, get_price_precision(SYM))
        assert state["stop_loss"] == pytest.approx(expected)
        args, kwargs = cm.tighten_stop_loss.await_args
        assert args == (SYM, "long", pytest.approx(expected))
        assert kwargs == {"stop_type": "breakeven", "source": "strategy"}

    def test_dynamic_trailing_reports_only_when_tightened(self):
        cm = _fake_cm()
        s = self._obj(cm)
        s._profit_target_min = 0.003
        s._trailing_stop_activation = 0.5
        s._trailing_stop_initial = 0.02
        s._trailing_stop_min = 0.005
        state = {"direction": "long", "entry_price": 100.0, "stop_loss": 98.0,
                 "current_profit": 0.03, "peak_price": 103.0}
        s._positions[SYM] = state
        asyncio.run(s._check_dynamic_trailing_stop(SYM, 103.0))
        expected = calculate_trailing_stop(100.0, 103.0, "long", 0.02, 0.005)
        assert state["stop_loss"] == pytest.approx(expected)
        args, kwargs = cm.tighten_stop_loss.await_args
        assert args[2] == round(expected, get_price_precision(SYM))
        assert kwargs["stop_type"] == "trailing" and kwargs["source"] == "strategy"

    def test_dynamic_trailing_no_report_when_looser(self):
        cm = _fake_cm()
        s = self._obj(cm)
        s._profit_target_min = 0.003
        s._trailing_stop_activation = 0.5
        s._trailing_stop_initial = 0.02
        s._trailing_stop_min = 0.005
        state = {"direction": "long", "entry_price": 100.0, "stop_loss": 102.9,
                 "current_profit": 0.03, "peak_price": 103.0}
        s._positions[SYM] = state
        asyncio.run(s._check_dynamic_trailing_stop(SYM, 103.0))
        assert state["stop_loss"] == pytest.approx(102.9)
        assert cm.tighten_stop_loss.await_count == 0

    def test_atr_trailing_reports(self):
        cm = _fake_cm()
        s = self._obj(cm)
        s._profit_target_min = 0.003
        s._get_atr = Mock(return_value=1.0)
        state = {"direction": "long", "entry_price": 100.0, "stop_loss": 98.0,
                 "current_profit": 0.02}
        s._positions[SYM] = state
        asyncio.run(s._check_atr_trailing_stop(SYM, 103.0))
        assert state["stop_loss"] == pytest.approx(101.5)
        args, kwargs = cm.tighten_stop_loss.await_args
        assert args[2] == pytest.approx(101.5)
        assert kwargs["stop_type"] == "atr_trailing" and kwargs["source"] == "strategy"

    def test_tp3_trailing_reports(self):
        cm = _fake_cm()
        s = self._obj(cm)
        s._take_profit_enabled = True
        s._tp1_ratio = 0.0
        s._tp1_pct = 0.0
        s._tp2_ratio = 0.0
        s._tp2_pct = 0.01
        s._tp3_ratio = 0.1
        s._tp3_trailing_pct = 0.01
        state = {"direction": "long", "entry_price": 100.0, "stop_loss": 98.0,
                 "current_profit": 0.02,
                 "_tp_state": {"tp1_done": True, "tp2_done": True, "tp3_done": False}}
        s._positions[SYM] = state
        asyncio.run(s._check_multiple_take_profit(SYM, 103.0))
        assert state["stop_loss"] == pytest.approx(103.0 * 0.99)
        args, kwargs = cm.tighten_stop_loss.await_args
        assert kwargs["stop_type"] == "tp3_trailing" and kwargs["source"] == "strategy"

    def test_manage_positions_vol_adaptive_reports(self):
        cm = _fake_cm()
        s = self._obj(cm)
        s._recover_orphan_positions = Mock()
        s._verify_exchange_position = AsyncMock(return_value=True)
        s._get_ticker_cached = AsyncMock(return_value={"last": 100.0})
        s._volatility_adaptive_sl = True
        s._get_atr = Mock(return_value=2.0)
        s._stop_loss = 0.01
        s._max_stop_loss_pct = 0.05
        s._max_single_trade_loss_usdt = 0
        s._run_position_check = AsyncMock()
        s._stop_loss_manager = None
        state = {"status": "open", "direction": "long", "entry_price": 100.0,
                 "peak_price": 100.0, "trough_price": 100.0, "stop_loss": 94.0,
                 "quantity": 1.0, "_last_verify_ts": time.time()}
        s._positions[SYM] = state
        asyncio.run(s._manage_positions())
        expected = max(94.0, adjust_stop_loss_for_volatility(100.0, "long", 2.0, 0.01))
        assert state["stop_loss"] == pytest.approx(expected)
        assert state["stop_loss"] > 94.0
        args, kwargs = cm.tighten_stop_loss.await_args
        assert args[0] == SYM and args[1] == "long"
        assert args[2] == pytest.approx(round(state["stop_loss"], get_price_precision(SYM)))
        assert kwargs["stop_type"] == "vol_adaptive" and kwargs["source"] == "strategy"

    def test_no_manager_never_breaks_scalping_check(self):
        s = self._obj(None)
        s._breakeven_trigger_pct = 0.01
        s._breakeven_stop_pct = 0.002
        state = {"direction": "long", "entry_price": 100.0, "stop_loss": 98.0,
                 "current_profit": 0.02}
        s._positions[SYM] = state
        asyncio.run(s._check_breakeven_stop(SYM, 102.0))
        assert state["_breakeven_set"] is True


class TestTrendFamilyUplink:
    def test_trend_trailing_reports_tightened_dynamic_stop(self):
        from strategies.trend_strategy import TrendStrategy
        cm = _fake_cm()
        s = object.__new__(TrendStrategy)
        s._position_state = {}
        s._conditional_order_manager = cm
        s.config = {"currencies": {
            "tier1_symbols": ["BTC"], "tier2_symbols": [], "tier3_symbols": [],
        }}
        s._trailing_stop_tier1 = 0.02
        s._trailing_stop_tier2 = 0.025
        s._trailing_stop_tier3 = 0.03
        s._trailing_stop_min = 0.005
        s._chandelier_exit_enabled = False
        sym = "BTC-USDT-SWAP"
        state = {"status": "open", "direction": "long", "entry_price": 100.0,
                 "peak_price": 105.0, "trough_price": 100.0, "current_quantity": 1.0}
        s._position_state[sym] = state
        asyncio.run(s._check_trailing_stop(sym, 105.0))
        expected = calculate_trailing_stop(100.0, 105.0, "long", 0.02, 0.005)
        assert state["dynamic_stop_loss"] == pytest.approx(expected)
        args, kwargs = cm.tighten_stop_loss.await_args
        assert args[0] == sym and args[1] == "long"
        assert args[2] == round(expected, get_price_precision(sym))
        assert kwargs == {"stop_type": "trailing", "source": "strategy"}

    def test_trend_trailing_short_reports(self):
        from strategies.trend_strategy import TrendStrategy
        cm = _fake_cm()
        s = object.__new__(TrendStrategy)
        s._position_state = {}
        s._conditional_order_manager = cm
        s.config = {"currencies": {
            "tier1_symbols": ["BTC"], "tier2_symbols": [], "tier3_symbols": [],
        }}
        s._trailing_stop_tier1 = 0.02
        s._trailing_stop_tier2 = 0.025
        s._trailing_stop_tier3 = 0.03
        s._trailing_stop_min = 0.005
        s._chandelier_exit_enabled = False
        sym = "BTC-USDT-SWAP"
        state = {"status": "open", "direction": "short", "entry_price": 100.0,
                 "peak_price": 100.0, "trough_price": 95.0, "current_quantity": 1.0}
        s._position_state[sym] = state
        asyncio.run(s._check_trailing_stop(sym, 95.0))
        expected = calculate_trailing_stop(100.0, 95.0, "short", 0.02, 0.005)
        assert state["dynamic_stop_loss"] == pytest.approx(expected)
        args, kwargs = cm.tighten_stop_loss.await_args
        assert args[1] == "short"
        assert args[2] == round(expected, get_price_precision(sym))
        assert kwargs["stop_type"] == "trailing"

    def test_donchian_trailing_reports_tightened_stop(self):
        from strategies.donchian_breakout_strategy import DonchianBreakoutStrategy
        cm = _fake_cm()
        s = object.__new__(DonchianBreakoutStrategy)
        s._position_state = {}
        s._conditional_order_manager = cm
        s._donchian_period = 20
        s._atr_sl_mult = 2.0
        s._atr_tp_mult = 3.0
        s._staged_tp_enabled = False
        s._tp1_atr_mult = 1.5
        s._tp1_close_ratio = 0.4
        s._tp2_atr_mult = 2.5
        s._tp2_close_ratio = 0.3
        s._fetch_klines = AsyncMock(
            return_value=[[i, "100", "101", "99", "103", "10"] for i in range(25)]
        )
        state = {"status": "open", "direction": "long", "entry_price": 100.0,
                 "current_quantity": 1.0, "stop_loss": 95.0}
        s._position_state[SYM] = state
        with patch("strategies.donchian_breakout_strategy.evaluate_donchian",
                   return_value={"signal": None, "atr": 2.0}):
            asyncio.run(s._manage_positions())
        assert state["stop_loss"] == pytest.approx(99.0)
        args, kwargs = cm.tighten_stop_loss.await_args
        assert args[0] == SYM and args[1] == "long"
        assert args[2] == pytest.approx(round(99.0, get_price_precision(SYM)))
        assert kwargs["stop_type"] == "donchian_trailing" and kwargs["source"] == "strategy"

    def test_donchian_no_report_when_not_tightened(self):
        from strategies.donchian_breakout_strategy import DonchianBreakoutStrategy
        cm = _fake_cm()
        s = object.__new__(DonchianBreakoutStrategy)
        s._position_state = {}
        s._conditional_order_manager = cm
        s._donchian_period = 20
        s._atr_sl_mult = 2.0
        s._atr_tp_mult = 3.0
        s._staged_tp_enabled = False
        s._tp1_atr_mult = 1.5
        s._tp1_close_ratio = 0.4
        s._tp2_atr_mult = 2.5
        s._tp2_close_ratio = 0.3
        s._fetch_klines = AsyncMock(
            return_value=[[i, "100", "101", "99", "103", "10"] for i in range(25)]
        )
        state = {"status": "open", "direction": "long", "entry_price": 100.0,
                 "current_quantity": 1.0, "stop_loss": 102.0}
        s._position_state[SYM] = state
        with patch("strategies.donchian_breakout_strategy.evaluate_donchian",
                   return_value={"signal": None, "atr": 2.0}):
            asyncio.run(s._manage_positions())
        assert state["stop_loss"] == pytest.approx(102.0)
        assert cm.tighten_stop_loss.await_count == 0

    def test_sniper_trailing_reports(self):
        from strategies.sniper_strategy import SniperStrategy
        cm = _fake_cm()
        s = object.__new__(SniperStrategy)
        s._position_state = {}
        s._conditional_order_manager = cm
        s._get_current_price = AsyncMock(return_value=103.0)
        s._fetch_klines = AsyncMock(
            return_value=[[i, "100", "101", "99", "103", "10"] for i in range(20)]
        )
        s._atr_period = 14
        s._atr = Mock(return_value=2.0)
        s._staged_tp_enabled = False
        s._trailing_stop_enabled = True
        s._trailing_atr_mult = 2.0
        s._publish_exit_signal = Mock()
        state = {"status": "open", "direction": "long", "entry_price": 100.0,
                 "take_profit": 200.0, "current_quantity": 1.0, "stop_loss": 95.0}
        s._position_state[SYM] = state
        asyncio.run(s._manage_positions())
        assert state["stop_loss"] == pytest.approx(99.0)
        args, kwargs = cm.tighten_stop_loss.await_args
        assert args[0] == SYM and args[1] == "long"
        assert kwargs["stop_type"] == "sniper_trailing" and kwargs["source"] == "strategy"
        s._publish_exit_signal.assert_not_called()


class TestStrategyInjectionChain:
    def test_scalping_config_mixin_has_conditional_manager_setter(self):
        from strategies.scalping._config import ScalpingConfigMixin
        obj = object.__new__(ScalpingConfigMixin)
        obj._conditional_order_manager = None
        cm = object()
        obj.set_conditional_order_manager(cm)
        assert obj._conditional_order_manager is cm

    def test_trend_base_has_conditional_manager_setter(self):
        from strategies._trend_base import TrendStrategyBase
        from strategies.donchian_breakout_strategy import DonchianBreakoutStrategy
        assert hasattr(TrendStrategyBase, "set_conditional_order_manager")
        obj = object.__new__(DonchianBreakoutStrategy)
        cm = object()
        obj.set_conditional_order_manager(cm)
        assert obj._conditional_order_manager is cm

    def test_strategy_manager_injects_into_scalping_instance(self):
        from core.strategy_manager import StrategyManager
        from strategies.scalping_strategy import ScalpingStrategy
        sm = object.__new__(StrategyManager)
        sm._adaptive_controller = None
        sm._stop_loss_manager = None
        sm._coordinator = None
        cm = object()
        sm._conditional_order_manager = cm
        inst = object.__new__(ScalpingStrategy)
        inst._conditional_order_manager = None
        sm._inject_to_instance("scalping", inst)
        assert inst._conditional_order_manager is cm


class TestConfigPins:
    def test_sl_sync_block_unchanged(self):
        cfg = yaml.safe_load((_ROOT / "config.yaml").read_text(encoding="utf-8"))
        sync = cfg["sl_sync"]
        assert sync["enabled"] is True
        assert sync["min_step_pct"] == 0.0015
        assert sync["min_interval_seconds"] == 60
