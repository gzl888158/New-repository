"""#12 聚焦池黑名单递补（CapitalAdaptiveAllocator）单元测试。

死锁场景（2026-10-11 生产实据）：聚焦优先级首位 ARB 被黑名单封 1 天，
旧 get_focused_symbol 无视黑名单永远返回 ARB，其他币全被 symbol_not_focused
拦截 → 系统零开单。AUTO 模式现须跳过在黑币递补下一候选。
"""
import time

import pytest

from core.capital_adaptive_allocator import CapitalAdaptiveAllocator


@pytest.fixture(autouse=True)
def _sandbox_decision_log(tmp_path, monkeypatch):
    """r140（E3）：evaluate_open 默认把 allocation_decision 追加到 data/（相对 cwd）。
    回归时 cwd 落 tmp，杜绝向实盘 data/allocation_decisions.jsonl 写测试行。"""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


def _make_allocator(**focus_cfg_overrides):
    cfg = {
        "focused_allocation": {
            "enabled": True,
            "nano_equity_threshold": 500.0,
            "focus_strategy": "auto",
            "focus_symbol": "auto",
            "symbol_priority": ["ARB", "SOL", "DOGE"],
            "focus_cache_ttl_sec": 60.0,
            **focus_cfg_overrides,
        },
        "currencies": {
            "tier1_symbols": ["ARB", "SOL", "DOGE"],
        },
    }
    return CapitalAdaptiveAllocator(cfg, account_manager=None)


class TestFocusedSymbolBlacklistFallback:
    def test_no_provider_keeps_original_priority(self):
        """无注入时行为与旧版完全一致（优先级首位）。"""
        assert _make_allocator().get_focused_symbol() == "ARB"

    def test_blacklisted_first_symbol_falls_back_to_next(self):
        """ARB 在黑 → 递补 SOL（死锁解锁主路径）。"""
        alloc = _make_allocator()
        alloc.set_blacklist_provider(lambda: {"ARB-USDT-SWAP"})
        assert alloc.get_focused_symbol() == "SOL"

    def test_multiple_blacklisted_skips_all(self):
        alloc = _make_allocator()
        alloc.set_blacklist_provider(lambda: {"ARB-USDT-SWAP", "SOL-USDT-SWAP"})
        assert alloc.get_focused_symbol() == "DOGE"

    def test_all_blacklisted_returns_first(self):
        """全部候选在黑：回退首选，FAST-BLOCK 仍会拦截，行为不劣于旧逻辑。"""
        alloc = _make_allocator()
        alloc.set_blacklist_provider(
            lambda: {"ARB-USDT-SWAP", "SOL-USDT-SWAP", "DOGE-USDT-SWAP"}
        )
        assert alloc.get_focused_symbol() == "ARB"

    def test_provider_exception_does_not_block_focus(self):
        """提供器异常必须 fail-open（返回空黑名单），不得连聚焦选择一起打死。"""
        alloc = _make_allocator()

        def boom():
            raise RuntimeError("agent unavailable")

        alloc.set_blacklist_provider(boom)
        assert alloc.get_focused_symbol() == "ARB"

    def test_explicit_focus_symbol_not_affected(self):
        """显式 focus_symbol（人工指定）优先级最高，不做黑名单递补。"""
        alloc = _make_allocator(focus_symbol="ARB")
        alloc.set_blacklist_provider(lambda: {"ARB-USDT-SWAP"})
        assert alloc.get_focused_symbol() == "ARB"

    def test_works_with_contract_form_configured_symbols(self):
        """configured 写合约全称时，靠 _base_symbol 归一仍能正确递补。"""
        alloc = _make_allocator()
        alloc.config["currencies"] = {"tier1_symbols": ["ARB-USDT-SWAP", "SOL-USDT-SWAP"]}
        alloc.set_blacklist_provider(lambda: {"ARB-USDT-SWAP"})
        assert alloc.get_focused_symbol() == "SOL-USDT-SWAP"

    def test_get_focus_caches_within_ttl(self):
        """get_focus 在 TTL 内缓存；provider 变化不立即穿透（60s 后重算）。"""
        alloc = _make_allocator(focus_cache_ttl_sec=300.0)
        provider_calls = []

        def provider():
            provider_calls.append(1)
            return set()

        alloc.set_blacklist_provider(provider)
        assert alloc.get_focus()[1] == "ARB"
        assert alloc.get_focus()[1] == "ARB"
        # 两次 get_focus 只算一次（TTL 内）
        assert len(provider_calls) == 1

    def test_get_focus_refreshes_after_ttl(self):
        """TTL 到期后重算，黑名单解禁最迟 TTL 后恢复聚焦。"""
        alloc = _make_allocator(focus_cache_ttl_sec=0.01)
        blocked = {"ARB-USDT-SWAP"}
        alloc.set_blacklist_provider(lambda: set(blocked))
        assert alloc.get_focus()[1] == "SOL"
        time.sleep(0.02)
        blocked.clear()  # 黑名单解禁
        assert alloc.get_focus()[1] == "ARB"


class TestFocusStarvationBypass:
    """聚焦门饥饿旁路：长期零放行时周期性放行，避免专一分配锁死交易。"""

    @staticmethod
    def _alloc(**overrides):
        alloc = _make_allocator(**overrides)
        alloc.config["trading"] = {"total_capital": 100.0}  # nano 权益 → 专一模式
        return alloc

    def test_non_focused_mode_always_allowed(self):
        """非专一模式（权益充足）恒放行，旁路逻辑不介入。"""
        alloc = self._alloc()
        alloc.config["trading"] = {"total_capital": 10000.0}
        assert alloc.evaluate_open("SUI-USDT-SWAP", "scalping", 0) == (True, "")

    def test_fresh_instance_keeps_symbol_gate(self):
        """idle 未超阈值：聚焦门照常拦截非聚焦标的。"""
        alloc = self._alloc()
        allowed, reason = alloc.evaluate_open("SUI-USDT-SWAP", "scalping", 0)
        assert allowed is False
        assert reason == "symbol_not_focused"

    def test_idle_over_threshold_bypasses_focus_gate(self):
        """idle 超阈值：旁路聚焦门，放行信号交由下游闸门裁决。"""
        alloc = self._alloc(focus_starve_sec=60.0, focus_starve_bypass_sec=30.0)
        alloc._focus_breaker._last_allow_at = time.monotonic() - 3600
        assert alloc.evaluate_open("SUI-USDT-SWAP", "scalping", 0) == (True, "")
        assert alloc._focus_breaker.snapshot()["bypass_windows"] == 1

    def test_bypass_window_expires_back_to_gating(self):
        """旁路窗口到期后恢复聚焦门拦截（限流而非永久关闭）。"""
        alloc = self._alloc(focus_starve_sec=60.0, focus_starve_bypass_sec=30.0)
        alloc._focus_breaker._last_allow_at = time.monotonic() - 3600
        assert alloc.evaluate_open("SUI-USDT-SWAP", "scalping", 0)[0] is True
        alloc._focus_breaker._bypass_until = time.monotonic() - 1
        allowed, reason = alloc.evaluate_open("SUI-USDT-SWAP", "scalping", 0)
        assert allowed is False
        assert reason == "symbol_not_focused"

    def test_disabled_by_zero_config(self):
        """配置关闭（0 秒）时完全保持旧行为。"""
        alloc = self._alloc(focus_starve_sec=0, focus_starve_bypass_sec=0)
        alloc._focus_breaker._last_allow_at = time.monotonic() - 3600
        assert alloc.evaluate_open("SUI-USDT-SWAP", "scalping", 0)[1] == "symbol_not_focused"

    def test_normal_allow_resets_idle_timer(self):
        """正常放行会重置 idle 计时，不触发旁路。"""
        alloc = self._alloc(focus_starve_sec=60.0, focus_starve_bypass_sec=30.0)
        alloc._focus_breaker._last_allow_at = time.monotonic() - 30
        before = time.monotonic()
        assert alloc.evaluate_open("ARB-USDT-SWAP", "scalping", 0) == (True, "")
        assert alloc._focus_breaker._last_allow_at >= before
        assert alloc._focus_breaker.snapshot()["bypass_windows"] == 0


class _FakeAccountManager:
    """轻量 mock：控制 equity（触发 focused_mode）和持仓 symbol 集合。"""

    def __init__(self, equity: float, held_symbols: set):
        self._equity = equity
        self._held = held_symbols

    def get_total_equity(self):
        return self._equity

    def get_symbol_unrealized_pnl(self):
        return {s: 0.0 for s in self._held}


def _make_allocator_with_positions(equity: float, held_symbols: set, **overrides):
    cfg = {
        "focused_allocation": {
            "enabled": True,
            "nano_equity_threshold": 500.0,
            "focus_strategy": "trend",
            "focus_symbol": "auto",
            "symbol_priority": ["ARB", "SOL", "DOGE"],
            "single_position": False,
            "focus_cache_ttl_sec": 60.0,
            **overrides,
        },
        "currencies": {"tier1_symbols": ["ARB", "SOL", "DOGE"]},
        "strategies": {"trend": {"enabled": True}, "grid": {"enabled": False}},
    }
    am = _FakeAccountManager(equity, held_symbols)
    return CapitalAdaptiveAllocator(cfg, account_manager=am), am


class TestEvaluateOpenDeadlockDefense:
    """P2.3: evaluate_open 死锁防御——已有持仓币种不被 focused_symbol 锁死。"""

    def test_held_symbol_passes_even_if_not_focused(self):
        """持仓 SOL 但 focused=ARB：SOL 的开仓信号应放行（补仓/策略切换）。"""
        alloc, _ = _make_allocator_with_positions(113.0, {"SOL-USDT-SWAP"})
        assert alloc.get_focused_symbol() == "ARB"
        allowed, reason = alloc.evaluate_open("SOL-USDT-SWAP", "trend", 1)
        assert allowed, f"死锁未解：SOL 已持仓却被拒 ({reason})"
        assert reason == ""

    def test_unheld_non_focused_symbol_blocked(self):
        """未持仓且非 focused 的币种仍被拒（防止资金碎片化）。"""
        alloc, _ = _make_allocator_with_positions(113.0, set())
        assert alloc.get_focused_symbol() == "ARB"
        allowed, reason = alloc.evaluate_open("DOGE-USDT-SWAP", "trend", 0)
        assert not allowed
        assert reason == "symbol_not_focused"

    def test_focused_symbol_passes_when_no_hold(self):
        """focused 币种未持仓时正常放行。"""
        alloc, _ = _make_allocator_with_positions(113.0, set())
        allowed, _ = alloc.evaluate_open("ARB-USDT-SWAP", "trend", 0)
        assert allowed

    def test_strategy_not_focused_still_blocks_held_symbol(self):
        """已持仓币种放行 symbol 检查，但策略不匹配仍被拒。"""
        alloc, _ = _make_allocator_with_positions(113.0, {"SOL-USDT-SWAP"})
        allowed, reason = alloc.evaluate_open("SOL-USDT-SWAP", "grid", 1)
        assert not allowed
        assert reason == "strategy_not_focused"

    def test_no_account_manager_keeps_original_behavior(self):
        """无 account_manager 时退化为原逻辑（held_bases 空集，不误放行）。"""
        cfg = {
            "focused_allocation": {
                "enabled": True,
                "nano_equity_threshold": 500.0,
                "focus_strategy": "trend",
                "focus_symbol": "ARB",
                "single_position": False,
            },
            "currencies": {"tier1_symbols": ["ARB", "SOL"]},
            "strategies": {"trend": {"enabled": True}},
        }
        alloc = CapitalAdaptiveAllocator(cfg, account_manager=None)
        # 无 account_manager → get_equity 回退 config total_capital=0 → is_focused_mode False
        # 用显式 equity 触发：直接测 evaluate_open 的 focused 路径
        alloc._account_manager = None
        allowed, _ = alloc.evaluate_open("SOL-USDT-SWAP", "trend", 0)
        # equity=0 → not focused_mode → 恒放行
        assert allowed

    def test_held_bases_normalizes_contract_symbol(self):
        """持仓写合约全称（SOL-USDT-SWAP）时，传入 SOL-USDT-SWAP 也能匹配。"""
        alloc, _ = _make_allocator_with_positions(113.0, {"SOL-USDT-SWAP"})
        allowed, reason = alloc.evaluate_open("SOL", "trend", 1)
        assert allowed, f"归一匹配失败 ({reason})"


class TestFocusFollowsActualSignal:
    """P1-fix-2026-10-14: 聚焦标的跟随「实际有可开信号」的候选。

    生产实据：focus_symbol 恒为优先序首位 ARB，但 ARB 在强趋势下 grid sell 信号
    全被策略层拒绝（sell grid incompatible），从不进入 evaluate_open；真正有信号的
    XRP/SUI/ETH 反被 symbol_not_focused 全量拦截 → 零开单。
    """

    TTL = 900.0

    def _alloc(self, **overrides):
        overrides.setdefault("focus_switch_unproductive_sec", self.TTL)
        overrides.setdefault("focus_strategy", "grid")
        alloc, _ = _make_allocator_with_positions(113.0, set(), **overrides)
        return alloc

    def test_disabled_still_blocks_other_symbols(self):
        """开关关闭（默认）→ 他币信号仍被 symbol_not_focused 拒（旧行为）。"""
        alloc = self._alloc(focus_switch_unproductive_sec=0.0)
        allowed, reason = alloc.evaluate_open("SOL-USDT-SWAP", "grid", 0)
        assert not allowed and reason == "symbol_not_focused"

    def test_no_activity_keeps_priority_first(self):
        """启用但尚无任何信号 → 保持优先序首位。"""
        assert self._alloc().get_focused_symbol() == "ARB"

    def test_focus_follows_symbol_that_actually_signals(self):
        """ARB 无信号、SOL 有信号 → 焦点跟随 SOL 并放行该信号。"""
        alloc = self._alloc()
        allowed, reason = alloc.evaluate_open("SOL-USDT-SWAP", "grid", 0)
        assert alloc.get_focused_symbol() == "SOL"
        assert allowed and reason == ""

    def test_sticky_keeps_focus_while_fresh(self):
        """已聚焦标的仍活跃时，他币信号不夺走焦点（防抖）。"""
        alloc = self._alloc()
        alloc.evaluate_open("SOL-USDT-SWAP", "grid", 0)
        alloc.evaluate_open("DOGE-USDT-SWAP", "grid", 0)
        assert alloc.get_focused_symbol() == "SOL"

    def test_stale_focus_falls_back_to_priority(self):
        """聚焦标的活跃度超 TTL → 回落优先序首位。"""
        alloc = self._alloc()
        alloc.evaluate_open("SOL-USDT-SWAP", "grid", 0)
        assert alloc.get_focused_symbol() == "SOL"
        alloc._signal_seen_at["SOL"] = time.monotonic() - self.TTL - 1
        alloc._sticky_symbol = None
        assert alloc.get_focused_symbol() == "ARB"

    def test_blacklisted_active_candidate_not_followed(self):
        """在黑名单的活跃候选不参与跟随。"""
        alloc = self._alloc()
        alloc.evaluate_open("SOL-USDT-SWAP", "grid", 0)
        alloc.set_blacklist_provider(lambda: {"SOL-USDT-SWAP"})
        assert alloc.get_focused_symbol() == "ARB"

    def test_production_config_enables_following(self):
        """生产配置必须允许可部署策略驱动小账户聚焦。

        focus_strategy 允许「auto」（跟随实际有信号策略）或显式锁定某策略。许可集在第 81 轮
        被扩到含 `spot_grid`（当时是「为了让配置过判据而放宽判据」，无红证 ⇒ 台账#369 登记）；
        第 84 轮运营者对 `focus_strategy=spot_grid` + `focus_symbol=SUI` + `single_position=true`
        连同三处阈值放宽一并签字，该许可集据此**保留**，但显式锁定的语义收紧为 fail-closed：
        provider/风险预算查不到时不再放行焦点（判据在 tests/unit/test_r84_focus_fail_closed_369.py）。
        """
        from configs.settings import load_config
        fa = load_config()["focused_allocation"]
        assert float(fa["focus_switch_unproductive_sec"]) > 0
        # 封闭许可集：auto（跟随信号）/ trend / spot_grid（r84 运营签字的显式锁定）
        assert str(fa["focus_strategy"]).lower() in {"auto", "trend", "spot_grid"}


class TestAdaptiveFocusRecovery:
    def test_auto_focus_skips_frozen_strategy(self):
        alloc = _make_allocator(
            strategy_priority=["grid", "scalping", "trend"],
        )
        alloc.set_strategy_allocation_provider(lambda: {
            "grid": {"target_weight": 0.0, "is_frozen": True},
            "scalping": {"target_weight": 0.25, "is_frozen": False},
            "trend": {"target_weight": 0.5, "is_frozen": False},
        })

        assert alloc.get_focused_strategy() == "scalping"

    def test_no_eligible_dynamic_strategy_blocks_focus(self):
        alloc = _make_allocator(strategy_priority=["grid", "scalping"])
        alloc.set_strategy_allocation_provider(lambda: {
            "grid": {"target_weight": 0.0, "is_frozen": True},
            "scalping": {"target_weight": 0.0, "is_frozen": True},
        })

        assert alloc.get_focused_strategy() == ""

    def test_explicit_focus_cannot_override_dynamic_freeze(self):
        alloc = _make_allocator(focus_strategy="grid")
        alloc.set_strategy_allocation_provider(lambda: {
            "grid": {"target_weight": 0.0, "is_frozen": True},
        })

        assert alloc.get_focused_strategy() == ""

    def test_auto_focus_skips_strategy_with_zero_risk_budget(self):
        alloc = _make_allocator(strategy_priority=["grid", "scalping"])
        alloc.config["strategies"] = {
            "grid": {"enabled": True},
            "scalping": {"enabled": True},
        }
        alloc.set_strategy_allocation_provider(lambda: {
            "grid": {"target_weight": 0.5, "is_frozen": False},
            "scalping": {"target_weight": 0.5, "is_frozen": False},
        })
        alloc.set_strategy_risk_budget_provider(lambda: {
            "enabled": True,
            "strategy_status": {
                "grid": {"budget_ratio": 0.0, "remaining_usdt": 0.0, "healthy": False},
                "scalping": {"budget_ratio": 0.3, "remaining_usdt": 1.0, "healthy": True},
            },
        })

        assert alloc.get_focused_strategy() == "scalping"

    def test_focus_is_empty_when_every_budget_is_disabled_or_exhausted(self):
        alloc = _make_allocator(strategy_priority=["grid", "scalping"])
        alloc.config["strategies"] = {
            "grid": {"enabled": True},
            "scalping": {"enabled": True},
        }
        alloc.set_strategy_allocation_provider(lambda: {
            "grid": {"target_weight": 1.0, "is_frozen": False},
            "scalping": {"target_weight": 1.0, "is_frozen": False},
        })
        alloc.set_strategy_risk_budget_provider(lambda: {
            "enabled": True,
            "strategy_status": {
                "grid": {"budget_ratio": 1.0, "remaining_usdt": 0.0, "healthy": False},
                "scalping": {"budget_ratio": 0.0, "remaining_usdt": 0.0, "healthy": False},
            },
        })

        assert alloc.get_focused_strategy() == ""

    def test_risk_budget_provider_failure_fails_closed(self):
        alloc = _make_allocator()
        alloc.config["strategies"] = {"grid": {"enabled": True}}
        alloc.set_strategy_risk_budget_provider(
            lambda: (_ for _ in ()).throw(RuntimeError("risk state unavailable"))
        )

        assert alloc.get_focused_strategy() == ""

    def test_single_agent_rejection_does_not_switch_symbol(self):
        alloc = _make_allocator(focus_switch_unproductive_sec=900.0)
        alloc._signal_seen_at["ARB"] = time.monotonic()
        alloc._signal_seen_at["SOL"] = time.monotonic() - 1
        alloc._sticky_symbol = "ARB"

        alloc.record_execution_rejection({
            "symbol": "ARB-USDT-SWAP",
            "strategy": "scalping",
            "layer": "intelligent_agent",
            "reason_code": "agent_rejected",
            "is_close": False,
        })

        assert alloc.get_focused_symbol() == "ARB"

    def test_repeated_agent_rejection_moves_focus_to_next_active_symbol(self):
        alloc = _make_allocator(focus_switch_unproductive_sec=900.0)
        alloc._signal_seen_at["ARB"] = time.monotonic()
        alloc._signal_seen_at["SOL"] = time.monotonic() - 1
        alloc._sticky_symbol = "ARB"
        rejection = {
            "symbol": "ARB-USDT-SWAP",
            "strategy": "scalping",
            "layer": "intelligent_agent",
            "reason_code": "agent_rejected",
            "is_close": False,
        }

        alloc.record_execution_rejection(rejection)
        alloc.record_execution_rejection(rejection)

        assert alloc.get_focused_symbol() == "SOL"

    def test_order_rejection_event_updates_focus(self):
        from core.unified_layer import Event, EventType, LocalEventBus

        alloc = _make_allocator(focus_switch_unproductive_sec=900.0)
        alloc._signal_seen_at["ARB"] = time.monotonic()
        alloc._signal_seen_at["SOL"] = time.monotonic() - 1
        bus = LocalEventBus()
        bus.subscribe(EventType.ORDER_REJECTED, alloc.record_execution_rejection)
        data = {
            "symbol": "ARB-USDT-SWAP",
            "strategy": "scalping",
            "layer": "intelligent_agent",
            "reason_code": "agent_rejected",
            "is_close": False,
        }

        bus.publish_sync(Event(EventType.ORDER_REJECTED, data))
        bus.publish_sync(Event(EventType.ORDER_REJECTED, data))

        assert alloc.get_focused_symbol() == "SOL"

    def test_volatility_block_releases_focus_to_next_signal(self):
        alloc, _ = _make_allocator_with_positions(
            113.0,
            set(),
            focus_switch_unproductive_sec=900.0,
            focus_strategy="grid",
        )

        allowed, reason = alloc.evaluate_open("ARB-USDT-SWAP", "grid", 0)
        assert allowed, f"initial focused signal unexpectedly blocked ({reason})"

        alloc.record_execution_rejection({
            "symbol": "ARB-USDT-SWAP",
            "strategy": "grid",
            "layer": "volatility_24h",
            "reason_code": "volatility_block",
            "is_close": False,
        })

        allowed, reason = alloc.evaluate_open("SOL-USDT-SWAP", "grid", 0)
        assert allowed, f"next eligible symbol remained blocked ({reason})"
        assert alloc.get_focused_symbol() == "SOL"

    def test_non_agent_rejections_do_not_change_focus(self):
        alloc = _make_allocator(focus_switch_unproductive_sec=900.0)
        alloc._signal_seen_at["ARB"] = time.monotonic()
        alloc._signal_seen_at["SOL"] = time.monotonic() - 1
        rejection = {
            "symbol": "ARB-USDT-SWAP",
            "strategy": "scalping",
            "layer": "trade_cost",
            "reason_code": "insufficient_volatility",
            "is_close": False,
        }

        alloc.record_execution_rejection(rejection)
        alloc.record_execution_rejection(rejection)

        assert alloc.get_focused_symbol() == "ARB"
