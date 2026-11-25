# -*- coding: utf-8 -*-
"""r85（台账#378）：最低保证金门槛要按账户算，但尺子只能有一把、且写在规则层。

= 实盘成因（取证：docs/ops/_r85_thirdparty_signal_processor_005613.txt ＋ 11-26 漏斗计数）=
`decision/rule_based_engine.py:1078` 把 `risk_min_margin` 写成绝对值 50 USDT
（`condition={"field":"margin_after","operator":"<","value":50}`，描述「交易后可用保证金低于
50USDT 时拒绝」）。当前账户 totalEq≈28.9、可用≈22.1 USDT ⇒ **可用保证金怎么花都不可能 ≥ 50**，
该规则对 nano 账户恒真＝一条永久关死开仓的墙。11-26 00:41 起 35 分钟漏斗里
`reason=rule_risk_min_margin` 3 条（SUI-USDT spot_grid ×2、ARB trend ×1），是聚焦路径的**终点站**。

11-26 00:56:13 另一个会话（未提交、未装载）在 `services/signal_processor.py` 的判决循环里加了
    min_margin_floor = min(50.0, max(5.0, available * 0.5))
    if rule.rule_id == "risk_min_margin" and enriched.get("margin_after", -1) >= min_floor: continue
意图正确（小账户按可用资金下探、大账户维持 50），形状不对：**在调用方绕过规则**——
规则表里那条 REJECT 还写着 50，`update_rule` 的版本历史/性能统计/冲突检测都看不见这次放行，
`rule_gate_liveness.py` 的字段归因也看不到新门槛；下一个改门槛的人只会改规则值，两边同时生效＝
两把尺。而 `core/capital_adaptive_allocator.py:158` 早就有 `is_nano`（`equity <= 500`）这类
账户分层的先例，门槛本该由「数据 + 规则」表达，不该由 if 特判表达。

= 本文件的判据 =
* 规则引擎支持字段对字段比较（`value_field`）；引用字段缺失/非数**回落到字面量 50**
  （fail-closed：读不到账户＝最严门槛＝不开仓，绝不因缺字段变成 0 而放行）。
* `risk_min_margin` 的默认模板声明 `value=50` ＋ `value_field="min_margin_after"`，
  描述同步改掉，不许「注释说自适应、规则写 50」。
* 门槛公式只有一个定义处（`utils/margin_floor.py`），且**有界**：
  `min(cap=50, max(floor=5, available*ratio=0.5))`；`available<=0` 或读不到 ⇒ cap（最严）。
  cap 是「不严于历史 50」的天花板，ratio>1 必须夹紧——配置只能收紧、不能把门槛压到 0。
* 判决循环里不许再出现对 `risk_min_margin` 的特判（第三方的 `continue` 必须被吸收掉）。
* 配对判据（#369 纪律）：本文件 test_ 定义 10 个；其中走新分支的＝value_field 比较 ×3、
  公式 ×5（含夹紧/回落）、结构面 ×2。**没有**任何用例把「门槛调到 0」当预期结果。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from decision.rule_based_engine import (  # noqa: E402
    Rule, RuleActionType, RuleBasedEngine, RuleGroupCategory,
)
from utils.margin_floor import min_margin_after_floor  # noqa: E402


def _rule(condition):
    return Rule(rule_id="t", name="t", condition=condition, action=RuleActionType.REJECT,
                priority=100, group=RuleGroupCategory.RISK)


def _fire(condition, data):
    # evaluate_condition 回 (matched, score)；REJECT 的判据只有 matched
    return _rule(condition).evaluate_condition(data, {})[0]


# ---------------------------------------------------------------------------
# 引擎：字段对字段
# ---------------------------------------------------------------------------
def test_value_field_makes_the_threshold_dynamic():
    """改前必红：字面量 50 时 12 会被判「低于门槛」而拒单。"""
    cond = {"field": "margin_after", "operator": "<", "value": 50,
            "value_field": "min_margin_after"}
    assert not _fire(cond, {"margin_after": 12.0, "min_margin_after": 11.05}), \
        "账户自适应门槛没生效，仍按 50 拒单"
    assert _fire(cond, {"margin_after": 9.0, "min_margin_after": 11.05})


def test_missing_reference_falls_back_to_the_strictest_literal():
    """读不到可用资金＝门槛回落到 50（fail-closed），而不是 0 放行。"""
    cond = {"field": "margin_after", "operator": "<", "value": 50,
            "value_field": "min_margin_after"}
    assert _fire(cond, {"margin_after": 12.0}), "门槛缺失时放行＝拿「不知道」当「可以开仓」"


@pytest.mark.parametrize("bad", [None, "", "abc", {}, []])
def test_unusable_reference_does_not_raise_and_stays_fail_closed(bad):
    cond = {"field": "margin_after", "operator": "<", "value": 50,
            "value_field": "min_margin_after"}
    assert _fire(cond, {"margin_after": 12.0, "min_margin_after": bad}) is True


def test_default_rule_declares_the_pair():
    rule = next(r for r in RuleBasedEngine().load_default_templates()
                if r.rule_id == "risk_min_margin")
    assert rule.condition["value"] == 50
    assert rule.condition.get("value_field") == "min_margin_after", \
        "规则仍是裸绝对值＝nano 账户永久开不了仓（#378 未修）"
    assert "自适应" in rule.description, "描述还写死 50USDT＝读规则的人会算错"


# ---------------------------------------------------------------------------
# 门槛公式：有界、可配、fail-closed
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("available,want", [
    (22.1, 11.05),   # 实测可用保证金：留一半
    (200.0, 50.0),   # 大账户＝历史 50 不变（cap 是天花板）
    (3.0, 5.0),      # 极小账户也有绝对下限
    (0.0, 50.0),     # 读不到＝最严
    (-12.0, 50.0),   # 负数＝最严
    (None, 50.0),    # 空值＝最严
])
def test_floor_formula_is_bounded_and_fail_closed(available, want):
    got = min_margin_after_floor(available, {})
    assert abs(got - want) < 1e-6, (available, got, want)


def test_formula_does_not_move_r84_intent():
    """00:56 那份未提交改动的公式必须在同样输入下给出同样的数（吸收而非覆盖）。"""
    for available in (22.1, 47.4, 60.0, 500.0, 5.5, 1.0):
        theirs = min(50.0, max(5.0, available * 0.5))
        assert abs(min_margin_after_floor(available, {}) - theirs) < 1e-9, available


def test_config_can_only_tighten_the_cap():
    tight = {"risk": {"min_margin_after": {"equity_ratio": 0.9}}}
    assert abs(min_margin_after_floor(22.1, tight) - 19.89) < 1e-6
    # 荒谬配置不许把门槛压到默认值以下：坏键各回各的默认，整条规则不因一个坏键失效
    wild = {"risk": {"min_margin_after": {"equity_ratio": 9.9, "cap_usdt": 1e9, "floor_usdt": -5}}}
    loose = {"risk": {"min_margin_after": {"equity_ratio": 0.0, "floor_usdt": 0.0, "cap_usdt": 0.1}}}
    for avail in (22.1, 3.0, 200.0, 0.0, None):
        base = min_margin_after_floor(avail, {})
        assert min_margin_after_floor(avail, wild) >= base, (avail, "wild")
        assert min_margin_after_floor(avail, loose) >= base, (avail, "loose")
    assert min_margin_after_floor(3.0, wild) == 5.0
    assert min_margin_after_floor(22.1, loose) == 11.05


def test_non_mapping_config_is_not_a_crash():
    assert min_margin_after_floor(22.1, None) == 11.05
    assert min_margin_after_floor(22.1, {"risk": []}) == 11.05


# ---------------------------------------------------------------------------
# 结构面：判决循环不许再有特判
# ---------------------------------------------------------------------------
def _src(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_the_gate_loop_has_no_min_margin_special_case():
    src = _src("services/signal_processor.py")
    block = src[src.index("def _run_rule_gate("):src.index("def _build_regime_gate_authorization(")]
    assert 'enriched["min_margin_after"]' in block, "门槛没进注入面＝规则永远拿不到引用字段"
    assert 'rule_id == "risk_min_margin"' not in block, "判决循环里还留着对单条规则的特判＝第二把尺"
    assert "min_margin_floor" not in block, "局部变量门槛没被吸收进注入值"
    assert "from utils.margin_floor import" in src, "门槛公式在调用方另写了一份"


def test_the_formula_is_defined_once():
    src = _src("utils/margin_floor.py")
    assert src.count("def min_margin_after_floor(") == 1
    hostiles = ["from core", "from services", "import core", "import services",
                "open(", "requests"]
    for h in hostiles:
        assert h not in src, f"门槛尺子引入了 {h}＝utils 反向依赖/碰盘"
