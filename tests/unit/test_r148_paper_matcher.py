"""r148 影子信号镜 Step 2：虚拟撮合（paper fill / 费 / 滑点 / PnL / 成本毛利）红绿验证。

预注册口径见 `docs/ops/_r148_shadow_paper_design.md` v1：
- 合格意图 = verdict passed 或仅被暂停拦下（trading_paused:*）；
- 限价单 15 分钟内触价成交（maker），市价单下一根 open + 3.6bp 不利滑点（taker）；
- 退出按策略固定括号（同根 K 线先触 SL，悲观口径）；纯离线、零委托、确定性。
"""
import ast
from datetime import datetime, timedelta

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
        "price": 100.0, "quantity": 1.0, "leverage": 1, "confidence": 0.6,
        "is_close": False,
    }
    row.update(over)
    return row


def _verdict(intent_id="SI00000001", verdict="passed", reason=""):
    return {"event": "verdict", "intent_id": intent_id, "verdict": verdict, "reason": reason}


def _k(ts_min, o, h, l, c):
    return (_ts(ts_min), o, h, l, c)


def _matcher(**over):
    from execution.paper_matcher import PaperMatcher
    kwargs = dict(
        brackets={
            "grid": {"sl": 0.015, "tp": 0.009},
            "scalping": {"sl": 0.002, "tp": 0.015, "max_hold_min": 30},
            "_default": {"sl": 0.015, "tp": 0.03},
        },
        fee_maker=0.0002, fee_taker=0.0005, slip_bps=3.6, fill_timeout_min=15,
    )
    kwargs.update(over)
    return PaperMatcher(**kwargs)


def _simulate(matcher, intents, klines, base_capital=14.1354):
    return matcher.simulate(intents, klines, base_capital=base_capital)


class TestJoinAndEligibility:
    def test_join_pairs_verdict(self):
        from execution.paper_matcher import join_intents
        rows = [_intent(), _verdict()]
        joined = join_intents(rows)
        assert len(joined) == 1
        assert joined[0]["verdict"] == "passed"
        assert joined[0]["symbol"] == "ARB-USDT-SWAP"

    def test_join_dedupes_same_signal_id(self):
        from execution.paper_matcher import join_intents
        rows = [_intent(), _intent(intent_id="SI00000009"), _verdict()]
        joined = join_intents(rows)
        assert len(joined) == 1  # 同一 signal_id 只取首条 intent

    def test_eligibility_rules(self):
        from execution.paper_matcher import is_would_trade
        assert is_would_trade({"verdict": "passed", "verdict_reason": ""})
        assert is_would_trade({"verdict": "blocked",
                               "verdict_reason": "trading_paused:global_risk:Max drawdown exceeded"})
        assert is_would_trade({"verdict": "blocked",
                               "verdict_reason": "risk_gate_timeout_trading_paused"})
        assert not is_would_trade({"verdict": "blocked",
                                   "verdict_reason": "risk_gate_blocked:l1_margin"})
        assert not is_would_trade({"verdict": "exception", "verdict_reason": "risk_check_raised"})
        assert not is_would_trade({"verdict": "blocked", "verdict_reason": ""})
        assert not is_would_trade({"verdict": "passed", "verdict_reason": "", "is_close": True})


class TestEntryFill:
    def test_limit_long_fills_at_price(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 101, 102, 100.5, 101.5),   # intent 分钟不吃
            _k(1, 100.6, 101.0, 99.8, 100.2),  # low<=100 → 成交 @100
            _k(2, 100.2, 100.5, 99.9, 100.0),
        ]}
        res = _simulate(m, [_intent()], klines)
        assert res["filled"] == 1
        tr = res["trades"][0]
        assert tr["entry_price"] == 100.0
        assert tr["entry_ts"] == _ts(1)

    def test_limit_unfilled_after_timeout(self):
        m = _matcher(fill_timeout_min=2)
        klines = {"ARB-USDT-SWAP": [
            _k(0, 101, 102, 100.5, 101.5),
            _k(1, 101, 102, 100.6, 101.5),
            _k(2, 101, 102, 100.7, 101.5),
            _k(3, 100.4, 100.6, 99.9, 100.1),  # 超时后的触价不算
        ]}
        res = _simulate(m, [_intent()], klines)
        assert res["filled"] == 0
        assert res["unfilled"] == 1

    def test_gap_open_below_limit_still_fills_at_limit_price(self):
        """预注册口径：限价成交价=委托价（即便开盘跳空到更优价，仍按保守委托价入账）。"""
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 100.5, 99.5, 100),
            _k(1, 99.5, 99.9, 99.0, 99.4),  # open 99.5 < 100
            _k(2, 99.4, 99.5, 99.2, 99.3),
        ]}
        res = _simulate(m, [_intent()], klines)
        assert res["trades"][0]["entry_price"] == 100.0

    def test_market_fill_with_adverse_slippage(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 101, 99, 100),
            _k(1, 100.0, 101.0, 99.0, 100.0),
            _k(2, 100.5, 101.0, 100.0, 100.5),
        ]}
        intent = _intent(order_type="market", price=None)
        res = _simulate(m, [intent], klines)
        assert res["filled"] == 1
        tr = res["trades"][0]
        assert abs(tr["entry_price"] - 100.0 * (1 + 3.6 / 10000)) < 1e-9
        assert tr["entry_fee_rate"] == 0.0005


class TestExitsAndPnl:
    def test_tp_exit_long_math(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 100.5, 99.5, 100),
            _k(1, 100.0, 100.5, 99.0, 100.0),   # 成交 @100
            _k(2, 100.5, 101.2, 100.3, 101.0),
            _k(3, 101.0, 101.2, 100.8, 101.0),  # 100.9 未触（grid tp=0.9%→100.9）
        ]}
        # 增加一根越过 TP 的 K 线
        klines["ARB-USDT-SWAP"].append(_k(4, 101.0, 101.5, 100.9, 101.2))
        res = _simulate(m, [_intent()], klines)
        tr = res["trades"][0]
        assert tr["exit_reason"] == "tp"
        assert tr["exit_price"] == pytest.approx(100.9)
        gross = 0.9 * 1.0
        fees = 100.0 * 0.0002 + 100.9 * 0.0002
        assert tr["gross"] == pytest.approx(gross)
        assert tr["fees"] == pytest.approx(fees)
        assert tr["net"] == pytest.approx(gross - fees)
        assert tr["exit_fee_rate"] == 0.0002

    def test_sl_priority_when_same_candle_touches_both(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 100.5, 99.5, 100),
            _k(1, 100.0, 100.4, 99.0, 100.0),   # 成交 @100
            _k(2, 100.0, 101.5, 98.0, 98.5),    # 同时触 SL 98.5 与 TP 100.9 → 先 SL
        ]}
        res = _simulate(m, [_intent()], klines)
        tr = res["trades"][0]
        assert tr["exit_reason"] == "sl"
        assert tr["exit_price"] == pytest.approx(98.5 * (1 - 3.6 / 10000), rel=1e-6)
        assert tr["exit_fee_rate"] == 0.0005
        assert tr["net"] < 0

    def test_short_direction_pnl(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 100.5, 99.5, 100),
            _k(1, 100.0, 100.2, 99.4, 99.8),    # sell @100 成交（high>=100）
            _k(2, 99.8, 99.9, 99.0, 99.2),      # tp=100*(1-0.9%)=99.1，low 99.0 触 → 99.1
        ]}
        res = _simulate(m, [_intent(direction="short")], klines)
        tr = res["trades"][0]
        assert tr["exit_reason"] == "tp"
        assert tr["exit_price"] == pytest.approx(99.1)
        assert tr["net"] > 0

    def test_scalping_time_exit(self):
        m = _matcher()
        klines = {"SUI-USDT-SWAP": [_k(0, 10, 10.1, 9.9, 10), _k(1, 10.0, 10.05, 9.95, 10.0)]}
        for i in range(2, 40):
            klines["SUI-USDT-SWAP"].append(_k(i, 10.0, 10.05, 9.99, 10.02))
        intent = _intent(symbol="SUI-USDT-SWAP", strategy="scalping", price=10.0, quantity=10)
        res = _simulate(m, [intent], klines)
        tr = res["trades"][0]
        assert tr["exit_reason"] == "time"
        assert tr["exit_ts"] == _ts(31)


class TestMetrics:
    def _run_two_trades(self):
        m = _matcher()
        klines = {"ARB-USDT-SWAP": [
            _k(0, 100, 100.5, 99.5, 100),
            _k(1, 100.0, 100.4, 99.0, 100.0),
            _k(2, 100.0, 101.5, 98.0, 98.5),
        ]}
        intents = [_intent(), _intent(intent_id="SI00000002", signal_id="sid2", price=100.0)]
        return _simulate(m, intents, klines)

    def test_metrics_shape_and_cost_ratio(self):
        res = self._run_two_trades()
        met = res["metrics"]
        assert met["filled"] == 2
        assert met["closed"] == 2
        assert 0 <= met["cost_gross_ratio"] <= 10
        assert met["sl_never_profitable_ratio"] == pytest.approx(1.0)  # 两笔都是 SL 且 MFE≤0
        assert met["max_drawdown_pct"] >= 0

    def test_determinism(self):
        a = self._run_two_trades()
        b = self._run_two_trades()
        assert a["metrics"] == b["metrics"]
        assert [t["net"] for t in a["trades"]] == [t["net"] for t in b["trades"]]

    def test_invalid_intent_skipped(self):
        m = _matcher()
        res = _simulate(m, [_intent(quantity=0)], {"ARB-USDT-SWAP": [_k(1, 100, 101, 99, 100)]})
        assert res["filled"] == 0
        assert res["invalid"] == 1

    def test_invalid_limit_without_price(self):
        m = _matcher()
        from execution.paper_matcher import join_intents
        rows = [_intent(price=0), _verdict()]
        res = _simulate(m, join_intents(rows), {"ARB-USDT-SWAP": [_k(1, 100, 101, 99, 100)]})
        assert res["invalid"] == 1
        assert res["filled"] == 0

    def test_not_eligible_skipped(self):
        m = _matcher()
        rows = [_intent(), _verdict(verdict="blocked", reason="risk_gate_blocked:l1_margin")]
        klines = {"ARB-USDT-SWAP": [_k(1, 100, 101, 99, 100)]}
        from execution.paper_matcher import join_intents
        res = _simulate(m, join_intents(rows), klines)
        assert res["skipped_not_eligible"] == 1
        assert res["filled"] == 0


class TestAtrSl:
    def test_wilder_atr_recursion(self):
        from execution.paper_matcher import atr_sl_pct
        candles = []
        price = 100.0
        for i in range(21):
            tr = 1.0 if i < 15 else 2.0  # 前 14 个 TR=1（种子），随后 6 个 TR=2
            o = price
            c = price
            candles.append((i * 900_000, o, c + tr / 2, c - tr / 2, c))
        # 前 14 根 TR=1（种子 ATR=1），后 6 根 TR=2，Wilder 递推
        # a6 = 1.3589393（手算），price=100、mult=2 → 2.7179%，cap=5% 不截断
        sl = atr_sl_pct(candles, price, atr_mult=2.0, sl_cap=0.05)
        assert sl == pytest.approx(0.027179, rel=1e-4)

    def test_atr_fallback_when_insufficient(self):
        from execution.paper_matcher import atr_sl_pct
        assert atr_sl_pct([(0, 100, 101, 99, 100)], 100, sl_cap=0.02) == 0.02


class TestSourceGate:
    def test_module_has_no_order_or_network_calls(self):
        """纯离线红线：模块源码不得出现下单/撤单/网络调用（AST，非 grep）。"""
        import execution.paper_matcher as pm
        tree = ast.parse(open(pm.__file__, encoding="utf-8").read())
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
                            or mod.startswith("urllib.request") or mod.startswith("http.client")
                            or mod.startswith("execution.order_executor")
                            or mod.startswith("core.okx_client")):
                    hits.append(mod)
        assert hits == [], f"paper_matcher 必须是纯离线模块；命中={hits}"
