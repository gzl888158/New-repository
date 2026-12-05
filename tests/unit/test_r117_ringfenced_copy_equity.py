# -*- coding: utf-8 -*-
"""r117（台账#500）：圈存跟单权益隔离 + L0 自动触发同口径。

= 现场 =
2026-12-05 15:37 EquityMonitor 以账户总权益（totalEq，含跟单圈存 smtSyncEq）
判定 EMERGENCY（raw 从 727 滑到 ~640），_kill_switch_auto_trip_check 随即
自动武装 L0（risk_auto，永久，只能运营者令牌解除）。而跟单盈亏：
* 不进 /trade/fills（r116 的成交流结构上看不见）；
* 不进 /account/positions（引擎持仓台账为空、交易所持仓为空）；
* 在统一账户里体现为 frozenBal ≡ smtSyncEq（按市价重估的圈存权益）。
运营者 2026-12-05 签字：「隔离 L0 自动触发」——EquityMonitor 与熔断/时亏/
日亏必须使用同一把「引擎归属权益」尺子。

= 修法口径 =
* 引擎权益 = totalEq − (框架外未实现盈亏 + 圈存权益) − 框架外已实现盈亏；
  圈存权益 = Σ smtSyncEq + Σ spotCopyTradingEq（交易所权威口径，无需解析成交）。
* EquityMonitor.set_equity_adjustment(adj) 后，feed 内部按 equity − adj 计算
  峰值/回撤/EMERGENCY/里程碑；adj 在 0↔非 0 之间切换时重锚一次基准
  （口径切换不是撤资/暴跌）。adj 随行情连续变化不重锚——totalEq 与
  smtSyncEq 同向移动，有效权益本身平滑。
* 引擎自己的回撤仍全额触发（第 4 条绿钉）；解析不出来 ⇒ adj=0，退回旧行为。
"""
import ast
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from core.account_equity import parse_equity_breakdown  # noqa: E402
from core.equity_monitor import EquityMode, EquityMonitor  # noqa: E402

GLOBAL_RISK_PATH = os.path.join(ROOT, "risk", "global_risk.py")
EQUITY_MONITOR_PATH = os.path.join(ROOT, "core", "equity_monitor.py")
CONFIG_BUILDER_PATH = os.path.join(
    ROOT, "orchestration", "scheduler", "_config_builder.py")
ACCOUNT_MANAGER_PATH = os.path.join(ROOT, "core", "account_manager.py")


def _balance_payload(usdt_eq=666.16, cash=577.46, frozen=88.70,
                     smt="88.70", spot_copy="0"):
    """现场形状的 /account/balance data[0]（2026-12-05 16:00 实盘读数）。"""
    return {
        "totalEq": str(usdt_eq),
        "details": [
            {
                "ccy": "USDT",
                "eq": str(usdt_eq),
                "cashBal": str(cash),
                "frozenBal": str(frozen),
                "availBal": str(cash),
                "availEq": str(cash),
                "upl": "0",
                "smtSyncEq": smt,
                "spotCopyTradingEq": spot_copy,
            }
        ],
    }


# ── 1. 圈存权益：交易所权威口径（smtSyncEq + spotCopyTradingEq） ─────────

def test_parse_equity_breakdown_exposes_ringfenced_equity():
    bd = parse_equity_breakdown(_balance_payload(smt="88.70", spot_copy="0.30"))
    assert bd.ringfenced_equity == pytest.approx(89.0)
    # 旧字段不受影响：total_equity 仍是 USDT eq + 现货市值
    assert bd.total_equity == pytest.approx(666.16)


def test_parse_equity_breakdown_without_copy_keys_is_zero():
    payload = _balance_payload()
    payload["details"][0].pop("smtSyncEq")
    payload["details"][0].pop("spotCopyTradingEq")
    bd = parse_equity_breakdown(payload)
    assert bd.ringfenced_equity == 0.0  # 旧响应 ⇒ 退回 #497 归因路径


# ── 2. EquityMonitor：口径切换重锚，不把圈存差算成 EMERGENCY ────────────

def test_adjustment_switch_does_not_trigger_emergency():
    em = EquityMonitor({})
    em.feed(equity=668.0)  # boot 后首喂：raw（含跟单圈存）
    em.set_equity_adjustment(89.0)  # GlobalRiskControl 首轮推送
    em.feed(equity=668.0)  # 同一 raw，有效权益 579
    assert em.is_new_position_allowed()
    assert em._current_mode != EquityMode.EMERGENCY
    assert em._peak_equity == pytest.approx(579.0)


def test_copy_swing_after_switch_is_invisible_to_drawdown():
    em = EquityMonitor({})
    em.feed(equity=668.0)
    em.set_equity_adjustment(89.0)
    em.feed(equity=668.0)  # 有效 579，基准已重锚
    # 跟单浮亏 10：raw 658，smtSyncEq 同步 79 ⇒ 有效权益仍 579
    em.set_equity_adjustment(79.0)
    em.feed(equity=658.0)
    assert em.is_new_position_allowed()
    assert em._max_drawdown_pct == pytest.approx(0.0, abs=1e-9)


def test_engine_own_loss_still_trips_emergency():
    em = EquityMonitor({})
    em.feed(equity=668.0)
    em.set_equity_adjustment(89.0)
    em.feed(equity=668.0)  # 有效 579
    # 引擎自己逐笔亏 10%（渐进下跌，每步 <5% 的充值/提现判定阈值；
    # 单步 ≥5% 会被既有提现检测当成外部划转，这是旧行为，不属本轮）
    for raw in (650.0, 632.0, 610.0):
        em.feed(equity=raw)
    assert em._current_mode == EquityMode.EMERGENCY
    assert not em.is_new_position_allowed()


def test_adjustment_zeroing_reanchors_again():
    em = EquityMonitor({})
    em.feed(equity=668.0)
    em.set_equity_adjustment(89.0)
    em.feed(equity=668.0)  # 有效 579
    em.set_equity_adjustment(0.0)  # 跟单被关：口径切回 raw
    em.feed(equity=668.0)  # 有效 668，重锚后无回撤
    assert em.is_new_position_allowed()
    assert em._peak_equity == pytest.approx(668.0)


# ── 3. AccountManager getter：读不出来/未初始化 ⇒ 0（fail-safe 旧行为） ──

def test_account_manager_ringfenced_getter_failsafe_zero():
    from core.account_manager import AccountManager

    bare = object.__new__(AccountManager)
    assert bare.get_ringfenced_strategy_equity() == 0.0


# ── 4. 接线门禁（AST）：调整量必须真的从 GlobalRisk 推到两处判据 ────────

def _function_source(path, name):
    tree = ast.parse(open(path, encoding="utf-8").read())
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == name:
            return ast.get_source_segment(
                open(path, encoding="utf-8").read(), node) or ""
    raise AssertionError(f"{path}:{name} not found")


def test_global_risk_wires_ringfenced_and_pushes_adjustment():
    src = open(GLOBAL_RISK_PATH, encoding="utf-8").read()
    assert "get_ringfenced_strategy_equity" in src
    assert "set_equity_adjustment" in src
    assert "engine_peak_equity" in src
    acc = _function_source(GLOBAL_RISK_PATH, "_check_account_risk")
    assert "get_ringfenced_strategy_equity" in acc
    assert "set_equity_adjustment" in acc
    assert "set_equity_monitor" in src


def test_config_builder_hands_equity_monitor_to_global_risk():
    src = open(CONFIG_BUILDER_PATH, encoding="utf-8").read()
    assert "global_risk.set_equity_monitor(self.equity_monitor)" in src


def test_account_manager_parses_ringfenced_from_live_payload():
    src = open(ACCOUNT_MANAGER_PATH, encoding="utf-8").read()
    assert "parse_equity_breakdown" in src
    assert "_ringfenced_strategy_equity" in src


def test_equity_monitor_applies_adjustment_inside_feed():
    body = _function_source(EQUITY_MONITOR_PATH, "feed")
    assert "_equity_adjustment" in body
    assert "_adjustment_boot_pending" in body


def test_ring_parse_is_atomic_with_equity_write():
    """r117c：ring 与 _total_capital 必须同处一个同步段（中间无 await）。

    否则每次 30s 刷新存在「新 ring + 旧 raw」读窗口：实测 engine_equity
    在 577.48↔582.88 间跳变（≈0.93%），正对 1% hourly 门/rapid_drawdown。
    """
    src = open(ACCOUNT_MANAGER_PATH, encoding="utf-8").read()
    tree = ast.parse(src)
    fn = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == "_update_account_status":
            fn = node
            break
    assert fn is not None
    positions_await = None
    parse_line = None
    capital_line = None
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "get_positions_async":
            positions_await = node.lineno
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == "parse_equity_breakdown":
            parse_line = node.lineno
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Attribute) and t.attr == "_total_capital":
                    capital_line = node.lineno
    assert positions_await and parse_line and capital_line
    assert positions_await < parse_line, "ring 必须先于/同于权益写点，不得在 await 前"
    lo, hi = sorted((parse_line, capital_line))
    between = [n.lineno for n in ast.walk(fn)
               if isinstance(n, ast.Await) and lo < n.lineno < hi]
    assert not between, f"ring 与 _total_capital 之间存在 await（行 {between}）"
