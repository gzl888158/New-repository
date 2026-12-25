"""平仓数量守卫：止损/平仓前按交易所真实剩余裁剪，成交后复核残仓并清尾。

根因：止损/平仓数量取策略层记账仓位（可能与交易所实际不同），出现两类事故：
1. 传入量 > 实际剩余 → reduce_only 超量被拒/部分成交，仓位继续裸奔；
2. 传入量 < 实际剩余 → 只平一部分，剩余仓位变成无策略归属的 orphan（如 ARB 止损失败后残 56.7 张）。
另：止损触发后若仅部分成交，无人复核残仓，残仓长期无止损保护。

闭环：
- 下单前：`_cap_close_qty_to_exchange` 用交易所持仓校正数量（查询失败 fail-open，止损优先保平仓）；
  现货走 `_cap_close_qty_to_spot_balance`（现货是余额不是持仓，`/api/v5/account/positions` 里没有它）；
- 成交后：`_notify_fill_callbacks` 检测止损类 reduce-only 成交 → 延迟复核残仓，
  仍有余量则 reduce-only 市价清尾（每 symbol 30s 冷却，最多一次）。
  #191: 清尾默认关（`execution.residual_sweep_enabled`），下单走正门 `_submit_order`
  并带 okxqt 归属前缀——旁路出口一旦丢了前缀，巡检与归属判定就认领不到自己的单。
"""
import asyncio
from datetime import datetime
from typing import Any, Dict

from loguru import logger

from kernel.contracts import is_spot_inst
from kernel.order_ownership import build_own_clordid

from ._close_qty_spot import SpotCloseQtyMixin
from ._critical_io import critical_to_thread

# 成交回执后等待交易所仓位落库的时间
SWEEP_SETTLE_SEC = 2.0
# 同一 symbol 的清尾冷却，防止与策略层自身的平仓/对账重复下单
SWEEP_COOLDOWN_SEC = 30.0


class CloseQtyGuardMixin(SpotCloseQtyMixin):
    """平仓数量守卫（裁剪 + 残仓清尾）。现货裁剪见 `_close_qty_spot`。"""

    @staticmethod
    def _match_side_contracts(positions: list, symbol: str, pos_side: str) -> float:
        """取 symbol+方向在交易所的合约张数。

        - 持仓带明确 long/short：按方向取，不跨方向混用（对冲模式下多空并存）；
        - 持仓为 net/空（单向模式）：直接取该 symbol 总量；
        - pos_side 未知：不按方向过滤，取总量（避免误跳过平仓）。
        """
        side = str(pos_side or "").lower()
        matched = 0.0
        net_total = 0.0
        side_known = False
        for pos_data in positions:
            if not isinstance(pos_data, dict) or pos_data.get("instId") != symbol:
                continue
            try:
                qty = abs(float(pos_data.get("pos") or 0))
            except (TypeError, ValueError):
                continue
            pos_s = str(pos_data.get("posSide", "") or "").lower()
            if pos_s in ("long", "short"):
                side_known = True
                if pos_s == side or not side:
                    matched = max(matched, qty)
            else:
                net_total = max(net_total, qty)
        return matched if side_known else net_total

    def _ensure_close_qty_guard_state(self) -> None:
        if getattr(self, "_cq_ready", False):
            return
        self._cq_sweep_last: Dict[str, datetime] = {}
        self._cq_sweep_tasks: Dict[str, Any] = {}
        self._cq_ready = True

    async def _cap_close_qty_to_exchange(
        self, symbol: str, pos_side: str, quantity: float
    ) -> float:
        """把平仓数量裁剪到交易所实际剩余。

        - 查询失败/返回 None → 返回原值（fail-open：止损不能因查询失败而放弃平仓）
        - 确认无该 symbol 持仓 → 0（调用方跳过下单，避免无效 reduce_only）
        - 实际剩余更小 → 用实际剩余，避免超量拒单；更大 → 保留原值，由残仓清尾补齐（夹量留 WARNING，#206）
        """
        if is_spot_inst(symbol):
            # 现货没有"持仓"：/api/v5/account/positions 只返回衍生品，ETH-USDT 现货余额
            # 在这里恒等于 0 → 平仓数量被裁成 0，止损/止盈信号被当成"已成交"丢弃
            # （2026-11-14 实盘 ETH-USDT stop_loss 每轮 "Close signal skipped: no exchange position"）。
            # 现货按 base 币可卖余额裁剪，语义与合约侧一致。
            return await self._cap_close_qty_to_spot_balance(symbol, quantity)
        try:
            positions = await critical_to_thread(self, self._get_positions_checked)
        except Exception as e:
            logger.debug(f"[CLOSE-QTY] position query error {symbol}: {e}")
            return quantity
        if positions is None:
            return quantity
        if not isinstance(positions, list):
            return quantity

        actual_contracts = self._match_side_contracts(positions, symbol, pos_side)
        if actual_contracts <= 0:
            return 0.0
        try:
            actual_coins = await critical_to_thread(self, 
                self._contracts_to_coins_checked, symbol, actual_contracts
            )
        except Exception:
            return quantity
        if actual_coins <= 0:
            return quantity
        capped = min(float(quantity), float(actual_coins))
        if capped < float(quantity):
            logger.warning(
                f"[CLOSE-QTY] cap close qty {symbol}: {quantity:.6f} -> {capped:.6f} "
                f"(exchange remaining {actual_coins:.6f})"
            )
        return capped

    def _notify_fill_callbacks(self, fill_payload: Dict[str, Any]):
        """止损类平仓成交后调度残仓复核。"""
        try:
            payload = fill_payload or {}
            if bool(payload.get("reduce_only")) and "stop" in str(
                payload.get("signal_type", "")
            ).lower():
                self._schedule_residual_sweep(payload)
        except Exception as e:
            logger.debug(f"[CLOSE-QTY] sweep schedule error: {e}")
        return super()._notify_fill_callbacks(fill_payload)

    def _schedule_residual_sweep(self, payload: Dict[str, Any]) -> None:
        # #191: 清尾是绕过策略层、直接对交易所下 reduce-only 市价单的出口，默认关。
        # 放在建任务之前：未上膛时连持仓查询的 REST 开销都不该产生。
        exec_cfg = self.config.get("execution") or {}
        if not exec_cfg.get("residual_sweep_enabled", False):
            return
        self._ensure_close_qty_guard_state()
        symbol = str(payload.get("symbol") or "")
        pos_side = str(payload.get("pos_side") or payload.get("direction") or "").lower()
        if not symbol or pos_side not in ("long", "short"):
            return
        key = f"{symbol}:{pos_side}"
        now = datetime.now()
        last = self._cq_sweep_last.get(key)
        if last and (now - last).total_seconds() < SWEEP_COOLDOWN_SEC:
            return
        task = self._cq_sweep_tasks.get(key)
        if task is not None and not task.done():
            return
        self._cq_sweep_last[key] = now
        task = asyncio.create_task(self._sweep_residual_position(symbol, pos_side))
        self._cq_sweep_tasks[key] = task

    async def _sweep_residual_position(self, symbol: str, pos_side: str) -> None:
        """复核止损后的交易所残仓；仍有余量则 reduce-only 市价清尾。"""
        await asyncio.sleep(SWEEP_SETTLE_SEC)
        try:
            positions = await critical_to_thread(self, self._get_positions_checked)
        except Exception as e:
            logger.warning(f"[CLOSE-QTY] residual check failed {symbol}: {e}")
            return
        if not isinstance(positions, list):
            return
        residual_contracts = self._match_side_contracts(positions, symbol, pos_side)
        leverage = 1
        for pos_data in positions:
            if not isinstance(pos_data, dict) or pos_data.get("instId") != symbol:
                continue
            try:
                leverage = int(float(pos_data.get("lever") or 1) or 1)
            except (TypeError, ValueError):
                leverage = 1
            break
        if residual_contracts <= 0:
            return
        try:
            residual_coins = await critical_to_thread(self, 
                self._contracts_to_coins_checked, symbol, residual_contracts
            )
        except Exception:
            return
        if residual_coins <= 0:
            return
        side = "sell" if pos_side == "long" else "buy"
        # #191: 正门是 _submit_order（签名逐位对应）；此前调的 _place_order_checked 在生产里
        # 根本不存在，AttributeError 被下面的 except 吞成 warning，清尾从未真发射。
        if not getattr(self, "_idempotency_enabled", True):
            # 关掉幂等键就等于关掉归属前缀，巡检与归属判定认领不到这张单——宁可不清尾。
            logger.error(f"[#191] 残仓清尾已拒: 幂等键关闭会丢 okxqt 归属前缀 {symbol}")
            return
        clordid = build_own_clordid(self.config, symbol, tag="sweep", strategy="closeqty")
        try:
            result = await self._submit_order(
                symbol, side, "market", residual_coins, 0, leverage,
                pos_side, True, clordid,
            )
        except Exception as e:
            logger.warning(
                f"[CLOSE-QTY] residual sweep order error {symbol}: {type(e).__name__}: {e}"
            )
            return
        if (
            isinstance(result, dict)
            and not result.get("_failed", False)
            and str(result.get("sCode", "0")) == "0"
        ):
            logger.warning(
                f"[CLOSE-QTY] residual position swept {symbol} {pos_side} "
                f"qty={residual_coins:.6f} ({residual_contracts:.4f} contracts)"
            )
        else:
            logger.error(
                f"[CLOSE-QTY] residual sweep failed {symbol} {pos_side}: {result}"
            )
