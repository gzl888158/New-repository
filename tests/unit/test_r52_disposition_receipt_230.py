"""第52轮 P1 #230：`risk/global_risk.py` 的处置必须逐条留下回执，不许只留承诺。

实盘取证（第 50 轮）：`global_risk` 一天写出 **287** 行「已承诺动作」的告警
（`Position loss … exceeds threshold` / `exceeds full close threshold` /
`Reducing position by 50%` / `Full close threshold reached` / `auto-closing` /
`reducing 50%` / `Reducing {symbol} by N% due to single symbol limit`），
但其中命中手动开单豁免的那一批在 `_close_position`/`_reduce_position` 门口被
**静默吞掉**：`_close_position` 裸 `return`（连返回值都没有），`_reduce_position`
`return False` 而三个调用点（`_check_position_risk` 强平距离分支、单品种上限分支、
`_handle_position_loss`）根本不消费返回值。全天唯一的处置回执只有 17:00:19 熔断那一条。

后果不是亏钱，是**取证不可证伪**：看板上「承诺减仓」与「实际什么都没做」长得一模一样，
而 `is_protected_symbol()` 的 CRITICAL 是 300 s 限频的——287 行承诺对最多每币种每日
288 条中的极少几条，两者数量级不匹配，无法逐条对齐。

**How to apply**：断言只读日志面与返回值契约，全部 mock，绝不真下单。
`_reduce_position` 的返回类型**必须是 bool**：把它改成返回 verdict 字符串会让
`_reduce_all_positions.reduce_one` 里 `verdict = "reduced" if acted else ...`
对非空字符串恒真 ⇒ 把「已跳过」报成「已减仓」（#221 同族的语义反转陷阱）。
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from loguru import logger

from kernel.manual_override_scope import set_protected_symbols
from kernel.models import Position
from risk.global_risk import VERDICT_PREFIXES, GlobalRiskControl

SYMBOL = "MANUAL-USDT-SWAP"


@pytest.fixture(autouse=True)
def _clean_registry():
    set_protected_symbols(set())
    yield
    set_protected_symbols(set())


@pytest.fixture
def caplog():
    """收集 (level, message)，格式自定 ⇒ 不注册任何文件 sink（#209）。"""
    lines = []
    sink_id = logger.add(
        lambda msg: lines.append((msg.record["level"].name, str(msg))),
        format="{level}|{message}",
        level="DEBUG",
        enqueue=False,
    )
    try:
        yield lines
    finally:
        logger.remove(sink_id)


def _config():
    return {
        "trading": {
            "max_drawdown": 0.25, "daily_max_loss": 0.03, "hourly_max_loss": 0.02,
            "weekly_max_loss": 0.06, "max_consecutive_losses": 5,
        },
        "risk": {
            "margin_call_threshold": 0.8, "margin_warning_threshold": 0.6,
            "position_loss_threshold": 0.5, "full_close_threshold": 0.8,
            "circuit_breakers": {
                "btc_movement_threshold": 0.08, "btc_movement_window": 300,
                "liquidation_volume_threshold": 100, "liquidation_window": 300,
                "api_timeout": 30, "network_timeout": 30,
            },
        },
        "sqlite": {"db_path": ":memory:"},
    }


def _position(symbol=SYMBOL, upl=-9.0, margin=10.0, qty=500.0):
    return Position(
        symbol=symbol, side="long", quantity=qty, avg_cost=0.0101, mark_price=0.00999,
        unrealized_pnl=upl, margin=margin, leverage=10, maintenance_margin_rate=0.005,
        notional_usd=500.0, liquidation_price=0.0,
    )


def _grc(positions, executor=None, place_result=None):
    okx = MagicMock()
    okx.get_positions.return_value = [{"instId": p.symbol} for p in positions]
    okx._parse_position.side_effect = lambda raw: next(
        p for p in positions if p.symbol == raw["instId"])
    okx.get_account_info.return_value = {"totalEq": "200"}
    okx.contracts_to_coins.return_value = 0.5
    okx.place_reduce_market.return_value = place_result if place_result is not None else {"sCode": "0"}
    grc = GlobalRiskControl(_config(), redis_cache=MagicMock(), okx_client=okx)
    if executor is not None:
        grc.set_order_executor(executor)
    return grc


def _receipts(lines, action=None):
    out = []
    for level, msg in lines:
        if "DISPOSITION[" not in msg:
            continue
        if action is not None and f"DISPOSITION[{action}]" not in msg:
            continue
        out.append((level, msg))
    return out


def test_close_skip_leaves_receipt_and_no_order():
    """豁免命中：动作一侧必须零动单（回执断言见下一条）。"""
    grc = _grc([_position()])
    grc.set_manual_override_symbols({SYMBOL})
    asyncio.run(grc._close_position(_position(), ratio=1.0))
    assert grc.okx_client.place_reduce_market.call_count == 0


def test_close_skip_receipt_names_the_verdict(caplog):
    grc = _grc([_position()])
    grc.set_manual_override_symbols({SYMBOL})
    asyncio.run(grc._close_position(_position(), ratio=1.0))
    got = _receipts(caplog, "close")
    assert len(got) == 1, f"豁免跳过必须恰好一行回执，实际 {len(got)}: {got}"
    assert "skipped:manual_override" in got[0][1]
    assert SYMBOL in got[0][1]


PROMISE_MARKS = (
    "exceeds threshold", "exceeds full close threshold", "Full close threshold reached",
    "Reducing position by 50%", "auto-closing", "reducing 50%", "due to single symbol limit",
)


def test_close_announcement_and_receipt_are_one_to_one(caplog):
    """#230 的核心可证伪判据：每一行「承诺动作」的告警后面必须紧跟同币种的回执。

    判据不用「承诺行数 == 回执行数」：同一次动作可以被外层与 `_handle_position_loss`
    各承诺一次（实盘 287 行/日里就有这种双层），行数相等会是巧合而不是性质。
    """
    grc = _grc([_position()])
    grc.set_manual_override_symbols({SYMBOL})
    asyncio.run(grc._check_position_risk())

    promised = [(i, m) for i, (_, m) in enumerate(caplog) if any(k in m for k in PROMISE_MARKS)]
    assert promised, "本用例依赖承诺行存在；若谓词失效请先修谓词"
    orphan = []
    for i, msg in promised:
        window = [m for _, m in caplog[i + 1:i + 4]]
        if not any("DISPOSITION[" in w and SYMBOL in w for w in window):
            orphan.append(msg)
    assert not orphan, f"{len(promised)} 行承诺中 {len(orphan)} 行没有回执 ⇒ 处置不可审计: {orphan[:2]}"


def test_close_returns_verdict_string():
    """调用方要能问出「到底做没做」——回执同时必须是返回值。"""
    grc = _grc([_position()])
    grc.set_manual_override_symbols({SYMBOL})
    verdict = asyncio.run(grc._close_position(_position(), ratio=1.0))
    assert isinstance(verdict, str) and verdict.startswith("skipped:"), verdict


def test_zero_quantity_close_leaves_receipt(caplog):
    """数量为零也是处置结论，不得裸 return（今天这条路无痕）。"""
    grc = _grc([_position(qty=0.0)])
    verdict = asyncio.run(grc._close_position(_position(qty=0.0), ratio=1.0))
    assert verdict.startswith("skipped:"), verdict
    assert len(_receipts(caplog, "close")) == 1
    assert grc.okx_client.place_reduce_market.call_count == 0


def test_executor_acceptance_is_info_not_warning(caplog):
    """真下单成功不得和失败共用 WARNING 级别，否则告警级别失去含义（#149 家族）。"""
    executor = MagicMock()
    executor.handle_signal = AsyncMock()
    grc = _grc([_position()], executor=executor)
    verdict = asyncio.run(grc._close_position(_position(), ratio=1.0))
    assert verdict.startswith("submitted:"), verdict
    assert executor.handle_signal.call_count == 1
    got = _receipts(caplog, "close")
    assert len(got) == 1 and got[0][0] == "INFO", got


def test_direct_rejection_receipt_carries_scode(caplog):
    # 51008=保证金不足（非限频码；50011/50013/50014 会换 key 重试，走的是另一个出口）
    grc = _grc([_position()], place_result={"_failed": True, "sCode": "51008", "sMsg": "insufficient margin"})
    verdict = asyncio.run(grc._close_position(_position(), ratio=1.0))
    assert verdict.startswith("rejected:"), verdict
    assert "51008" in verdict, "拒单码必须进回执，否则又是一条无法归因的失败（#142 同族）"
    got = _receipts(caplog, "close")
    assert len(got) == 1, got
    assert got[0][0] == "ERROR", f"拒单/失败不得与成功同级（#149 家族）：{got}"


def test_rate_limited_exhaustion_is_failed(caplog):
    """三次都被限频 ⇒ 出口是 failed:，不是 submitted:（与 #180 缓解预算同一把尺子）。"""
    grc = _grc([_position()], place_result={"_failed": True, "sCode": "50013", "sMsg": "rate limit"})
    verdict = asyncio.run(grc._close_position(_position(), ratio=1.0))
    assert verdict.startswith("failed:"), verdict
    assert len(_receipts(caplog, "close")) == 1
    assert grc.okx_client.place_reduce_market.call_count == 3
    assert grc.okx_client._rotate_key.call_count >= 1


def test_reduce_skip_leaves_receipt_but_keeps_bool_contract(caplog):
    """回执照留；返回值仍是 bool——改成字符串会让 reduce_one 把跳过报成已减仓。"""
    grc = _grc([_position()])
    grc.set_manual_override_symbols({SYMBOL})
    acted = asyncio.run(grc._reduce_position(_position(), 0.5))
    assert acted is False, f"bool 契约不得破坏，实际 {type(acted)} {acted!r}"
    got = _receipts(caplog, "reduce")
    assert len(got) == 1 and "skipped:manual_override" in got[0][1], got


def test_reduce_success_receipt_is_info(caplog):
    executor = MagicMock()
    executor.handle_signal = AsyncMock()
    grc = _grc([_position()], executor=executor)
    acted = asyncio.run(grc._reduce_position(_position(), 0.5))
    assert acted is True
    got = _receipts(caplog, "reduce")
    assert len(got) == 1 and got[0][0] == "INFO", got
    assert "submitted:order_executor" in got[0][1]


def test_receipts_are_not_throttled(caplog):
    """300 s 限频的豁免 CRITICAL 不能顶替逐条回执，否则仍无法与承诺对齐。"""
    grc = _grc([_position()])
    grc.set_manual_override_symbols({SYMBOL})

    async def _run():
        await grc._reduce_position(_position(), 0.5)
        await grc._reduce_position(_position(), 0.5)
        await grc._close_position(_position(), ratio=1.0)

    asyncio.run(_run())
    assert len(_receipts(caplog, "reduce")) == 2
    assert len(_receipts(caplog, "close")) == 1
    guard_lines = [m for _, m in caplog if "[manual-override-scope]" in m]
    assert len(guard_lines) <= 1, "豁免 CRITICAL 自身仍应限频，回执负责逐条对齐"


def test_receipt_lines_carry_action_symbol_and_ratio(caplog):
    """回执必须自带绝对数（#210：无数值的行不可证伪）。"""
    grc = _grc([_position()])
    grc.set_manual_override_symbols({SYMBOL})
    asyncio.run(grc._reduce_position(_position(), 0.35))
    text = " ".join(m for _, m in _receipts(caplog, "reduce"))
    assert SYMBOL in text and "35" in text, text


def test_verdict_vocabulary_is_closed(caplog):
    """词汇表封闭：新分支只能复用四类前缀，不许再发明「成功」的同义词（③ 口径的一部分）。"""
    grc = _grc([_position()])

    async def _run():
        await grc._reduce_position(_position(), 0.5)      # submitted
        await grc._close_position(_position(qty=0.0), 1.0)  # skipped:zero
        grc.set_manual_override_symbols({SYMBOL})
        await grc._close_position(_position(), 1.0)      # skipped:manual_override

    asyncio.run(_run())
    verdicts = []
    for _, msg in _receipts(caplog):
        tail = msg.split("verdict=", 1)
        assert len(tail) == 2, f"回执缺 verdict= 字段: {msg}"
        verdicts.append(tail[1].split()[0])
    assert verdicts, "没有任何回执"
    bad = [v for v in verdicts if not v.startswith(VERDICT_PREFIXES)]
    assert not bad, f"词汇表外的回执前缀: {bad}"


def test_verdict_prefix_table_is_the_closed_set():
    """词汇表本身也必须可证伪：导入常量再自证等于自己，会退化成恒真（#132 家族）。"""
    assert VERDICT_PREFIXES == ("submitted:", "skipped:", "rejected:", "failed:")


def test_unknown_verdict_raises_instead_of_logging_it():
    """发明新的「成功」同义词时宁可炸，也不要悄悄多一种说法（③ 口径的执行侧）。"""
    grc = _grc([_position()])
    with pytest.raises(ValueError):
        grc._disposition("close", _position(), "done:probably")
