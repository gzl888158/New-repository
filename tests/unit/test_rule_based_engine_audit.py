"""rule_based_engine 审计回归测试：条件缓存指纹覆盖、min_confidence 门控顺序、
值域重叠边界逻辑、import_rules_json 裸列表格式。"""
import json

from decision.rule_based_engine import (
    Rule,
    RuleActionType,
    RuleBasedEngine,
)


def _engine(**rule_cfg):
    return RuleBasedEngine({"rule_engine": {"cache_enabled": True, **rule_cfg}})


def _reject_rule(rule_id="r_pos", field="current_position_count", op=">", value=5,
                 priority=100, min_confidence=0.0, weight=1.0):
    return Rule(
        rule_id=rule_id,
        name=rule_id,
        condition={"field": field, "operator": op, "value": value},
        action=RuleActionType.REJECT,
        priority=priority,
        min_confidence=min_confidence,
        weight=weight,
    )


def test_cache_fingerprint_covers_referenced_fields():
    """P1-1: 风控字段变化时必须使缓存失效，不能命中陈旧 REJECT 判定。"""
    engine = _engine()
    engine.add_rule(_reject_rule())

    base = {"symbol": "BTC-USDT-SWAP", "direction": "buy",
            "price": 100.0, "quantity": 1.0, "confidence": 0.9}

    # 首次：position_count=6 > 5 → 匹配 REJECT
    res_match = engine.evaluate({**base, "current_position_count": 6})
    assert len(res_match) == 1

    # 相同 5 个基础字段，但风控字段降到 4 → 不应命中缓存，不应 REJECT
    res_nomatch = engine.evaluate({**base, "current_position_count": 4})
    assert len(res_nomatch) == 0, "cache must key on referenced risk field, not stale verdict"


def test_cache_hit_respects_min_confidence_gate():
    """P1-2: min_confidence 门控必须在写缓存之前；缓存命中不得绕过门控。"""
    engine = _engine()
    engine.add_rule(_reject_rule(field="price", op=">", value=50, min_confidence=0.8))

    # confidence 0.5 < 0.8 → 条件虽匹配但被门控抑制
    data = {"symbol": "BTC-USDT-SWAP", "direction": "buy",
            "price": 100.0, "quantity": 1.0, "confidence": 0.5}

    first = engine.evaluate(data)
    assert len(first) == 0
    # 相同数据再次评估（缓存命中）——仍须被门控，不能返回 REJECT
    second = engine.evaluate(data)
    assert len(second) == 0, "cache hit must not bypass min_confidence gate"


def test_cache_hit_counts_and_carries_weight():
    """P1-2: 缓存命中应与首次评估一致——递增 matched_count 且携带真实 score。"""
    engine = _engine()
    rule = _reject_rule(field="price", op=">", value=50, weight=3.0)
    engine.add_rule(rule)

    data = {"symbol": "BTC-USDT-SWAP", "direction": "buy",
            "price": 100.0, "quantity": 1.0, "confidence": 0.9}

    first = engine.evaluate(data)
    assert len(first) == 1
    count_after_first = rule.matched_count

    second = engine.evaluate(data)  # 缓存命中
    assert len(second) == 1
    assert rule.matched_count == count_after_first + 1, "cache hit must increment matched_count"


def test_value_ranges_complementary_do_not_overlap():
    """P3: x<0.15 与 x>=0.15 是互补区间，相接于单点但不重叠。"""
    lt = {"field": "confidence", "operator": "<", "value": 0.15}
    gte = {"field": "confidence", "operator": ">=", "value": 0.15}
    assert RuleBasedEngine._value_ranges_overlap(lt, gte) is False


def test_value_ranges_inclusive_touch_overlaps():
    """边界点同属两个闭区间时才算重叠。"""
    lte = {"field": "confidence", "operator": "<=", "value": 0.15}
    gte = {"field": "confidence", "operator": ">=", "value": 0.15}
    assert RuleBasedEngine._value_ranges_overlap(lte, gte) is True


def test_value_ranges_genuine_overlap():
    lt = {"field": "confidence", "operator": "<", "value": 0.5}
    gte = {"field": "confidence", "operator": ">=", "value": 0.3}
    assert RuleBasedEngine._value_ranges_overlap(lt, gte) is True


def test_import_rules_json_accepts_bare_list(tmp_path):
    """P2: 顶层为规则列表的 JSON 应可导入，而非 AttributeError。"""
    engine = _engine()
    rules = [{
        "rule_id": "r_a", "name": "A",
        "condition": {"field": "price", "operator": ">", "value": 1},
        "action": "reject",
    }]
    path = tmp_path / "rules_list.json"
    path.write_text(json.dumps(rules), encoding="utf-8")

    engine.import_rules_json(str(path))
    assert engine.get_rule("r_a") is not None


def test_import_rules_json_accepts_dict_wrapper(tmp_path):
    engine = _engine()
    payload = {"rules": [{
        "rule_id": "r_b", "name": "B",
        "condition": {"field": "price", "operator": ">", "value": 1},
        "action": "reject",
    }]}
    path = tmp_path / "rules_dict.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    engine.import_rules_json(str(path))
    assert engine.get_rule("r_b") is not None


def test_remove_rule_clears_version_history():
    """P3-4: remove_rule 应清理版本历史，避免陈旧条目泄漏。"""
    engine = _engine()
    rule = _reject_rule()
    engine.add_rule(rule)
    engine.update_rule("r_pos", {"priority": 90})  # 触发一次版本快照
    assert engine.get_rule_versions("r_pos")

    engine.remove_rule("r_pos")
    assert engine.get_rule_versions("r_pos") == []
