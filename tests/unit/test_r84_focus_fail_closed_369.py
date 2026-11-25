# -*- coding: utf-8 -*-
"""r84（台账#369）：聚焦策略的否决必须是 fail-closed——「查不到」不等于「可以给钱」。

= 实盘成因（11-25，取证不是推测）=
16:03:52 未提交的改动（16:33:40 随 `87c814d` 入库）把 `get_focused_strategy()` 里 6 处
fail-closed 改成了「`explicitly_focused` 时直接返回聚焦策略」：
provider 抛异常 / provider 返回非法快照 / 风险预算 provider 抛异常 / 风险预算返回非法快照 /
`strategy_status` 不是字典 / 全部策略 `healthy=False` ⇒ 原本 `return ""`，改后 `return self._focus_strategy`。
这六处的共同点是**问不到**：拿不到分配快照、拿不到风险预算、拿不到策略健康度。改后语义＝
「只要查不到，就按运营者写死的 focus_strategy 给钱」，而 focus_strategy 在 15:35:52 被改成
`spot_grid` ⇒ 否决权从「风控/分配引擎」转到「一次配置写入」。它改的正是**钱给谁**。
行为反证（不是文本推断）：`capital_focus_no_eligible_strategy` 15:31–16:27 出现 90 次，
16:28 之后归零，同时 `capital_focus_symbol_not_focused` 从 5 涨到 77。
测试面：`tests/unit/test_focus_blacklist_fallback.py` 有 59 个 `test_` 定义，**0 个**断言走到这些
新分支 ⇒ 全绿回归不为它说话（假绿第三型：分母正常、分子为零）。

= 本文件的判据 =
* 六道否决点逐一行为断言：provider/风险预算查不到或快照非法 ⇒ `""`（不给聚焦策略发钱）。
* 两条硬风控（`is_frozen`、`streak_lock_active`）与非健康策略**必须**继续否决 focus。
* 正向对照：数据齐备且健康时**必须**返回 `spot_grid`——否则上面全是假绿（判据恒真）。
* `weight<=0` 的例外只保「显式聚焦 + provider 认识它 + 未冻结」这一种情形（r81 的运营意图），
  并且用断言钉住，不再是「绕过回收但没人知道」。
* 结构闸门：`get_focused_strategy` 体内 `return self._focus_strategy` 只剩尾部 1 处。
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from core.capital_adaptive_allocator import CapitalAdaptiveAllocator  # noqa: E402

FOCUS = "spot_grid"


def _allocator(monkeypatch, *, alloc=None, alloc_error=None, risk=None, risk_error=None):
    """显式聚焦 + 注入 provider；披露：配置只给 `focused_allocation`，不继承生产 config.yaml。"""
    config = {"focused_allocation": {"enabled": True, "focus_strategy": FOCUS,
                                      "focus_symbol": "SUI", "single_position": True,
                                      "nano_equity_threshold": 50.0,
                                      "strategy_priority": [FOCUS, "grid", "scalping"]},
              "trading": {"total_capital": 30.0}}
    a = CapitalAdaptiveAllocator(config, None)
    assert a._focus_strategy == FOCUS, "explicitly_focused 前提没成立 ⇒ 本文件所有用例都是假绿"

    def allocation_provider():
        if alloc_error is not None:
            raise alloc_error
        return {} if alloc is None else alloc

    def risk_provider():
        if risk_error is not None:
            raise risk_error
        return {} if risk is None else risk

    monkeypatch.setattr(a, "_strategy_allocation_provider", allocation_provider, raising=False)
    monkeypatch.setattr(a, "_strategy_risk_budget_provider", risk_provider, raising=False)
    # 轮换分支要的是统计而非 provider，这里全部给「不轮换」的确定态（避免判据被轮转换掉）
    for name in ("_rotate_slippage_blocked_strategy", "_rotate_regime_blocked_strategy"):
        monkeypatch.setattr(a, name, lambda items, _n=name: list(items), raising=False)
    monkeypatch.setattr(a, "_rotate_unproductive_strategy",
                        lambda items: [items[0], *items[1:]], raising=False)
    return a


HEALTHY_RISK = {"enabled": True, "streak_lock_active": False,
                "strategy_status": {FOCUS: {"budget_ratio": 0.6, "remaining_usdt": 12.0,
                                            "healthy": True}}}
GOOD_ALLOC = {FOCUS: {"target_weight": 0.5, "is_probing": False, "is_frozen": False}}


def _func_src():
    with open(os.path.join(ROOT, "core", "capital_adaptive_allocator.py"), encoding="utf-8") as f:
        src = f.read()
    return src[src.index("def get_focused_strategy("):src.index("def _rotate_unproductive_strategy(")]


# ---------------------------------------------------------------------------
# 正向对照：先证明这把尺能给出「放行」
# ---------------------------------------------------------------------------
def test_healthy_and_allocated_focus_is_let_through(monkeypatch):
    a = _allocator(monkeypatch, alloc=GOOD_ALLOC, risk=HEALTHY_RISK)
    assert a.get_focused_strategy() == FOCUS, "对照失败＝后面的拒绝用例全在测「恒等于空串」"


def test_no_providers_at_all_keeps_the_explicit_focus(monkeypatch):
    """运营者写死 focus_strategy 且没有任何否决数据源时，仍然按焦点走（这条不是 #369 的对象）。"""
    a = _allocator(monkeypatch)
    monkeypatch.setattr(a, "_strategy_allocation_provider", None, raising=False)
    monkeypatch.setattr(a, "_strategy_risk_budget_provider", None, raising=False)
    assert a.get_focused_strategy() == FOCUS


# ---------------------------------------------------------------------------
# 六道查不到 ⇒ fail-closed
# ---------------------------------------------------------------------------
def test_allocation_provider_exception_does_not_fund_the_focus(monkeypatch):
    a = _allocator(monkeypatch, alloc_error=RuntimeError("provider boom"))
    assert a.get_focused_strategy() == "", "#369：分配 provider 报错却照发钱"


def test_allocation_provider_invalid_snapshot_does_not_fund_the_focus(monkeypatch):
    a = _allocator(monkeypatch, alloc=["不是字典"])
    assert a.get_focused_strategy() == "", "#369：非法快照被当成「没有否决」"


def test_risk_budget_provider_exception_does_not_fund_the_focus(monkeypatch):
    a = _allocator(monkeypatch, alloc=GOOD_ALLOC, risk_error=RuntimeError("risk boom"))
    assert a.get_focused_strategy() == "", "#369：风险预算查不到＝裸发"


def test_risk_budget_invalid_snapshot_does_not_fund_the_focus(monkeypatch):
    a = _allocator(monkeypatch, alloc=GOOD_ALLOC, risk="字符串")
    assert a.get_focused_strategy() == ""


def test_missing_strategy_status_does_not_fund_the_focus(monkeypatch):
    a = _allocator(monkeypatch, alloc=GOOD_ALLOC, risk={"enabled": True, "strategy_status": None})
    assert a.get_focused_strategy() == "", "#369：拿不到策略健康度也照发"


def test_all_unhealthy_does_not_fund_the_focus(monkeypatch):
    risk = {"enabled": True, "streak_lock_active": False,
            "strategy_status": {FOCUS: {"budget_ratio": 0.6, "remaining_usdt": 12.0,
                                        "healthy": False}}}
    a = _allocator(monkeypatch, alloc=GOOD_ALLOC, risk=risk)
    assert a.get_focused_strategy() == "", "#369：healthy=False 是风控否决，不是可绕过项"


def test_zero_budget_does_not_fund_the_focus(monkeypatch):
    risk = {"enabled": True, "streak_lock_active": False,
            "strategy_status": {FOCUS: {"budget_ratio": 0.0, "remaining_usdt": 0.0,
                                        "healthy": True}}}
    a = _allocator(monkeypatch, alloc=GOOD_ALLOC, risk=risk)
    assert a.get_focused_strategy() == ""


# ---------------------------------------------------------------------------
# 两条硬否决 + 回收例外：都是「以前没人断言」的分支
# ---------------------------------------------------------------------------
def test_dynamic_freeze_still_vetoes_the_focus(monkeypatch):
    a = _allocator(monkeypatch, alloc={FOCUS: {"target_weight": 0.5, "is_probing": False,
                                               "is_frozen": True}}, risk=HEALTHY_RISK)
    assert a.get_focused_strategy() == ""


def test_streak_lock_still_vetoes_the_focus(monkeypatch):
    risk = {"enabled": True, "streak_lock_active": True, "strategy_status": {}}
    a = _allocator(monkeypatch, alloc=GOOD_ALLOC, risk=risk)
    assert a.get_focused_strategy() == ""


def test_weight_zero_focus_is_the_only_reclaim_exception(monkeypatch):
    """显式聚焦 + 未冻结 ⇒ weight<=0 不夺焦点（r81 的运营意图，本轮起有断言而不是口头）。"""
    a = _allocator(monkeypatch, alloc={FOCUS: {"target_weight": 0.0, "is_probing": False,
                                               "is_frozen": False}}, risk=HEALTHY_RISK)
    assert a.get_focused_strategy() == FOCUS


def test_non_focused_zero_weight_strategy_is_still_reclaimed(monkeypatch):
    """例外只覆盖聚焦策略本身：别的策略 weight=0 仍旧被回收，池子不因例外扩面。"""
    a = _allocator(monkeypatch,
                   alloc={FOCUS: {"target_weight": 0.5, "is_frozen": False},
                          "grid": {"target_weight": 0.0, "is_frozen": False}},
                   risk={"enabled": True, "streak_lock_active": False,
                         "strategy_status": {FOCUS: {"budget_ratio": 0.6, "remaining_usdt": 12.0,
                                                      "healthy": True},
                                              "grid": {"budget_ratio": 0.4, "remaining_usdt": 8.0,
                                                        "healthy": True}}})
    picked = a.get_focused_strategy()
    assert picked == FOCUS, picked
    assert picked != "grid", "weight=0 的非聚焦策略被例外带进来了"


def test_provider_that_only_knows_other_strategies_leaves_the_focus_unfunded(monkeypatch):
    """provider/风险预算都不认识聚焦策略 ⇒ 焦点没有分配依据，不发钱（别的策略不自动递补）。"""
    a = _allocator(monkeypatch, alloc={"grid": {"target_weight": 0.7, "is_frozen": False}},
                   risk={"enabled": True, "streak_lock_active": False,
                         "strategy_status": {"grid": {"budget_ratio": 0.7, "remaining_usdt": 9.0,
                                                       "healthy": True}}})
    assert a.get_focused_strategy() == "", (
        "焦点被裁光时返回别的策略＝把「专一模式」变成「随便给一个」，"
        "与 config 里 single_position/focus_symbol 的语义不符")


# ---------------------------------------------------------------------------
# 结构闸门：fail-open 的写法不许再长回来
# ---------------------------------------------------------------------------
def test_fail_open_sites_are_gone_from_the_method():
    body = _func_src()
    assert body.count("return self._focus_strategy") == 1, (
        "除了尾部那处，方法里又多了一处「查不到也返回聚焦策略」＝#369 复发")
    assert "blocking focused entries" in body, "provider 失败的日志口径被删＝否决无声"
    assert body.count("return \"\"") >= 6, (
        f"fail-closed 出口只剩 {body.count('return \"\"')} 处，六道查不到门被吃掉了")


def test_the_six_veto_sites_are_each_asserted_here():
    """判据分母自证：本文件对 `get_focused_strategy` 的直接调用次数（含对照）。"""
    src = open(os.path.abspath(__file__), encoding="utf-8").read()
    calls = src.count(".get_focused_strategy()")
    assert calls >= 13, (f"断言面 {calls} 条 < 6 道否决 + 硬风控 + 对照，覆盖面不足就别宣称已修")
