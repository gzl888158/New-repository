# -*- coding: utf-8 -*-
"""#251 调参账本闭合性：每一次 min_signal_quality 写点都必须留下一条可读回的回执。

实盘反证（2026-11-23 20:21 读取 data/adaptive_tuning_ledger.json + 11-22/11-23 权威日志）：

  * 账本 50 行里 min_signal_quality 只有 22 条，全部 reason=low_win_rate、全部收紧；
    方向统计 = 收紧 22 / 放宽 0 / 持平 0。
  * 同窗口日志里 `Adaptive strategy parameter applied` = 43 条（capital_utilization_engine 22
    + restore_initial_threshold 21），`Auto-tune ... min_signal_quality` = 收紧 6 / 放宽 2。
    ⇒ 至少 45 次阈值写入没有任何账本回执。
  * ema_trend 轨迹里 `0.7 → 0.35 → 0.4 → …` 这类断裂来自不登记的写主，
    14/19 行 `old` ≠ 前一条 `new`。

本测试锁三件事：
  A) 每个写点（引擎收紧 / 恢复初始 / auto_tune 两条放宽 / P3-3 自动恢复）都产出 1 行；
  B) 链条断裂必须显式记账（chain_gap）而不是静默；
  C) 落盘可信：原子写、留存窗口放大、被裁掉的行数可见。

#256（进程身份）附在最后一节：`dashboard_api` 被引擎导入时不得改写 proc_role。
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta

import pytest

from risk.adaptive_controller import AdaptiveController

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _controller(**overrides):
    controller = AdaptiveController.__new__(AdaptiveController)
    controller.config = {"strategies": {"grid": {"min_signal_quality": 0.45}}}
    controller._locked_params = {}
    controller._initial_signal_quality = {"grid": 0.45}
    controller._tuning_ledger = []
    controller._tuning_cooldown = {}
    controller._tuning_ledger_path_cache = None
    controller._strategy_optimizer = None
    controller._signal_quality_floor = {"grid": 0.10}
    controller._capital_utilization = {}
    controller._analyze_strategy_performance = lambda days: {
        "grid": {"win_rate": 0.60, "total_trades": 20}
    }
    for key, val in overrides.items():
        setattr(controller, key, val)
    return controller


def _rows(controller, param="min_signal_quality", strategy="grid"):
    return [
        r for r in controller._tuning_ledger
        if r.get("param") == param and r.get("strategy") == strategy
    ]


class TestEveryWriterIsReceipted:
    """A) 写点即回执——方向、来源、进程都必须落在账本里。"""

    def test_engine_tighten_is_receipted(self):
        """capital_utilization_engine 收紧（0.45→0.65）此前被 new>=old 判据整条丢弃。"""
        controller = _controller()

        changed = controller._apply_adaptive_signal_quality(
            "grid", 0.65, "capital_utilization_engine"
        )

        assert changed is True
        rows = _rows(controller)
        assert len(rows) == 1, f"引擎收紧必须留 1 行回执，实际 {len(rows)} 行: {rows}"
        assert rows[0]["direction"] == "tighten"
        assert rows[0]["old"] == 0.45 and rows[0]["new"] == 0.65
        assert rows[0]["source"] == "signal_relaxation"
        # 收紧不是胜率实验，不得进入 observing（否则会新增 _should_skip_tuning 拦截）
        assert rows[0]["status"] != "observing"

    def test_loosen_keeps_exactly_one_observing_row(self):
        """放宽仍是唯一的观察窗实验，且不得重复登记。"""
        controller = _controller()

        controller._apply_adaptive_signal_quality("grid", 0.40, "idle_cash_severity")

        rows = _rows(controller)
        assert len(rows) == 1
        assert rows[0]["status"] == "observing"
        assert rows[0]["direction"] == "loosen"

    def test_restore_initial_threshold_is_receipted(self):
        """restore_initial_threshold 此前只关闭实验、不记本次写入。"""
        controller = _controller()
        controller._apply_adaptive_signal_quality("grid", 0.40, "idle_cash_severity")
        assert controller.config["strategies"]["grid"]["min_signal_quality"] == 0.40

        controller._apply_adaptive_signal_quality("grid", 0.45, "restore_initial_threshold")

        rows = _rows(controller)
        assert len(rows) == 2, f"恢复初始阈值必须补一行回执，实际 {rows}"
        assert rows[0]["status"] == "closed_restored"      # 原有语义保留
        assert rows[1]["reason"] == "restore_initial_threshold"
        assert rows[1]["old"] == 0.40 and rows[1]["new"] == 0.45
        assert rows[1]["direction"] == "tighten"
        assert controller.config["strategies"]["grid"]["min_signal_quality"] == 0.45

    def test_deferred_loosen_is_receipted_not_dropped(self):
        """放宽被观察窗挡下时值已改变，仍须留痕（用 receipt 而非 observing）。"""
        controller = _controller()
        # 同策略已有未结算实验（另一参数）⇒ _should_skip_tuning("grid") 为真
        controller._tuning_ledger.append({
            "ts": datetime.now().isoformat(), "strategy": "grid",
            "param": "stop_loss_pct", "old": 0.02, "new": 0.018,
            "reason": "low_profit_factor", "source": "auto_tune", "status": "observing",
            "min_trades": 8, "max_hours": 6.0, "cooldown_hours": 6.0,
        })
        # 绕过 _apply_* 的 blocked 前置，直接验证跟踪器本身不再吞掉被挡下的放宽
        controller._track_signal_relaxation_experiment("grid", 0.50, 0.40, "idle_cash_severity")

        rows = _rows(controller)
        assert len(rows) == 1, f"被观察窗挡下的放宽仍要留痕: {rows}"
        assert rows[0]["status"] == "receipt"
        assert rows[0]["direction"] == "loosen"
        assert rows[0]["note"] == "experiment_deferred_pending_window"

    @pytest.mark.parametrize(
        "win_rate,reason,utilization",
        [
            (0.50, "win_rate_recovered", 0.9),   # 胜率恢复 → 回调
            (0.42, "low_utilization", 0.0),      # 利用率过低 → 强制回调
        ],
    )
    def test_auto_tune_loosen_branches_are_receipted(self, win_rate, reason, utilization):
        """adaptive_controller 两条放宽分支只打日志不登记：账本放宽 0 条 vs 日志 2 条。"""
        controller = _controller(
            _min_utilization=0.1,
            _dynamic_allocations={"grid": 1.0},
            _factor_log=[],
            profit_optimizer=None,
        )
        controller.config["strategies"]["grid"]["min_signal_quality"] = 0.50
        controller._capital_utilization = {"utilization_rate": utilization}
        controller._analyze_strategy_performance = lambda days: {
            "grid": {"total_trades": 20, "win_rate": win_rate,
                     "profit_factor": 2.0, "total_pnl": 1.0}
        }
        controller._sync_trade_history_to_optimizer = lambda: None

        asyncio.run(controller._auto_tune_parameters())

        rows = _rows(controller)
        assert len(rows) == 1, f"auto_tune 放宽必须留 1 行（{reason}），实际 {rows}"
        assert rows[0]["source"] == "auto_tune"
        assert rows[0]["reason"] == reason
        assert rows[0]["direction"] == "loosen"
        assert rows[0]["new"] < rows[0]["old"]
        # 放宽不得伪装成胜率实验去新增拦截
        assert rows[0]["status"] == "receipt"

    def test_auto_tune_tighten_still_creates_observing_experiment(self):
        """收紧分支的闭环语义不变（仍是 observing，仍会挡后续调参）。"""
        controller = _controller(
            _min_utilization=0.1,
            _dynamic_allocations={"grid": 1.0},
            _factor_log=[],
            profit_optimizer=None,
        )
        controller._capital_utilization = {"utilization_rate": 0.9}
        controller._analyze_strategy_performance = lambda days: {
            "grid": {"total_trades": 20, "win_rate": 0.30,
                     "profit_factor": 2.0, "total_pnl": 1.0}
        }
        controller._sync_trade_history_to_optimizer = lambda: None

        asyncio.run(controller._auto_tune_parameters())

        rows = _rows(controller)
        assert len(rows) == 1
        assert rows[0]["status"] == "observing"
        assert rows[0]["direction"] == "tighten"


class TestChainGapIsExplicit:
    """B) 链条断裂从「静默」变成「显式记账」。"""

    def test_continuity_holds_no_gap_recorded(self):
        controller = _controller()
        controller._record_tuning("grid", "min_signal_quality", 0.45, 0.50,
                                  {"win_rate": 0.3, "total_trades": 20}, "low_win_rate")
        controller._record_tuning("grid", "min_signal_quality", 0.50, 0.55,
                                  {"win_rate": 0.3, "total_trades": 20}, "low_win_rate")

        rows = _rows(controller)
        assert "chain_gap" not in rows[0]        # 首行无前驱
        assert "chain_gap" not in rows[1]        # 0.50 == 前一条 new

    def test_unaccounted_jump_is_flagged(self):
        controller = _controller()
        controller._record_tuning("grid", "min_signal_quality", 0.45, 0.70,
                                  {"win_rate": 0.3, "total_trades": 20}, "low_win_rate")
        # 下一个写主声称从 0.35 起步——说明中间有一次没登记的写入
        controller._record_tuning("grid", "min_signal_quality", 0.35, 0.40,
                                  {"win_rate": 0.3, "total_trades": 20},
                                  "signal_relaxation:idle_cash_severity")

        gap = _rows(controller)[1].get("chain_gap")
        assert gap, "链条断裂必须被记账，不能静默"
        assert gap["prev_new"] == 0.70 and gap["observed_old"] == 0.35
        assert gap["kind"] in ("unaccounted_write", "restart")

    def test_cross_process_gap_is_labelled_restart(self):
        controller = _controller()
        controller._tuning_ledger.append({
            "ts": (datetime.now() - timedelta(hours=9)).isoformat(),
            "strategy": "grid", "param": "min_signal_quality",
            "old": 0.45, "new": 0.70, "reason": "low_win_rate",
            "source": "auto_tune", "status": "confirmed", "pid": os.getpid() + 1,
        })
        controller._record_tuning("grid", "min_signal_quality", 0.35, 0.40,
                                  {"win_rate": 0.3, "total_trades": 20},
                                  "signal_relaxation:idle_cash_severity")

        gap = _rows(controller)[1]["chain_gap"]
        assert gap["kind"] == "restart", f"跨进程断裂应判为重启，实际 {gap}"

    def test_rows_carry_process_identity(self):
        """账本自带 pid：#210 的日志 proc_role 已证实会说谎，取证不能依赖标签。"""
        controller = _controller()
        controller._apply_adaptive_signal_quality("grid", 0.65, "capital_utilization_engine")

        assert _rows(controller)[0]["pid"] == os.getpid()

    def test_closure_stats_are_queryable(self):
        controller = _controller()
        controller._record_tuning("grid", "min_signal_quality", 0.45, 0.70,
                                  {"win_rate": 0.3, "total_trades": 20}, "low_win_rate")
        controller._record_tuning("grid", "min_signal_quality", 0.35, 0.40,
                                  {"win_rate": 0.3, "total_trades": 20}, "low_win_rate")

        closure = controller.get_tuning_status()["closure"]
        assert closure["rows"] == 2
        assert closure["gapped"] == 1
        assert closure["clean"] == 1


class TestLedgerPersistenceIsTrustworthy:
    """C) 账本文件本身要可信：原子、留存够长、裁掉多少看得见。"""

    class _Storage:
        def __init__(self, db_path):
            self._db_path = db_path

    def _controller_on_disk(self, tmp_path):
        controller = _controller()
        controller.sqlite_storage = self._Storage(str(tmp_path / "trading.db"))
        # 缓存键必须整条删掉：`hasattr` 判据下显式置 None 等于「已算过 ⇒ 路径就是 None」，
        # 账本会静默不落盘（生产里 __init__ 从不预设该键，所以落盘正常）。
        del controller._tuning_ledger_path_cache
        return controller

    def test_persist_is_atomic_when_replace_fails(self, tmp_path, monkeypatch):
        controller = self._controller_on_disk(tmp_path)
        controller._record_tuning("grid", "min_signal_quality", 0.45, 0.50,
                                  {"win_rate": 0.3, "total_trades": 20}, "low_win_rate")
        path = controller._tuning_ledger_path_value()
        before = json.loads(open(path, encoding="utf-8").read())
        assert len(before["ledger"]) == 1

        def boom(src, dst):
            raise PermissionError(13, "simulated concurrent reader")

        monkeypatch.setattr(os, "replace", boom)
        controller._record_tuning("grid", "min_signal_quality", 0.50, 0.55,
                                  {"win_rate": 0.3, "total_trades": 20}, "low_win_rate")
        monkeypatch.undo()

        # 裸 open(path,"w") 会先把文件截断再失败 ⇒ 账本直接丢史
        after = json.loads(open(path, encoding="utf-8").read())
        assert len(after["ledger"]) == 1, f"失败的写入不得破坏既有账本，实际 {after['ledger']}"

    def test_retention_holds_more_than_fifty_rows(self, tmp_path):
        controller = self._controller_on_disk(tmp_path)
        for i in range(60):
            controller._record_tuning("grid", "min_signal_quality", 0.10 + i * 0.001,
                                      0.11 + i * 0.001, {"win_rate": 0.3, "total_trades": 20},
                                      "low_win_rate")

        payload = json.loads(open(controller._tuning_ledger_path_value(), encoding="utf-8").read())
        assert len(payload["ledger"]) >= 60, (
            f"50 行上限把审计轨迹裁掉了：{len(payload['ledger'])}")
        assert payload.get("dropped_rows", 0) == 0

    def test_dropped_rows_are_reported(self, tmp_path):
        controller = self._controller_on_disk(tmp_path)
        for i in range(460):
            controller._tuning_ledger.append({
                "ts": datetime.now().isoformat(), "strategy": "grid",
                "param": "min_signal_quality", "old": 0.1, "new": 0.2,
                "reason": "low_win_rate", "source": "auto_tune", "status": "confirmed",
            })
        controller._persist_tuning_ledger()

        payload = json.loads(open(controller._tuning_ledger_path_value(), encoding="utf-8").read())
        assert payload["dropped_rows"] == 60, payload.get("dropped_rows")
        assert len(payload["ledger"]) == payload["retention"]

    def test_restore_reads_back_everything_persisted(self, tmp_path):
        controller = self._controller_on_disk(tmp_path)
        for i in range(120):
            controller._record_tuning("grid", "min_signal_quality", 0.10 + i * 0.001,
                                      0.11 + i * 0.001, {"win_rate": 0.3, "total_trades": 20},
                                      "low_win_rate")
        persisted = len(json.loads(open(controller._tuning_ledger_path_value(),
                                        encoding="utf-8").read())["ledger"])

        restored = self._controller_on_disk(tmp_path)
        restored._restore_tuning_ledger()

        assert len(restored._tuning_ledger) == persisted == 120, (
            f"恢复窗口比落盘窗口短 ⇒ 重启即静默丢账（落盘 {persisted} / 恢复 "
            f"{len(restored._tuning_ledger)}）")

    def test_idle_evaluation_cycle_does_not_rewrite_the_ledger(self, tmp_path, monkeypatch):
        """无状态变化就不重落盘：sync 文件写在事件循环上（#57/#65 同一课）。"""
        controller = self._controller_on_disk(tmp_path)
        controller._record_tuning("grid", "min_signal_quality", 0.45, 0.50,
                                  {"win_rate": 0.3, "total_trades": 20}, "low_win_rate")
        calls = []
        real = AdaptiveController._persist_tuning_ledger

        def spy(self, *a, **k):
            calls.append(1)
            return real(self, *a, **k)

        monkeypatch.setattr(AdaptiveController, "_persist_tuning_ledger", spy)
        controller._count_trades_since = lambda strategy, since: 0
        controller._evaluate_pending_tunings({"grid": {"win_rate": 0.30}})

        assert not calls, "仍在观察窗内的空评估不应重写账本文件"


class TestSchedulerAutoRecoveryUsesAuthoritativeSetter:
    """D) P3-3 自动恢复曾是第二个裸写点（直改 config 字典 + except: pass）。"""

    class _Strat:
        def __init__(self, trend):
            self.trend = trend

    class _Snapshot:
        def __init__(self, strategies):
            self.strategies = strategies

    class _StubScheduler:
        def __init__(self, controller):
            from orchestration.scheduler._analysis import AnalysisMixin

            self.__class__ = type("_StubScheduler", (AnalysisMixin,), {})
            self.adaptive_controller = controller
            self.intelligent_agent = None
            self.strategy_manager = None
            self.config = controller.config

    def test_p3_3_write_lands_in_the_ledger(self):
        controller = _controller()
        controller.config["strategies"]["grid"]["min_signal_quality"] = 0.60
        scheduler = self._StubScheduler(controller)

        asyncio.run(scheduler._auto_recover_declining_strategies(
            self._Snapshot({"grid": self._Strat("declining")}), 1, 20.0))

        rows = _rows(controller)
        assert rows, "P3-3 自动恢复的阈值写入必须进账本"
        assert rows[-1]["source"] == "auto_recovery"
        assert rows[-1]["direction"] == "loosen"
        assert rows[-1]["new"] < 0.60
        assert controller.config["strategies"]["grid"]["min_signal_quality"] == rows[-1]["new"]

    def test_no_raw_dict_write_remains_in_the_recovery_path(self):
        src = open(os.path.join(ROOT, "orchestration", "scheduler", "_analysis.py"),
                   encoding="utf-8").read()
        assert '["min_signal_quality"] = ' not in src, (
            "阈值写点必须收敛到 _apply_adaptive_signal_quality，否则账本永远闭合不了")
        assert "_apply_adaptive_signal_quality" in src


class Test256ProcessIdentityIsNotStolenByImport:
    """#256：引擎进程导入 dashboard_api 后，整进程日志被改标成 dashboard。

    实盘反证（trading_2026-11-23.log，pid=64316＝heartbeat.json 的引擎 PID）：
    该进程 2933 行全部标 `dashboard`，`engine` 0 行——首行即 dashboard.engine:__init__:331。
    """

    def test_dashboard_identity_is_gated_behind_entry_script(self):
        src = open(os.path.join(ROOT, "dashboard_api.py"), encoding="utf-8").read()
        assert "claim_process_identity" in src, (
            "dashboard_api 必须走带入口判据的身份申请，不能在 import 期无条件 configure")
        assert 'logger.configure(extra={"proc_role": "dashboard"' not in src, (
            "模块级 logger.configure 会把导入它的引擎进程一起改标")

    @staticmethod
    def _role_now():
        from loguru import logger

        seen = []
        sink = logger.add(lambda m: seen.append(m.record), level="DEBUG")
        try:
            logger.info("#251 identity probe")
        finally:
            logger.remove(sink)
        return seen[-1]["extra"].get("proc_role")

    def test_claim_only_applies_for_the_matching_entry_script(self, monkeypatch):
        from kernel.unified_layer import StructuredLogger
        from loguru import logger

        monkeypatch.setattr(sys, "argv", [os.path.join(ROOT, "main.py")])
        logger.configure(extra={"proc_role": "engine", "pid": 1})
        assert StructuredLogger.claim_process_identity("dashboard", "dashboard_api.py") is False
        assert self._role_now() == "engine", "被引擎导入时不得改写整进程身份"

        monkeypatch.setattr(sys, "argv", [os.path.join(ROOT, "dashboard_api.py")])
        assert StructuredLogger.claim_process_identity("dashboard", "dashboard_api.py") is True
        assert self._role_now() == "dashboard"
