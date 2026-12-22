"""订单账本自愈：INIT 残留判定/终结 + 巡检后的闸门裁决。

背景：发单在「本地已记账（INIT）→ 交易所回执未到」之间被进程重启打断，就会留下一条
没有 exchange_order_id 的 INIT 行。启动同步按 fail-closed 把它判成脏单并关闸
（`gate.close("dirty_orders")`），而巡检原本只跳过 INIT 单、且 dirty_orders 不在可重开
原因里——这条残留单于是能让整个进程生命周期都无法下单（实盘表现：反复
「开仓执行链路不可用」）。本模块把两条规则收敛成唯一实现：

1. `is_init_residue`：宽限期口径与启动同步完全一致——在途单（校验/发单中）不可判死，
   只有超过宽限期仍未拿到交易所 order_id 才算上个进程的残留（沿用 20dd999 语义）。
2. `apply_patrol_gate`：巡检每轮的闸门裁决（不一致→关闸，连续干净→重开），
   并把 dirty_orders 纳入可重开原因，使关闸状态无需重启即可自愈。
"""
from __future__ import annotations

import time
from typing import Any, Dict, FrozenSet, List, Tuple

from loguru import logger

# INIT 残留宽限期：本地已记账但从未拿到交易所 order_id 的单，在此窗口内视为在途
# 提高到 600s：代理 API 延迟 3s+ + 巡检超时 10s 叠加时，发单到回执超过 300s 很常见
INIT_RESIDUE_GRACE_SECONDS = 600.0

# 巡检可以把它重新打开的关闸原因（其余原因说明另有硬锁，巡检无权解除）
GATE_REOPEN_REASONS: FrozenSet[str] = frozenset({
    "patrol_api_failed",
    "patrol_mismatch",
    "patrol_reconciliation_failed",
    "dirty_orders",
})

# #397：硬锁类原因——只有对应链路自己（启动同步/完整性校验）能解除；
# 巡检关闸不得覆盖它，否则一次 API 瞬断就把硬锁「洗白」成可重开原因。
GATE_HARD_LOCK_REASONS: FrozenSet[str] = frozenset({
    "not_synced",
    "db_integrity_failed",
    "order_api_failed",
})


def is_init_residue(status: Any, exchange_order_id: Any, create_time: Any,
                    now: float, grace_seconds: float = INIT_RESIDUE_GRACE_SECONDS) -> bool:
    """INIT + 无交易所 order_id + 创建超过宽限期 = 进程重启留下的残留单。"""
    if _status_name(status) != "init" or exchange_order_id:
        return False
    try:
        age = now - float(create_time or 0)
    except (TypeError, ValueError):
        return False
    return age > grace_seconds


def _status_name(status: Any) -> str:
    """状态可能是 str 或 PersistedOrderStatus，统一取小写值名。"""
    return str(getattr(status, "value", status) or "").strip().lower()


class OrderSelfHealMixin:
    """OrderPatrolService 的自愈步骤（依赖 store/gate/_alert/_run_patrol_io/_successful_clean_patrols）。"""

    async def heal_init_residue(self, lo: Dict[str, Any], exchange_orders: List[Dict[str, Any]],
                                mismatches: List[Dict[str, Any]]) -> bool:
        """处置超期 INIT 残留单；返回 False 表示该单仍在宽限期内（在途，不能判死）。

        交易所侧仍能按 clOrdId 对上时说明不是残留而是丢回执，记为不一致并保持关闸，
        绝不把可能被受理的订单写成终态。
        """
        from execution.order_persistence import PersistedOrderStatus, _ORDER_PATROL_DB_EXECUTOR

        if not is_init_residue(lo.get("status"), lo.get("exchange_order_id"),
                               lo.get("create_time"), time.time()):
            return False
        trace_id = lo.get("trace_id", "")
        cl_ord_id = lo.get("cl_ord_id") or ""
        if cl_ord_id and any((od.get("clOrdId") or "") == cl_ord_id for od in exchange_orders):
            mismatches.append({
                "trace_id": trace_id,
                "local_status": lo.get("status"),
                "exchange_status": "live_but_local_init",
                "reason": f"init residue still on exchange via clOrdId={cl_ord_id}",
            })
            return True
        try:
            transitioned = await self._run_patrol_io(
                "order_store.transition_status",
                self.store.transition_status,
                trace_id,
                PersistedOrderStatus.REJECTED,
                executor=_ORDER_PATROL_DB_EXECUTOR,
                timeout=self._db_io_timeout,
            )
        except Exception as exc:
            logger.warning(f"[order_persistence] init residue transition error: {trace_id}: {exc}")
            transitioned = False
        if transitioned is None:
            # 返回值缺失按未成功处理（fail-closed：宁可继续关闸，不猜成交结）
            transitioned = False
        if not transitioned:
            mismatches.append({
                "trace_id": trace_id,
                "local_status": lo.get("status"),
                "exchange_status": "none",
                "reason": "init residue transition refused",
            })
            return True
        logger.info(f"[order_persistence] init residue -> rejected: {trace_id} {lo.get('symbol')}")
        return True

    async def apply_patrol_gate(self, mismatches: List[Dict[str, Any]], in_flight: int) -> None:
        """巡检收尾裁决：不一致即关闸告警，连续干净才重开（含启动同步留下的 dirty_orders）。"""
        self._last_patrol_clean = False
        if mismatches:
            self._successful_clean_patrols = 0
            logger.warning(f"[order_persistence] patrol mismatch: {mismatches}")
            await self._alert("order_state_mismatch",
                              f"巡检发现 {len(mismatches)} 个订单状态不一致",
                              "WARNING", metadata={"mismatches": mismatches})
            self.gate.close("patrol_mismatch", by_patrol=True)
            return
        if in_flight:
            # 在途单尚未拿到交易所 order_id：本轮不算干净，等宽限期到点由残留规则处置
            self._successful_clean_patrols = 0
            return
        open_now, reason = self._gate_snapshot()
        if open_now:
            self._successful_clean_patrols = 0
            return
        if reason not in GATE_REOPEN_REASONS:
            self._successful_clean_patrols = 0
            return
        self._successful_clean_patrols += 1
        self._last_patrol_clean = True
        if self._successful_clean_patrols >= self._reopen_successes:
            self._successful_clean_patrols = 0
            self.gate.open()

    def _gate_snapshot(self) -> Tuple[bool, str]:
        state = self.gate.get_state()
        return bool(state.get("open")), str(state.get("reason") or "")
