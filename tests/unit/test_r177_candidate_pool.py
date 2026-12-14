# -*- coding: utf-8 -*-
"""r177（T2.2）—— 多币候选池：聚焦 symbol 门放宽为显式白名单。

方案：docs/ops/_r177_t22_candidate_pool_plan.md（Phase 0 重放基线
docs/ops/_r177_pool_replay_20261214.json）。

锁定：
  A. `CandidatePool` 策略对象——默认关/空池/坏配置 → 关闭（旧行为）；池名归一；
     黑名单实时活取（提供器异常 fail-closed 到拒绝池路径）；
  B. `_evaluate_open_core` 仅放开 symbol 门：池内非聚焦币返回 `(True, "allow_pool")`；
     策略门、single_position、死锁防御、聚焦币原因码均不变；
  C. 审计：`allocation_decisions.jsonl` 出现 reason=allow_pool（不改 schema）。
"""
import json
import time

import pytest

from core.capital_adaptive_allocator import CapitalAdaptiveAllocator
from kernel.focus_candidate_pool import CandidatePool


@pytest.fixture(autouse=True)
def _sandbox_decision_log(tmp_path, monkeypatch):
    """evaluate_open 默认把 allocation_decision 追加到 data/（相对 cwd），
    回归时 cwd 落 tmp，杜绝向实盘 data/allocation_decisions.jsonl 写测试行。"""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


def _make_allocator(**overrides):
    cfg = {
        "focused_allocation": {
            "enabled": True,
            "nano_equity_threshold": 500.0,
            "focus_strategy": "trend",
            "focus_symbol": "ARB",
            "single_position": False,
            "focus_cache_ttl_sec": 60.0,
            "candidate_pool_mode": True,
            "candidate_pool": ["XRP", "SUI", "ARB"],
            **overrides,
        },
        "currencies": {"tier1_symbols": ["ARB", "XRP", "SUI"]},
        "strategies": {"trend": {"enabled": True}, "grid": {"enabled": True}},
        "trading": {"total_capital": 100.0},  # nano → 专一模式
    }
    return CapitalAdaptiveAllocator(cfg, account_manager=None)


class _FakeAccountManager:
    def __init__(self, equity: float, held_symbols: set):
        self._equity = equity
        self._held = held_symbols

    def get_total_equity(self):
        return self._equity

    def get_symbol_unrealized_pnl(self):
        return {s: 0.0 for s in self._held}


# ── A. CandidatePool 策略对象 ──────────────────────────────────

class TestCandidatePoolPolicy:
    def test_empty_config_disables(self):
        pool = CandidatePool.from_config({})
        assert pool.enabled is False
        assert pool.allows("XRP-USDT-SWAP") is False

    def test_mode_off_disables_even_with_pool(self):
        pool = CandidatePool.from_config(
            {"candidate_pool_mode": False, "candidate_pool": ["XRP"]})
        assert pool.allows("XRP") is False

    def test_pool_entries_normalized(self):
        pool = CandidatePool.from_config(
            {"candidate_pool_mode": True, "candidate_pool": ["xrp-usdt-swap", "SUI"]})
        assert pool.allows("XRP-USDT-SWAP") is True
        assert pool.allows("SUI") is True
        assert pool.allows("SUI-USDT-SWAP") is True
        assert pool.allows("DOGE-USDT-SWAP") is False

    def test_string_pool_accepted(self):
        pool = CandidatePool.from_config(
            {"candidate_pool_mode": True, "candidate_pool": "SUI"})
        assert pool.allows("SUI-USDT-SWAP") is True

    def test_bad_pool_type_disables(self):
        pool = CandidatePool.from_config(
            {"candidate_pool_mode": True, "candidate_pool": 12345})
        assert pool.enabled is False
        assert pool.allows("XRP") is False

    def test_empty_pool_disables_even_if_mode_on(self):
        pool = CandidatePool.from_config(
            {"candidate_pool_mode": True, "candidate_pool": []})
        assert pool.enabled is False

    def test_blacklist_provider_live(self):
        blocked = {"XRP-USDT-SWAP"}
        pool = CandidatePool.from_config(
            {"candidate_pool_mode": True, "candidate_pool": ["XRP", "SUI"]},
            provider_getter=lambda: (lambda: set(blocked)),
        )
        assert pool.allows("XRP") is False
        assert pool.allows("SUI") is True  # 同池成员不受他币黑名单影响
        blocked.clear()  # 活取：解禁即恢复
        assert pool.allows("XRP") is True

    def test_blacklist_provider_exception_fails_closed(self):
        def boom():
            raise RuntimeError("agent unavailable")

        pool = CandidatePool.from_config(
            {"candidate_pool_mode": True, "candidate_pool": ["XRP"]},
            provider_getter=lambda: boom,
        )
        assert pool.allows("XRP") is False, "黑名单不可知时不得放行池路径"


# ── B. 门控行为：仅放开 symbol 门 ─────────────────────────────

class TestEvaluateOpenPoolGate:
    def test_mode_off_keeps_old_behavior(self):
        alloc = _make_allocator(candidate_pool_mode=False)
        assert alloc.evaluate_open("XRP-USDT-SWAP", "trend", 0) == (
            False, "symbol_not_focused")

    def test_pool_symbol_allowed(self):
        alloc = _make_allocator()
        assert alloc.evaluate_open("XRP-USDT-SWAP", "trend", 0) == (True, "allow_pool")

    def test_focused_symbol_reason_unchanged(self):
        alloc = _make_allocator()
        assert alloc.evaluate_open("ARB-USDT-SWAP", "trend", 0) == (True, "")

    def test_non_pool_symbol_still_blocked(self):
        alloc = _make_allocator()
        assert alloc.evaluate_open("DOGE-USDT-SWAP", "trend", 0) == (
            False, "symbol_not_focused")

    def test_blacklisted_pool_symbol_blocked(self):
        alloc = _make_allocator()
        blocked = {"XRP-USDT-SWAP"}
        alloc.set_blacklist_provider(lambda: set(blocked))
        assert alloc.evaluate_open("XRP-USDT-SWAP", "trend", 0) == (
            False, "symbol_not_focused")
        blocked.clear()
        assert alloc.evaluate_open("XRP-USDT-SWAP", "trend", 0) == (True, "allow_pool")

    def test_strategy_gate_still_applies_to_pool_symbol(self):
        alloc = _make_allocator()
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 0) == (
            False, "strategy_not_focused")

    def test_single_position_still_applies_to_pool_symbol(self):
        alloc = _make_allocator(single_position=True)
        assert alloc.evaluate_open("XRP-USDT-SWAP", "trend", 1) == (
            False, "single_position_limit")

    def test_held_symbol_deadlock_defense_unchanged(self):
        """持有非池 DOGE：死锁防御放行 symbol 门，原因码仍为空（池不介入）。"""
        cfg_pool = _make_allocator().config["focused_allocation"]
        cfg = {"focused_allocation": cfg_pool,
               "currencies": {"tier1_symbols": ["ARB", "XRP", "SUI"]},
               "strategies": {"trend": {"enabled": True}}}
        alloc = CapitalAdaptiveAllocator(
            cfg, account_manager=_FakeAccountManager(100.0, {"DOGE-USDT-SWAP"}))
        assert alloc.evaluate_open("DOGE-USDT-SWAP", "trend", 1) == (True, "")

    def test_non_focused_mode_unchanged(self):
        alloc = _make_allocator()
        alloc.config["trading"] = {"total_capital": 10000.0}
        assert alloc.evaluate_open("DOGE-USDT-SWAP", "trend", 0) == (True, "")


# ── B2. r177.1：饥饿旁路只放池内符号 ─────────────────────────
# 实据（12-14 影子窗）：ETH/BTC 借旁路 300s 窗口穿透至提交层（shadow 抑制）；
# Phase 2 实盘将成真实委托。旁路开启时候选池开启 → 仅池内符号放行。

class TestBypassPoolOnly:
    @staticmethod
    def _alloc(pool_mode=True):
        alloc = _make_allocator(
            candidate_pool_mode=pool_mode,
            focus_starve_sec=60.0, focus_starve_bypass_sec=30.0)
        alloc._focus_breaker._last_allow_at = time.monotonic() - 3600
        return alloc

    def test_bypass_admits_pool_symbol_with_label(self):
        """旁路窗口 + 池内非聚焦币（XRP）→ 放行且审计标签为 allow_pool。"""
        alloc = self._alloc()
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 0) == (
            True, "allow_pool")

    def test_bypass_rejects_non_pool_symbol(self):
        """旁路窗口 + 池外币（DOGE）→ 仍被 symbol 门拒绝，不得穿透。"""
        alloc = self._alloc()
        assert alloc.evaluate_open("DOGE-USDT-SWAP", "trend", 0) == (
            False, "symbol_not_focused")

    def test_bypass_blacklisted_pool_symbol_rejected(self):
        """旁路窗口 + 池内但在黑（XRP）→ fail-closed 拒绝。"""
        alloc = self._alloc()
        alloc.set_blacklist_provider(lambda: {"XRP-USDT-SWAP"})
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 0) == (
            False, "symbol_not_focused")

    def test_bypass_blacklist_exception_fails_closed(self):
        """旁路窗口 + 黑名单不可知 → 池路径拒绝（fail-closed）。"""
        def boom():
            raise RuntimeError("agent unavailable")
        alloc = self._alloc()
        alloc.set_blacklist_provider(boom)
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 0) == (
            False, "symbol_not_focused")

    def test_bypass_pool_off_keeps_legacy_behavior(self):
        """池关闭时旁路保持旧行为（全符号限流放行，reason 空串）。"""
        alloc = self._alloc(pool_mode=False)
        assert alloc.evaluate_open("DOGE-USDT-SWAP", "trend", 0) == (True, "")

    def test_bypass_focused_symbol_reason_unchanged(self):
        """旁路窗口 + 聚焦币（ARB）→ 走正常门，reason 仍为空串。"""
        alloc = self._alloc()
        assert alloc.evaluate_open("ARB-USDT-SWAP", "trend", 0) == (True, "")

    def test_bypass_expiry_restores_pool_gating(self):
        """旁路窗口到期后池内币恢复常规门：策略门重新生效。"""
        alloc = self._alloc()
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 0)[0] is True
        alloc._focus_breaker._bypass_until = time.monotonic() - 1
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 0) == (
            False, "strategy_not_focused")


# ── C. 审计：池放行落盘可分辨 ─────────────────────────────────

class TestPoolAuditTrail:
    def test_decision_log_records_allow_pool(self, tmp_path):
        alloc = _make_allocator()
        assert alloc.evaluate_open("XRP-USDT-SWAP", "trend", 0) == (True, "allow_pool")

        path = tmp_path / "data" / "allocation_decisions.jsonl"
        rows = [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert rows, "allocation_decision 未落盘"
        row = rows[-1]
        assert row["allowed"] is True
        assert row["reason"] == "allow_pool"
        assert row["symbol"] == "XRP-USDT-SWAP"
        assert row["schema"] == "allocation_decision.v1", "schema 不因池放行而变更"
