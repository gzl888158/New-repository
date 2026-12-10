"""r154 影子纸面撮合 v2：容量/保证金、权益路径回撤、bps 指标、ATR 归位、双成交口径。

预注册稿见 `docs/ops/_r154_shadow_paper_design_v2.md`（待签字；签字前 v1 仍是判据）：
- P1 max_open＋保证金占用上限（悲观：未实现盈利不计、亏损全额计入）；
- P2 权益路径回撤（含 open MTM，破产钳制 100%）；
- P3 主指标 net/notional bps；P4 ema_trend 按 ATR 括号＋CLI 供 15m；
- P5 双口径（L=限价触价主口径 / M=次根 open 市价对照）；P7 参考漂移观测。
纯离线、确定性、零委托；AST 门禁锁定无下单/网络调用。
"""
import ast
from datetime import datetime

import pytest

BASE_TS = int(datetime(2026, 12, 10, 0, 0, 0).timestamp() * 1000)
M1 = 60_000


def _ts(minute):
    return BASE_TS + minute * M1


def _intent(**over):
    row = {
        "event": "intent", "intent_id": "SI00000001", "ts": "2026-12-10T00:00:00",
        "trace_id": "trc1", "signal_id": "sid1",
        "symbol": "ARB-USDT-SWAP", "strategy": "grid", "signal_type": "grid_trade",
        "direction": "long", "order_type": "limit",
        "price": 100.0, "quantity": 1.0, "leverage": 5, "confidence": 0.6,
        "is_close": False,
    }
    row.update(over)
    return row


def _verdict(intent_id="SI00000001", verdict="passed", reason=""):
    return {"event": "verdict", "intent_id": intent_id, "verdict": verdict, "reason": reason}


def _k(ts_min, o, h, l, c):
    return (_ts(ts_min), o, h, l, c)


def _matcher(**over):
    from execution.paper_matcher_v2 import PaperMatcherV2
    kwargs = dict(
        brackets={
            "grid": {"sl": 0.015, "tp": 0.009},
            "scalping": {"sl": 0.002, "tp": 0.015, "max_hold_min": 30},
            "ema_trend": {"sl": None, "tp": 0.03, "atr_mult": 2.0, "sl_cap": 0.02},
            "trend": {"sl": None, "tp": 0.03, "atr_mult": 2.0, "sl_cap": 0.02},
            "_default": {"sl": 0.015, "tp": 0.03},
        },
        fee_maker=0.0002, fee_taker=0.0005, slip_bps=3.6, fill_timeout_min=15,
    )
    kwargs.update(over)
    return PaperMatcherV2(**kwargs)


def _simulate(matcher, intents, klines, base_capital=14.1354, mode="limit",
              atr15m_by_symbol=None):
    return matcher.simulate(intents, klines, base_capital=base_capital, mode=mode,
                            atr15m_by_symbol=atr15m_by_symbol)


def _accepted(res):
    return [t for t in res["trades"] if t.get("accepted")]


class TestCapacityAndMargin:
    def test_margin_cap_rejects_second_entry(self):
        """悲观可用权益：两笔各占满额保证金时，第二笔只能被 margin 拒。"""
        m = _matcher(max_open=12)
        klines = {"ARB-USDT-SWAP": [
            _k(0, 101, 102, 100.5, 101.5),
            _k(1, 100.6, 101.0, 99.8, 100.2),
        ]}
        intents = [
            _intent(quantity=0.5),  # notional 50, margin 10 = equity 10
            _intent(intent_id="SI00000002", signal_id="sid2", quantity=0.5),
        ]
        res = _simulate(m, intents, klines, base_capital=10.0)
        assert res["filled"] == 1
        assert res["capacity_rejected"]["margin"] == 1
        acc = _accepted(res)
        assert len(acc) == 1 and acc[0]["margin"] == pytest.approx(10.0)

    def test_slots_cap(self):
        m = _matcher(max_open=1)
        klines = {"ARB-USDT-SWAP": [
            _k(0, 101, 102, 100.5, 101.5),
            _k(1, 100.6, 101.0, 99.8, 100.2),
            _k(2, 100.2, 100.5, 99.9, 100.0),
        ]}
        intents = [
            _intent(quantity=0.1),
            _intent(intent_id="SI00000002", signal_id="sid2", quantity=0.1),
        ]
        res = _simulate(m, intents, klines, base_capital=10.0)
        assert res["filled"] == 1
        assert res["capacity_rejected"]["slots"] == 1

    def test_margin_freed_when_exit_same_minute(self):
        """同分钟先出后进：A 在 bar5 止盈平仓，B 在 bar5 入场应通过。"""
        m = _matcher(max_open=12)
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 101, 99, 100),
            _k(1, 100.0, 100.4, 99.0, 100.0),   # A 成交 @100
            _k(2, 100.4, 100.8, 100.2, 100.6),
            _k(3, 100.6, 100.85, 100.4, 100.7),
            _k(4, 100.7, 100.88, 100.5, 100.8),
            _k(5, 100.8, 101.2, 100.7, 101.0),  # A TP 100.9 成交；B open 100.8 成交
        ]}
        intents = [
            _intent(quantity=0.5),  # margin 10 = equity 10（占满）
            _intent(intent_id="SI00000002", signal_id="sid2", ts="2026-12-10T00:04:00",
                    order_type="market", price=None, quantity=0.5),
        ]
        res = _simulate(m, intents, klines, base_capital=10.0)
        assert res["filled"] == 2
        assert res["capacity_rejected"]["margin"] == 0
        acc = _accepted(res)
        assert acc[0]["exit_ts"] == _ts(5)
        assert acc[1]["entry_ts"] == _ts(5)

    def test_negative_upnl_triggers_bankrupt(self):
        """持仓浮亏吃穿权益：后续入场全拒（bankrupt），dd 钳制 100%。"""
        m = _matcher(max_open=12,
                     brackets={"grid": {"sl": 0.9, "tp": 0.9}})  # 括号放宽不触发退出
        klines = {"ARB-USDT-SWAP": [_k(0, 100, 100.5, 99.5, 100), _k(1, 100, 100.5, 99, 100)]}
        for i in range(2, 13):
            price = max(75.0, 100 - (i - 1) * 2.5)
            klines["ARB-USDT-SWAP"].append(_k(i, price, price + 0.5, price - 0.5, price))
        intents = [
            _intent(quantity=0.5),  # margin 10 = equity 10
            _intent(intent_id="SI00000002", signal_id="sid2", ts="2026-12-10T00:10:00",
                    order_type="market", price=None, quantity=0.5),
        ]
        res = _simulate(m, intents, klines, base_capital=10.0)
        assert res["filled"] == 1
        assert res["capacity_rejected"]["bankrupt"] == 1
        assert res["metrics"]["max_drawdown_pct"] == pytest.approx(100.0)
        assert res["metrics"]["bankrupt_ts"] is not None


class TestEquityDrawdown:
    def test_open_mtm_counted_in_drawdown(self):
        """闭仓-only 的 v1 dd=0；v2 必须计入 open 浮亏（100→95 ≈ 5%）。"""
        m = _matcher(brackets={"grid": {"sl": 0.5, "tp": 0.9}})
        klines = {"ARB-USDT-SWAP": [_k(0, 100, 100.5, 99.5, 100), _k(1, 100, 100.5, 99.5, 100)]}
        for i in range(2, 12):
            price = 100 - (i - 1) * 0.5
            klines["ARB-USDT-SWAP"].append(_k(i, price + 0.5, price + 0.6, price - 0.6, price))
        res = _simulate(m, [_intent(quantity=1.0)], klines, base_capital=100.0)
        assert res["filled"] == 1 and res["open"] == 1 and res["closed"] == 0
        assert res["metrics"]["max_drawdown_pct"] == pytest.approx(5.0, abs=0.2)
        assert res["metrics"]["max_drawdown_usdt"] == pytest.approx(5.0, abs=0.2)
        assert res["metrics"]["bankrupt_ts"] is None

    def test_no_trades_no_drawdown(self):
        m = _matcher()
        res = _simulate(m, [], {"ARB-USDT-SWAP": [_k(1, 100, 101, 99, 100)]})
        assert res["metrics"]["max_drawdown_pct"] == 0.0
        assert res["filled"] == 0


class TestAtrBracket:
    def _atr15m(self, tr=0.5, n=16):
        rows = []
        for i in range(n):
            rows.append((i * 900_000, 100.0, 100 + tr / 2, 100 - tr / 2, 100.0))
        return rows

    def test_ema_trend_uses_atr_sl(self):
        """ATR=0.5 @100 → SL=min(2×0.5%,2%)=1%：98.5 不触发、99 触发。"""
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 101, 99, 100),
            _k(1, 100.0, 100.3, 99.9, 99.5),   # 成交 @100；sl=99 未触发（若落 1.5%=98.5 更不会）
            _k(2, 99.5, 99.6, 98.9, 99.0),     # sl=99 触发
        ]}
        intent = _intent(strategy="ema_trend", quantity=0.1)
        res = _simulate(m, [intent], klines, base_capital=100.0,
                        atr15m_by_symbol={"ARB-USDT-SWAP": self._atr15m()})
        tr = res["trades"][0]
        assert tr["exit_reason"] == "sl"
        assert tr["exit_price"] == pytest.approx(99.0 * (1 - 3.6 / 10000), rel=1e-6)
        assert res["atr_fallback"] == 0

    def test_ema_trend_atr_fallback_uses_cap(self):
        """无 15m 数据 → 回退 2%（不是 _default 1.5%）。"""
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 101, 99, 100),
            _k(1, 100.0, 100.3, 98.9, 99.2),   # 2%=98 未触发
            _k(2, 99.2, 99.4, 97.9, 98.1),     # 98 触发
        ]}
        intent = _intent(strategy="ema_trend", quantity=0.1)
        res = _simulate(m, [intent], klines, base_capital=100.0)
        tr = res["trades"][0]
        assert tr["exit_reason"] == "sl"
        assert tr["exit_price"] == pytest.approx(98.0 * (1 - 3.6 / 10000), rel=1e-6)
        assert res["atr_fallback"] == 1


class TestDualModes:
    def test_market_mode_fills_where_limit_misses(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 101, 102, 100.5, 101.5),
            _k(1, 100.0, 100.4, 99.2, 99.8),   # low 99.2 > 90 → L 不成交
        ]}
        intent = _intent(price=90.0, quantity=0.1)
        res_l = _simulate(m, [intent], klines, mode="limit")
        res_m = _simulate(m, [intent], klines, mode="market")
        assert res_l["filled"] == 0 and res_l["unfilled"] == 1
        assert res_m["filled"] == 1
        tr = _accepted(res_m)[0]
        assert tr["entry_price"] == pytest.approx(100.0 * (1 + 3.6 / 10000))
        assert tr["entry_fee_rate"] == 0.0005

    def test_dual_mode_same_intents_market_intent_identical(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 101, 102, 100.5, 101.5),
            _k(1, 100.0, 100.4, 99.2, 99.8),
            _k(2, 99.8, 100.2, 99.5, 100.0),
        ]}
        intent = _intent(order_type="market", price=None, quantity=0.1)
        a = _simulate(m, [intent], klines, mode="limit")
        b = _simulate(m, [intent], klines, mode="market")
        assert a["filled"] == b["filled"] == 1
        assert _accepted(a)[0]["entry_price"] == _accepted(b)[0]["entry_price"]


class TestMetricsBps:
    def test_bps_metrics_from_notional(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 100.5, 99.5, 100),
            _k(1, 100.0, 100.5, 99.0, 100.0),
            _k(2, 100.5, 101.2, 100.3, 101.0),
            _k(3, 101.0, 101.5, 100.9, 101.2),  # tp=100.9 触发
        ]}
        res = _simulate(m, [_intent(quantity=1.0)], klines, base_capital=100.0)
        net = 0.9 - (100.0 * 0.0002 + 100.9 * 0.0002)
        assert res["metrics"]["mean_net_bps"] == pytest.approx(net / 100.0 * 10000, abs=0.01)
        assert res["metrics"]["weighted_bps"] == pytest.approx(net / 100.0 * 10000, abs=0.01)
        assert res["metrics"]["sum_net"] == pytest.approx(net, abs=1e-9)

    def test_by_strategy_symbol_grouping(self):
        m = _matcher(max_open=12)
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 100.5, 99.5, 100),
            _k(1, 100.0, 100.5, 99.0, 100.0),
            _k(2, 100.5, 101.2, 100.3, 101.0),
        ]}
        intents = [
            _intent(quantity=0.1),
            _intent(intent_id="SI00000002", signal_id="sid2", strategy="ema_trend",
                    quantity=0.1),
        ]
        res = _simulate(m, intents, klines, base_capital=100.0)
        assert set(res["by_strategy"]) == {"grid", "ema_trend"}
        assert res["by_strategy"]["grid"]["n"] == 1
        assert res["by_symbol"]["ARB-USDT-SWAP"]["n"] == 2


class TestRefDrift:
    def test_entry_ref_drift_vs_start_bar_open(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 101, 102, 100.5, 101.5),
            _k(1, 100.2, 100.4, 99.8, 100.0),   # 成交 @100 vs 首根 open 100.2 → 20bp
            _k(2, 100.0, 101.2, 99.9, 101.0),   # tp 100.9
        ]}
        res = _simulate(m, [_intent(quantity=1.0)], klines, base_capital=100.0)
        assert res["ref_drift"]["entry"]["samples"] == 1
        assert res["ref_drift"]["entry"]["p50_bp"] == pytest.approx(20.0, abs=0.1)


class TestParityWithV1:
    def test_sl_priority_same_bar(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 100.5, 99.5, 100),
            _k(1, 100.0, 100.4, 99.0, 100.0),
            _k(2, 100.0, 101.5, 98.0, 98.5),   # 同根触 SL/TP → SL
        ]}
        res = _simulate(m, [_intent(quantity=0.1)], klines, base_capital=100.0)
        tr = _accepted(res)[0]
        assert tr["exit_reason"] == "sl"
        assert tr["exit_price"] == pytest.approx(98.5 * (1 - 3.6 / 10000), rel=1e-6)

    def test_scalping_time_exit(self):
        m = _matcher()
        klines = {"SUI-USDT-SWAP": [_k(0, 10, 10.1, 9.9, 10), _k(1, 10.0, 10.05, 9.95, 10.0)]}
        for i in range(2, 40):
            klines["SUI-USDT-SWAP"].append(_k(i, 10.0, 10.05, 9.99, 10.02))
        intent = _intent(symbol="SUI-USDT-SWAP", strategy="scalping", price=10.0, quantity=10)
        res = _simulate(m, [intent], klines, base_capital=100.0)
        tr = _accepted(res)[0]
        assert tr["exit_reason"] == "time"
        assert tr["exit_ts"] == _ts(31)

    def test_eligibility_reuses_v1_rules(self):
        from execution.paper_matcher import join_intents
        m = _matcher()
        rows = [_intent(), _verdict(verdict="blocked", reason="risk_gate_blocked:l1_margin")]
        klines = {"ARB-USDT-SWAP": [_k(1, 100, 101, 99, 100)]}
        res = _simulate(m, join_intents(rows), klines)
        assert res["skipped_not_eligible"] == 1
        assert res["filled"] == 0

    def test_invalid_limit_without_price(self):
        m = _matcher()
        res = _simulate(m, [_intent(price=0)], {"ARB-USDT-SWAP": [_k(1, 100, 101, 99, 100)]})
        assert res["invalid"] == 1

    def test_determinism(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 100.5, 99.5, 100),
            _k(1, 100.0, 100.5, 99.0, 100.0),
            _k(2, 100.5, 101.2, 100.3, 101.0),
        ]}
        a = _simulate(m, [_intent(quantity=0.1)], klines, base_capital=100.0)
        b = _simulate(m, [_intent(quantity=0.1)], klines, base_capital=100.0)
        assert a["metrics"] == b["metrics"]
        assert [t["net"] for t in a["trades"]] == [t["net"] for t in b["trades"]]


class TestSourceGate:
    def test_module_has_no_order_or_network_calls(self):
        import execution.paper_matcher_v2 as pm2
        tree = ast.parse(open(pm2.__file__, encoding="utf-8").read())
        banned = {
            "place_order", "submit_order", "create_order", "cancel_order",
            "cancel_orders", "transfer", "withdraw", "_make_request", "urlopen",
        }
        hits = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else (
                    fn.id if isinstance(fn, ast.Name) else "")
                if name in banned:
                    hits.append(name)
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mod = node.module if isinstance(node, ast.ImportFrom) else ",".join(
                    a.name for a in node.names)
                if mod and (mod.startswith("requests") or mod.startswith("aiohttp")
                            or mod.startswith("urllib") or mod.startswith("http.client")
                            or mod.startswith("execution.order_executor")
                            or mod.startswith("core.okx_client")):
                    hits.append(mod)
        assert hits == [], f"paper_matcher_v2 必须是纯离线模块；命中={hits}"
