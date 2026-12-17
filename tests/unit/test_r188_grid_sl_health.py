"""r188 C：Grid 内部止损状态同步（假 degraded）红测/回归。

背景（r183 12-17 17:56:16 XRP/SUI degraded → 17:58:16 自愈）：
`strategies/grid_strategy/_coin_health.py:555` 旧判据 `symbol not in self._stop_loss_orders`
只看永不填充的本地字典（`_add_stop_loss_order` 全仓零调用点）；真实保护单由执行器
ConditionalOrderManager（COM）管理（交易所条件单 + 本地 active_orders + r187 在途登记）。
本文件验收：
1. 共享保护真相（纯函数/新模块 `_sl_health_truth.py`）：本地 active ∪ COM.has_active_stop_loss（按持仓方向）；
2. 有保护 → 不告警不 degraded；真无保护 → 仍告警 degraded；
3. provider 缺失/无方法/抛异常 → fail-safe 保守告警 + 留痕（不静默放行、不误清零）；
4. `_check_coin_health` 与 `get_coin_health_report` 端到端（有 COM SL 不再假 degraded / 报告不误报）；
5. 事件循环不阻塞门禁：健康检查路径不得直接调用 okx_client REST（ticker 仅在本地 SL 时走既有路径）/不得新增同步 REST；
6. 源码门禁：旧 `symbol not in self._stop_loss_orders` 假判据已移除、新钩子接线在位。
"""
import asyncio
import inspect
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SYM = "XRP-USDT-SWAP"


# ════════════════════════════════════════════════════════════════════════
# 辅助
# ════════════════════════════════════════════════════════════════════════

def _grid(side="buy", filled=True, price=0.75, layer=0, qty=10.0):
    return {"price": price, "side": side, "filled": filled, "layer": layer,
            "quantity": qty, "density_factor": 1.0, "adjusted_spacing": 0.01}


class _Com:
    """COM 替身：按 (symbol, pos_side) 记录保护集合。"""

    def __init__(self, protected=(), raises=None):
        self.protected = set(protected)
        self.raises = raises
        self.calls = []

    def has_active_stop_loss(self, symbol, side):
        self.calls.append((symbol, side))
        if self.raises:
            raise self.raises
        return (symbol, side) in self.protected


def _make_grid(com=None, grids=None, position_side=None, local_sl=None, **overrides):
    from strategies.grid_strategy import GridStrategy
    s = object.__new__(GridStrategy)
    s._grids = {SYM: list(grids if grids is not None else [_grid("buy", True)])}
    s._stop_loss_orders = dict(local_sl or {})
    s._position_side = {SYM: position_side} if position_side is not None else {}
    s._trend_mode = {}
    s._grid_pending_at = {}
    s._trailing_state = {}
    s._position_entry_time = {}
    s._martingale_state = {}
    s._grid_retry_count = {}
    s._grid_rollback_cooldown = {}
    s._pending_orders = {}
    s._all_symbols = [SYM]
    s._coin_health = {}
    s._coin_paused = {}
    s._coin_lifecycle = {}
    s._coin_max_lifecycle_events = 200
    s._coin_health_degraded_score = 0.6
    s._coin_auto_pause_on_error = True
    s._coin_health_max_errors = 3
    s._coin_health_check_interval = 60
    s._conditional_order_manager = com
    s.okx_client = SimpleNamespace()
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


# ════════════════════════════════════════════════════════════════════════
# 1. 纯函数 / 新模块：保护真相
# ════════════════════════════════════════════════════════════════════════

class TestSlHealthTruth:
    def test_com_active_sl_protects_filled_long_grid(self):
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection
        com = _Com(protected={(SYM, "long")})
        r = evaluate_grid_sl_protection(SYM, [_grid("buy", True)], {}, com, "buy")
        assert r["protected"] is True
        assert r["source"] == "conditional_manager"
        assert r["sides"] == ["long"]
        assert com.calls == [(SYM, "long")]

    def test_sell_grid_maps_to_short_side(self):
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection
        com = _Com(protected={(SYM, "short")})
        r = evaluate_grid_sl_protection(SYM, [_grid("sell", True)], {}, com, "sell")
        assert r["protected"] is True and r["source"] == "conditional_manager"
        assert r["sides"] == ["short"]

    def test_direction_mismatch_is_not_protected(self):
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection
        com = _Com(protected={(SYM, "short")})  # 多单只有空方向 SL → 不算保护
        r = evaluate_grid_sl_protection(SYM, [_grid("buy", True)], {}, com, "buy")
        assert r["protected"] is False
        assert r["source"] == "missing_stop_loss"
        assert r["missing_sides"] == ["long"]

    def test_local_active_sl_protects_without_com(self):
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection
        local = {SYM: {"status": "active", "price": 0.70, "direction": "long"}}
        r = evaluate_grid_sl_protection(SYM, [_grid("buy", True)], local, None, "buy")
        assert r["protected"] is True and r["source"] == "local_active"

    def test_cancelled_local_sl_does_not_protect(self):
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection
        local = {SYM: {"status": "cancelled", "price": 0.70, "direction": "long"}}
        r = evaluate_grid_sl_protection(SYM, [_grid("buy", True)], local, None, "buy")
        assert r["protected"] is False and r["source"] == "provider_unavailable"

    def test_no_position_no_warning(self):
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection, grid_sl_missing_warning
        grids = [_grid("buy", False), _grid("sell", "pending")]
        r = evaluate_grid_sl_protection(SYM, grids, {}, _Com(), "buy")
        assert r["protected"] is True and r["source"] == "no_position"
        assert r["sides"] == []
        assert grid_sl_missing_warning(SYM, grids, {}, _Com(), "buy") is None

    def test_true_missing_sl_reports_warning(self):
        from strategies.grid_strategy._sl_health_truth import grid_sl_missing_warning
        w = grid_sl_missing_warning(SYM, [_grid("buy", True)], {}, _Com(), "buy")
        assert w == "Active positions without stop loss order"

    def test_provider_none_is_fail_safe_warning(self):
        from loguru import logger
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection, grid_sl_missing_warning
        r = evaluate_grid_sl_protection(SYM, [_grid("buy", True)], {}, None, "buy")
        assert r["protected"] is False and r["source"] == "provider_unavailable"
        records = []
        hid = logger.add(lambda m: records.append(str(m)), level="WARNING")
        try:
            w = grid_sl_missing_warning(SYM, [_grid("buy", True)], {}, None, "buy")
        finally:
            logger.remove(hid)
        assert w == "Active positions without stop loss order"
        assert any("r188" in rec and "provider_unavailable" in rec for rec in records)

    def test_provider_without_method_is_fail_safe_warning(self):
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection
        r = evaluate_grid_sl_protection(SYM, [_grid("buy", True)], {}, SimpleNamespace(), "buy")
        assert r["protected"] is False and r["source"] == "provider_unavailable"

    def test_provider_exception_is_fail_safe_warning(self):
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection, grid_sl_missing_warning
        com = _Com(raises=RuntimeError("boom"))
        r = evaluate_grid_sl_protection(SYM, [_grid("buy", True)], {}, com, "buy")
        assert r["protected"] is False and r["source"] == "provider_error"
        assert "boom" in r["detail"]
        assert grid_sl_missing_warning(SYM, [_grid("buy", True)], {}, com, "buy") == \
            "Active positions without stop loss order"

    def test_multiple_filled_sides_require_all_protected(self):
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection
        grids = [_grid("buy", True), _grid("sell", True)]
        com = _Com(protected={(SYM, "long")})  # 只保护 long，short 缺失 → 仍告警
        r = evaluate_grid_sl_protection(SYM, grids, {}, com, "buy")
        assert set(r["sides"]) == {"long", "short"}
        assert r["protected"] is False and r["missing_sides"] == ["short"]

    def test_unknown_side_with_position_is_conservative(self):
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection
        grids = [{"price": 0.75, "filled": True, "layer": 0, "quantity": 1.0}]  # 缺 side
        com = _Com(protected={(SYM, "long"), (SYM, "short")})
        r = evaluate_grid_sl_protection(SYM, grids, {}, com, None)
        assert r["protected"] is False and r["source"] == "side_unknown"
        assert com.calls == []  # 不盲目两端放行

    def test_position_side_fallback_when_filled_grid_lacks_side(self):
        from strategies.grid_strategy._sl_health_truth import evaluate_grid_sl_protection
        grids = [{"price": 0.75, "filled": True, "layer": 0, "quantity": 1.0}]
        com = _Com(protected={(SYM, "short")})
        r = evaluate_grid_sl_protection(SYM, grids, {}, com, "sell")
        assert r["protected"] is True and r["sides"] == ["short"]


# ════════════════════════════════════════════════════════════════════════
# 2. 端到端：_check_coin_health / get_coin_health_report
# ════════════════════════════════════════════════════════════════════════

class TestGridCoinHealthEndToEnd:
    def test_filled_grid_with_com_sl_is_healthy_not_degraded(self):
        com = _Com(protected={(SYM, "long")})
        s = _make_grid(com=com)
        asyncio.run(s._check_coin_health(SYM))
        h = s._coin_health[SYM]
        assert h["status"] == "healthy"
        assert "Active positions without stop loss order" not in h["warnings"]
        assert com.calls == [(SYM, "long")]

    def test_filled_grid_without_any_sl_is_degraded(self):
        s = _make_grid(com=_Com())  # COM 在但无任何保护
        asyncio.run(s._check_coin_health(SYM))
        h = s._coin_health[SYM]
        assert h["status"] == "degraded"
        assert "Active positions without stop loss order" in h["warnings"]

    def test_filled_grid_provider_missing_stays_degraded(self):
        s = _make_grid(com=None)
        asyncio.run(s._check_coin_health(SYM))
        h = s._coin_health[SYM]
        assert h["status"] == "degraded"
        assert "Active positions without stop loss order" in h["warnings"]

    def test_provider_error_keeps_conservative_degraded(self):
        s = _make_grid(com=_Com(raises=TimeoutError("provider down")))
        asyncio.run(s._check_coin_health(SYM))
        h = s._coin_health[SYM]
        assert h["status"] == "degraded"
        assert "Active positions without stop loss order" in h["warnings"]

    def test_com_move_stop_counts_as_protection(self):
        class _MoveCom:
            def has_active_stop_loss(self, symbol, side):
                return symbol == SYM and side == "short"
        s = _make_grid(com=_MoveCom(), grids=[_grid("sell", True)], position_side="sell")
        asyncio.run(s._check_coin_health(SYM))
        assert s._coin_health[SYM]["status"] == "healthy"

    def test_health_report_recommendation_not_false_positive(self):
        com = _Com(protected={(SYM, "long")})
        s = _make_grid(com=com)
        asyncio.run(s._check_coin_health(SYM))
        rep = s.get_coin_health_report(SYM)
        joined = " ".join(rep["recommendations"])
        assert "Active positions without stop loss: risk exposure" not in joined
        assert rep["status"] == "healthy"

    def test_health_report_true_missing_still_recommends(self):
        s = _make_grid(com=_Com())
        asyncio.run(s._check_coin_health(SYM))
        rep = s.get_coin_health_report(SYM)
        assert "Active positions without stop loss: risk exposure" in " ".join(rep["recommendations"])


# ════════════════════════════════════════════════════════════════════════
# 3. 事件循环不阻塞 & 源码门禁
# ════════════════════════════════════════════════════════════════════════

class TestR188SourceGates:
    def test_health_path_makes_no_sync_rest_calls(self):
        """有 COM 保护时健康检查不得触发 ticker/REST（okx_client 无方法也不应被调用）。"""
        com = _Com(protected={(SYM, "long")})
        s = _make_grid(com=com)
        # okx_client 为空对象：若代码误走 ticker 会 AttributeError → health=error
        asyncio.run(s._check_coin_health(SYM))
        assert s._coin_health[SYM]["status"] == "healthy"

    def test_old_false_predicate_removed_and_hook_wired(self):
        src = (ROOT / "strategies/grid_strategy/_coin_health.py").read_text(encoding="utf-8")
        assert "symbol not in self._stop_loss_orders" not in src
        assert "grid_sl_missing_warning" in src

    def test_new_truth_module_is_read_only_no_rest_no_io(self):
        src = (ROOT / "strategies/grid_strategy/_sl_health_truth.py").read_text(encoding="utf-8")
        for forbidden in ("requests.", "httpx", "urlopen", "aiohttp", "open(", "place_order", "cancel_"):
            assert forbidden not in src, forbidden
        assert "has_active_stop_loss" in src

    def test_coin_health_file_growth_limited_to_import(self):
        lines = (ROOT / "strategies/grid_strategy/_coin_health.py").read_text(encoding="utf-8").splitlines()
        assert len(lines) <= 628, len(lines)  # 原 627 行，仅允许 +1 行新模块 import

    def test_check_coin_health_function_did_not_grow(self):
        from strategies.grid_strategy import GridStrategy
        n = len(inspect.getsource(GridStrategy._check_coin_health).splitlines())
        assert n <= 117, n  # 原 498-614 ≈ 117 行
