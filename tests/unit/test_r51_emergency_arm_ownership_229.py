"""#229（第 51 轮）— 框架外手动仓不得替引擎自武装 L0，但也不得把它从风险判据里抹掉。

实盘失败模式（2026-11-21 只读取证，截止 20:55:59）：
03:14:36 `data/kill_switch_state.json` 被引擎自己武装 —— `enabled_by=risk_monitor:direction`、
`value=1.0000 > 0.6000`。触发者是一笔**用户手动** UP-USDT-SWAP 多单（144 张，名义 343–354 USDT，
已 ≥ 权益 139–145 USDT），它先被 `Orphan position tracked`  Adopt 进 `get_all_positions()`，
再进 `_check_direction_risk`（`core/risk_monitor.py:395`，无归属过滤）。#145 的
`exposure_scale=min(1, 名义/权益)` 使「一笔 ≥ 权益的单边仓」**必然**得 1.00，
于是 L0 冻结 17h18m44s：1623 次 `RiskGate BLOCKED`、21 次 `Mitigation NOT executed`、
43 条送不达的 CRITICAL。

关键不对称：引擎冻住自己的开仓，**降不了**主要由用户持仓构成的账户风险——它只会把
「处置」变成「僵住」，而且因为手动仓不会自己消失，L0 也就不会自己解除。

口径（决策 ⑨ 的落点，本模块用测试把它钉死）：
1. **判据不动**：框架外名义继续进评分、继续报 CRITICAL/emergency——抹掉它就是拿看不见换安静
   （#145/#154 的方向相反，恒真是病，视而不见不是药）。
2. **只武装动作加归属前提**：`enable_kill_switch` 是持仓驱动路径的唯一正门
   （`core/risk_mitigation.py:249`；其余门是操作者与 EquityMonitor/L5，与持仓归属无关）。
   引擎自有名义占比 < 15% ⇒ 不自武装，回执 `skipped:foreign_only_exposure`。
   15% 沿用 `_check_direction_risk` 里「名义 < 权益×15% 不算实质风险」同一把尺子。
   作用域只限**名义占比族**（direction/concentration/correlation，即 #145 那条
   `min(1, 名义/权益)` 算术）；margin/drawdown/liquidity 量的是账户级资金状态，
   volatility/leverage 取的是持仓 max——拦掉它们就是凭空削防线，方向比 03:14:36 更坏。
3. **r117d 起豁免表即外部（12-05 升级）**：交易所按 instId 聚合持仓，`strategy_name` 只能
   证明「该品种有引擎记录」，不能证明聚合名义的份额归属；22:33 跟单 ETH 9,455 名义因此被
   整本记成 ema_trend。豁免表内 symbol 一律判外部，与 `AccountManager.foreign_upl` 的 OR
   口径一致；未登记品种仍按自有（fail-open 到保护侧）。
4. **拿不到就放行**：持仓管理器缺失/异常 ⇒ 照旧武装（保守侧＝多做一次保护），并把原因写进
   回执说明，不留静默。
"""
import pytest
from types import SimpleNamespace

from core import risk_exposure_ownership as owner
from core.risk_monitor import (
    MitigationAction,
    RealTimeRiskMonitor,
    RiskAlertLevel,
    RiskDimension,
    RiskEvent,
)
from kernel import manual_override_scope as mos

# 2026-11-21 03:14:36 实盘主角：手动 UP 多单，名义 353.90 ≥ 权益 145.28
UP = "UP-USDT-SWAP"
UP_NOTIONAL = 353.90
ETH = "ETH-USDT-SWAP"
ETH_NOTIONAL = 200.00


@pytest.fixture(autouse=True)
def _clean_override_scope():
    """进程级可变状态：豁免表与拦截限频表进出都清零。

    否则上一条测试用 `time.time()` 打的时间戳会让「t0=1_000_000 的首次调用必须可见」
    变成假阴性——限频表里存着一个远晚于 t0 的时间戳，谓词恒判「仍在窗口内」。
    """
    mos.set_protected_symbols(set())
    owner._notice_ts.clear()
    yield
    mos.set_protected_symbols(set())
    owner._notice_ts.clear()


def _pos(symbol, notional_usd, *, strategy_name="", side_value="long"):
    """PositionSnapshot 的最小面：名义走 #153 首选口径 `notional_usd`，避免取数分支干扰断言。"""
    return SimpleNamespace(
        symbol=symbol,
        side=SimpleNamespace(value=side_value),
        quantity=144.0,
        mark_price=0.0,
        leverage=10.0,
        margin=notional_usd / 10.0,
        notional_usd=notional_usd,
        strategy_name=strategy_name,
    )


class FakeRiskGate:
    def __init__(self):
        self.enable_calls = []

    def enable_kill_switch(self, reason: str = "", by: str = "") -> None:
        self.enable_calls.append({"reason": reason, "by": by})

    def is_kill_switch_enabled(self) -> bool:
        return False


class FakePositionManager:
    def __init__(self, positions, *, raises=False):
        self._positions = list(positions)
        self._raises = raises

    def get_all_positions(self):
        if self._raises:
            raise RuntimeError("position book unavailable")
        return list(self._positions)


def _monitor(tmp_path, *, positions):
    mon = RealTimeRiskMonitor({
        "system": {"data_dir": str(tmp_path / "data")},
        "risk_monitor": {"auto_mitigation": {"emergency_stop_min_hits": 1}},
    })
    gate = FakeRiskGate()
    mon.inject_dependencies(risk_gate=gate, position_manager=positions)
    mon._mitigation_cooldown = 0.0
    mon._max_mitigations_per_hour = 10 ** 6
    return mon, gate


def _event(dimension=RiskDimension.DIRECTION, value=1.0, threshold=0.6):
    return RiskEvent(
        event_id="evt-229", event_type=f"risk_{dimension.value}", level=RiskAlertLevel.EMERGENCY,
        dimension=dimension, value=value, threshold=threshold,
        mitigation=MitigationAction.EMERGENCY_STOP, message="direction risk: 100.00%",
    )


# ═══════════════ 实盘重放：一笔 ≥ 权益的手动单不该冻死引擎 ═══════════════

async def test_031436_replay_foreign_only_book_does_not_arm(tmp_path):
    """豁免表内、无引擎归属证据的一笔大仓把 direction 顶到 1.00 ⇒ 只能报警，不能自锁 L0。"""
    mos.set_protected_symbols({UP})
    mon, gate = _monitor(tmp_path, positions=FakePositionManager([_pos(UP, UP_NOTIONAL)]))
    event = _event()

    await mon._execute_mitigation(event)

    assert gate.enable_calls == [], "框架外名义单独不得武装 L0（03:14:36 的成因）"
    assert event.mitigation_result == "skipped:foreign_only_exposure", "不武装也必须留诚实回执"


async def test_account_level_dimension_still_arms(tmp_path):
    """作用域边界：margin 量的是账户级资金状态，与「名义是谁开的」无关 ⇒ 不在门禁范围内。

    把它一起拦下来＝在真正超杠杆的账户上取消保护，方向比 03:14:36 更坏，所以必须钉住。
    """
    mos.set_protected_symbols({UP})
    mon, gate = _monitor(tmp_path, positions=FakePositionManager([_pos(UP, UP_NOTIONAL)]))
    event = _event(dimension=RiskDimension.MARGIN, value=0.95, threshold=0.85)

    await mon._execute_mitigation(event)

    assert len(gate.enable_calls) == 1, "非名义占比族维度不得被 #229 门禁顺带削弱"
    assert event.mitigation_result == "executed:kill_switch_frozen"


async def test_suppression_still_emits_an_observable_warning(tmp_path):
    """少做一次保护比误动更危险（#115/#230 同族）：拦下来必须有 WARNING，且带两个数。"""
    from loguru import logger

    mos.set_protected_symbols({UP})
    mon, _gate = _monitor(tmp_path, positions=FakePositionManager([_pos(UP, UP_NOTIONAL)]))
    captured = []
    sink_id = logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        await mon._execute_mitigation(_event())
    finally:
        logger.remove(sink_id)

    text = "".join(captured)
    assert "Mitigation NOT executed: emergency_stop" in text
    assert "353.90" in text, "外部名义数额必须可读，否则回执不可证伪"


async def test_suppression_is_not_charged_to_the_mitigation_budget(tmp_path):
    """#180 口径：没动的动作不吃小时预算，否则空分支又会挡住真要冻结开仓的那一次。"""
    from core.risk_mitigation import _consumes_mitigation_budget

    mos.set_protected_symbols({UP})
    mon, _gate = _monitor(tmp_path, positions=FakePositionManager([_pos(UP, UP_NOTIONAL)]))
    event = _event()

    await mon._execute_mitigation(event)

    assert _consumes_mitigation_budget(event.mitigation_result) is False


# ═══════════════ 判据不动：框架外名义继续进评分、继续报急 ═══════════════

async def test_scoring_is_untouched_by_the_gate(tmp_path):
    """决策 ⑨＝「拦武装、不拦判据」：同一笔外部仓的 direction 仍然是 1.00/emergency。

    若把外部名义从评分里摘掉（口径 A），账户真实风险就在看板和账本上一起消失，且
    `strategy_name == ""` 并不能证明仓不是引擎的（#86）——那会变成系统性少保护。
    """
    mos.set_protected_symbols({UP})
    mon, gate = _monitor(tmp_path, positions=FakePositionManager([_pos(UP, UP_NOTIONAL)]))

    score = mon._check_direction_risk()

    assert score.score == 1.0
    assert score.level is RiskAlertLevel.EMERGENCY
    assert gate.enable_calls == []


# ═══════════════ 反向边界：该武装的仍然要武装 ═══════════════

async def test_unregistered_engine_book_arms_exactly_as_before(tmp_path):
    """豁免表为空 + 真实引擎署名 ⇒ 行为与改前逐字一致（未登记＝不改变语义）。"""
    mon, gate = _monitor(tmp_path, positions=FakePositionManager([
        _pos(UP, UP_NOTIONAL, strategy_name="grid"),
    ]))

    await mon._execute_mitigation(_event())

    assert len(gate.enable_calls) == 1
    assert gate.enable_calls[0]["by"] == "risk_monitor:direction"


async def test_mixed_book_arms_when_engine_share_is_material(tmp_path):
    """混合簿：引擎自有名义占 20/55 ⇒ 过 15% 门槛，照旧冻结（保守侧＝多做一次保护）。"""
    mos.set_protected_symbols({UP})
    mon, gate = _monitor(tmp_path, positions=FakePositionManager([
        _pos(UP, UP_NOTIONAL), _pos(ETH, ETH_NOTIONAL, strategy_name="grid"),
    ]))

    await mon._execute_mitigation(_event())

    assert len(gate.enable_calls) == 1, "自有敞口已经是实质风险来源，不该被同簿的手动仓豁免掉"


async def test_engine_position_on_a_protected_symbol_is_foreign_after_r117d(tmp_path):
    """12-05 升级：同一 instId 的引擎记录不能证明聚合名义归属 ⇒ 豁免表内一律外部。

    22:33 实盘：跟单 ETH 空单 9,455 名义（exposure_equity_ratio 12.27）因 22:01 引擎
    ema_trend 空单仍在账本里被整本署名，旧 AND 口径把 99.9% 外部名义算成自有 ⇒ L0。
    """
    mos.set_protected_symbols({ETH})
    mon, gate = _monitor(tmp_path, positions=FakePositionManager([
        _pos(ETH, ETH_NOTIONAL, strategy_name="grid"),
    ]))
    event = _event()

    await mon._execute_mitigation(event)

    assert gate.enable_calls == []
    assert event.mitigation_result == "skipped:foreign_only_exposure"


async def test_fail_open_when_the_book_is_unavailable(tmp_path):
    """取不到持仓＝说不清归属，此时按更保守的一侧走：照旧武装，并把原因留在回执里。"""
    mon, gate = _monitor(tmp_path, positions=FakePositionManager([], raises=True))
    event = _event()

    await mon._execute_mitigation(event)

    assert len(gate.enable_calls) == 1
    assert event.mitigation_result == "executed:kill_switch_frozen"


async def test_fail_open_when_no_position_manager_is_injected(tmp_path):
    """生产里 `_position_manager` 可能为 None：门禁不得把一个从未被归属过滤过的路径改成不冻。"""
    mon, gate = _monitor(tmp_path, positions=None)

    await mon._execute_mitigation(_event())

    assert len(gate.enable_calls) == 1


# ═══════════════ 纯判据层：可单测、不发 REST、不碰账本 ═══════════════

def test_gate_scope_is_exactly_the_notional_share_family():
    """作用域清单本身要可证伪：新增维度必须是有意的决定，不能顺手扩大拦截面。"""
    assert owner.NOTIONAL_SHARE_DIMENSIONS == frozenset({"direction", "concentration", "correlation"})
    for account_level in ("margin", "drawdown", "liquidity", "volatility", "leverage"):
        assert account_level not in owner.NOTIONAL_SHARE_DIMENSIONS


def test_ownership_split_matches_r117d_or_rule():
    from core.risk_exposure_ownership import classify_exposure_ownership

    XRP = "XRP-USDT-SWAP"
    SOL = "SOL-USDT-SWAP"
    book = [
        _pos(UP, UP_NOTIONAL),                              # 豁免内 → 外部
        _pos(ETH, ETH_NOTIONAL, strategy_name="grid"),      # 未登记 + 真实归属 → 自有
        _pos(XRP, 50.0, strategy_name="sync"),              # 豁免内 + 占位行 → 外部
        _pos(SOL, 100.0, strategy_name="sync"),             # 未登记 + sync 占位行 → 外部（r117d）
    ]
    mos.set_protected_symbols({UP, XRP})
    own = classify_exposure_ownership(
        book, notional_of=lambda p: p.notional_usd, protected=mos.protected_symbols())

    assert own.foreign_notional == pytest.approx(UP_NOTIONAL + 50.0 + 100.0)
    assert own.own_notional == pytest.approx(ETH_NOTIONAL)
    assert own.total_notional == pytest.approx(UP_NOTIONAL + ETH_NOTIONAL + 50.0 + 100.0)
    assert own.foreign_symbols == (SOL, UP, XRP)
    # 边界：未登记 + 真实策略署名 = 自有（豁免表未登记不改变语义）；空/sync 占位行一律
    # 外部——引擎台账里没有它的开仓记录（#116 D5/#86）。#129 liveness 与豁免表登记是
    # 「登记过的手动仓」这半边的前置条件。


def test_arm_gate_requires_material_engine_share_of_the_same_book():
    from core.risk_exposure_ownership import classify_exposure_ownership

    def _ownership(own_usd, foreign_usd):
        book = []
        if own_usd:
            book.append(_pos(ETH, own_usd, strategy_name="grid"))
        if foreign_usd:
            book.append(_pos(UP, foreign_usd))
        return classify_exposure_ownership(
            book, notional_of=lambda p: p.notional_usd, protected={UP})

    allow, detail = _ownership(0.0, UP_NOTIONAL).allow_emergency_stop_arm()
    assert allow is False and "353.90" in detail

    allow, _ = _ownership(60.0, UP_NOTIONAL).allow_emergency_stop_arm()   # 60/413.9 ≈ 0.145
    assert allow is False

    allow, _ = _ownership(60.0, 300.0).allow_emergency_stop_arm()         # 60/360 ≈ 0.167
    assert allow is True


def test_empty_book_fails_open_to_the_protected_side():
    """空簿/零名义时没有「外部敞口」可谈：门禁不得反向变成一个永不冻结的死开关。"""
    from core.risk_exposure_ownership import classify_exposure_ownership

    ownership = classify_exposure_ownership(
        [], notional_of=lambda p: p.notional_usd, protected={UP})

    allow, detail = ownership.allow_emergency_stop_arm()
    assert allow is True
    assert "empty" in detail or "0.00" in detail


def test_arm_suppression_notice_is_throttled():
    """拦截每 60s 触发一次：回执每次落账本，日志限频，否则 WARNING 通道又变成 #232。"""
    from core.risk_exposure_ownership import note_emergency_arm_suppressed

    t0 = 1_000_000.0
    detail = "own=0.00 foreign=353.90 share=0.000"
    assert note_emergency_arm_suppressed("emergency_stop for risk_direction", detail, now=t0) is True
    assert note_emergency_arm_suppressed("emergency_stop for risk_direction", detail, now=t0 + 60) is False
    assert note_emergency_arm_suppressed("emergency_stop for risk_direction", detail, now=t0 + 301) is True
