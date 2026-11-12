"""现货已实现利润自动落袋（Profit Sweep）。

口径：「已实现利润」= trade_records 中现货已平仓记录（symbol 不含 -SWAP）的 pnl 累计；
首次运行记录 baseline（存量盈亏不计入落袋），此后待落袋利润 = 已实现利润 - baseline -
已划转金额；达阈值且过冷却期后按 transfer_ratio 划转到资金账户，其余留在交易账户复投。
划转/查询失败只记日志，不影响主交易循环（fail-safe）。
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger

DEFAULT_STATE_PATH = "./data/profit_sweep_state.json"
SPOT_STRATEGIES = ("spot_grid", "spot_martingale")


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    """原子写 JSON（临时文件 + os.replace）；不依赖 utils，避免 kernel↔utils 双向依赖。"""
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _f(value: Any, default: float = 0.0) -> float:
    """安全转 float（None/空串/NaN/Inf 均回退默认值）。"""
    try:
        if value is None or value == "":
            return default
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number == number and number not in (float("inf"), float("-inf")) else default


class ProfitSweepEngine:
    """把现货已实现利润按比例划转到资金账户（真实资金流落袋）。"""

    def __init__(self, config: Dict[str, Any], okx_client, state_path: str = DEFAULT_STATE_PATH):
        cfg = config.get("profit_sweep") or {}
        self._enabled = bool(cfg.get("enabled", False))
        self._threshold = max(0.0, _f(cfg.get("threshold_usdt"), 5.0))
        self._ratio = min(1.0, max(0.0, _f(cfg.get("transfer_ratio"), 0.5)))
        self._min_transfer = max(0.0, _f(cfg.get("min_transfer_usdt"), 0.5))
        self._cooldown = max(0.0, _f(cfg.get("min_interval_seconds"), 3600.0))
        self._currency = str(cfg.get("currency") or "USDT")
        self.loop_interval = max(30.0, _f(cfg.get("loop_interval_seconds"), 600.0))
        self._db_path = str((config.get("sqlite") or {}).get("db_path") or "./data/trading.db")
        self._okx = okx_client
        self._state_path = state_path
        self._state = self._load_state()
        logger.info(
            f"[PROFIT_SWEEP] enabled={self._enabled} threshold={self._threshold:.2f} "
            f"ratio={self._ratio:.0%} cooldown={self._cooldown:.0f}s currency={self._currency}"
        )

    @property
    def enabled(self) -> bool:
        return self._enabled

    # ==================== 状态持久化 ====================

    def _load_state(self) -> Dict[str, Any]:
        try:
            with open(self._state_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                return {
                    "baseline_pnl": raw.get("baseline_pnl"),
                    "swept_total": _f(raw.get("swept_total")),
                    "last_transfer_ts": _f(raw.get("last_transfer_ts")),
                    "history": list(raw.get("history") or [])[-20:],
                }
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.warning(f"[PROFIT_SWEEP] state load failed: {exc}")
        return {"baseline_pnl": None, "swept_total": 0.0, "last_transfer_ts": 0.0, "history": []}

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._state_path) or ".", exist_ok=True)
            _atomic_write_json(self._state_path, dict(self._state, updated_at=datetime.now().isoformat()))
        except Exception as exc:
            logger.warning(f"[PROFIT_SWEEP] state save failed: {exc}")

    # ==================== 数据查询 ====================

    def realized_spot_profit(self) -> Optional[float]:
        """现货已实现盈亏累计；查询失败返回 None（本轮放弃，不误判为 0）。"""
        try:
            conn = sqlite3.connect(self._db_path, timeout=5)
            try:
                row = conn.execute(
                    "SELECT COALESCE(SUM(pnl), 0) FROM trade_records "
                    "WHERE status = 'closed' AND symbol NOT LIKE '%-SWAP' "
                    "AND strategy_name IN (?, ?)",
                    SPOT_STRATEGIES,
                ).fetchone()
            finally:
                conn.close()
        except Exception as exc:
            logger.debug(f"[PROFIT_SWEEP] trade_records query failed: {exc}")
            return None
        return _f(row[0]) if row else None

    def _available_balance(self) -> Optional[float]:
        """交易账户可用余额（划转上限）；查询失败返回 None，由交易所侧兜底。"""
        try:
            balance = self._okx.get_spot_balance(self._currency)
        except Exception as exc:
            logger.debug(f"[PROFIT_SWEEP] balance query failed: {exc}")
            return None
        if not isinstance(balance, dict):
            return None
        return max(0.0, _f(balance.get("available")))

    # ==================== 主流程 ====================

    def sweep_once(self) -> Dict[str, Any]:
        """执行一次落袋判定（同步，供调度器线程池调用；异常不外抛）。"""
        result = {"action": "skip", "pending": 0.0, "transferred": 0.0}
        if not self._enabled:
            return result
        transfer = getattr(self._okx, "transfer_to_funding", None)
        if not callable(transfer):
            result["action"] = "unsupported"
            return result
        total = self.realized_spot_profit()
        if total is None:
            return result

        baseline = self._state.get("baseline_pnl")
        if baseline is None:
            self._state["baseline_pnl"] = round(total, 4)
            self._save_state()
            logger.info(f"[PROFIT_SWEEP] baseline captured: {total:.4f} (存量盈亏不计入落袋)")
            result["action"] = "baseline"
            return result

        pending = total - _f(baseline) - _f(self._state.get("swept_total"))
        result["pending"] = round(pending, 4)
        if pending < self._threshold:
            return result
        if time.time() - _f(self._state.get("last_transfer_ts")) < self._cooldown:
            result["action"] = "cooldown"
            return result

        amount = round(pending * self._ratio, 2)
        available = self._available_balance()
        if available is not None:
            amount = round(min(amount, available), 2)
        if amount < max(self._min_transfer, 0.01):
            result["action"] = "below_min"
            logger.info(
                f"[PROFIT_SWEEP] pending={pending:.4f} 但可划转 {amount:.2f} < 最小额 "
                f"{self._min_transfer:.2f}，跳过本轮"
            )
            return result
        if not transfer(self._currency, amount):
            result["action"] = "failed"
            return result

        self._state["swept_total"] = round(_f(self._state.get("swept_total")) + amount, 4)
        self._state["last_transfer_ts"] = time.time()
        history = list(self._state.get("history") or [])
        history.append({"ts": datetime.now().isoformat(), "amount": amount, "pending": round(pending, 4)})
        self._state["history"] = history[-20:]
        self._save_state()
        result.update(action="transferred", transferred=amount)
        logger.info(
            f"[PROFIT_SWEEP] 已划转 {amount:.2f} {self._currency} 到资金账户 "
            f"(pending={pending:.4f}, ratio={self._ratio:.0%})"
        )
        return result


async def profit_sweep_loop(engine: ProfitSweepEngine) -> None:
    """后台循环：周期性检查并执行落袋（任何异常都不影响主循环）。"""
    await asyncio.sleep(60)
    while True:
        try:
            await asyncio.to_thread(engine.sweep_once)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[PROFIT_SWEEP] loop error: {exc}")
        await asyncio.sleep(engine.loop_interval)


def attach_profit_sweep(scheduler) -> Any:
    """在调度器上装配利润落袋组件，返回可注册的后台循环协程。"""
    engine = ProfitSweepEngine(scheduler.config, getattr(scheduler, "okx_client", None))
    scheduler.profit_sweep = engine
    return profit_sweep_loop(engine)
