"""#449：`position_loss_warning` 的尺子量的是 0.5%，不是它自己写的 50%。

供数链（四段全是实盘代码，逐点核过，非夹具）：
  dashboard/engine.py:815        `pnl_pct=round(upl / (margin …) * 100, 2)`  ← 百分数
  dashboard/engine.py:877        `"pnl_pct": p.pnl_pct`                       ← get_position_distribution 原样透出
  eval/alert_evaluator.py:315/320 `max_pos_loss = max(…, abs(pnl_pct))` → `metrics["position_loss_pct"]`
  monitoring/alert_registry.py:265-278 `threshold=0.5, comparison="gte", description="单仓位亏损超过 50%"`

⇒ 浮亏 ≥0.5% 的仓位一律报成「亏损超过 50%」。今日实测（`data/alert_delivery.jsonl`，
   12:28 普查）：131 条 `ALERT_POSITION_LOSS_WARNING`，value 0.60–8.81（95 个不同值、中位 2.69），
   **无一 ≥50**；threshold 恒为 0.5；其中 121 条已被升级成 CRITICAL（300 s 冷却 × 升级窗口
   3600 s / ≥3 次 ⇒ 一小时 12 次触发必然升级）；131 条 delivery 全是 `no_channel_configured`（＝#448）。

修法选阈值侧（0.5 → 50.0）而不是供数侧：那份百分数是 dashboard 持仓表共用的（前端同字段），
动它牵连面比动一条阈值大；本规则是这条链上唯一按小数写阈值的。
抑制面＝修后今日 131 条全部不再触发（告警量下降＝削弱类，已签字）。
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from eval.alert_evaluator import _collect_account_metrics
from monitoring.alert_registry import AlertSeverity, get_alert_registry

RULE = "position_loss_warning"
METRIC = "position_loss_pct"

# 今日真实读数（data/alert_delivery.jsonl 里 95 个不同值的等分位抽样）
LIVE_VALUES = (0.60, 1.52, 2.06, 2.69, 3.90, 8.05, 8.81)

# 单位家族：值从哪个表达式来就是哪个口径；只有本仓 `eval/alert_evaluator.py` 亲自产出的指标
PRODUCED_UNITS = {
    "drawdown_pct": "fraction",       # :336 ← risk_status.json current_drawdown（磁盘实测 0.0015 量级）
    "daily_loss_pct": "fraction",     # :330 abs(realized)/equity
    "hourly_loss_pct": "fraction",    # :127 abs(hour_pnl)/equity
    "margin_rate": "fraction",        # :325 ← engine.py:459 (equity - used_margin)/equity
    "win_rate": "fraction",           # :159 wins/total
    "memory_usage_pct": "percent",    # :179 psutil.virtual_memory().percent
    "cpu_usage_pct": "percent",       # :180 psutil.cpu_percent()
    METRIC: "percent",                # :320 ← engine.py:815 upl/margin*100
}


def _registry():
    reg = get_alert_registry()
    reg.reset()
    reg.clear_cooldowns()
    return reg


def _rule(name=RULE):
    for rule in _registry()._rules.values():
        if rule.name == name:
            return rule
    raise AssertionError(f"rule {name} not registered")


def _position(symbol="SUI-USDT-SWAP", pnl_pct=-7.64, margin=3.59, upl=-0.2741):
    """形状取自 dashboard/engine.py:866-884（get_position_distribution 的 positions 元素）。"""
    return {
        "symbol": symbol, "symbol_base": symbol.split("-")[0], "inst_type": "SWAP",
        "side": "long", "quantity": 4.1, "entry_price": 0.6641, "mark_price": 0.5924,
        "liq_price": 0.0, "margin": margin, "unrealized_pnl": upl, "pnl_pct": pnl_pct,
        "leverage": 3, "strategy": "trend", "strategy_display": "趋势",
        "risk_score": 20.0, "risk_level": "caution", "notional": 2.43,
    }


class _Engine:
    """dashboard/engine.py 的最小可替身：只暴露 _collect_account_metrics 实际调用的三个方法。"""

    def __init__(self, positions):
        self._positions = positions

    def get_account_snapshot(self):
        return SimpleNamespace(
            total_equity=178.94,        # 今日实盘权益（注资后）
            margin_ratio=0.9435,        # 小数口径：(equity - used_margin)/equity
            realized_pnl_today=0.0,     # 置 0 以免本用例牵进 daily_loss_limit
        )

    def get_position_distribution(self):
        return {"positions": self._positions, "distribution": {}}

    def get_risk_dashboard(self):
        return {"risk_metrics": {"current_drawdown": 0.0}}


def test_pnl_pct_is_born_as_a_percent_in_the_dashboard_engine():
    """单位口径钉在出生地：改 engine.py:815 的 *100 必须让本文件一起变红。"""
    src = (Path(__file__).resolve().parents[2] / "dashboard" / "engine.py").read_text(
        encoding="utf-8", errors="replace"
    )
    assert re.search(r"pnl_pct=round\([^=]*\*\s*100,\s*2\)", src), (
        "engine.py 里 pnl_pct 不再是百分数口径 ⇒ PRODUCED_UNITS 与 position_loss_warning "
        "阈值都要重新核对（#449 的成因就是两侧口径没对齐）"
    )


def test_producer_emits_percent_not_fraction():
    metrics = _collect_account_metrics(_Engine([_position(pnl_pct=-7.64)]))
    assert metrics[METRIC] == pytest.approx(7.64)


def test_a_sub_percent_loss_is_not_a_50_percent_loss():
    assert RULE not in {a.rule_name for a in _registry().evaluate({METRIC: 0.60})}, (
        "0.60 是「亏 0.6%」还是「亏 0.6 倍」取决于阈值单位；按规则文本（超过 50%）它不该触发"
    )


@pytest.mark.parametrize("value", LIVE_VALUES)
def test_every_value_seen_live_today_is_below_the_advertised_threshold(value):
    fired = [a for a in _registry().evaluate({METRIC: value}) if a.rule_name == RULE]
    assert not fired, f"value={value} 是浮亏 {value}% 而不是 {value * 100}%，按文本不应触发"


def test_the_real_producer_shape_does_not_alert():
    """端到端：真实 dashboard 形状 → 真实采集函数 → 真实规则表。"""
    metrics = _collect_account_metrics(_Engine([_position(pnl_pct=-7.64)]))
    fired = [a for a in _registry().evaluate(metrics) if a.rule_name == RULE]
    assert not fired, f"position_loss_pct={metrics[METRIC]} 触发了「超过 50%」"


def test_a_genuine_50_percent_loss_still_alerts():
    """收紧不能把真事件一起关掉：50% 必须仍然出声。"""
    fired = [a for a in _registry().evaluate({METRIC: 50.0}) if a.rule_name == RULE]
    assert fired, "阈值对齐后真正的 50% 单仓亏损仍应触发"


@pytest.mark.parametrize("metric", sorted(PRODUCED_UNITS))
def test_rule_threshold_matches_the_unit_its_producer_emits(metric):
    """单位契约门：规则文本里写的百分数必须等于阈值在该指标单位下的值。"""
    checked = 0
    for rule in _registry()._rules.values():
        if rule.metric != metric:
            continue
        m = re.search(r"(\d+(?:\.\d+)?)\s*%", rule.description or "")
        if not m:
            continue
        checked += 1
        quoted = float(m.group(1))
        expected = quoted / 100.0 if PRODUCED_UNITS[metric] == "fraction" else quoted
        assert rule.threshold == pytest.approx(expected), (
            f"{rule.name}: metric={metric} 供数是 {PRODUCED_UNITS[metric]}，"
            f"文本说 {quoted}% 却用 threshold={rule.threshold} 比较 "
            f"（应为 {expected}）——两侧口径不一致即 #449"
        )
    assert checked, f"{metric} 没有带百分数文本的规则，PRODUCED_UNITS 需要更新"


def test_the_unit_bug_self_amplifies_into_critical():
    """升级面：冷却 300 s ⇒ 12 次/小时，升级窗口 3600 s/≥3 次 ⇒ 第 3 次起恒为 CRITICAL。"""
    reg = _registry()
    rule = _rule()
    assert rule.severity is AlertSeverity.WARNING
    assert rule.cooldown_seconds == 300
    now = time.time()
    reg._trigger_times[rule.name] = [now - 1200.0, now - 600.0]
    severity, escalated = reg._record_trigger_and_escalate(rule, now)
    assert escalated and severity is AlertSeverity.CRITICAL


def test_the_firehose_never_reaches_the_trading_gate():
    """131 条/日虽响，但 actions 里没有暂停类动作 ⇒ 未下发 global_pause（#449 不是资金面）。"""
    rule = _rule()
    pause_actions = {"pause_trading", "pause_new_entries", "pause_trading_1h"}
    assert rule.actions == ["notify_admin"]
    assert not (set(rule.actions) & pause_actions)
