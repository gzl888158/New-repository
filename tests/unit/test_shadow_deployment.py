"""P0-4 影子部署门控测试：状态机 / 门控标准 / vs 基线边际 / 持久化 / fail-closed。"""
from datetime import datetime, timedelta, timezone

from live.shadow_deployment import ShadowGate, metrics_from_paper, sharpe_from_equity_curve

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
GOOD = {"sharpe": 1.5, "drawdown_pct": 5.0, "win_rate": 0.55, "profit_factor": 1.8, "trades": 50}


def _gate(tmp_path, criteria=None):
    g = ShadowGate(str(tmp_path / "shadow.json"))
    g.register("cand-1", params={"v": 2}, criteria=criteria, now=T0)
    return g


class TestShadowGate:
    def test_register_idempotent(self, tmp_path):
        g = _gate(tmp_path, {"min_shadow_hours": 1})
        g.update_metrics("cand-1", GOOD)
        again = g.register("cand-1", params={"v": 3}, now=T0 + timedelta(hours=5))
        assert again["started_at"] == T0.isoformat()  # 影子起点不被重置
        assert again["metrics"] == GOOD

    def test_shadow_period_too_short_blocks(self, tmp_path):
        g = _gate(tmp_path, {"min_shadow_hours": 72})
        g.update_metrics("cand-1", GOOD)
        r = g.evaluate("cand-1", now=T0 + timedelta(hours=10))
        assert not r["approved"] and r["status"] == "shadowing"
        assert any("shadow_hours" in x for x in r["reasons"])

    def test_full_pass_approves(self, tmp_path):
        g = _gate(tmp_path, {"min_shadow_hours": 72})
        g.update_metrics("cand-1", GOOD)
        r = g.evaluate("cand-1", now=T0 + timedelta(hours=80))
        assert r["approved"] and r["status"] == "approved" and r["reasons"] == []

    def test_insufficient_trades_rejected_after_period(self, tmp_path):
        g = _gate(tmp_path, {"min_shadow_hours": 24, "min_trades": 30})
        g.update_metrics("cand-1", {**GOOD, "trades": 5})
        r = g.evaluate("cand-1", now=T0 + timedelta(hours=30))
        assert not r["approved"] and r["status"] == "rejected"
        assert any("trades 5 < 30" in x for x in r["reasons"])

    def test_bad_metrics_rejected(self, tmp_path):
        g = _gate(tmp_path, {"min_shadow_hours": 1})
        g.update_metrics("cand-1", {"sharpe": -0.5, "drawdown_pct": 35.0,
                                    "win_rate": 0.3, "profit_factor": 0.8, "trades": 100})
        r = g.evaluate("cand-1", now=T0 + timedelta(hours=2))
        assert r["status"] == "rejected"
        assert len(r["reasons"]) >= 3  # sharpe/drawdown/profit_factor 多点拦截

    def test_baseline_margin(self, tmp_path):
        g = ShadowGate(str(tmp_path / "s.json"))
        g.register("c", criteria={"min_shadow_hours": 10, "baseline_sharpe_margin": 0.1},
                   baseline_sharpe=1.0, now=T0)
        g.update_metrics("c", {**GOOD, "sharpe": 1.05})  # 1.05 < 1.0*1.1
        r = g.evaluate("c", now=T0 + timedelta(hours=2))
        assert not r["approved"] and any("baseline" in x for x in r["reasons"])
        g.update_metrics("c", {**GOOD, "sharpe": 1.2})
        assert g.evaluate("c", now=T0 + timedelta(hours=12))["approved"]

    def test_promote_gating_and_idempotent(self, tmp_path):
        g = _gate(tmp_path, {"min_shadow_hours": 72})
        assert not g.promote("cand-1")["promoted"]  # shadowing 不可晋升
        g.update_metrics("cand-1", GOOD)
        g.evaluate("cand-1", now=T0 + timedelta(hours=80))
        assert g.promote("cand-1")["promoted"]
        assert g.promote("cand-1")["promoted"]  # 幂等

    def test_promote_rejected_blocked(self, tmp_path):
        g = _gate(tmp_path, {"min_shadow_hours": 1})
        g.update_metrics("cand-1", {"sharpe": -1, "drawdown_pct": 99, "win_rate": 0,
                                    "profit_factor": 0, "trades": 0})
        g.evaluate("cand-1", now=T0 + timedelta(hours=2))
        r = g.promote("cand-1")
        assert not r["promoted"] and "not approved" in r["reason"]

    def test_persistence_roundtrip(self, tmp_path):
        g = _gate(tmp_path, {"min_shadow_hours": 1})
        g.update_metrics("cand-1", GOOD)
        g.evaluate("cand-1", now=T0 + timedelta(hours=2))
        g2 = ShadowGate(str(tmp_path / "shadow.json"))
        rec = g2.status()["cand-1"]
        assert rec["status"] == "approved" and rec["metrics"] == GOOD

    def test_missing_candidate_fail_closed(self, tmp_path):
        g = ShadowGate(str(tmp_path / "shadow.json"))
        assert not g.evaluate("ghost")["approved"]
        assert not g.promote("ghost")["promoted"]
        assert not g.update_metrics("ghost", GOOD)


class TestPaperIntegration:
    """与 paper_trading_bridge 绩效口径的适配。"""

    def test_metrics_from_paper_maps_units(self):
        perf = {"max_drawdown_pct": 6.5, "win_rate_pct": 58.0,
                "profit_factor": 1.6, "closed_trades_count": 42}
        curve = [{"total_equity": 10000 + i * 12} for i in range(10)]
        m = metrics_from_paper(perf, curve)
        assert m["drawdown_pct"] == 6.5              # 已是百分数，不重复换算
        assert m["win_rate"] == 0.58                # 0-100 → 0-1
        assert m["trades"] == 42 and m["profit_factor"] == 1.6
        assert m["sharpe"] is not None and m["sharpe"] > 0

    def test_metrics_from_empty_paper_fail_closed(self, tmp_path):
        m = metrics_from_paper({}, [])
        assert m["sharpe"] is None and m["trades"] == 0
        g = ShadowGate(str(tmp_path / "s.json"))
        g.register("c", criteria={"min_shadow_hours": 0}, now=T0)
        g.update_metrics("c", m)
        assert not g.evaluate("c", now=T0 + timedelta(hours=1))["approved"]

    def test_sharpe_needs_enough_points(self):
        assert sharpe_from_equity_curve([{"total_equity": 100}]) is None
        assert sharpe_from_equity_curve([{"total_equity": 100}] * 8) is None  # 零波动
        assert sharpe_from_equity_curve([{"bad": 1}] * 8) is None  # 字段缺失

    def test_paper_metrics_pass_gate_end_to_end(self, tmp_path):
        g = ShadowGate(str(tmp_path / "s.json"))
        g.register("v2", criteria={"min_shadow_hours": 24}, now=T0)
        perf = {"max_drawdown_pct": 4.0, "win_rate_pct": 60.0,
                "profit_factor": 2.0, "closed_trades_count": 60}
        curve = [{"total_equity": 10000 + i * 25} for i in range(20)]
        g.update_metrics("v2", metrics_from_paper(perf, curve))
        r = g.evaluate("v2", now=T0 + timedelta(hours=30))
        assert r["approved"] and g.promote("v2")["promoted"]
