# -*- coding: utf-8 -*-
"""r114（台账#495）：规则门 order_min_quantity 的 0.001 绝对硬底。

= 成因（r113 观察窗登记）=
`decision/rule_based_engine.py` 的默认规则 `order_min_quantity` 写成
`condition={"field":"quantity","operator":"<","value":0.001}`，在任何品种上
按「base 数量 < 0.001」拒单。BTC-USDT-SWAP 的 minSz=0.0001 张、ctVal=0.01，
~$6.1 万价位下引擎正常信号量级 0.00016–0.00019 base（名义 ~$10）⇒ 结构性
被这条规则拦死，永远到不了决策校验器。而 `decision/decision_validator.py`
（#494 已修）对**所有过 process_signal 的信号**统一执行「qty<=0 → 
INVALID_QUANTITY」与「qty < minSz×ctVal（按合约规格折算）→ QUANTITY_TOO_SMALL」
⇒ 品种最小量已有唯一权威尺，规则层的 0.001 是第二把尺：对 BTC 过严（~10×），
对 SUI 之类 minSz×ctVal≈0.1 的品种反而过松。

= 本文件的判据 =
* `order_min_quantity` 只保留**结构校验**语义：非正数量拒绝（`quantity <= 0`）。
* 品种最小数量一律交 `decision/decision_validator.py`（ctVal 折算）执行，
  规则层不再持有任何绝对数量底线。
* 绿钉：qty=0 与负数量在改前/改后都必须被本规则拒绝——放宽不得连结构性
  垃圾（零/负数量）也放出去。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from decision.rule_based_engine import RuleBasedEngine  # noqa: E402


def _rejected_by_min_qty(quantity):
    """取工厂默认模板里的 order_min_quantity 规则，对只含该规则的引擎评估一次。"""
    engine = RuleBasedEngine({"rule_engine": {"cache_enabled": False}})
    rule = next(r for r in engine.load_default_templates()
                if r.rule_id == "order_min_quantity")
    engine.add_rule(rule)
    data = {"symbol": "BTC-USDT-SWAP", "direction": "buy", "price": 60800.0,
            "quantity": quantity, "confidence": 0.9}
    return "order_min_quantity" in [r["rule_id"] for r in engine.evaluate(data)]


def test_btc_like_small_base_qty_passes_the_rule():
    """改前必红：BTC ~$10 名义（0.00019 base）被 0.001 硬底拒，到不了校验器。"""
    assert not _rejected_by_min_qty(0.00019), \
        "0.001 绝对硬底仍在＝BTC 结构性无法开仓（#495 未修）；品种最小量应由校验器按 ctVal 折算"


def test_half_milli_boundary_passes_the_rule():
    """改前必红：0.0005 是旧 0.001 门槛之下但品种合规的边界数量。"""
    assert not _rejected_by_min_qty(0.0005), \
        "0.0005 仍被规则层拒＝绝对底线未降级为结构校验"


def test_zero_quantity_still_rejected():
    """绿钉（改前改后都必须拒）：0 数量是结构性无效，不是品种阈值问题。"""
    assert _rejected_by_min_qty(0.0), "零数量被放行＝结构校验被整体撤掉"


def test_negative_quantity_still_rejected():
    """绿钉（改前改后都必须拒）：负数量是结构性无效。"""
    assert _rejected_by_min_qty(-1.0), "负数量被放行＝结构校验被整体撤掉"
