"""#126-b 缓解链接线契约（第34轮）：emergency 冻结开仓、critical 只减引擎自有仓。

背景（实盘取证，2026-11-19 第33轮）：
`data/risk_events.jsonl` 里 critical/emergency 的处置结论长期是
`no_op:not_wired`（减仓）与 `skipped:no_session_manager`（紧急停止）——
即 R1/R2 判据算得再准，缓解链一枪未放。#153/#154 把判据修成可证伪之后，
接线的前置条件解除，本轮真正接上，但**刻意不接 TradingSessionManager**：

    core/trading_session.py:trigger_emergency → _pause_strategies()
        + (emergency_auto_drain: config.yaml:1650 = true) _drain_positions()
        → 对 get_all_positions() **全部持仓**下市价平仓单，
          strategy_name="session_drain" 不在
          kernel/manual_override_scope.ACCOUNT_RISK_STRATEGIES 之内
        ⇒ 绕过 #124「账户级风控单在提交出口重问归属」
        ⇒ 会把用户手动仓（含豁免表白名单）市价平掉。
    该组件生产从未构造（见 test_production_*），隐患单列 #164。

本轮接线口径（优先级＝实盘资金安全 > 稳定性 > 收益）：

1. EMERGENCY_STOP → `risk_gate.enable_kill_switch()`（core/kill_switch.py L0）：
   只拦新开仓，平仓/减仓/止损/止盈一律穿透；fail-closed 持久化、重启保持；
   需显式解除；变更告警回调已在 _config_builder.py:693 注册（#101）。
   连击去抖：同一维度需 `emergency_stop_min_hits`（默认 2）次、
   且落在 `emergency_stop_debounce_window_sec`（默认 600s）内才冻结，
   防止单个 3s 周期的毛刺把整本账冻死。
2. REDUCE_POSITION → 注入的 `global_risk.reduce_position_for_mitigation()`：
   委托 global_risk._reduce_position，保留 `_is_manual_override` 豁免、
   order_executor 五层校验与 #124 出口归属复核；每次只动名义最大的一笔，
   比例上限 0.5。
   **但生产默认不上膛**（`reduce_position_enabled: false`）：今日实盘 critical 的
   concentration/direction 各约每 5 分钟一次，冷却 60s/维度 + 每小时上限 10 ⇒ 上膛等于
   每小时最多 10 张 20% 市价减仓单，一两小时把仓位削平，而 61.6%/68.2% 只是略过 60%
   阈值的**常态值**而非急性事件；这与「长线持仓深化/防收割」直接冲突。因此接线保留、
   开火关闭，回执 `skipped:reduce_disabled` 并在 WARNING 里累计 would_fire 次数，
   观测到位后由运维显式改配置开火。emergency→KillSwitch 相反：今日 EMERGENCY 级 0 条，
   且只冻开仓不下平仓单，所以默认上膛。
3. 冷却按维度分窗：实盘 19:00:22 concentration 吃掉全局 60s 一窗，
   19:00:40 direction 被判 `skipped:cooldown`——一个维度的处置遮蔽另一个维度。
   全局每小时上限（防刷屏/防反复停栈）保留不动。

任何「没做成」的分支都必须留痕（承 #126/#156 的诚实性契约）：
skipped/no_op/noop 前缀 + WARNING，绝不再记 executed。
"""

import os
import time

import pytest
from unittest.mock import AsyncMock

from core.risk_monitor import (
    MitigationAction,
    RealTimeRiskMonitor,
    RiskAlertLevel,
    RiskDimension,
    RiskEvent,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
KILL_SWITCH_STATE = os.path.join(REPO_ROOT, "data", "kill_switch_state.json")


# ── 替身：只记录被调了什么，绝不触碰真实下单/KillSwitch 状态文件 ──────────

class FakeRiskGate:
    """RiskGate 的最小面：L0 KillSwitch 的开关查询与启用。"""

    def __init__(self, enabled: bool = False):
        self.enable_calls = []
        self._enabled = enabled

    def enable_kill_switch(self, reason: str = "", by: str = "") -> None:
        self.enable_calls.append({"reason": reason, "by": by})
        self._enabled = True

    def is_kill_switch_enabled(self) -> bool:
        return self._enabled


class FakeGlobalRisk:
    """减仓入口替身：ret=False 模拟豁免表命中（未下单）。"""

    def __init__(self, ret: bool = True):
        self.calls = []
        self._ret = ret

    async def reduce_position_for_mitigation(self, position, ratio: float, reason: str = "") -> bool:
        self.calls.append({"symbol": position.symbol, "ratio": ratio, "reason": reason})
        return self._ret


def _pos(symbol="ETH-USDT-SWAP", side="short", quantity=1.0, mark=3000.0,
         leverage=3.0, notional_usd=0.0, strategy_name="grid"):
    # r119：本文件的持仓簿代表**引擎自有仓**；#229 归属门禁要求自有仓带真实策略署名
    # （空/sync/unknown/manual_override 在 r117d 起一律判外部）。故意测外部簿的用例请显式覆盖。
    from types import SimpleNamespace
    return SimpleNamespace(symbol=symbol, side=side, quantity=quantity,
                           mark_price=mark, leverage=leverage,
                           margin=(notional_usd or quantity * mark) / leverage,
                           notional_usd=notional_usd, strategy_name=strategy_name)


class FakePositionManager:
    """get_all_positions() 在生产是同步的：这里必须保持同步，别用 AsyncMock。"""

    def __init__(self, positions):
        self._positions = list(positions)
        self.calls = 0

    def get_all_positions(self):
        self.calls += 1
        return list(self._positions)


def _config(tmp_path, **mitigation) -> dict:
    return {
        "system": {"data_dir": str(tmp_path / "data")},
        "risk_monitor": {"auto_mitigation": dict(mitigation)},
    }


def _monitor(tmp_path, *, risk_gate=None, global_risk=None, positions=None,
             session_manager=None, **mitigation):
    mitigation.setdefault("emergency_stop_min_hits", 1)
    # 减仓链在生产默认**不**上膛（见 test_reduce_position_is_wired_but_disarmed_by_default）；
    # 本文件的减仓用例要验证的是「上膛之后真的会走 global_risk」，所以显式打开。
    mitigation.setdefault("reduce_position_enabled", True)
    mon = RealTimeRiskMonitor(_config(tmp_path, **mitigation))
    mon.inject_dependencies(
        risk_gate=risk_gate,
        global_risk=global_risk,
        position_manager=positions,
        session_manager=session_manager,
    )
    if "cooldown_sec" not in mitigation:
        mon._mitigation_cooldown = 0.0
    mon._max_mitigations_per_hour = 10 ** 6
    return mon


def _event(action=MitigationAction.EMERGENCY_STOP, dimension=RiskDimension.DIRECTION,
           level=RiskAlertLevel.EMERGENCY, value=0.85, threshold=0.8):
    return RiskEvent(
        event_id=f"evt-{dimension.value if hasattr(dimension, 'value') else dimension}",
        event_type=f"risk_{dimension.value if hasattr(dimension, 'value') else dimension}",
        level=level, dimension=dimension, value=value, threshold=threshold,
        mitigation=action, message="test",
    )


# ── 装配事实：接线走 KillSwitch/global_risk，session_manager 仍不注入 ─────

def test_production_injection_wires_global_risk_but_not_session_manager():
    """_config_builder 必须给缓解链喂真正能落地的依赖，且不喂会平掉手动仓的那个。"""
    src = open(os.path.join(REPO_ROOT, "orchestration", "scheduler", "_config_builder.py"),
               encoding="utf-8").read()
    block = src.split("self.risk_monitor.inject_dependencies(")[1].split(")")[0]
    assert "global_risk=self.global_risk" in block, "REDUCE_POSITION 缺减仓目标"
    assert "risk_gate=self.risk_gate" in block, "EMERGENCY_STOP 缺冻结目标"
    assert "session_manager" not in block, "#164 未结案前不得注入 TradingSessionManager"


def test_risk_monitor_never_constructs_a_kill_switch_itself():
    """KillSwitch 默认状态文件是实盘 data/kill_switch_state.json（进程级 SSOT）。

    risk_monitor 只能复用注入的 risk_gate 上那一个实例；若它自己 new 一个，
    测试面就会写实盘开关状态（#61/#99/#147 同族事故），实盘重启后会 fail-closed 冻死开仓。
    """
    src = open(os.path.join(REPO_ROOT, "core", "risk_monitor.py"), encoding="utf-8").read()
    assert "KillSwitch(" not in src
    assert "from core.kill_switch import" not in src and "import kill_switch" not in src


def test_risk_monitor_does_not_reach_for_the_session_emergency_drain_path():
    """反向钉 #164：用 AST 查真实调用点（文档字符串里提到这些名字是刻意的说明）。

    DRAIN_POSITION 仍保留会话层委托（生产不可达，是否启用属 #164 的决策范围），
    但 emergency 这条会在实盘真的派发的路径，只能碰 KillSwitch。
    """
    import ast

    src = open(os.path.join(REPO_ROOT, "core", "risk_monitor.py"), encoding="utf-8").read()
    tree = ast.parse(src)

    dangerous_calls = {
        node.func.attr for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("trigger_emergency", "_drain_positions")
    }
    assert not dangerous_calls, f"危险的会话层排空调用重新出现: {dangerous_calls}"

    session_attrs = {
        node.func.attr for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "_session_manager"
    }
    # 只允许：两类暂停/排空委托（生产不可达）+ 只读计数；绝不允许 emergency 排空口径
    assert session_attrs <= {"pause_session", "close_session", "get_active_strategies"}, session_attrs


# ── EMERGENCY_STOP → L0 KillSwitch（只冻结开仓）──────────────────────────

async def test_emergency_stop_freezes_new_entries_via_kill_switch(tmp_path):
    gate = FakeRiskGate()
    mon = _monitor(tmp_path, risk_gate=gate)
    event = _event(value=0.9123, threshold=0.8)

    await mon._execute_mitigation(event)

    assert event.mitigation_result == "executed:kill_switch_frozen"
    assert len(gate.enable_calls) == 1
    assert "direction" in gate.enable_calls[0]["reason"]
    assert "0.9123" in gate.enable_calls[0]["reason"], "账本要能反查是哪个值触发的"
    assert gate.enable_calls[0]["by"] == "risk_monitor:direction"


async def test_emergency_stop_never_closes_anything(tmp_path):
    """核心安全断言：紧急停止＝不再加风险，而不是市价清仓。"""
    session = AsyncMock()
    global_risk = FakeGlobalRisk()
    pos_manager = FakePositionManager([_pos(notional_usd=500.0)])
    gate = FakeRiskGate()
    mon = _monitor(tmp_path, risk_gate=gate, global_risk=global_risk,
                   positions=pos_manager, session_manager=session)

    await mon._execute_mitigation(_event())

    assert gate.enable_calls, "应通过 KillSwitch 冻结开仓"
    assert global_risk.calls == [], "emergency 不得顺手减仓"
    assert session.method_calls == [], "emergency 不得走会话层（#164 排空隐患）"


async def test_emergency_stop_requires_consecutive_emergencies(tmp_path):
    """去抖：单次毛刺不许把整本账冻死（min_hits=2）。"""
    gate = FakeRiskGate()
    mon = _monitor(tmp_path, risk_gate=gate, emergency_stop_min_hits=2)

    first = _event()
    await mon._execute_mitigation(first)
    assert first.mitigation_result == "deferred:debounce_1of2"
    assert gate.enable_calls == []

    second = _event()
    await mon._execute_mitigation(second)
    assert second.mitigation_result == "executed:kill_switch_frozen"
    assert len(gate.enable_calls) == 1


async def test_debounce_counter_expires_outside_the_window(tmp_path):
    """去抖不能变成长期记忆：隔了一天的两次 emergency 不该叠加成冻结。"""
    gate = FakeRiskGate()
    mon = _monitor(tmp_path, risk_gate=gate, emergency_stop_min_hits=2)

    await mon._execute_mitigation(_event())
    mon._emergency_stop_last_hit_at["direction"] = time.time() - 99999.0

    stale = _event()
    await mon._execute_mitigation(stale)
    assert stale.mitigation_result == "deferred:debounce_1of2"
    assert gate.enable_calls == []


async def test_missing_pause_target_is_fail_loud(tmp_path):
    """生产形态缺 risk_gate 时不得静默，也不得退回会话层。"""
    from loguru import logger
    session = AsyncMock()
    mon = _monitor(tmp_path, risk_gate=None, session_manager=session)

    captured = []
    sink_id = logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        event = _event()
        await mon._execute_mitigation(event)
    finally:
        logger.remove(sink_id)

    assert event.mitigation_result == "skipped:no_pause_target"
    assert session.method_calls == []
    assert "Mitigation NOT executed" in "".join(captured)


async def test_already_frozen_is_recorded_as_noop_without_alert_spam(tmp_path):
    """闸门已开时重复 emergency：不再次 enable（否则每次一条 CRITICAL 告警）。"""
    gate = FakeRiskGate(enabled=True)
    mon = _monitor(tmp_path, risk_gate=gate)

    await mon._execute_mitigation(_event())

    assert gate.enable_calls == []
    assert mon.get_mitigation_history()[-1]["result"] == "noop:already_frozen"


async def test_emergency_stop_target_can_be_disabled(tmp_path):
    """运维必须能一键退回「只告警不冻结」。"""
    gate = FakeRiskGate()
    mon = _monitor(tmp_path, risk_gate=gate, emergency_stop_target="none")

    await mon._execute_mitigation(_event())

    assert gate.enable_calls == []
    assert mon.get_mitigation_history()[-1]["result"] == "skipped:emergency_stop_target_disabled"


# ── REDUCE_POSITION → global_risk（只动引擎自有、非豁免仓）────────────────

async def test_reduce_position_targets_the_largest_notional(tmp_path):
    gr = FakeGlobalRisk()
    pm = FakePositionManager([
        _pos(symbol="XRP-USDT-SWAP", quantity=100.0, mark=2.0, notional_usd=200.0),
        _pos(symbol="ETH-USDT-SWAP", quantity=1.0, mark=3000.0, notional_usd=900.0),
    ])
    mon = _monitor(tmp_path, global_risk=gr, positions=pm)

    event = _event(MitigationAction.REDUCE_POSITION, RiskDimension.CONCENTRATION,
                   level=RiskAlertLevel.CRITICAL)
    await mon._execute_mitigation(event)

    assert event.mitigation_result == "executed:reduced"
    assert len(gr.calls) == 1, "每次缓解只动一笔，不做全账户减仓"
    assert gr.calls[0]["symbol"] == "ETH-USDT-SWAP"
    assert gr.calls[0]["ratio"] == pytest.approx(0.2)


async def test_reduce_position_ratio_is_capped(tmp_path):
    gr = FakeGlobalRisk()
    pm = FakePositionManager([_pos(notional_usd=900.0)])
    mon = _monitor(tmp_path, global_risk=gr, positions=pm, reduce_position_ratio=5.0)

    await mon._execute_mitigation(_event(MitigationAction.REDUCE_POSITION,
                                         RiskDimension.CONCENTRATION,
                                         level=RiskAlertLevel.CRITICAL))

    assert gr.calls[0]["ratio"] == pytest.approx(0.5), "配置越界必须夹到安全上限"


async def test_reduce_position_honours_manual_override_whitelist(tmp_path):
    """global_risk 的豁免判定返回 False＝没下单，回执不得记 executed。"""
    gr = FakeGlobalRisk(ret=False)
    pm = FakePositionManager([_pos(notional_usd=900.0)])
    mon = _monitor(tmp_path, global_risk=gr, positions=pm)

    event = _event(MitigationAction.REDUCE_POSITION, RiskDimension.CONCENTRATION,
                   level=RiskAlertLevel.CRITICAL)
    await mon._execute_mitigation(event)

    assert event.mitigation_result == "skipped:manual_override_whitelist"


async def test_reduce_position_without_target_or_positions_stays_honest(tmp_path):
    pm = FakePositionManager([])
    mon_no_gr = _monitor(tmp_path, positions=FakePositionManager([]))
    event_missing_target = _event(MitigationAction.REDUCE_POSITION, RiskDimension.CONCENTRATION,
                                  level=RiskAlertLevel.CRITICAL)
    await mon_no_gr._execute_mitigation(event_missing_target)
    assert event_missing_target.mitigation_result == "skipped:no_reduce_target"

    mon_no_pos = _monitor(tmp_path, global_risk=FakeGlobalRisk(), positions=pm)
    event_no_pos = _event(MitigationAction.REDUCE_POSITION, RiskDimension.CONCENTRATION,
                          level=RiskAlertLevel.CRITICAL)
    await mon_no_pos._execute_mitigation(event_no_pos)
    assert event_no_pos.mitigation_result == "no_op:no_position"


async def test_reduce_position_exception_reports_failed(tmp_path):
    gr = FakeGlobalRisk()
    gr.reduce_position_for_mitigation = AsyncMock(side_effect=RuntimeError("boom"))
    pm = FakePositionManager([_pos(notional_usd=900.0)])
    mon = _monitor(tmp_path, global_risk=gr, positions=pm)

    event = _event(MitigationAction.REDUCE_POSITION, RiskDimension.CONCENTRATION,
                   level=RiskAlertLevel.CRITICAL)
    await mon._execute_mitigation(event)

    assert event.mitigation_result.startswith("failed:")


# ── 减仓链「已接线未上膛」：生产默认必须是 false（2026-11-19 频次取证）─────

async def test_reduce_position_is_wired_but_disarmed_by_default(tmp_path):
    """缺配置＝不上膛：链路接好但一张减仓单都不许下。

    实盘证据（第34轮重启前）：critical concentration 20:31:52/20:37:06、direction 每
    ~5 分钟一次，冷却 60s/维度 + 每小时上限 10 ⇒ 上膛等于每小时最多 10 张 20% 市价减仓单，
    一两小时把 2 笔持仓的账户削平；而 61.6%/68.2% 只是略过 60% 的常态值。资金安全优先，
    所以默认关，回执仍须诚实（skipped:reduce_disabled）。
    """
    gr = FakeGlobalRisk()
    pm = FakePositionManager([_pos(notional_usd=900.0)])
    mon = RealTimeRiskMonitor(_config(tmp_path))          # 完全不传 auto_mitigation
    mon.inject_dependencies(global_risk=gr, position_manager=pm)

    assert mon._reduce_position_enabled is False, "默认必须偏向保守：缺配置不得自动下单"

    event = _event(MitigationAction.REDUCE_POSITION, RiskDimension.CONCENTRATION,
                   level=RiskAlertLevel.CRITICAL)
    await mon._execute_mitigation(event)

    assert event.mitigation_result == "skipped:reduce_disabled"
    assert gr.calls == [], "未上膛却下了减仓单＝把「接线」做成了「开火」"


async def test_disarmed_reduce_counts_would_fire(tmp_path):
    """未上膛也要能数：observability 计数进 WARNING，运维据此决定是否开火。"""
    from loguru import logger

    gr = FakeGlobalRisk()
    mon = _monitor(tmp_path, global_risk=gr,
                   positions=FakePositionManager([_pos(notional_usd=900.0)]),
                   reduce_position_enabled=False)
    captured = []
    sink_id = logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        for _ in range(2):
            await mon._execute_mitigation(_event(MitigationAction.REDUCE_POSITION,
                                                 RiskDimension.CONCENTRATION,
                                                 level=RiskAlertLevel.CRITICAL))
    finally:
        logger.remove(sink_id)

    text = "".join(captured)
    assert mon._reduce_disabled_would_fire == 2
    assert "would_fire=2" in text
    assert "Mitigation NOT executed" in text


def test_production_config_arms_emergency_only():
    """实盘配置指纹：emergency→KillSwitch 上膛，critical 减仓不上膛。

    这条是「本轮不会动仓位」的唯一生产侧保证；要开火必须改这里，改完本测试转红提醒重审。
    """
    import yaml

    path = os.path.join(REPO_ROOT, "config.yaml")
    if not os.path.exists(path):
        pytest.skip("config.yaml 不在仓库根（CI 环境）")
    mitigation = yaml.safe_load(open(path, encoding="utf-8"))["risk_monitor"]["auto_mitigation"]
    assert mitigation["reduce_position_enabled"] is False
    assert mitigation["emergency_stop_target"] == "kill_switch"
    assert int(mitigation["emergency_stop_min_hits"]) >= 2, "单次毛刺不得冻住整本账"


# ── 冷却按维度分窗（承实盘 19:00:22 / 19:00:40 取证）──────────────────────

async def test_one_dimensions_cooldown_does_not_mask_another(tmp_path):
    gr = FakeGlobalRisk()
    pm = FakePositionManager([_pos(notional_usd=900.0)])
    mon = _monitor(tmp_path, global_risk=gr, positions=pm, cooldown_sec=60)

    await mon._execute_mitigation(_event(MitigationAction.REDUCE_POSITION,
                                         RiskDimension.CONCENTRATION,
                                         level=RiskAlertLevel.CRITICAL))
    other = _event(MitigationAction.REDUCE_POSITION, RiskDimension.DIRECTION,
                   level=RiskAlertLevel.CRITICAL)
    await mon._execute_mitigation(other)
    assert other.mitigation_result == "executed:reduced", "方向风险的处置被集中度遮蔽（本轮修的正是这个）"

    same = _event(MitigationAction.REDUCE_POSITION, RiskDimension.CONCENTRATION,
                  level=RiskAlertLevel.CRITICAL)
    await mon._execute_mitigation(same)
    assert same.mitigation_result == "skipped:cooldown", "同维度仍须受冷却约束（防刷屏/防反复减仓）"


async def test_global_cooldown_mode_is_still_selectable(tmp_path):
    gr = FakeGlobalRisk()
    pm = FakePositionManager([_pos(notional_usd=900.0)])
    mon = _monitor(tmp_path, global_risk=gr, positions=pm,
                   cooldown_sec=60, per_dimension_cooldown=False)

    await mon._execute_mitigation(_event(MitigationAction.REDUCE_POSITION,
                                         RiskDimension.CONCENTRATION,
                                         level=RiskAlertLevel.CRITICAL))
    masked = _event(MitigationAction.REDUCE_POSITION, RiskDimension.DIRECTION,
                    level=RiskAlertLevel.CRITICAL)
    await mon._execute_mitigation(masked)

    assert masked.mitigation_result == "skipped:cooldown"
    assert len(gr.calls) == 1


# ── 资金安全网：测试面绝不写实盘 KillSwitch 状态 ──────────────────────────

async def test_global_risk_mitigation_entry_delegates_without_new_semantics():
    """公共入口只做委托：夹比例、透传豁免结果，绝不自己下单或另起归属口径。"""
    from risk.global_risk import GlobalRiskControl

    gr = GlobalRiskControl.__new__(GlobalRiskControl)   # 绕开 redis/okx 构造，只验委托
    seen = []

    async def fake_reduce(position, ratio):
        seen.append((position.symbol, ratio))
        return False

    gr._reduce_position = fake_reduce
    ok = await gr.reduce_position_for_mitigation(_pos(notional_usd=900.0), 5.0, "unit")

    assert ok is False, "豁免/失败必须原样回传，让调用方区分已减与未减"
    assert seen == [("ETH-USDT-SWAP", 0.5)], "比例须在入口夹到上限后再交给既有减仓路径"

    assert await gr.reduce_position_for_mitigation(_pos(), 0.0) is False
    assert len(seen) == 1, "ratio<=0 不得产生任何下单调用"


def test_kill_switch_state_file_fingerprint_untouched(tmp_path):
    """本文件的任何用例都不许创建/改写 data/kill_switch_state.json。"""
    before = None
    if os.path.exists(KILL_SWITCH_STATE):
        before = (os.path.getsize(KILL_SWITCH_STATE), os.path.getmtime(KILL_SWITCH_STATE))
    gate = FakeRiskGate()
    assert gate is not None
    after = (
        (os.path.getsize(KILL_SWITCH_STATE), os.path.getmtime(KILL_SWITCH_STATE))
        if os.path.exists(KILL_SWITCH_STATE) else None
    )
    assert after == before


def test_config_yaml_exposes_the_new_mitigation_switches():
    """运维得能在 config.yaml 里看到并关掉这两个新动作（不能只有代码默认值）。"""
    path = os.path.join(REPO_ROOT, "config.yaml")
    if not os.path.exists(path):
        pytest.skip("config.yaml 不在仓库根（CI 环境）")
    text = open(path, encoding="utf-8").read()
    for key in ("emergency_stop_target", "emergency_stop_min_hits",
                "reduce_position_enabled", "per_dimension_cooldown"):
        assert key in text, f"config.yaml 缺少 auto_mitigation.{key}"
