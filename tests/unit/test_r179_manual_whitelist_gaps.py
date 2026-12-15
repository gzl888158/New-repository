# -*- coding: utf-8 -*-
"""r179 P1 手动白名单盲区补强 — 红绿测试（P1-a~e 按批追加）。

方案：`docs/ops/_r179_manual_whitelist_plan.md` §三 / §五 / §六。
每项红证先于实现（对应 `docs/ops/_r179_p1*_red.out`），随后修码并跑定向绿。
全部用例只读、不触网、只写 tmp_path（stub 文件），绝不写实盘 data/ 目录。
"""
import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from loguru import logger


@pytest.fixture(autouse=True)
def _clean_manual_override_scope():
    """隔离进程级豁免集合与限频表，避免用例互相污染。"""
    from kernel.manual_override_scope import _notice_ts, set_protected_symbols
    set_protected_symbols(set())
    _notice_ts.clear()
    yield
    set_protected_symbols(set())
    _notice_ts.clear()


def _capture_critical():
    """返回 (records, sink_id)；用后须 logger.remove(sink_id)。"""
    records = []
    sink_id = logger.add(lambda m: records.append(str(m)), level="CRITICAL")
    return records, sink_id


def _capture_warning():
    records = []
    sink_id = logger.add(lambda m: records.append(str(m)), level="WARNING")
    return records, sink_id


def _capture_info():
    records = []
    sink_id = logger.add(lambda m: records.append(str(m)), level="INFO")
    return records, sink_id


# ═══════════════════════════════════════════════════════════════
# P1-a liveness 首轮即查（先 observe 再 sleep）
# ═══════════════════════════════════════════════════════════════

def _liveness_row(inst_id, pos="1"):
    return {"instId": inst_id, "pos": pos, "posSide": "net", "instType": "SWAP"}


class _LivenessClient:
    def __init__(self, positions):
        self.positions = positions
        self.calls = 0

    def get_positions_checked(self):
        self.calls += 1
        return list(self.positions)


class _LivenessHost:
    def __init__(self, positions, symbols, interval_sec=60):
        self.okx_client = _LivenessClient(positions)
        self.config = {
            "risk_monitor": {
                "manual_override_liveness": {
                    "enabled": True,
                    "interval_sec": interval_sec,
                    "min_absent_hits": 2,
                }
            }
        }
        self._symbols = set(symbols)
        self.sync_calls = 0

    def _manual_override_symbols(self):
        return set(self._symbols)

    def _sync_manual_override_to_risk_gate(self):
        self.sync_calls += 1


class TestP1aLivenessObservesFirst:
    async def test_liveness_observes_on_start_before_first_sleep(self):
        """interval=0.2s，启动后 0.1s 断言 observe 已发生（旧实现对先 sleep ⇒ 0 次 → 红）。"""
        from orchestration.scheduler._override_liveness import liveness_loop

        host = _LivenessHost([_liveness_row("SOL-USDT-SWAP")], {"SOL-USDT-SWAP"})
        task = asyncio.create_task(liveness_loop(host, interval=0.2))
        try:
            await asyncio.sleep(0.1)
            calls_at_100ms = host.okx_client.calls
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        assert calls_at_100ms >= 1, (
            f"启动 0.1s 内未 observe（sleep-first 回归）：calls={calls_at_100ms}"
        )

    async def test_liveness_loop_calls_observe_before_sleep(self, monkeypatch):
        """确定性顺序断言：循环首次挂起必须是 observe 之后的 sleep。"""
        import orchestration.scheduler._override_liveness as liveness_mod

        host = _LivenessHost([_liveness_row("SOL-USDT-SWAP")], {"SOL-USDT-SWAP"})
        seen = []

        async def _fake_sleep(delay, *a, **k):
            seen.append((delay, host.okx_client.calls))
            raise asyncio.CancelledError

        monkeypatch.setattr(liveness_mod.asyncio, "sleep", _fake_sleep)
        with pytest.raises(asyncio.CancelledError):
            await liveness_mod.liveness_loop(host, interval=0.2)
        assert seen == [(0.2, 1)], f"首次 sleep 前必须已 observe 过一轮：{seen}"


# ═══════════════════════════════════════════════════════════════
# P1-b 所有权冲突巡检（只告警，不自动择边）
# ═══════════════════════════════════════════════════════════════

def _xrp_position_state():
    return {
        "positions": {
            "XRP-USDT-SWAP:short": {
                "symbol": "XRP-USDT-SWAP", "side": "short", "quantity": 0.11,
                "avg_cost": 0.7849, "mark_price": 0.7474,
                "strategy_name": "grid", "status": "active",
            }
        },
        "timestamp": "2026-12-15T09:00:00",
    }


def _manual_protection_host(tmp_path, state=None, whitelist=None, okx_client=None):
    from orchestration.scheduler._manual_protection import ManualProtectionMixin

    class _Host(ManualProtectionMixin):
        pass

    host = _Host()
    host.order_executor = SimpleNamespace(
        _manual_override_positions=dict(
            whitelist if whitelist is not None else {
                "XRP-USDT-SWAP:short": {
                    "symbol": "XRP-USDT-SWAP", "side": "short", "qty": -0.07,
                    "strategy": "manual_override",
                }
            }
        )
    )
    if state is not None:
        p = tmp_path / "position_state.json"
        p.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        host._position_state_path = str(p)
    else:
        host._position_state_path = str(tmp_path / "missing_position_state.json")
    host._manual_protection_status_file = str(tmp_path / "manual_protection_status.json")
    host.alert_manager = None
    if okx_client is not None:
        host.okx_client = okx_client
    return host


class TestP1bOwnershipConflicts:
    def test_ownership_conflicts_pure_function(self):
        from kernel.manual_override_conflicts import ownership_conflicts

        rows = {
            "XRP-USDT-SWAP:short": {
                "symbol": "XRP-USDT-SWAP", "side": "short", "quantity": 0.11,
                "strategy_name": "grid", "status": "active",
            },
            "SOL-USDT-SWAP:long": {
                "symbol": "SOL-USDT-SWAP", "side": "long", "quantity": 1.0,
                "strategy_name": "trend", "status": "open",
            },
            "SUI-USDT-SWAP:long": {
                "symbol": "SUI-USDT-SWAP", "side": "long", "quantity": 0.0,
                "strategy_name": "grid", "status": "closed",
            },
            "ETH-USDT-SWAP:short": {
                "symbol": "ETH-USDT-SWAP", "side": "short", "quantity": 1.0,
                "strategy_name": "", "status": "active",
            },
        }
        keys = ["XRP-USDT-SWAP:short", "SOL-USDT-SWAP:long",
                "SUI-USDT-SWAP:long", "ETH-USDT-SWAP:short"]
        assert ownership_conflicts(keys, rows) == [
            "SOL-USDT-SWAP:long", "XRP-USDT-SWAP:short"]
        assert ownership_conflicts([], rows) == []
        assert ownership_conflicts(keys, None) == []
        assert ownership_conflicts(keys, []) == []

    async def test_conflict_alert(self, tmp_path, monkeypatch):
        """stub 文件：XRP 冲突键首轮即报出；同键集 600s 内不重发，过窗/变键集再报。"""
        import orchestration.scheduler._manual_protection as mp_mod
        from kernel.manual_override_scope import set_protected_symbols

        clock = {"t": 1000.0}
        monkeypatch.setattr(mp_mod, "_monotonic", lambda: clock["t"])
        set_protected_symbols({"XRP-USDT-SWAP"})
        host = _manual_protection_host(tmp_path, state=_xrp_position_state())
        records, sink = _capture_critical()
        try:
            await host._manual_protection_tick()
            hits = [m for m in records if "MANUAL_OVERRIDE_OWNERSHIP_CONFLICT" in m]
            assert len(hits) == 1, f"首轮应报出冲突键一次：{records}"
            assert "XRP-USDT-SWAP:short" in hits[0]
            status = json.loads(open(
                host._manual_protection_status_file, encoding="utf-8").read())
            assert status["ownership_conflicts"] == ["XRP-USDT-SWAP:short"]
            assert status["ownership_check_ok"] is True
            assert status["manual_protection"] == {
                "protected_symbols": ["XRP-USDT-SWAP"], "count": 1}
            assert status["writer"]["pid"]

            await host._manual_protection_tick()
            hits = [m for m in records if "MANUAL_OVERRIDE_OWNERSHIP_CONFLICT" in m]
            assert len(hits) == 1, "同键集 600s 内不得重发"

            clock["t"] += 601.0
            await host._manual_protection_tick()
            hits = [m for m in records if "MANUAL_OVERRIDE_OWNERSHIP_CONFLICT" in m]
            assert len(hits) == 2, "限频窗口过后应再次告警"
        finally:
            logger.remove(sink)

    async def test_missing_position_state_is_fail_safe(self, tmp_path):
        host = _manual_protection_host(tmp_path, state=None)
        records, sink = _capture_critical()
        try:
            await host._manual_protection_tick()
        finally:
            logger.remove(sink)
        assert not [m for m in records if "MANUAL_OVERRIDE_OWNERSHIP_CONFLICT" in m]


# ═══════════════════════════════════════════════════════════════
# P1-c 裸口覆盖巡检（只读，绝不补挂/平仓）
# ═══════════════════════════════════════════════════════════════

def _xrp_pos(pos="-0.11", pos_side="short"):
    return {
        "instId": "XRP-USDT-SWAP", "pos": pos, "posSide": pos_side,
        "avgPx": "0.7849", "markPx": "0.7465", "liqPx": "1.17188",
        "instType": "SWAP",
    }


def _cond_sl(sz, px, pos_side="short", side="buy", inst_id="XRP-USDT-SWAP"):
    return {
        "instId": inst_id, "algoId": f"sl-{sz}-{px}", "ordType": "conditional",
        "posSide": pos_side, "side": side, "sz": str(sz),
        "slTriggerPx": str(px), "tpTriggerPx": "", "state": "live",
    }


def _move_stop(sz, pos_side="short", side="buy", inst_id="XRP-USDT-SWAP"):
    return {
        "instId": inst_id, "algoId": f"ms-{sz}", "ordType": "move_order_stop",
        "posSide": pos_side, "side": side, "sz": str(sz),
        "callbackRatio": "0.01", "slTriggerPx": "", "triggerPx": "0.80", "state": "live",
    }


class _CoverageClient:
    def __init__(self, positions, cond, move=None):
        self.positions = positions
        self.cond = cond
        self.move = move if move is not None else []
        self.fail_move = False
        self.fail_cond = False

    def get_positions_checked(self):
        return list(self.positions)

    async def get_algo_orders_async(self, symbol=None, ord_type="conditional"):
        if ord_type == "move_order_stop":
            return None if self.fail_move else list(self.move)
        return None if self.fail_cond else list(self.cond)


class TestP1cCoverageGaps:
    def test_coverage_gaps_pure_function(self):
        """0.13 仓 / 0.08 SL ⇒ sl_cov=0.08, uncovered=0.05；他币与他向不计。"""
        from kernel.manual_coverage import coverage_gaps
        from kernel.manual_override_scope import set_protected_symbols

        set_protected_symbols({"XRP-USDT-SWAP"})
        positions = [
            _xrp_pos("-0.13", "short"),
            {"instId": "SUI-USDT-SWAP", "pos": "-1", "posSide": "short",
             "markPx": "0.5", "liqPx": "1", "avgPx": "0.6"},
        ]
        algos = [
            _cond_sl(0.07, 0.7938),
            _cond_sl(0.01, 0.7953),
            _cond_sl(0.5, 0.70, pos_side="long", side="sell"),   # 反向：不计
            _cond_sl(0.5, 0.70, inst_id="SUI-USDT-SWAP"),        # 非保护币：不计
            {"instId": "XRP-USDT-SWAP", "ordType": "conditional", "posSide": "short",
             "side": "buy", "sz": "0.5", "tpTriggerPx": "0.70", "slTriggerPx": ""},
        ]
        gaps = coverage_gaps(positions, algos)
        assert len(gaps) == 1
        g = gaps[0]
        assert g["symbol"] == "XRP-USDT-SWAP" and g["side"] == "short"
        assert g["pos_sz"] == pytest.approx(0.13)
        assert g["sl_cov"] == pytest.approx(0.08)
        assert g["uncovered"] == pytest.approx(0.05)
        assert g["mark_px"] == pytest.approx(0.7465)
        assert g["liq_px"] == pytest.approx(1.17188)
        assert g["avg_px"] == pytest.approx(0.7849)
        # 无保护 symbol ⇒ 空；覆盖满 ⇒ 空；None 实参容错
        set_protected_symbols(set())
        assert coverage_gaps(positions, algos) == []
        set_protected_symbols({"XRP-USDT-SWAP"})
        assert coverage_gaps(positions[:1], [_cond_sl(0.13, 0.79)]) == []
        assert coverage_gaps(None, algos) == []
        assert len(coverage_gaps(positions[:1], None)) == 1

    def test_move_stop_counts_and_side_fallback(self):
        """move_stop 计入覆盖；同向判定按 posSide 优先、side 兜底、两者皆缺宽计。"""
        from kernel.manual_coverage import coverage_gaps
        from kernel.manual_override_scope import set_protected_symbols

        set_protected_symbols({"XRP-USDT-SWAP"})
        pos = [_xrp_pos("-0.11", "short")]
        wrong_pos_side = _cond_sl(0.11, 0.80, pos_side="long", side="buy")
        wrong_side = _cond_sl(0.11, 0.80, pos_side="", side="sell")
        gaps = coverage_gaps(pos, [wrong_pos_side, wrong_side])
        assert len(gaps) == 1 and gaps[0]["uncovered"] == pytest.approx(0.11)

        assert coverage_gaps(pos, [_move_stop(0.11)]) == []
        alias = dict(_move_stop(0.11)); alias["ordType"] = "move_stop"
        assert coverage_gaps(pos, [alias]) == []  # 旧别名兼容
        ms_net = _move_stop(0.06, pos_side="", side="buy")
        g = coverage_gaps(pos, [ms_net])
        assert len(g) == 1 and g[0]["sl_cov"] == pytest.approx(0.06)
        assert g[0]["uncovered"] == pytest.approx(0.05)
        legacy = {"instId": "XRP-USDT-SWAP", "ordType": "conditional",
                  "sz": "0.04", "slTriggerPx": "0.80", "side": "", "posSide": ""}
        g = coverage_gaps(pos, [legacy])
        assert len(g) == 1 and g[0]["sl_cov"] == pytest.approx(0.04)

    async def test_uncovered_position_alerts_after_sustain(self, tmp_path, monkeypatch):
        """stub 0.13 仓 / 0.08 SL：前 4 轮不报，第 5 轮 CRITICAL；1800s 限频。"""
        import orchestration.scheduler._manual_protection as mp_mod
        from kernel.manual_override_scope import set_protected_symbols

        clock = {"t": 1000.0}
        monkeypatch.setattr(mp_mod, "_monotonic", lambda: clock["t"])
        set_protected_symbols({"XRP-USDT-SWAP"})
        client = _CoverageClient(
            [_xrp_pos("-0.13", "short")],
            [_cond_sl(0.07, 0.7938), _cond_sl(0.01, 0.7953)],
        )
        host = _manual_protection_host(tmp_path, state=None, okx_client=client)
        records, sink = _capture_critical()
        try:
            for i in range(4):
                await host._manual_protection_tick()
                hits = [m for m in records if "MANUAL_POSITION_UNCOVERED" in m]
                assert hits == [], f"第 {i + 1} 轮不应告警（需连续 5 轮）：{hits}"
            status = json.loads(open(
                host._manual_protection_status_file, encoding="utf-8").read())
            assert status["coverage_check_ok"] is True
            assert len(status["coverage_gaps"]) == 1
            assert status["coverage_gaps"][0]["uncovered"] == pytest.approx(0.05)

            await host._manual_protection_tick()  # 第 5 轮
            hits = [m for m in records if "MANUAL_POSITION_UNCOVERED" in m]
            assert len(hits) == 1, f"第 5 轮应告警一次：{records}"
            msg = hits[0]
            assert "XRP-USDT-SWAP" in msg
            assert "pos=0.13" in msg and "sl_cov=0.08" in msg
            assert "uncovered=0.05" in msg
            assert "mark=0.7465" in msg and "liqPx=1.17188" in msg

            await host._manual_protection_tick()  # 第 6 轮：1800s 内不重发
            hits = [m for m in records if "MANUAL_POSITION_UNCOVERED" in m]
            assert len(hits) == 1, "同 symbol 1800s 内不得重发"

            clock["t"] += 1801.0
            await host._manual_protection_tick()  # 第 7 轮：过窗再报
            hits = [m for m in records if "MANUAL_POSITION_UNCOVERED" in m]
            assert len(hits) == 2, "1800s 限频窗过后应再次告警"
        finally:
            logger.remove(sink)

    async def test_covered_position_never_alerts(self, tmp_path, monkeypatch):
        import orchestration.scheduler._manual_protection as mp_mod
        from kernel.manual_override_scope import set_protected_symbols

        clock = {"t": 5000.0}
        monkeypatch.setattr(mp_mod, "_monotonic", lambda: clock["t"])
        set_protected_symbols({"XRP-USDT-SWAP"})
        client = _CoverageClient(
            [_xrp_pos("-0.11", "short")],
            [_cond_sl(0.07, 0.7938), _cond_sl(0.04, 0.7953)],
        )
        host = _manual_protection_host(tmp_path, state=None, okx_client=client)
        records, sink = _capture_critical()
        try:
            for _ in range(6):
                clock["t"] += 61.0
                await host._manual_protection_tick()
            hits = [m for m in records if "MANUAL_POSITION_UNCOVERED" in m]
            assert hits == [], f"全覆盖仓不得告警：{hits}"
            status = json.loads(open(
                host._manual_protection_status_file, encoding="utf-8").read())
            assert status["coverage_check_ok"] is True
            assert status["coverage_gaps"] == []
        finally:
            logger.remove(sink)

    async def test_coverage_query_failure_is_fail_safe(self, tmp_path, monkeypatch):
        """任一查询 None ⇒ 当轮不推进/不告警（4 轮成功＋1 轮失败＋1 轮成功 ⇒ 第 5 可判轮才报）。"""
        import orchestration.scheduler._manual_protection as mp_mod
        from kernel.manual_override_scope import set_protected_symbols

        clock = {"t": 2000.0}
        monkeypatch.setattr(mp_mod, "_monotonic", lambda: clock["t"])
        set_protected_symbols({"XRP-USDT-SWAP"})
        client = _CoverageClient(
            [_xrp_pos("-0.13", "short")],
            [_cond_sl(0.07, 0.7938), _cond_sl(0.01, 0.7953)],
        )
        host = _manual_protection_host(tmp_path, state=None, okx_client=client)
        records, sink = _capture_critical()
        try:
            for _ in range(4):
                await host._manual_protection_tick()
            client.fail_move = True  # move_stop 查询失败 ⇒ 不可判
            await host._manual_protection_tick()
            hits = [m for m in records if "MANUAL_POSITION_UNCOVERED" in m]
            assert hits == [], "查询失败轮不得告警"
            status = json.loads(open(
                host._manual_protection_status_file, encoding="utf-8").read())
            assert status["coverage_check_ok"] is False
            client.fail_move = False
            await host._manual_protection_tick()  # 第 5 个可判轮
            hits = [m for m in records if "MANUAL_POSITION_UNCOVERED" in m]
            assert len(hits) == 1, "恢复后累计第 5 个可判轮应告警"
        finally:
            logger.remove(sink)

    def test_p1c_readonly_no_trade_tokens(self):
        """只读铁律机检：新模块（含注释/docstring）不得出现任何交易写令牌。"""
        from pathlib import Path

        repo = Path(__file__).resolve().parents[2]
        files = [
            repo / "kernel" / "manual_coverage.py",
            repo / "orchestration" / "scheduler" / "_manual_protection.py",
        ]
        forbidden = ("place_order", "place_reduce_market", "close_position",
                     "place_stop_loss", "cancel_")
        for path in files:
            assert path.exists(), f"缺少新模块：{path}"
            src = path.read_text(encoding="utf-8")
            for token in forbidden:
                assert token not in src, f"{path.name} 含交易写令牌 {token!r}（违反只读铁律）"


# ═══════════════════════════════════════════════════════════════
# P1-d auto_close 归属复核（白名单仓绝不被自动平仓）
# ═══════════════════════════════════════════════════════════════

class _OrphanHost:
    """复用 ReconciliationMixin 的最小宿主（不触网、不写实盘）。"""

    def __init__(self, auto_close=True, whitelist=None):
        from execution.order_executor._reconciliation import ReconciliationMixin

        self._base = ReconciliationMixin
        self.config = {"execution": {"orphan_position_auto_close": auto_close}}
        self.okx_client = SimpleNamespace(
            close_position=Mock(return_value={"success": True}))
        self.sqlite_storage = Mock()
        self._alert_manager = None
        self._manual_override_positions = dict(whitelist or {})
        self._manual_override_file = ""

    def __getattr__(self, name):
        # 把 mixin 方法绑定到本宿主
        attr = getattr(self._base, name)
        return attr.__get__(self, type(self))


class TestP1dAutoCloseGuard:
    async def test_auto_close_never_closes_protected_symbol(self, tmp_path):
        """auto_close=true + 白名单 symbol（发布集合优先）⇒ close_position 0 次，且不自动新增登记。"""
        from kernel.manual_override_scope import set_protected_symbols

        set_protected_symbols({"XRP-USDT-SWAP"})
        host = _OrphanHost(auto_close=True)
        host._manual_override_file = str(tmp_path / "manual_override_positions.json")
        pos = SimpleNamespace(symbol="XRP-USDT-SWAP", side="short", quantity=-0.11)
        records, sink = _capture_warning()
        try:
            await host._handle_orphan_positions([pos])
        finally:
            logger.remove(sink)
        assert host.okx_client.close_position.call_count == 0, (
            "受保护 symbol 被 auto_close 自动平仓（违反 never_touch）")
        skipped = [m for m in records if "[guard-disposition]" in m
                   and "框架外持仓自动平仓" in m and "XRP-USDT-SWAP" in m]
        assert len(skipped) >= 1, f"跳过必须留 guard-disposition 回执：{records}"
        assert host._manual_override_positions == {}, "受保护仓不应被自动登记进豁免表"
        # 检测事件仍照常落库（orphan 风险提示保留），只有自动平仓动作被守卫拦下
        assert host.sqlite_storage.save_risk_event.call_count == 1

    async def test_auto_close_still_closes_unprotected_orphan(self):
        """未受保护的框架外持仓：auto_close=true 行为不变（仍调用 close_position）。"""
        from kernel.manual_override_scope import set_protected_symbols

        set_protected_symbols(set())
        host = _OrphanHost(auto_close=True)
        pos = SimpleNamespace(symbol="SOL-USDT-SWAP", side="short", quantity=-5.0)
        await host._handle_orphan_positions([pos])
        host.okx_client.close_position.assert_called_once_with("SOL-USDT-SWAP", "short")
        assert host.sqlite_storage.save_risk_event.call_count == 1

    def test_load_manual_override_warns_when_auto_close_true(self, tmp_path):
        """orphan_position_auto_close=true 时加载白名单须打 WARNING 说明风险语义。"""
        path = tmp_path / "manual_override_positions.json"
        path.write_text(json.dumps({
            "XRP-USDT-SWAP:short": {
                "symbol": "XRP-USDT-SWAP", "side": "short", "qty": -0.07,
                "strategy": "manual_override"},
        }), encoding="utf-8")
        host = _OrphanHost(auto_close=True)
        host._manual_override_file = str(path)
        records, sink = _capture_warning()
        try:
            host._load_manual_override_positions()
        finally:
            logger.remove(sink)
        hits = [m for m in records if "orphan_position_auto_close" in m]
        assert len(hits) == 1, f"auto_close=true 须打一条风险语义 WARNING：{records}"
        assert "XRP-USDT-SWAP:short" in host._manual_override_positions

    def test_load_manual_override_silent_when_auto_close_false(self, tmp_path):
        path = tmp_path / "manual_override_positions.json"
        path.write_text("{}", encoding="utf-8")
        host = _OrphanHost(auto_close=False)
        host._manual_override_file = str(path)
        records, sink = _capture_warning()
        try:
            host._load_manual_override_positions()
        finally:
            logger.remove(sink)
        assert not [m for m in records if "orphan_position_auto_close" in m]


# ═══════════════════════════════════════════════════════════════
# P1-e 可见性收口（risk_status.manual_protection）
# ═══════════════════════════════════════════════════════════════

def test_risk_status_includes_manual_protection(tmp_path, monkeypatch):
    """_export_risk_status 落盘的 risk_status.json 含 manual_protection（列表与计数同源）。"""
    from kernel.manual_override_scope import set_protected_symbols
    from risk.global_risk import GlobalRiskControl

    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)
    set_protected_symbols({"XRP-USDT-SWAP", "SUI-USDT-SWAP"})
    cfg = {
        "trading": {"max_drawdown": 0.25, "daily_max_loss": 0.03, "hourly_max_loss": 0.025,
                    "weekly_max_loss": 0.06, "max_consecutive_losses": 5, "total_capital": 44},
        "risk": {"margin_call_threshold": 0.8, "margin_warning_threshold": 0.6,
                 "position_loss_threshold": 0.5, "full_close_threshold": 0.8,
                 "circuit_breakers": {"btc_movement_threshold": 0.08, "btc_movement_window": 300,
                                      "liquidation_volume_threshold": 100, "liquidation_window": 300,
                                      "api_timeout": 30, "network_timeout": 30}},
        "sqlite": {"db_path": ":memory:"},
    }
    gr = GlobalRiskControl(cfg, MagicMock(), MagicMock())
    gr._equity_initialized = True
    gr._current_equity = 90.0
    gr._engine_equity = 88.0
    gr._peak_equity = 100.0
    gr._effective_peak = 100.0
    gr._engine_peak_equity = 95.0
    gr._initial_equity = 100.0
    gr._daily_start_equity = 100.0
    gr._hourly_start_equity = 100.0
    gr._weekly_start_equity = 100.0
    gr._force_liquidation = AsyncMock()
    gr._reduce_all_positions = AsyncMock()
    gr._export_risk_status()

    rs = json.loads((tmp_path / "data" / "risk_status.json").read_text(encoding="utf-8"))
    assert rs["manual_protection"] == {
        "protected_symbols": ["SUI-USDT-SWAP", "XRP-USDT-SWAP"], "count": 2}
    # 空保护集合时也必须显式给字段（count=0），不能缺键
    set_protected_symbols(set())
    gr._export_risk_status()
    rs = json.loads((tmp_path / "data" / "risk_status.json").read_text(encoding="utf-8"))
    assert rs["manual_protection"] == {"protected_symbols": [], "count": 0}


# ═══════════════════════════════════════════════════════════════
# P2-a 白名单 merge-only 热重载（mtime 节拍；只加不减；INFO 回执）
# ═══════════════════════════════════════════════════════════════

def _wkey(symbol, side, qty):
    return {"symbol": symbol, "side": side, "qty": qty, "strategy": "manual_override"}


def _p2_hot_reload_host(tmp_path, whitelist, disk_entries):
    """带真实归一化器的最小宿主（executor 内存表 + 磁盘文件 + 发布记录）。"""
    from execution.order_executor._reconciliation import ReconciliationMixin

    class _ReloadExecutor(ReconciliationMixin):
        pass

    host = _manual_protection_host(tmp_path, state=None, whitelist=whitelist)
    ex = _ReloadExecutor()
    ex._manual_override_positions = dict(whitelist)
    path = tmp_path / "manual_override_positions.json"
    path.write_text(json.dumps(disk_entries, ensure_ascii=False), encoding="utf-8")
    ex._manual_override_file = str(path)
    host.order_executor = ex
    sync_calls = []
    host._sync_manual_override_to_risk_gate = lambda: sync_calls.append(1)
    return host, path, sync_calls


def _bump_mtime(path, delta_ns):
    ns = time.time_ns() + delta_ns
    os.utime(path, ns=(ns, ns))


class TestP2aMergeOnlyHotReload:
    def test_merge_new_entries_only_adds_and_never_removes(self):
        from kernel.manual_override_reload import merge_new_entries

        current = {"XRP-USDT-SWAP:short": {"symbol": "XRP-USDT-SWAP", "side": "short", "qty": -0.07}}
        raw = {
            "XRP-USDT-SWAP:short": {"symbol": "XRP-USDT-SWAP", "side": "short", "qty": -99},
            "SOL-USDT-SWAP:long": {"symbol": "SOL-USDT-SWAP", "side": "long", "qty": 1},
        }
        merged, added = merge_new_entries(current, raw, lambda r: dict(r))
        assert added == ["SOL-USDT-SWAP:long"]
        assert merged["XRP-USDT-SWAP:short"]["qty"] == pytest.approx(-0.07), "已有键不得被磁盘覆盖"
        assert "SOL-USDT-SWAP:long" in merged
        # 磁盘删键：内存保留（只加不减）
        merged2, added2 = merge_new_entries(current, {}, lambda r: dict(r))
        assert added2 == [] and list(merged2) == ["XRP-USDT-SWAP:short"]
        # normalize 抛异常向上传递（调用方 fail-safe 保留原表）
        with pytest.raises(ValueError):
            merge_new_entries(current, raw, lambda r: (_ for _ in ()).throw(ValueError("bad")))

    async def test_hot_reload_adds_new_key_only_and_logs_info(self, tmp_path, monkeypatch):
        import orchestration.scheduler._manual_protection as mp_mod

        monkeypatch.setattr(mp_mod, "audit_copies", lambda path, entries: [])
        xrp = _wkey("XRP-USDT-SWAP", "short", -0.07)
        host, path, sync_calls = _p2_hot_reload_host(
            tmp_path,
            whitelist={"XRP-USDT-SWAP:short": dict(xrp)},
            disk_entries={
                "XRP-USDT-SWAP:short": _wkey("XRP-USDT-SWAP", "short", -5),  # 已存在：不得更新
                "SOL-USDT-SWAP:long": _wkey("SOL-USDT-SWAP", "long", 3),
            },
        )
        records, sink = _capture_info()
        try:
            await host._manual_protection_tick()
            table = host.order_executor._manual_override_positions
            assert set(table) == {"XRP-USDT-SWAP:short", "SOL-USDT-SWAP:long"}, table
            assert table["XRP-USDT-SWAP:short"]["qty"] == pytest.approx(-0.07), "已有键保持内存值"
            assert table["SOL-USDT-SWAP:long"]["symbol"] == "SOL-USDT-SWAP"
            assert len(sync_calls) == 1, "新增条目须即时发布到风控闸"
            infos = [m for m in records if "[r179][P2-a]" in m and "新增" in m]
            assert len(infos) == 1 and "新增 1 条" in infos[0] and "SOL-USDT-SWAP" in infos[0], records

            # 文件未变化 ⇒ 不重读、不重复回执、不重复发布
            await host._manual_protection_tick()
            assert len(sync_calls) == 1
            infos = [m for m in records if "[r179][P2-a]" in m and "新增" in m]
            assert len(infos) == 1

            # 磁盘删 XRP、增 SUI ⇒ 只加不减：XRP/SOL 均保留，SUI 并入
            path.write_text(json.dumps({"SUI-USDT-SWAP:long": _wkey("SUI-USDT-SWAP", "long", 10)},
                                       ensure_ascii=False), encoding="utf-8")
            _bump_mtime(path, 10_000_000)
            await host._manual_protection_tick()
            table = host.order_executor._manual_override_positions
            assert set(table) == {"XRP-USDT-SWAP:short", "SOL-USDT-SWAP:long", "SUI-USDT-SWAP:long"}
            assert len(sync_calls) == 2

            # 文件变化但无新增键（只剩已有键）⇒ INFO 留痕、不发布
            path.write_text(json.dumps({"SOL-USDT-SWAP:long": _wkey("SOL-USDT-SWAP", "long", 3)},
                                       ensure_ascii=False), encoding="utf-8")
            _bump_mtime(path, 20_000_000)
            await host._manual_protection_tick()
            assert len(sync_calls) == 2
            noadd = [m for m in records if "[r179][P2-a]" in m and "无新增键" in m]
            assert len(noadd) == 1, records

            # 坏 JSON ⇒ fail-safe：内存表不变、不发布、不抛异常
            path.write_text("{broken", encoding="utf-8")
            _bump_mtime(path, 30_000_000)
            await host._manual_protection_tick()
            assert set(host.order_executor._manual_override_positions) == {
                "XRP-USDT-SWAP:short", "SOL-USDT-SWAP:long", "SUI-USDT-SWAP:long"}
            assert len(sync_calls) == 2
        finally:
            logger.remove(sink)

    def test_p2a_readonly_no_trade_tokens(self):
        from pathlib import Path

        repo = Path(__file__).resolve().parents[2]
        src = (repo / "kernel" / "manual_override_reload.py").read_text(encoding="utf-8")
        for token in ("place_order", "place_reduce_market", "close_position",
                      "place_stop_loss", "cancel_"):
            assert token not in src, f"manual_override_reload.py 含交易写令牌 {token!r}"


# ═══════════════════════════════════════════════════════════════
# P2-b 发布链失败连续计数（≥3 次 WARNING，计入保护状态文件）
# ═══════════════════════════════════════════════════════════════

class _FlakyGate:
    def __init__(self):
        self.fail = False
        self.seen = []

    def set_manual_override_symbols(self, symbols):
        if self.fail:
            raise RuntimeError("gate down")
        self.seen.append(set(symbols))


def _publish_host(risk_gate=None):
    from orchestration.scheduler._risk_gate_sync import RiskGateSyncMixin

    class _PublishHost(RiskGateSyncMixin):
        def __init__(self):
            self.order_executor = SimpleNamespace(
                get_manual_override_symbols=lambda: {"XRP-USDT-SWAP"})
            self.config = {}
            self.risk_gate = risk_gate or _FlakyGate()
            self.global_risk = _FlakyGate()
            self._override_liveness_task = object()  # 已挂载：跳过任务注册

    return _PublishHost()


class TestP2bPublishFailureStreak:
    def test_publish_failure_streak_warns_at_three_and_recovers(self, monkeypatch):
        import kernel.manual_override_publish as pub_mod
        from kernel.manual_override_scope import protected_symbols

        clock = {"t": 100.0}
        monkeypatch.setattr(pub_mod, "_monotonic", lambda: clock["t"])
        gate = _FlakyGate()
        host = _publish_host(gate)
        records, sink = _capture_info()
        try:
            gate.fail = True
            host._sync_manual_override_to_risk_gate()
            host._sync_manual_override_to_risk_gate()
            hits = [m for m in records if "[r179][P2-b]" in m]
            assert hits == [], f"前 2 次失败不告警：{hits}"
            host._sync_manual_override_to_risk_gate()
            hits = [m for m in records if "[r179][P2-b]" in m and "WARNING" in m]
            assert len(hits) == 1 and "连续失败 3" in hits[0], records
            assert host._manual_override_publish_fail_streak == 3
            assert "gate down" in host._manual_override_publish_last_error

            # 300s 内继续失败不重复 WARNING；超窗后再报（计数继续累加）
            host._sync_manual_override_to_risk_gate()
            hits2 = [m for m in records if "[r179][P2-b]" in m and "WARNING" in m]
            assert len(hits2) == 1
            clock["t"] += 301.0
            host._sync_manual_override_to_risk_gate()
            hits3 = [m for m in records if "[r179][P2-b]" in m and "WARNING" in m]
            assert len(hits3) == 2 and "连续失败 5" in hits3[1]

            # 恢复：streak 归零 + INFO 恢复回执；保护集合仍被发布
            gate.fail = False
            host._sync_manual_override_to_risk_gate()
            assert host._manual_override_publish_fail_streak == 0
            assert host._manual_override_publish_last_error == ""
            infos = [m for m in records if "[r179][P2-b]" in m and "恢复" in m]
            assert len(infos) == 1 and "5" in infos[0]
            assert protected_symbols() == {"XRP-USDT-SWAP"}

            # 再次失败从 1 重新计数：不立刻告警
            gate.fail = True
            host._sync_manual_override_to_risk_gate()
            assert host._manual_override_publish_fail_streak == 1
            hits4 = [m for m in records if "[r179][P2-b]" in m and "WARNING" in m]
            assert len(hits4) == 2
        finally:
            logger.remove(sink)

    async def test_status_includes_publish_fail_streak(self, tmp_path, monkeypatch):
        import orchestration.scheduler._manual_protection as mp_mod

        monkeypatch.setattr(mp_mod, "audit_copies", lambda path, entries: [])
        host = _manual_protection_host(tmp_path, state=None)
        host._manual_override_publish_fail_streak = 3
        host._manual_override_publish_last_error = "RuntimeError: gate down"
        await host._manual_protection_tick()
        status = json.loads(open(
            host._manual_protection_status_file, encoding="utf-8").read())
        assert status["manual_override_publish"] == {
            "fail_streak": 3, "last_error": "RuntimeError: gate down", "degraded": True}
        host._manual_override_publish_fail_streak = 0
        host._manual_override_publish_last_error = ""
        await host._manual_protection_tick()
        status = json.loads(open(
            host._manual_protection_status_file, encoding="utf-8").read())
        assert status["manual_override_publish"] == {
            "fail_streak": 0, "last_error": "", "degraded": False}


# ═══════════════════════════════════════════════════════════════
# P2-c 副本漂移周期审计（600s 限频复用 audit_copies；只告警不改文件）
# ═══════════════════════════════════════════════════════════════

class TestP2cCopyDriftAudit:
    async def test_copy_drift_audit_rate_limited_600s(self, tmp_path, monkeypatch):
        import orchestration.scheduler._manual_protection as mp_mod
        from kernel.manual_override_visibility import Finding

        clock = {"t": 1000.0}
        monkeypatch.setattr(mp_mod, "_monotonic", lambda: clock["t"])
        calls = []
        state = {"findings": [Finding("WARNING", "duplicate_whitelist_copy", "检测到第二份豁免表 X")]}

        def _stub_audit(path, entries):
            calls.append((path, dict(entries)))
            return list(state["findings"])

        monkeypatch.setattr(mp_mod, "audit_copies", _stub_audit)
        host = _manual_protection_host(tmp_path, state=None)
        host.order_executor._manual_override_file = str(tmp_path / "manual_override_positions.json")
        records, sink = _capture_info()
        try:
            await host._manual_protection_tick()
            assert len(calls) == 1
            assert calls[0][0] == host.order_executor._manual_override_file
            assert "XRP-USDT-SWAP:short" in calls[0][1]
            warns = [m for m in records
                     if "[manual-override-visibility][duplicate_whitelist_copy]" in m]
            assert len(warns) == 1, records

            # 600s 内不重复巡检
            clock["t"] += 300.0
            await host._manual_protection_tick()
            assert len(calls) == 1

            # 过窗：同一发现不重复刷屏
            clock["t"] += 301.0
            await host._manual_protection_tick()
            assert len(calls) == 2
            warns = [m for m in records
                     if "[manual-override-visibility][duplicate_whitelist_copy]" in m]
            assert len(warns) == 1

            # 发现升级（冲突副本）⇒ 立即记录 CRITICAL
            state["findings"] = [Finding("CRITICAL", "duplicate_whitelist_conflict", "检测到冲突副本 Y")]
            clock["t"] += 601.0
            await host._manual_protection_tick()
            assert len(calls) == 3
            crits = [m for m in records
                     if "[manual-override-visibility][duplicate_whitelist_conflict]" in m]
            assert len(crits) == 1 and "CRITICAL" in crits[0]

            # 副本消失 ⇒ 记一条恢复 INFO，且不重复
            state["findings"] = []
            clock["t"] += 601.0
            await host._manual_protection_tick()
            assert len(calls) == 4
            clear = [m for m in records if "[manual-override-visibility][copies_clear]" in m]
            assert len(clear) == 1
            clock["t"] += 601.0
            await host._manual_protection_tick()
            assert len(calls) == 5
            clear = [m for m in records if "[manual-override-visibility][copies_clear]" in m]
            assert len(clear) == 1
        finally:
            logger.remove(sink)
