"""exit_reason 归因补全单元测试（#7）。

历史事故：2026-08 有 510 条平仓 exit_reason 为空/伪 close，归因统计长期失真。
规则：能从 signal_type 推断的必须映射到标准原因码；无线索时显式 "unknown"，
禁止空字符串、禁止伪装成 "close"。
"""

from core.trade_journal import TradeJournal


def test_infer_known_reasons():
    assert TradeJournal._infer_exit_reason("grid_stop_loss") == "stop_loss"
    assert TradeJournal._infer_exit_reason("take_profit_2") == "take_profit"
    assert TradeJournal._infer_exit_reason("reversal_signal") == "reversal_partial_exit"
    assert TradeJournal._infer_exit_reason("profit_lock") == "profit_lock_breakeven"
    assert TradeJournal._infer_exit_reason("trailing_grid_exit") == "trailing_stop"
    assert TradeJournal._infer_exit_reason("liquidation") == "liquidation"
    assert TradeJournal._infer_exit_reason("margin_call_alert") == "liquidation"
    assert TradeJournal._infer_exit_reason("strategy_exit") == "exit_signal"
    assert TradeJournal._infer_exit_reason("grid_trade") == "grid_layer_exit"
    assert TradeJournal._infer_exit_reason("reduce_position") == "risk_reduce"
    assert TradeJournal._infer_exit_reason("orphaned_cleanup") == "orphan_cleanup"
    assert TradeJournal._infer_exit_reason("ghost_close") == "ghost_close"
    assert TradeJournal._infer_exit_reason("rebalance") == "rebalance"


def test_infer_unknown_is_explicit():
    """无任何线索时必须返回显式 unknown，不得返回空串或 close。"""
    assert TradeJournal._infer_exit_reason("") == "unknown"
    assert TradeJournal._infer_exit_reason("unrelated_signal_x") == "unknown"
    assert TradeJournal._infer_exit_reason(None) == "unknown"


def test_stop_priority_over_tp():
    """止损关键词优先（复合 signal_type 时止损归因不被止盈吞掉）。"""
    assert TradeJournal._infer_exit_reason("tp_then_stop_loss") == "stop_loss"
