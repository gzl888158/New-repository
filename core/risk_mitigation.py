"""#126-b 缓解执行策略（RealTimeRiskMonitor 的 mixin）。

拆出来放这里的原因有两层：

1. 职责：`core/risk_monitor.py` 负责「算风险分」，本模块负责「风险算出来之后做什么」。
   这两件事的变更频率和风险等级完全不同——判据改动影响告警，处置改动影响下单。
2. 复杂度冻结门禁：存量文件行数已冻结，新增处置逻辑必须落到新模块。

处置口径（第34轮，优先级＝实盘资金安全 > 系统稳定性 > 策略收益）：

    EMERGENCY_STOP → risk_gate.enable_kill_switch()   只冻结新开仓（L0，平仓穿透）——已上膛
    REDUCE_POSITION → global_risk.reduce_position_for_mitigation()  只动名义最大的一笔——已接线，默认不上膛
    PAUSE_STRATEGY / PAUSE_ALL / DRAIN_POSITION → 仍走 session_manager（生产未注入，#164）

REDUCE 刻意「接好线但不上膛」，依据是 18:43:31 重启之后到本次重启之前的频次取证
（`data/risk_events.jsonl` + `logs/trading_2026-11-19.log`）：critical 的 concentration/direction
各约每 5 分钟一次，冷却 60s/维度 + 每小时上限 10 ⇒ 上膛等于每小时对最大一笔下最多 10 张
20% 市价减仓单；本账户只有 ETH 空 0.08 张（≈14 USD）与 XRP 空 0.54 张（≈53 USD）两笔，
一两小时就能削平一条腿且每笔付吃单费，而 61.6%/68.2% 只是略过 60% 阈值的**常态值**，
不是急性事件——与「长线持仓深化/防收割」冲突且会亏真钱。所以生产保持
`reduce_position_enabled: false`，回执 `skipped:reduce_disabled` 并累计 would_fire 次数。
EMERGENCY→KillSwitch 相反：今日 EMERGENCY 级 0 条（判据第32/33轮已可证伪化），且它只冻
开仓、永不下平仓单，所以默认上膛。

#180（第 39 轮）：全局小时预算（`max_per_hour`，默认 10）只统计**真实干预**（`executed*`，
外加可能已部分落地的 `failed*`）。旧口径在派发**之前**就 `+1`，实盘 195 行账本里
`noop:already_frozen` 39 次与 `skipped:reduce_disabled` 31 次把预算填满，于是
`emergency + skipped:hourly_limit` 出现 73 次——什么都没做的分支挡住了真要冻结开仓的那一次。
尝试频率仍由冷却（默认 60s/维度）限制，所以改的是记账，不是节流。

#229（第 51 轮）：名义占比族维度（direction/concentration/correlation）的 emergency 在武装
L0 前多问一句「这簿敞口有多少是引擎自己的」（判据与告警一字未动）。实盘 2026-11-21 03:14:36
就是一笔 ≥ 权益的手动 UP 多单把 direction 顶到 1.0000 让引擎自锁 17h18m44s——冻住引擎开仓
降不了主要由用户持仓构成的风险，只会把「处置」变成「僵住」。口径与 15% 门槛见
`core/risk_exposure_ownership.py`；未过门槛回执 `skipped:foreign_only_exposure`（#180：不吃预算），
取不到持仓则照旧武装。

刻意**不**接 TradingSessionManager.trigger_emergency：它会 asyncio.create_task 排空全部持仓，
strategy_name="session_drain" 不在 ACCOUNT_RISK_STRATEGIES 内，会绕过 #124 的提交出口归属复核，
把用户手动仓（含豁免表白名单）市价平掉。

诚实性契约（承 #126/#156）：任何「没做成」的分支都必须把结论写回 `mitigation_result`
并落 WARNING/CRITICAL，绝不再记 executed——假回执比不处置更危险，它让运维以为防线在。
"""

from __future__ import annotations

import asyncio
import time
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, List, Tuple

from loguru import logger

from core.risk_event_details import provenance_suffix  # #336: 武装原因须区分实测与 fail-closed 兜底
from core.risk_exposure_ownership import (
    NOTIONAL_SHARE_DIMENSIONS,
    emergency_arm_allowed,
    note_emergency_arm_suppressed,
)

if TYPE_CHECKING:  # 仅类型引用，避免与 core.risk_monitor 形成循环导入
    from core.risk_monitor import RiskEvent


class MitigationAction(Enum):
    """缓解动作"""
    NONE = "none"                    # 无动作
    NOTIFY = "notify"                # 通知
    REDUCE_POSITION = "reduce_position"  # 减仓
    PAUSE_STRATEGY = "pause_strategy"    # 暂停策略
    PAUSE_ALL = "pause_all"              # 暂停全部
    DRAIN_POSITION = "drain_position"    # 排空持仓
    EMERGENCY_STOP = "emergency_stop"    # 紧急停止


# #126：这三类缓解仍依赖 session_manager（实盘从未注入，见 #164），缺它时只能空转，不得记 executed。
# #126-b：EMERGENCY_STOP 已从不安全的会话层排空口径（trigger_emergency → 排空全部持仓，
# 含用户手动仓）改接 L0 KillSwitch，故不再属于「会话绑定」集合。
_SESSION_BOUND_MITIGATIONS = frozenset({MitigationAction.PAUSE_STRATEGY, MitigationAction.PAUSE_ALL,
                                        MitigationAction.DRAIN_POSITION})

# 冷却/去抖/减仓比例的硬边界：配置写错时宁可保守，不可放大风险动作
_MAX_REDUCE_RATIO = 0.5
_MIN_REDUCE_RATIO = 0.05

# #180：小时预算只统计**真实干预**。`executed*` 显然算；`failed*` 也算——派发中途抛异常
# 时动作可能已部分落地（例如 enable_kill_switch 写完状态才崩），失败的干预照样要付预算，
# 这是保守的一侧。其余 `noop:` / `skipped:` / `deferred:` / `notified_only` / `no_op:`
# 一个动作都没做，不付预算：限制"尝试频率"本来就该由冷却负责（默认 60s/维度），
# 而不是由限制"干预次数"的预算负责。
_BUDGET_CONSUMING_PREFIXES = ("executed", "failed")


def _consumes_mitigation_budget(result: str) -> bool:
    """本轮处置是否真的动了（#180 的小时预算口径）。"""
    return str(result or "").startswith(_BUDGET_CONSUMING_PREFIXES)


class RiskMitigationMixin:
    """把 RiskEvent 的缓解动作派发到真正能落地的目标，并把结果写成可审计的回执。

    宿主（RealTimeRiskMonitor）须提供：`_risk_gate` / `_global_risk` / `_session_manager` /
    `_position_manager`，以及 `_mitigation_cooldown` / `_per_dimension_cooldown` /
    `_max_mitigations_per_hour` / `_emergency_stop_*` / `_reduce_position_*` 等配置项，
    和 `_last_mitigation_time(_by_dim)` / `_mitigation_count_hour` / `_mitigation_hour_start` /
    `_emergency_stop_hits` / `_emergency_stop_last_hit_at` / `_mitigation_history` 等状态。
    """

    # ── 入口 ─────────────────────────────────────────────────

    async def _execute_mitigation(self, event: RiskEvent):
        """执行自动风险缓解（#126-b 接真动作；#156 任何提前返回都要把结论写回 event）"""
        dim_key = self._dimension_key(event)
        cooldown = self._mitigation_cooldown_label(dim_key)
        if cooldown:
            logger.debug(f"Mitigation cooldown active, skipping: {event.event_type} [{dim_key}]")
            event.mitigation_result = cooldown
            return

        if self._mitigation_hourly_limit_reached():
            logger.warning(f"Mitigation limit reached ({self._max_mitigations_per_hour}/hour)")
            event.mitigation_result = "skipped:hourly_limit"
            return

        now = time.time()
        self._last_mitigation_time = now
        self._last_mitigation_time_by_dim[dim_key] = now

        result = await self._dispatch_mitigation(event, dim_key)
        # #180：预算在派发**之后**按结论计。旧口径先 `+1` 再派发，于是 `noop:already_frozen`
        # 与 `skipped:reduce_disabled` 这类「一个动作都没做」的分支也吃满全局 10 次/小时，
        # 真 emergency 落在被空动作填满的窗口里只能拿到 `skipped:hourly_limit`——
        # 防线被自己的记账挡住。冷却仍按原口径推进（限制尝试频率，防日志刷屏）。
        if _consumes_mitigation_budget(result):
            self._mitigation_count_hour += 1
        event.mitigation_result = result

        self._mitigation_history.append({
            "event_id": event.event_id,
            "action": event.mitigation.value,
            "result": event.mitigation_result,
            "timestamp": now,
        })

        for cb in self._mitigation_callbacks:
            try:
                if asyncio.iscoroutinefunction(cb):
                    await cb(event)
                else:
                    cb(event)
            except Exception as e:
                logger.error(f"Mitigation callback error: {e}")

    # ── 节流 ─────────────────────────────────────────────────

    @staticmethod
    def _dimension_key(event: RiskEvent) -> str:
        """事件维度键：兼容 RiskDimension 与裸字符串（历史账本/回放两种形态都有）。"""
        dim = getattr(event, "dimension", None)
        return str(getattr(dim, "value", dim) or "unknown")

    def _mitigation_cooldown_label(self, dim_key: str) -> str:
        """冷却判定。

        默认按维度分窗（#126-b）：实盘 19:00:22 concentration 处置吃掉全局 60s 一窗，
        19:00:40 direction 被判 skipped:cooldown——一个维度的处置把另一个维度遮蔽了。
        """
        if self._per_dimension_cooldown:
            last = self._last_mitigation_time_by_dim.get(dim_key, 0.0)
        else:
            last = self._last_mitigation_time
        if time.time() - last < self._mitigation_cooldown:
            return "skipped:cooldown"
        return ""

    def _mitigation_hourly_limit_reached(self) -> bool:
        """每小时处置上限（全局）：防刷屏，也防反复停栈——本轮不动这条口径。"""
        now = time.time()
        if now - self._mitigation_hour_start > 3600:
            self._mitigation_hour_start = now
            self._mitigation_count_hour = 0
        return self._mitigation_count_hour >= self._max_mitigations_per_hour

    # ── 分派 ─────────────────────────────────────────────────

    async def _dispatch_mitigation(self, event: RiskEvent, dim_key: str) -> str:
        """把缓解动作派到真正能落地的目标；任何未落地分支都要留痕。"""
        action = event.mitigation
        try:
            if action == MitigationAction.EMERGENCY_STOP:
                return await self._mitigate_emergency_stop(event, dim_key)
            if action == MitigationAction.REDUCE_POSITION:
                return await self._mitigate_reduce_position(event, dim_key)
            if action in _SESSION_BOUND_MITIGATIONS:
                if self._session_manager is None:
                    logger.warning(
                        f"Mitigation NOT executed: {action.value} for {event.event_type} "
                        "-> session_manager 未注入（#164），风险未处置"
                    )
                    return "skipped:no_session_manager"
                logger.info(f"Mitigation dispatch: {action.value} for {event.event_type}")
                await self._mitigate_via_session(action, event)
                return "executed"
            return "notified_only"
        except Exception as e:
            logger.error(f"Mitigation failed: {action.value} - {e}")
            return f"failed: {e}"

    async def _mitigate_via_session(self, action: MitigationAction, event: RiskEvent):
        """会话层处置（仅在真的注入了 session_manager 时到达，越权隐患见 #164）。"""
        reason = f"Risk mitigation: {event.event_type} ({event.level.value})"
        if action == MitigationAction.DRAIN_POSITION:
            await self._session_manager.close_session(drain_first=True)
        elif action == MitigationAction.PAUSE_ALL:
            await self._session_manager.pause_session(reason=f"Risk mitigation ALL: {reason}")
        else:
            await self._session_manager.pause_session(reason=reason)

    # ── EMERGENCY_STOP：只冻结开仓 ───────────────────────────

    async def _mitigate_emergency_stop(self, event: RiskEvent, dim_key: str) -> str:
        """#126-b：emergency 缓解＝经 L0 KillSwitch 冻结新开仓，不强平、不排空。

        选 KillSwitch（core/kill_switch.py）而不是会话层紧急停止的理由：
        - 只拦开仓，平仓/减仓/止损/止盈一律穿透（永不阻断降风险路径）；
        - fail-closed 持久化、重启保持，需显式解除——不会「冷却期一到自动放行」；
        - 状态变更告警回调已在 _config_builder 注册（#101），运维一定收得到；
        - 会话层的紧急停止会排空全部持仓，且绕过 #124 归属复核（见 #164）。
        """
        if self._emergency_stop_target != "kill_switch":
            logger.warning(
                f"Mitigation NOT executed: emergency_stop for {event.event_type} "
                f"-> emergency_stop_target={self._emergency_stop_target}，开仓未冻结"
            )
            return "skipped:emergency_stop_target_disabled"
        if self._risk_gate is None:
            logger.error(
                f"Mitigation NOT executed: emergency_stop for {event.event_type} "
                "-> 无开仓冻结目标（risk_gate 未注入），风险未处置"
            )
            return "skipped:no_pause_target"

        already_frozen = getattr(self._risk_gate, "is_kill_switch_enabled", None)
        if callable(already_frozen) and already_frozen():
            self._reset_emergency_hits(dim_key)
            return "noop:already_frozen"

        # r251: UNKNOWN margin telemetry is not a measured threshold breach.
        # Block NEW entries transiently while blind and auto-clear on the next
        # valid measurement; never arm persistent L0 (operator token needed)
        # for data unavailability alone. Real measured emergencies keep the
        # original debounced L0 path below. If a wired gate lacks the guard API,
        # fall through to old L0 behavior (fail-closed compatibility).
        if dim_key == "margin" and bool((getattr(event, "details", None) or {}).get("unknown")):
            note_unknown = getattr(self._risk_gate, "note_margin_observation", None)
            if callable(note_unknown):
                _why = f"{event.message or 'margin risk'} [unknown: margin observation unavailable]"
                note_unknown(measured=False, reason=_why)
                logger.warning(
                    "r251 margin observation UNKNOWN: transient new-entry block "
                    "(auto-recovers on valid measurement; persistent L0 NOT armed)"
                )
                return "transient_block:margin_unknown"

        hits, ready = self._count_emergency_hit(dim_key)
        if not ready:
            logger.warning(
                f"Emergency stop debounced: {event.event_type} hits={hits}/{self._emergency_stop_min_hits}"
            )
            return f"deferred:debounce_{hits}of{self._emergency_stop_min_hits}"

        # #229：direction/concentration/correlation 的分母是全账户名义，而冻结引擎开仓只能
        # 降引擎自己那部分风险。一笔未纳管的手动单就能把分数推到 1.0 并自武装 L0
        # （2026-11-21 03:14:36，冻死 17h18m44s）。判据不动、只拦武装；其余维度不在此列。
        if dim_key in NOTIONAL_SHARE_DIMENSIONS:
            allow_arm, ownership_detail = emergency_arm_allowed(
                self._position_manager,
                notional_of=lambda pos: self._position_notional(pos)[0],
                quantity_of=lambda pos: self._to_float(getattr(pos, "quantity", 0)),
            )
            if not allow_arm:
                note_emergency_arm_suppressed(
                    f"emergency_stop for {event.event_type}", ownership_detail)
                return "skipped:foreign_only_exposure"

        reason = (
            f"realtime_risk {event.event_type} value={event.value:.4f}"
            f"{provenance_suffix(getattr(event, 'details', None))} "  # #336: 兜底 1.0000 须自称未测得
            f"threshold={event.threshold:.4f} level={event.level.value}"
        )
        logger.info(
            f"Mitigation dispatch: emergency_stop for {event.event_type} -> L0 KillSwitch 冻结新开仓"
        )
        self._risk_gate.enable_kill_switch(reason=reason, by=f"risk_monitor:{dim_key}")
        self._reset_emergency_hits(dim_key)
        return "executed:kill_switch_frozen"

    def _count_emergency_hit(self, dim_key: str) -> Tuple[int, bool]:
        """去抖计数：只有落在窗口内的连续 emergency 才累加，避免变成长期记忆。"""
        now = time.time()
        in_window = now - self._emergency_stop_last_hit_at.get(dim_key, 0.0) <= self._emergency_stop_window
        hits = (self._emergency_stop_hits.get(dim_key, 0) if in_window else 0) + 1
        self._emergency_stop_hits[dim_key] = hits
        self._emergency_stop_last_hit_at[dim_key] = now
        return hits, hits >= self._emergency_stop_min_hits

    def _reset_emergency_hits(self, dim_key: str) -> None:
        self._emergency_stop_hits[dim_key] = 0
        self._emergency_stop_last_hit_at[dim_key] = 0.0

    # ── REDUCE_POSITION：只减一笔、只走已审计的归属口径 ──────

    async def _mitigate_reduce_position(self, event: RiskEvent, dim_key: str) -> str:
        """critical 缓解＝减一笔名义最大的仓。

        归属与下单安全全部复用 global_risk 的既有口径（reduce_position_for_mitigation）：
        `_is_manual_override` 豁免表 → order_executor 五层风控 → #124 提交出口归属复核。
        本模块不另起一套归属判据——#96/#98/#115/#124 的教训就是重复口径必然漏。
        """
        if not self._reduce_position_enabled:
            # 未上膛也要能数：观察期靠这个计数判断「接了但不开火」是否真在漏风险
            self._reduce_disabled_would_fire = getattr(self, "_reduce_disabled_would_fire", 0) + 1
            logger.warning(
                f"Mitigation NOT executed: reduce_position for {event.event_type} "
                f"-> reduce_position_enabled=false（#126-b 已接线未上膛），"
                f"would_fire={self._reduce_disabled_would_fire} 次，风险未处置"
            )
            return "skipped:reduce_disabled"
        reduce_fn = getattr(self._global_risk, "reduce_position_for_mitigation", None)
        if not callable(reduce_fn):
            logger.warning(
                f"Mitigation NOT executed: reduce_position for {event.event_type} "
                "-> global_risk 未注入（或缺 reduce_position_for_mitigation），风险未处置"
            )
            return "skipped:no_reduce_target"
        target = self._largest_notional_position()
        if target is None:
            return "no_op:no_position"
        logger.info(
            f"Mitigation dispatch: reduce_position for {event.event_type} "
            f"-> {target.symbol} ratio={self._reduce_position_ratio:.2f}"
        )
        reduced = await reduce_fn(
            target, self._reduce_position_ratio,
            f"risk_monitor {event.event_type} value={event.value:.4f}",
        )
        return "executed:reduced" if reduced else "skipped:manual_override_whitelist"

    def _largest_notional_position(self):
        """挑名义敞口最大的一笔（#153 口径）；取不到持仓时返回 None 而不是瞎猜。"""
        if self._position_manager is None:
            return None
        try:
            positions = [
                pos for pos in self._position_manager.get_all_positions()
                if abs(self._to_float(getattr(pos, "quantity", 0))) > 0
            ]
        except Exception as e:
            logger.warning(f"Failed to list positions for mitigation: {e}")
            return None
        if not positions:
            return None
        return max(positions, key=lambda pos: self._position_notional(pos)[0])

    # ── 配置取数（宿主 __init__ 调用）────────────────────────

    @staticmethod
    def _cfg_number(source: Dict[str, Any], key: str, default: float) -> float:
        """缓解配置取数：非数值时告警并回退默认，绝不让 3s 风险循环因 YAML 笔误崩掉。"""
        raw = source.get(key, default)
        try:
            return float(raw)
        except (TypeError, ValueError):
            logger.warning(f"auto_mitigation.{key}={raw!r} 非数值，回退默认 {default}")
            return float(default)

    def _load_mitigation_policy(self, mitigation: Dict[str, Any]) -> List[str]:
        """读取 #126-b 的处置策略开关，返回可读的指纹行（供启动日志留痕）。

        两个默认值是刻意不对称的：emergency→KillSwitch 默认上膛（今日 EMERGENCY 0 条，
        且只冻开仓、不碰仓位）；reduce_position 默认**不**上膛（本账户的 critical 是常态
        告警，上膛等于每小时削平仓位）。缺配置一律按更保守的一侧走，绝不因笔误自动下单。
        """
        self._emergency_stop_target = str(mitigation.get("emergency_stop_target", "kill_switch"))
        self._emergency_stop_min_hits = max(1, int(self._cfg_number(mitigation, "emergency_stop_min_hits", 2)))
        self._emergency_stop_window = max(
            1.0, self._cfg_number(mitigation, "emergency_stop_debounce_window_sec", 600))
        self._reduce_position_enabled = bool(mitigation.get("reduce_position_enabled", False))
        # 单次缓解只动一笔，比例夹在 [0.05, 0.5]：上限防一把砍掉半仓以上
        self._reduce_position_ratio = min(_MAX_REDUCE_RATIO, max(
            _MIN_REDUCE_RATIO, self._cfg_number(mitigation, "reduce_position_ratio", 0.2)))
        self._per_dimension_cooldown = bool(mitigation.get("per_dimension_cooldown", True))
        return [
            f"#126-b mitigation policy: emergency_stop->{self._emergency_stop_target} "
            f"(min_hits={self._emergency_stop_min_hits}, window={self._emergency_stop_window:.0f}s)",
            f"#126-b mitigation policy: reduce_position={self._reduce_position_enabled} "
            f"ratio={self._reduce_position_ratio:.2f}",
            f"#126-b mitigation policy: per_dimension_cooldown={self._per_dimension_cooldown}",
        ]
