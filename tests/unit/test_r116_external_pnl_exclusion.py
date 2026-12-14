# -*- coding: utf-8 -*-
"""r116（台账#497）：跟单/框架外成交盈亏隔离。

= 指令与成因 =
运营者 2026-12-05 指令「跟单浮亏不算入，防止反复上锁」。账户里的跟单程序
（clOrdId 空串、15 张量级的大仓成交，见 12-05 14:0x–14:4x fills）不是引擎
下单，但其已实现/未实现盈亏全部体现在账户权益里，直接推动引擎的
时亏/日亏/周亏与回撤熔断反复上锁（14:10 解除后 5s 即被 Hourly max loss 重锁）。

= 修法口径（单向保守，宁可把可疑成交算成引擎的） =
* 引擎权益 = 账户权益 − 框架外未实现盈亏 − 本次 boot 以来框架外已实现盈亏。
* 框架外成交 = SWAP 成交 且 clOrdId 不以 okxqt 开头 且 品种不在引擎持仓
  台账（data/position_state.json）里（引擎条件单触发后的成交 clOrdId 是空串，
  靠台账归属兜底；台账读不出来就整段不隔离，维持旧行为）。
* 引擎自己的亏损仍全额进入时亏/日亏/回撤熔断（第 1 条绿钉）。
"""
import ast
import json
import os
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from kernel.external_trade_flow import (  # noqa: E402
    ExternalTradeLedger,
    ExternalTradeTracker,
    EngineBookReader,
    classify_fill,
    engine_attributed_equity,
    is_foreign_position,
    net_fill_pnl,
)

GLOBAL_RISK_PATH = os.path.join(ROOT, "risk", "global_risk.py")


def _fill(inst="BTC-USDT-SWAP", cl="", pnl="", fee="-0.01",
          ts_ms="1796453037148", bill="b1", ord="o1"):
    return {"instId": inst, "clOrdId": cl, "fillPnl": pnl, "fee": fee,
            "ts": ts_ms, "billId": bill, "ordId": ord, "tradeId": "t1"}


# ── 1. 权益口径：跟单盈亏不进判据，引擎自己的亏损必须看得见 ──────────

def test_engine_equity_excludes_copy_swing_but_keeps_own_loss():
    start = engine_attributed_equity(1000.0, 0.0, 0.0)
    assert start == pytest.approx(1000.0)
    # 跟单浮亏 40（raw 960，foreign_upl=-40）⇒ 引擎口径权益不动
    assert engine_attributed_equity(960.0, -40.0, 0.0) == pytest.approx(start)
    # 跟单平仓落袋 -5（raw 995，ext=-5）⇒ 仍不动
    assert engine_attributed_equity(995.0, 0.0, -5.0) == pytest.approx(start)
    # 引擎自己再亏 10（raw 985）⇒ 引擎口径 -10，时亏/日亏判据必须看见
    assert engine_attributed_equity(985.0, 0.0, -5.0) == pytest.approx(start - 10.0)


# ── 2. 成交归类（单向保守） ──────────────────────────────────────

def test_classify_engine_by_okxqt_clordid():
    assert classify_fill(_fill(cl="okxqtriskBTCSWA1796452923063redu"), set()) == "engine"


def test_classify_empty_clordid_with_book_symbol_is_engine():
    # 引擎条件单触发后的成交 clOrdId 是空串（core/conditional_order_manager.py:492），
    # 品种还在引擎台账里 ⇒ 按引擎处理。
    assert classify_fill(_fill(), {"BTC-USDT-SWAP"}) == "engine"


def test_classify_empty_clordid_without_book_symbol_is_external():
    assert classify_fill(_fill(), set()) == "external"


def test_classify_unreadable_book_falls_back_to_engine():
    # 台账不可读（None）⇒ fail-safe 一律按引擎，不隔离。
    assert classify_fill(_fill(), None) == "engine"


def test_classify_non_swap_is_ignored():
    # 本版只隔离 SWAP 跟单；现货成交不参与（残余登记在 #497）。
    assert classify_fill(_fill(inst="BTC-USDT", cl=""), set()) == "ignore"


def test_is_foreign_position_failsafe():
    assert is_foreign_position("BTC-USDT-SWAP", set()) is True
    assert is_foreign_position("BTC-USDT-SWAP", {"BTC-USDT-SWAP"}) is False
    # 台账不可读 ⇒ 不判外（维持旧行为）
    assert is_foreign_position("BTC-USDT-SWAP", None) is False


# ── 3. 已实现盈亏净额与台账去重/窗口 ───────────────────────────────

def test_net_fill_pnl_handles_empty_pnl_and_fee():
    assert net_fill_pnl(_fill(pnl="", fee="-1.337446746")) == pytest.approx(-1.337446746)
    assert net_fill_pnl(_fill(pnl="4.94173", fee="-0.621724")) == pytest.approx(4.320006)


def test_ledger_dedupes_by_bill_id_and_filters_since_boot():
    led = ExternalTradeLedger(retention_days=8)
    boot = 1796450000.0
    f_old = _fill(bill="old", ts_ms=str(int((boot - 60) * 1000)), pnl="1", fee="-0.1")
    f_new = _fill(bill="new", ts_ms=str(int((boot + 60) * 1000)), pnl="2", fee="-0.2")
    added = led.ingest_fills([f_old, f_new, f_new], set(), now=boot + 120)
    assert added == 2            # 同一 billId 只记一次
    assert led.count_since(boot) == 1
    assert led.sum_since(boot) == pytest.approx(1.8)


# ── 4. 轮询节流与失败封闭 ────────────────────────────────────────

class _StubClient:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = 0

    def get_fills(self, limit=100):
        self.calls += 1
        page = self.pages.pop(0) if self.pages else []
        return page            # None 表示请求失败


def test_tracker_throttles_polls_and_dedupes_across_pages():
    # 台账按墙钟保留 8 天；固定 boot_ts=2026-12-05 会在 12-14 后把成交裁掉
    # （时间炸弹，与实现无关）。用“1 小时前”保持测试永久有效。
    boot = time.time() - 3600.0
    f1 = _fill(bill="n1", ts_ms=str(int((boot + 10) * 1000)), pnl="3", fee="-0.3")
    f2 = _fill(bill="n2", ts_ms=str(int((boot + 20) * 1000)), pnl="1", fee="-0.1")
    cli = _StubClient([[f1], [f1, f2]])
    t = ExternalTradeTracker(cli, boot_ts=boot, book_provider=lambda: set(),
                             poll_interval=20.0)
    t.maybe_poll(now=1000.0)
    assert cli.calls == 1
    t.maybe_poll(now=1005.0)      # 节流窗内不重复拉
    assert cli.calls == 1
    t.maybe_poll(now=1030.0)
    assert cli.calls == 2
    assert t.external_realized_since_boot() == pytest.approx(3.6)


def test_tracker_failure_keeps_previous_sum_and_records_error():
    cli = _StubClient([None])
    t = ExternalTradeTracker(cli, boot_ts=1000.0, book_provider=lambda: set(),
                             poll_interval=20.0)
    t.maybe_poll(now=1000.0)      # 不抛异常
    assert t.external_realized_since_boot() == 0.0
    assert t.last_error


def test_tracker_disabled_does_nothing():
    cli = _StubClient([[_fill(bill="x", ts_ms="1001000", pnl="9", fee="0")]])
    t = ExternalTradeTracker(cli, boot_ts=1000.0, book_provider=lambda: set(),
                             poll_interval=20.0, enabled=False)
    t.maybe_poll(now=1000.0)
    assert cli.calls == 0
    assert t.external_realized_since_boot() == 0.0


# ── 5. 引擎持仓台账读取 ─────────────────────────────────────────

def test_engine_book_reader_parses_open_symbols_and_failsafe(tmp_path):
    p = tmp_path / "position_state.json"
    p.write_text(json.dumps({"positions": {
        "BTC-USDT-SWAP_long": {"symbol": "BTC-USDT-SWAP", "status": "open",
                               "strategy_name": "grid"},
        "ETH-USDT-SWAP_short": {"symbol": "ETH-USDT-SWAP", "status": "closed",
                                "strategy_name": "trend"},
        # r117d（#503）：sync_from_exchange 收编的外部仓（无策略归属）不算引擎台账
        "XRP-USDT-SWAP_short": {"symbol": "XRP-USDT-SWAP", "status": "active",
                                "strategy_name": ""},
    }}), encoding="utf-8")
    r = EngineBookReader(str(p), ttl=0.0)
    assert r.symbols() == {"BTC-USDT-SWAP"}
    p.write_text("{not json", encoding="utf-8")
    r2 = EngineBookReader(str(p), ttl=0.0)
    assert r2.symbols() is None


# ── 6. 断路器权益基准带调整量 ────────────────────────────────────

def _cb_config():
    return {"risk": {"circuit_breakers": {
        "btc_movement_threshold": 0.05, "btc_movement_window": 300,
        "liquidation_volume_threshold": 1000000, "liquidation_window": 300,
        "api_timeout": 5, "network_timeout": 10,
    }}}


def test_breaker_equity_source_applies_adjustment_and_clamps_at_zero():
    from risk.global_risk import CircuitBreakers

    class _AM:
        def __init__(self, eq):
            self.eq = eq

        def get_total_equity(self):
            return self.eq

    cb = CircuitBreakers(_cb_config(), okx_client=None, account_manager=_AM(1000.0))
    assert cb._current_equity_source() == pytest.approx(1000.0)
    cb.set_equity_adjustment(40.0)
    assert cb._current_equity_source() == pytest.approx(960.0)
    cb.set_equity_adjustment(1500.0)
    assert cb._current_equity_source() == 0.0


# ── 7. 接线源码门禁（AST，防止行为测试绿而线上没接） ────────────────

def _called_names(func_node):
    """收集 Calls 的函数名与全部属性引用（to_thread(self.x.maybe_poll) 内层不是 Call）。"""
    names = set()
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name):
                names.add(f.id)
            elif isinstance(f, ast.Attribute):
                names.add(f.attr)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return names


def test_global_risk_wiring_ast_gate():
    with open(GLOBAL_RISK_PATH, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    funcs = {n.name: n for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    acc = _called_names(funcs["_check_account_risk"])
    assert "engine_attributed_equity" in acc, "账户权益口径未接 #497"
    assert "set_equity_adjustment" in acc, "断路器权益调整未接 #497"
    pos = _called_names(funcs["_check_position_risk"])
    assert "is_foreign_position" in pos, "框架外持仓判定未接 #497"
    loop = _called_names(funcs["_monitor_loop"])
    # r177.2：监控体抽为 _monitor_iteration（监督壳续跑），接线判据随结构下潜且更严：
    # 壳必须接迭代体，迭代体必须接 #497 轮询。
    assert "_monitor_iteration" in loop, "r177.2 监督壳未接迭代体"
    body = _called_names(funcs["_monitor_iteration"])
    assert "maybe_poll" in body, "框架外成交轮询未接 #497"
