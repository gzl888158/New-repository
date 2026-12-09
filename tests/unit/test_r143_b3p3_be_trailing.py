"""r143（B3-P3）保本/移动分层 — 红证先行单元测试。

覆盖矩阵（r134 §4 P3）：
  A. config.yaml 参数锚定：profit_lock 保本 0.4% / 移动 0.5% / 冷却 120s / MFE 门 1%
  B. ProfitLockEngine：trailing 全平受「MFE ≥ 1%」门控（未达 MFE 不落袋）
  C. ProfitLockEngine：保本 0.4% 触发 + 回落成本全平；120s 冷却去重
  D. EnhancedStopLoss：breakeven_enabled 关闭 tp1/外部落袋/盈利触发三条保本抬升；
     trailing_min_profit_pct 门控移动止损激活
  E. TrendStrategy 策略层：breakeven_enabled=false 不再把止损抬到成本+0.3%
  F. GridStrategy（StopLossMixin）：关闭保本、仅移动（trailing_activated 仍武装）
  G. exit_arbiter_audit：MFE 捕获 p50 + 保本族占比口径（capture-baseline/verify）
"""

import asyncio
import importlib.util
import statistics
import time
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]


def _cfg_yaml():
    return yaml.safe_load((_ROOT / "config.yaml").read_text(encoding="utf-8"))


# ═══════════════════════════════════════════════════════════════
# A. config.yaml 参数锚定
# ═══════════════════════════════════════════════════════════════

class TestConfigPins:
    def test_profit_lock_pins(self):
        pl = _cfg_yaml()["profit_lock"]
        assert pl["breakeven_pct"] == 0.004, "P3：保本触发 0.9%→0.4%（带 0.35–0.5%）"
        assert pl["trailing_distance_pct"] == 0.005, "P3：移动回撤 0.7%→0.5%"
        assert pl["cooldown_seconds"] == 120, "P3：冷却 60s→120s"
        assert pl["trailing_activation_mfe_pct"] == 0.01, "P3：移动仅在 MFE≥1% 后激活"

    def test_trend_family_be_off_trailing_handover(self):
        t = _cfg_yaml()["strategies"]["trend"]
        assert t["breakeven_enabled"] is False, "trend 保本层退场，交给移动层"
        assert t["trailing_stop_pct"] == 0.01, "trend 移动 1.0%（替换 4% 宽追踪）"
        assert t["trailing_min_profit_pct"] == 0.012, "移动层在原保本触发点（1.2%）接管"

    def test_grid_family_be_off_trailing_only(self):
        g = _cfg_yaml()["strategies"]["grid"]
        assert g["breakeven_enabled"] is False, "grid 关闭保本、仅移动"
        assert 0.008 <= g["trailing_stop_pct"] <= 0.01, "grid 移动须在 0.8–1.0% 带内"


# ═══════════════════════════════════════════════════════════════
# B/C. ProfitLockEngine：MFE 门 + 保本 0.4% + 120s 冷却
# ═══════════════════════════════════════════════════════════════

from core.profit_lock_engine import ProfitLockEngine


def _eng(**overrides) -> ProfitLockEngine:
    cfg = {"profit_lock": {}}
    for k, v in overrides.items():
        cfg["profit_lock"][k] = v
    return ProfitLockEngine(cfg)


_GATE_BASE = dict(
    breakeven_pct=0.004, partial_pct=0.005, partial_ratio=0.5,
    trailing_distance_pct=0.005, cooldown_seconds=0,
    breakeven_retrace_partial_enabled=False, deepen_enabled=False,
    trailing_activation_mfe_pct=0.01,
)


class TestTrailingMfeGate:
    def test_engine_parses_gate(self):
        assert _eng(trailing_activation_mfe_pct=0.01)._trailing_activation_mfe_pct == 0.01
        assert _eng()._trailing_activation_mfe_pct == 0.0  # 缺省无门（旧行为）

    def test_trailing_suppressed_below_mfe(self):
        """MFE 0.6% < 1%：回撤 0.51% 也不得全平（防止小峰值噪声落袋）。"""
        eng = _eng(**_GATE_BASE)
        assert eng.compute("BTC", "long", 100, 100.0).action == "none"
        d = eng.compute("BTC", "long", 100, 100.6)  # +0.6%：保本武装 + partial → trailing
        assert d.action == "partial"
        d = eng.compute("BTC", "long", 100, 100.09)  # 自峰回撤 0.507% ≥0.5%
        assert d.action == "none", "MFE 未达 1% 前 trailing 不得全平"

    def test_trailing_fires_after_mfe_reached(self):
        eng = _eng(**_GATE_BASE)
        eng.compute("BTC", "long", 100, 100.0)
        eng.compute("BTC", "long", 100, 100.6)   # partial
        eng.compute("BTC", "long", 100, 101.2)   # 新高：MFE 1.2% ≥ 1%
        d = eng.compute("BTC", "long", 100, 100.6)  # 回撤 0.593%
        assert d.action == "full"
        assert d.exit_reason == "profit_lock_trailing"

    def test_gate_default_off_preserves_legacy(self):
        cfg = {k: v for k, v in _GATE_BASE.items() if k != "trailing_activation_mfe_pct"}
        eng = _eng(**cfg)
        eng.compute("BTC", "long", 100, 100.0)
        eng.compute("BTC", "long", 100, 100.6)
        d = eng.compute("BTC", "long", 100, 100.09)
        assert d.action == "full", "缺省 gate=0 时必须与旧行为一致"


class TestBreakevenAndCooldown:
    def test_breakeven_arms_at_040_exits_at_cost(self):
        eng = _eng(breakeven_pct=0.004, partial_pct=0.012, trailing_distance_pct=0.005,
                   cooldown_seconds=0, breakeven_retrace_partial_enabled=False,
                   deepen_enabled=False)
        assert eng.compute("BTC", "long", 100, 100.35).phase == "none"   # +0.35% 未触发
        assert eng.compute("BTC", "long", 100, 100.45).phase == "breakeven"
        d = eng.compute("BTC", "long", 100, 100.0)
        assert d.action == "full"
        assert d.exit_reason == "profit_lock_breakeven"

    def test_cooldown_120s_blocks_then_allows(self):
        cfg = dict(_GATE_BASE, trailing_activation_mfe_pct=0.0, cooldown_seconds=120)
        eng = _eng(**cfg)
        eng.compute("BTC", "long", 100, 100.0)
        assert eng.compute("BTC", "long", 100, 100.6).action == "partial"
        d = eng.compute("BTC", "long", 100, 100.09)   # 回撤触发但冷却中
        assert d.action == "none"
        eng._states["BTC:long"]["last_action_ts"] = time.time() - 121  # 冷却已过
        d = eng.compute("BTC", "long", 100, 100.09)
        assert d.action == "full", "冷却 120s 到期后应恢复全平"


# ═══════════════════════════════════════════════════════════════
# D. EnhancedStopLoss：保本开关 + 移动激活门槛
# ═══════════════════════════════════════════════════════════════

from kernel.profit_optimizer import EnhancedStopLoss


def _esl(**overrides) -> EnhancedStopLoss:
    blk = {
        "stop_loss_pct": 0.02, "breakeven_trigger_pct": 0.012,
        "breakeven_stop_pct": 0.003, "trailing_stop_enabled": True,
        "trailing_stop_pct": 0.01, "breakeven_enabled": False,
        "trailing_min_profit_pct": 0.012,
        "take_profit_enabled": False, "time_exit_enabled": False,
        "volatility_stop_enabled": False,
    }
    blk.update(overrides)
    return EnhancedStopLoss({"strategies": {"trend": blk},
                             "sqlite": {"db_path": ""}}, "trend")


class TestEnhancedStopLossLayers:
    def test_be_disabled_no_tp1_uplift(self):
        sm = _esl()
        sm.init_position_stop("X", 100.0, "long", 1.0)
        stop, typ = sm.update_stop("X", 101.0)   # 1.0% < 移动门槛 1.2%
        assert (stop, typ) == (98.0, "initial")
        sm._position_stops["X"]["tp1_filled"] = True
        stop, typ = sm.update_stop("X", 101.5)   # 移动层接管：101.5×0.99
        assert typ == "trailing"
        assert abs(stop - 100.485) < 1e-9
        assert sm._position_stops["X"]["breakeven_activated"] is False

    def test_trailing_gated_by_min_profit(self):
        sm = _esl(trailing_min_profit_pct=0.02)
        sm.init_position_stop("X", 100.0, "long", 1.0)
        stop, typ = sm.update_stop("X", 101.5)   # 1.5% < 2%
        assert stop == 98.0 and typ == "initial"
        stop, typ = sm.update_stop("X", 102.5)   # 2.5% ≥ 2%
        assert typ == "trailing"
        assert abs(stop - 102.5 * 0.99) < 1e-9

    def test_defaults_preserve_legacy_tp1_breakeven(self):
        sm = _esl(breakeven_enabled=True, trailing_min_profit_pct=0.0,
                  trailing_stop_enabled=False)
        sm.init_position_stop("X", 100.0, "long", 1.0)
        sm._position_stops["X"]["tp1_filled"] = True
        stop, typ = sm.update_stop("X", 100.5)
        assert typ == "tp1_breakeven"
        assert abs(stop - 100.3) < 1e-9
        assert sm._position_stops["X"]["breakeven_activated"] is True

    def test_record_partial_close_gated(self):
        sm = _esl()
        sm.init_position_stop("X", 100.0, "long", 1.0)
        sm.update_stop("X", 100.5)
        sm.record_partial_close("X", 0.4, rebalance_tp=True)
        st = sm._position_stops["X"]
        assert st["breakeven_activated"] is False
        assert st["current_stop"] == 98.0, "保本关闭时外部落袋不得抬升止损"

    def test_record_partial_close_legacy_uplift(self):
        sm = _esl(breakeven_enabled=True)
        sm.init_position_stop("X", 100.0, "long", 1.0)
        sm.update_stop("X", 100.5)
        sm.record_partial_close("X", 0.4, rebalance_tp=True)
        st = sm._position_stops["X"]
        assert st["breakeven_activated"] is True
        assert abs(st["current_stop"] - 100.3) < 1e-9


# ═══════════════════════════════════════════════════════════════
# E. TrendStrategy 策略层：保本开关
# ═══════════════════════════════════════════════════════════════

from strategies.trend_strategy import TrendStrategy


def _trend_instance(be_enabled: bool):
    st = object.__new__(TrendStrategy)
    st.config = {"strategies": {"trend": {
        "breakeven_enabled": be_enabled,
        "breakeven_trigger_pct": 0.012, "breakeven_stop_pct": 0.003,
        "false_break_threshold": 0.012, "max_stop_loss_pct": 0.03,
    }}}
    st._volatility_adaptive_sl = False
    st._false_break_threshold = 0.012
    st._max_stop_loss_pct = 0.03
    st._stop_loss_manager = None
    st._position_state = {"X": {"status": "open", "direction": "long",
                                "entry_price": 100.0, "atr": 0.0,
                                "adjusted_stop_loss": 98.8}}
    calls = []

    async def fake_close(symbol, force=False):
        calls.append((symbol, force))

    st._close_position = fake_close
    return st, calls


class TestTrendLayerBeSwitch:
    """策略层每 tick 以现价重算止损：可观测语义＝persisted adjusted_stop_loss。

    （平仓判定仅用本地重算值；保本抬升值供 StopLossManager/审计消费。）
    """

    def test_be_off_keeps_initial_stop(self):
        st, calls = _trend_instance(False)
        asyncio.run(st._check_stop_loss("X", 101.2))  # +1.2% 达保本触发线
        # 非自适应分支 → 97.0（max_stop_loss 钳制持久化），未叠加保本
        assert st._position_state["X"]["adjusted_stop_loss"] == pytest.approx(97.0)
        assert calls == []

    def test_be_on_uplifts_adjusted_stop(self):
        st, calls = _trend_instance(True)
        asyncio.run(st._check_stop_loss("X", 101.2))  # 保本抬到 100.3（persisted）
        assert st._position_state["X"]["adjusted_stop_loss"] == pytest.approx(100.3)


# ═══════════════════════════════════════════════════════════════
# F. Grid 策略层：关闭保本、仅移动
# ═══════════════════════════════════════════════════════════════

from strategies.grid_strategy._stop_loss import StopLossMixin


class _GridShim(StopLossMixin):
    pass


def _grid_instance(be_enabled: bool):
    g = _GridShim()
    g._stop_loss_orders = {"X": {"status": "active", "price": 98.0,
                                 "direction": "long", "entry_price": 100.0}}
    g._trailing_state = {"X": {}}
    g._breakeven_trigger_pct = 0.012
    g._breakeven_stop_pct = 0.003
    g._breakeven_enabled = be_enabled
    g._trailing_stop_enabled = True
    g._trailing_stop_pct = 0.01
    g._time_exit_enabled = False
    g._position_entry_time = {}
    g._volatility_stop_enabled = False
    g._volatility_threshold = 0.04
    g._vol_spike_threshold = 3.5
    g._vol_stop_partial_pct = 0.3
    g._get_fresh_atr = lambda symbol, default=0: 0.0
    calls = []

    class _Client:
        async def get_ticker_async(self, symbol):
            return {"last": "101.5", "markPx": "101.5"}

    g.okx_client = _Client()

    async def upd(symbol, price):
        calls.append(float(price))
        return True

    async def trig(symbol, order):
        pass

    g._update_stop_loss_order = upd
    g._trigger_stop_loss = trig
    return g, calls


class TestGridLayerBeSwitch:
    def test_be_off_trailing_only(self):
        g, calls = _grid_instance(False)
        asyncio.run(g._check_stop_loss_orders("X"))
        assert calls, "移动层应更新止损单"
        assert abs(calls[-1] - 101.5 * 0.99) < 1e-6
        assert all(abs(c - 100.3) > 1e-6 for c in calls), "关闭保本后不得抬到成本+0.3%"
        assert g._trailing_state["X"].get("trailing_activated") is True

    def test_be_on_legacy_uplift_first(self):
        g, calls = _grid_instance(True)
        asyncio.run(g._check_stop_loss_orders("X"))
        assert abs(calls[0] - 100.3) < 1e-6
        assert abs(calls[-1] - 101.5 * 0.99) < 1e-6


# ═══════════════════════════════════════════════════════════════
# G. 审计工具：MFE 捕获 + 保本族口径
# ═══════════════════════════════════════════════════════════════

def _audit_mod():
    path = _ROOT / "scripts" / "ops" / "exit_arbiter_audit.py"
    spec = importlib.util.spec_from_file_location("exit_arbiter_audit_r143", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestCaptureAudit:
    def test_schema_constant(self):
        assert _audit_mod().CAPTURE_BASELINE_SCHEMA == "mfe_capture_baseline.v1"

    def test_trailing_stop_reason_classified(self):
        assert _audit_mod().classify_family("trailing_stop") == "trailing"

    def test_capture_summary_math(self):
        mod = _audit_mod()
        rows = [
            ("A", "2026-12-01 10:00:00", "take_profit", 0.1, 1.0),
            ("B", "2026-12-01 10:05:00", "profit_lock_breakeven", 0.02, 0.5),
            ("C", "2026-12-01 10:10:00", "dynamic_tp1_breakeven_stop", 0.03, 0.5),
            ("D", "2026-12-01 10:15:00", "stop_loss", -0.2, 0.0),
            ("E", "2026-12-01 10:20:00", "profit_lock_trailing", 0.4, 1.0),
        ]
        s = mod.capture_summary(rows)
        assert s["total"] == 5
        assert s["be_family"] == 2
        assert s["be_share"] == 0.4
        assert s["capture_n"] == 4          # mfe>0 才进捕获口径
        assert s["capture_p50"] == 0.08     # median(0.04,0.06,0.10,0.40)

    def test_capture_verify_rc_semantics(self):
        mod = _audit_mod()
        assert mod.capture_verify_rc({"capture_p50": 0.5, "be_share": 0.1}) == 0
        assert mod.capture_verify_rc({"capture_p50": 0.5, "be_share": 0.1},
                                     baseline=None) == 2
        assert mod.capture_verify_rc({"capture_p50": 0.39, "be_share": 0.1},
                                     baseline={}) == 1
        assert mod.capture_verify_rc({"capture_p50": 0.5, "be_share": 0.16},
                                     baseline={}) == 1
        assert mod.capture_verify_rc({"capture_p50": 0.38, "be_share": 0.1},
                                     baseline={}, tolerance=0.02) == 0
