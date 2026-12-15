"""r179 P1-b/c: 手动豁免表的所有权冲突与裸口覆盖巡检（只读、只告警，零交易写动作）。

接线：`orchestration/scheduler/_monitoring.py::_auto_recovery_loop` 60s 节拍调用
`_manual_protection_tick`（与 r177.2 心跳看门狗同处）。数据源全部只读：
`data/position_state.json`（P1-b）与交易所只读查询（P1-c）。
动作仅限：logger.critical 告警 + 写 `data/manual_protection_status.json`；
绝不自动择边、不自动删登记、不发送任何交易请求。
"""
import asyncio
import json
import time
from typing import Any, Mapping

from loguru import logger

from kernel.manual_coverage import coverage_gaps
from kernel.manual_override_conflicts import ownership_conflicts
from kernel.manual_override_scope import manual_override_whitelist_path
from kernel.manual_protection_status import build_manual_protection_status
from utils.atomic_writer import atomic_write_json

OWNERSHIP_ALERT_INTERVAL_SEC = 600.0
COVERAGE_SUSTAIN_ROUNDS = 5
COVERAGE_ALERT_INTERVAL_SEC = 1800.0


def _monotonic() -> float:
    return time.monotonic()


def _read_json(path: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001 —— fail-safe：读不到=不报
        return None


class ManualProtectionMixin:
    """auto_recovery 60s 节拍调用的手动保护巡检（只读、只告警）。"""

    def _manual_protected_keys(self) -> set:
        """优先取执行器内存豁免表键；执行器不可用时退到权威登记文件键。"""
        table = getattr(getattr(self, "order_executor", None),
                        "_manual_override_positions", None)
        if isinstance(table, Mapping):
            return {str(k) for k in table}
        data = _read_json(manual_override_whitelist_path())
        return {str(k) for k in data} if isinstance(data, Mapping) else set()

    async def _manual_protection_tick(self) -> None:
        conflicts, conflicts_ok = [], False
        try:
            state = await asyncio.to_thread(
                _read_json, getattr(self, "_position_state_path", "./data/position_state.json"))
            if isinstance(state, Mapping):
                conflicts = ownership_conflicts(
                    self._manual_protected_keys(), state.get("positions"))
                conflicts_ok = True
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[r179] ownership conflict check error: {e}")
        if conflicts:
            await self._alert_ownership_conflicts(conflicts)
        gaps, gaps_ok = await self._check_manual_coverage()
        if gaps_ok:
            for gap in self._advance_coverage_sustain(gaps):
                await self._alert_uncovered(gap)
        self._write_manual_protection_status(conflicts, conflicts_ok, gaps, gaps_ok)

    async def _alert_ownership_conflicts(self, conflicts: list) -> None:
        """CRITICAL 告警：同一冲突键集 600s 限频；键集变化立即再报。"""
        signature = tuple(conflicts)
        last = getattr(self, "_ownership_conflict_alert", None) or {}
        now = _monotonic()
        if (last.get("signature") == signature
                and now - float(last.get("ts") or 0.0) < OWNERSHIP_ALERT_INTERVAL_SEC):
            return
        self._ownership_conflict_alert = {"signature": signature, "ts": now}
        msg = (
            f"[r179] MANUAL_OVERRIDE_OWNERSHIP_CONFLICT 豁免键与策略台账双声称所有权: "
            f"{list(signature)} —— 策略账本与手动白名单同时声称该仓，须人工裁决（不自动择边）")
        logger.critical(msg)
        am = getattr(self, "alert_manager", None)
        if am is not None and hasattr(am, "send_alert"):
            try:
                await am.send_alert(
                    "MANUAL_OVERRIDE_OWNERSHIP_CONFLICT", msg, severity="CRITICAL")
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[r179] conflict alert send failed: {e}")

    async def _check_manual_coverage(self) -> tuple:
        """只读查询持仓＋conditional＋move_stop；任一不可得 ⇒ ([], False) 不推进不告警。"""
        client = getattr(self, "okx_client", None)
        if client is None:
            return [], False
        try:
            positions = await asyncio.to_thread(client.get_positions_checked)
            cond = await client.get_algo_orders_async()
            # OKX orders-algo-pending 的追踪止损枚举为 move_order_stop（move_stop 实测 51000）
            move = await client.get_algo_orders_async(None, "move_order_stop")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[r179] coverage query failed (fail-safe): {e}")
            return [], False
        if not all(isinstance(x, (list, tuple)) for x in (positions, cond, move)):
            return [], False
        return coverage_gaps(positions, list(cond) + list(move)), True

    def _advance_coverage_sustain(self, gaps: list) -> list:
        """连续轮计数：gap 符号 +1；不再裸口的符号清零；返回达到 5 轮的 gap 行。"""
        rounds = getattr(self, "_manual_uncovered_rounds", None)
        if not isinstance(rounds, dict):
            rounds = {}
            self._manual_uncovered_rounds = rounds
        current = {g["symbol"] for g in gaps}
        for sym in list(rounds):
            if sym not in current:
                rounds.pop(sym, None)
        due = []
        for gap in gaps:
            sym = gap["symbol"]
            rounds[sym] = min(int(rounds.get(sym, 0)) + 1, COVERAGE_SUSTAIN_ROUNDS)
            if rounds[sym] >= COVERAGE_SUSTAIN_ROUNDS:
                due.append(gap)
        return due

    async def _alert_uncovered(self, gap: dict) -> None:
        """CRITICAL 告警：同 symbol 1800s 限频；只读告警，不自动补挂任何保护单。"""
        sym = gap["symbol"]
        ts_map = getattr(self, "_manual_coverage_alert_ts", None)
        if not isinstance(ts_map, dict):
            ts_map = {}
            self._manual_coverage_alert_ts = ts_map
        now = _monotonic()
        last = float(ts_map.get(sym) or 0.0)
        if last and now - last < COVERAGE_ALERT_INTERVAL_SEC:
            return
        ts_map[sym] = now
        msg = (
            f"[r179] MANUAL_POSITION_UNCOVERED 手动保护仓裸口持续"
            f"{COVERAGE_SUSTAIN_ROUNDS}轮: {sym} {gap.get('side')} "
            f"pos={gap.get('pos_sz'):g} sl_cov={gap.get('sl_cov'):g} "
            f"uncovered={gap.get('uncovered'):g} mark={gap.get('mark_px'):g} "
            f"liqPx={gap.get('liq_px'):g} —— 只读告警，不自动补挂/不自动平仓")
        logger.critical(msg)
        am = getattr(self, "alert_manager", None)
        if am is not None and hasattr(am, "send_alert"):
            try:
                await am.send_alert(
                    "MANUAL_POSITION_UNCOVERED", msg, severity="CRITICAL", symbol=sym)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[r179] uncovered alert send failed: {e}")

    def _write_manual_protection_status(self, conflicts, conflicts_ok: bool,
                                        gaps=None, gaps_ok: bool = False) -> None:
        path = getattr(self, "_manual_protection_status_file",
                       "./data/manual_protection_status.json")
        try:
            payload = build_manual_protection_status(
                ownership_conflicts=conflicts, ownership_check_ok=conflicts_ok,
                coverage_gaps=gaps, coverage_check_ok=gaps_ok)
            atomic_write_json(path, payload)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[r179] manual_protection_status write failed: {e}")
