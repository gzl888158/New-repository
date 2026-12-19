# -*- coding: utf-8 -*-
"""r192：周期基线在外部流 adjustment 实质变化时重锚（镜像 r191 Fix3 的 _equity_history 重锚语义）。

背景（2026-12-19 00:00:02 实盘事故）：
- GlobalRisk._check_account_risk 每 tick 用 engine_equity 锚定日/时/周基线
  （_roll_period_baselines），而 engine_equity = raw − foreign_upl − external_realized；
- 外部手动仓（MMT）盈亏漂移/瞬态 foreign_upl 会把 engine_equity 抬/压后锚成基线；
- 12-19 00:00 周基线=608.55（高于引擎真实峰值 506.95）→ Weekly max loss -108.20 幻影暂停。
- 修复：adjustment（foreign_upl＋ringfenced＋external_realized）实质漂移（≥epsilon）时
  把三基线重置为当前 engine_equity。真实引擎盈亏不改变 adjustment，故不被误重锚。
"""
import ast
from datetime import datetime
from pathlib import Path

import pytest

from risk.global_risk import GlobalRiskControl

ROOT = Path(__file__).resolve().parents[2]


def _gr(epsilon=0.05):
    gr = object.__new__(GlobalRiskControl)
    gr._period_reanchor_epsilon = epsilon
    gr._period_anchor_adjustment = None
    gr._period_reanchor_count = 0
    gr._daily_start_equity = 100.0
    gr._hourly_start_equity = 100.0
    gr._weekly_start_equity = 100.0
    gr._is_paused = False
    gr._pause_reason = None
    gr._pause_time = None
    now = datetime.now()
    gr._last_daily_reset_date = now.date()
    gr._last_hourly_reset = now.replace(minute=0, second=0, microsecond=0)
    gr._last_weekly_reset_isoweek = now.isocalendar()[:2]
    return gr


class TestR192PeriodBaselineReanchor:
    def test_first_tick_records_anchor_without_reanchor(self):
        gr = _gr()
        now = datetime.now()
        gr._roll_period_baselines(100.0, now, adjustment=5.0)
        assert gr._period_anchor_adjustment == 5.0
        assert gr._daily_start_equity == 100.0  # rollover 未触发、未重锚
        assert gr._period_reanchor_count == 0

    def test_material_adjustment_change_reanchors_all_three_baselines(self):
        gr = _gr()
        now = datetime.now()
        gr._roll_period_baselines(100.0, now, adjustment=5.0)
        # |6.0 - 5.0| = 1.0 >= 0.05 → 重锚三基线到当前 equity
        gr._roll_period_baselines(95.0, now, adjustment=6.0)
        assert gr._daily_start_equity == 95.0
        assert gr._hourly_start_equity == 95.0
        assert gr._weekly_start_equity == 95.0
        assert gr._period_anchor_adjustment == 6.0
        assert gr._period_reanchor_count == 1

    def test_small_adjustment_drift_keeps_baselines(self):
        gr = _gr()
        now = datetime.now()
        gr._roll_period_baselines(100.0, now, adjustment=5.0)
        gr._roll_period_baselines(90.0, now, adjustment=5.02)  # 0.02 < 0.05
        assert gr._daily_start_equity == 100.0
        assert gr._period_reanchor_count == 0

    def test_epsilon_zero_disables_reanchor(self):
        gr = _gr(epsilon=0.0)
        now = datetime.now()
        gr._roll_period_baselines(100.0, now, adjustment=5.0)
        gr._roll_period_baselines(90.0, now, adjustment=200.0)
        assert gr._daily_start_equity == 100.0
        assert gr._period_reanchor_count == 0

    def test_two_arg_call_defaults_adjustment_to_zero(self):
        gr = _gr()
        now = datetime.now()
        gr._roll_period_baselines(100.0, now)
        assert gr._period_anchor_adjustment == 0.0

    def test_boot_transient_anchor_corrected_by_adjustment_change(self):
        """实盘事故复现：boot 首 tick 把瞬态 engine_equity 608.55 锚成周基线，随后 MMT 平仓
        adjustment 实质变化 → 三基线重锚到真实 engine_equity 500.35，幻影周亏归零。"""
        gr = _gr()
        now = datetime.now()
        gr._daily_start_equity = 608.55
        gr._hourly_start_equity = 608.55
        gr._weekly_start_equity = 608.55
        gr._period_anchor_adjustment = -108.75
        gr._roll_period_baselines(500.35, now, adjustment=0.0)
        assert gr._daily_start_equity == 500.35
        assert gr._hourly_start_equity == 500.35
        assert gr._weekly_start_equity == 500.35
        assert gr._period_reanchor_count == 1
        weekly_pnl = 500.35 - gr._weekly_start_equity
        assert weekly_pnl == 0.0

    def test_engine_real_pnl_is_not_reanchored_away(self):
        """真实引擎亏损不改变 adjustment ⇒ 基线不重锚，亏损仍可见。"""
        gr = _gr()
        now = datetime.now()
        gr._daily_start_equity = 500.0
        gr._hourly_start_equity = 500.0
        gr._weekly_start_equity = 500.0
        gr._period_anchor_adjustment = 5.0
        # 引擎亏 10（engine_equity 490），外部 adjustment 未动（仍 5.0）
        gr._roll_period_baselines(490.0, now, adjustment=5.0)
        assert gr._weekly_start_equity == 500.0
        assert 490.0 - gr._weekly_start_equity == pytest.approx(-10.0)

    def test_paired_snapshot_external_close_does_not_reanchor_tiny_pnl(self):
        """r185 现场：已配对快照下正常外部平仓（ext 已隔离）仅真实微动 −0.0016，
        adjustment 实质变化但基线未陈旧 → 不重锚，真实小时盈亏保持可见。"""
        gr = _gr()
        now = datetime.now()
        gr._daily_start_equity = 483.8372
        gr._hourly_start_equity = 483.8372
        gr._weekly_start_equity = 483.8372
        gr._period_anchor_adjustment = 1.4999
        gr._roll_period_baselines(483.8356, now, adjustment=3.0244)
        assert gr._hourly_start_equity == 483.8372
        assert 483.8356 - gr._hourly_start_equity == pytest.approx(-0.0016, abs=1e-4)
        assert gr._period_reanchor_count == 0

    def test_check_account_risk_passes_total_adjustment_to_roll(self):
        src = (ROOT / "risk" / "global_risk.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and n.name == "_check_account_risk")
        calls = [n for n in ast.walk(fn)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "_roll_period_baselines"]
        assert len(calls) == 1
        args = calls[0].args
        assert len(args) == 3
        assert isinstance(args[2], ast.Name) and args[2].id == "total_adjustment"

    def test_config_reads_period_reanchor_epsilon(self):
        """config.yaml 显式声明 period_reanchor_epsilon（默认 0.05）。"""
        import yaml
        cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
        ext = cfg["risk"]["external_pnl_exclusion"]
        assert ext.get("period_reanchor_epsilon") == 0.05
