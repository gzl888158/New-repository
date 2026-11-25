"""#143 B：规则引擎风控门活性检查工具（scripts/ops/rule_gate_liveness.py）覆盖。

全只读：不碰 data/、不碰交易所、不写日志。测试全部用内存字符串与内存引擎，
杜绝任何实盘 I/O。

三组断言各钉一个真相：
  A 组 = 字段收集与注入集合提取（静态归因的正确性）；
  B 组 = 日志跳过行聚合（运行时「规则被 fail-open 跳过」的权威证据）；
  C 组 = 活性判定（确认失效 vs 疑似静默失效，退出码 0/2）。
"""
import importlib.util
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(
        name, _ROOT / "scripts" / "ops" / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rgl = _load("rule_gate_liveness", "rule_gate_liveness.py")

from decision.rule_based_engine import RuleBasedEngine, RuleActionType  # noqa: E402


# ── A 组：静态归因 ─────────────────────────────────────────────

def test_collect_condition_fields_flat():
    assert rgl.collect_condition_fields(
        {"field": "margin_after", "operator": "<", "value": 50}
    ) == {"margin_after"}


def test_collect_condition_fields_nested_and_or_not():
    cond = {"and": [
        {"or": [{"field": "a"}, {"field": "b"}]},
        {"not": {"field": "c"}},
    ]}
    assert rgl.collect_condition_fields(cond) == {"a", "b", "c"}


def test_gate_injected_fields_exact():
    # 与 services/signal_processor.py:_run_rule_gate 的显式注入保持一致；
    # 若有人新增/删除注入字段，这里会红——那是故意的（提示同步更新工具认知）。
    # #143 A 起多注入 margin_after；#378 起多注入 min_margin_after。
    # 后者**不进** collect_condition_fields：fail-open 守卫若把它当必需字段，
    # 「读不到门槛」就会变成「跳过 REJECT」＝放行开仓；引擎侧的回落是字面量 50（更严）。
    assert rgl.gate_injected_fields() == {
        "confidence", "leverage", "direction", "quantity", "current_position_count",
        "margin_after", "min_margin_after"}


# ── B 组：运行时跳过聚合 ───────────────────────────────────────

_LOG_SAMPLE = """\
2026-11-18 00:00:26.597 | DEBUG    | - | services.signal_processor:_run_rule_gate:589 - Rule risk_min_margin skipped (field missing, fail-open)
2026-11-18 00:02:42.235 | DEBUG    | - | services.signal_processor:_run_rule_gate:589 - Rule risk_min_margin skipped (field missing, fail-open)
2026-11-18 00:09:26.487 | DEBUG    | - | services.signal_processor:_run_rule_gate:589 - Rule risk_daily_loss_limit skipped (field missing, fail-open)
2026-11-18 00:10:00.000 | INFO     | - | services.signal_processor:_run_rule_gate:591 - Rule risk_max_exposure rejected (unrelated line, must be ignored)
"""


def test_parse_skip_lines_aggregates_by_rule():
    agg = rgl.parse_skip_lines(_LOG_SAMPLE)
    assert agg["risk_min_margin"]["count"] == 2
    assert agg["risk_min_margin"]["first"] == "2026-11-18 00:00:26.597"
    assert agg["risk_min_margin"]["last"] == "2026-11-18 00:02:42.235"
    assert agg["risk_daily_loss_limit"]["count"] == 1
    assert "risk_max_exposure" not in agg  # 那行是 reject 不是 skip


def test_parse_skip_lines_empty():
    assert rgl.parse_skip_lines("nothing here\n") == {}


# ── C 组：活性判定 ─────────────────────────────────────────────

def _reject_rules():
    engine = RuleBasedEngine()
    return [(r.rule_id, rgl.collect_condition_fields(r.condition))
            for r in engine.load_default_templates()
            if r.action == RuleActionType.REJECT]


def test_reject_inventory_has_expected_rules():
    rules = dict(_reject_rules())
    assert "risk_min_margin" in rules
    assert rules["risk_min_margin"] == {"margin_after"}
    assert "risk_daily_loss_limit" in rules
    assert "daily_loss_pct" in rules["risk_daily_loss_limit"]
    assert "risk_max_exposure" in rules
    assert "exposure" in rules["risk_max_exposure"]


def test_assess_no_skips_and_all_injected_is_healthy():
    injected = {"margin_after", "daily_loss_pct", "exposure"}
    exit_code, _ = rgl.assess(
        [("risk_min_margin", {"margin_after"})], injected, {})
    assert exit_code == 0


def test_assess_confirmed_inert_via_skips():
    # 字段已注入、但运行时仍被跳过 ⇒ 确认失效（例如注入后依然缺值的极端场景）
    injected = {"margin_after"}
    exit_code, lines = rgl.assess(
        [("risk_min_margin", {"margin_after"})], injected,
        {"risk_min_margin": {"count": 404, "first": "t0", "last": "t1"}})
    assert exit_code == 2
    assert any("risk_min_margin" in l for l in lines)


def test_assess_suspected_silent_inert():
    # 字段不在注入集合里、也无跳过行 ⇒ 疑似静默失效（恒假路径，连 DEBUG 都没有）
    injected = {"confidence", "leverage", "direction", "quantity", "current_position_count"}
    exit_code, lines = rgl.assess(
        [("risk_daily_loss_limit", {"daily_loss_pct"})], injected, {})
    assert exit_code == 2
    assert any("risk_daily_loss_limit" in l and "疑似" in l for l in lines)


def test_assess_rule_with_all_fields_injected_is_not_flagged():
    injected = {"exposure", "confidence", "leverage", "direction", "quantity",
                "current_position_count"}
    exit_code, lines = rgl.assess(
        [("risk_max_exposure", {"exposure"})], injected, {})
    assert exit_code == 0
    assert lines == []
