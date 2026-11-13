"""已实现利润自动落袋（Profit Sweep）。

口径：「已实现利润」默认取全部策略的已平仓 pnl（scope=all，与 PnLReconciler 的权威口径
同源，含 trade_records 分片）；原实现只统计 `symbol NOT LIKE '%-SWAP'` 且 strategy_name
∈ (spot_grid, spot_martingale) 的记录，实测 trading.db 里这类记录 0 行，待落袋利润恒为空，
落袋链路从未真正执行过一次。scope 仍可显式收紧为 spot（只落现货利润）。

流程：首次运行记录 baseline（存量盈亏不计入落袋）→ 待落袋利润 = 已实现利润 - baseline -
已落袋金额 → 达阈值且过冷却期后按 transfer_ratio 划转到资金账户 → 校验资金账户到账 →
写入持久化账本 profit_sweep_ledger，并把出账金额从进程内 total_capital 快照中扣掉。
已落袋金额同时记账本与状态 JSON，取较大者：宁可少落袋，也不重复划转已经出账的利润。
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
LEDGER_TABLE = "profit_sweep_ledger"
LEDGER_JSON_TOLERANCE = 0.01      # 账本与状态 JSON 的累计差额容忍（超出则告警）
FUNDING_ARRIVAL_TOLERANCE = 0.99  # 资金账户到账增量至少覆盖划转额的 99%
SCOPE_ALL = "all"
SCOPE_SPOT = "spot"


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


def tighten_tradable_capital(config: Dict[str, Any], amount: float) -> bool:
    """把已划走的利润从进程内本金快照里扣掉。

    交易所侧 totalEq/availBal 已随划转真实减少，只有 config.trading.total_capital
    （启动时按权益播种、进程内不再更新）会因此虚高，进而放大仓位。
    """
    if amount <= 0:
        return False
    trading = config.get("trading") if isinstance(config, dict) else None
    if not isinstance(trading, dict):
        return False
    current = _f(trading.get("total_capital"))
    if current <= 0:
        return False
    tightened = round(current - amount, 8)
    if tightened <= 0:
        logger.warning(f"[PROFIT_SWEEP] total_capital {current:.4f} 不足以扣减落袋 {amount:.4f}，保持不动")
        return False
    trading["total_capital"] = tightened
    logger.info(f"[PROFIT_SWEEP] 可投本金快照收紧: {current:.4f} -> {tightened:.4f}")
    return True


class ProfitSweepEngine:
    """把已实现利润按比例划转到资金账户（真实资金流落袋）。"""

    def __init__(self, config: Dict[str, Any], okx_client, state_path: str = DEFAULT_STATE_PATH,
                 sqlite_storage: Any = None):
        cfg = (config or {}).get("profit_sweep") or {}
        self._config = config if isinstance(config, dict) else {}
        self._enabled = bool(cfg.get("enabled", False))
        self._threshold = max(0.0, _f(cfg.get("threshold_usdt"), 5.0))
        self._ratio = min(1.0, max(0.0, _f(cfg.get("transfer_ratio"), 0.5)))
        self._min_transfer = max(0.0, _f(cfg.get("min_transfer_usdt"), 0.5))
        self._cooldown = max(0.0, _f(cfg.get("min_interval_seconds"), 3600.0))
        self._currency = str(cfg.get("currency") or "USDT")
        self._scope = SCOPE_SPOT if str(cfg.get("scope") or SCOPE_ALL).strip().lower() == SCOPE_SPOT else SCOPE_ALL
        self._verify_funding = bool(cfg.get("verify_funding", True))
        self._adjust_capital = bool(cfg.get("adjust_tradable_capital", True))
        self.loop_interval = max(30.0, _f(cfg.get("loop_interval_seconds"), 600.0))
        self._db_path = str((self._config.get("sqlite") or {}).get("db_path") or "./data/trading.db")
        self._okx = okx_client
        self._storage = sqlite_storage
        self._state_path = state_path
        self._state = self._load_state()
        logger.info(
            f"[PROFIT_SWEEP] enabled={self._enabled} scope={self._scope} threshold={self._threshold:.2f} "
            f"ratio={self._ratio:.0%} cooldown={self._cooldown:.0f}s currency={self._currency} "
            f"verify_funding={self._verify_funding}"
        )

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def scope(self) -> str:
        return self._scope

    # ==================== 状态持久化 ====================

    def _load_state(self) -> Dict[str, Any]:
        state = {"baseline_pnl": None, "swept_total": 0.0, "last_transfer_ts": 0.0,
                 "history": [], "scope": self._scope}
        try:
            with open(self._state_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                state["swept_total"] = _f(raw.get("swept_total"))
                state["last_transfer_ts"] = _f(raw.get("last_transfer_ts"))
                state["history"] = list(raw.get("history") or [])[-20:]
                stored_scope = raw.get("scope")
                if stored_scope != self._scope:
                    # 口径换了（旧版基线是在永远命中 0 行的现货过滤下记的，等于 0），基线必须重取
                    if raw.get("baseline_pnl") is not None:
                        logger.warning(
                            f"[PROFIT_SWEEP] 状态口径 {stored_scope or 'legacy'} != 当前 {self._scope}，"
                            f"丢弃旧 baseline {raw.get('baseline_pnl')!r} 并重新记账"
                        )
                    return state
                state["baseline_pnl"] = raw.get("baseline_pnl")
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.warning(f"[PROFIT_SWEEP] state load failed: {exc}")
        return state

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._state_path) or ".", exist_ok=True)
            _atomic_write_json(self._state_path, dict(self._state, updated_at=datetime.now().isoformat()))
        except Exception as exc:
            logger.warning(f"[PROFIT_SWEEP] state save failed: {exc}")

    # ==================== 数据查询 ====================

    def _query_sum(self, sql: str, params: tuple = ()) -> Optional[float]:
        """本库只读聚合；表缺失/查询失败返回 None（调用方按 fail-closed 处理，不当作 0）。"""
        try:
            conn = sqlite3.connect(self._db_path, timeout=5)
            try:
                row = conn.execute(sql, params).fetchone()
            finally:
                conn.close()
        except Exception as exc:
            logger.debug(f"[PROFIT_SWEEP] query failed ({sql}): {exc}")
            return None
        return _f(row[0]) if row and len(row) else None

    def _realized_all_from_db(self) -> Optional[float]:
        return self._query_sum(
            "SELECT COALESCE(SUM(pnl), 0) FROM trade_records WHERE status = 'closed' AND pnl IS NOT NULL"
        )

    def _realized_spot_from_db(self) -> Optional[float]:
        return self._query_sum(
            "SELECT COALESCE(SUM(pnl), 0) FROM trade_records "
            "WHERE status = 'closed' AND pnl IS NOT NULL AND symbol NOT LIKE '%-SWAP' "
            "AND strategy_name IN (?, ?)",
            SPOT_STRATEGIES,
        )

    def _is_zero_sentinel(self, total: float) -> bool:
        """get_authoritative_realized_pnl 失败时返回 0.0，与真实 0 盈亏无法区分 → 用热表直查做哨兵。"""
        if abs(total) > 1e-12:
            return False
        direct = self._realized_all_from_db()
        return direct is not None and abs(direct) > 1e-12

    def realized_profit(self) -> Optional[float]:
        """按 scope 口径的已实现利润；任何一处不可信都返回 None（本轮放弃，不误判为 0）。

        scope=all 必须走对账同源的分片感知口径：热表直查会漏掉 trade_records_YYYYMM 分片，
        两种口径混用会让 pending 凭空跳涨（实测热表 -7.13 vs 全口径 -20.68），等于把本金当利润落袋。
        """
        if self._scope == SCOPE_SPOT:
            return self._realized_spot_from_db()
        getter = getattr(self._storage, "get_authoritative_realized_pnl", None)
        if not callable(getter):
            logger.warning("[PROFIT_SWEEP] scope=all 缺少 sqlite_storage（无法跨分片统计），本轮不落袋")
            return None
        try:
            total = _f(getter())
        except Exception as exc:
            logger.warning(f"[PROFIT_SWEEP] authoritative pnl unavailable: {exc}")
            return None
        if self._is_zero_sentinel(total):
            logger.warning("[PROFIT_SWEEP] 权威口径返回 0 而热表非零，判定为查询失败哨兵，本轮不落袋")
            return None
        return total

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

    def _funding_balance(self) -> Optional[float]:
        """资金账户余额（到账校验用）；不支持或未就绪返回 None（不下结论）。"""
        getter = getattr(self._okx, "get_funding_balance", None)
        if not callable(getter) or not self._verify_funding:
            return None
        try:
            balance = getter(self._currency)
        except Exception as exc:
            logger.debug(f"[PROFIT_SWEEP] funding balance query failed: {exc}")
            return None
        if not isinstance(balance, dict):
            return None
        return _f(balance.get("available"))

    def _confirm_arrival(self, before: Optional[float], amount: float) -> Optional[bool]:
        """划转后资金账户增量是否覆盖划转额；None = 无法判定（不阻断记账，仅不算验证通过）。"""
        if before is None:
            return None
        after = self._funding_balance()
        if after is None:
            return None
        delta = after - before
        if delta >= amount * FUNDING_ARRIVAL_TOLERANCE:
            return True
        logger.warning(
            f"[PROFIT_SWEEP] 划转 {amount:.4f} {self._currency} 未见到账 "
            f"(资金账户增量 {delta:+.4f})，已记账但标记未验证，请核对交易所划转记录"
        )
        return False

    # ==================== 已落袋账本（持久化，状态 JSON 丢失也不重复划转） ====================

    def banked_total(self) -> Optional[float]:
        """账本累计已落袋金额；表尚未创建或查询失败返回 None（调用方回退状态 JSON）。"""
        return self._query_sum(f"SELECT COALESCE(SUM(amount), 0) FROM {LEDGER_TABLE}")

    def unverified_total(self) -> Optional[float]:
        return self._query_sum(f"SELECT COALESCE(SUM(amount), 0) FROM {LEDGER_TABLE} WHERE verified = 0")

    def _resolve_banked(self) -> float:
        """账本与状态 JSON 双记取较大者：宁可少落袋，也不把已出账的利润再划一次。"""
        ledger = self.banked_total()
        state = _f(self._state.get("swept_total"))
        if ledger is None:
            return state
        if abs(ledger - state) > LEDGER_JSON_TOLERANCE:
            logger.warning(
                f"[PROFIT_SWEEP] 落袋账本 {ledger:.4f} 与状态文件 {state:.4f} 不一致，按较大值记账"
            )
        return max(ledger, state)

    def _append_ledger(self, amount: float, pending: float, verified: bool) -> bool:
        """落袋流水入库（首次划转才建表，避免无谓写实盘库 schema）。失败返回 False，只告警。"""
        entry = {
            "ts": datetime.now().isoformat(),
            "amount": amount,
            "pending": round(pending, 4),
            "currency": self._currency,
            "scope": self._scope,
            "verified": 1 if verified else 0,
        }
        try:
            conn = sqlite3.connect(self._db_path, timeout=5)
            try:
                conn.execute(
                    f"CREATE TABLE IF NOT EXISTS {LEDGER_TABLE} ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, amount REAL NOT NULL, "
                    "pending REAL, currency TEXT, scope TEXT, verified INTEGER DEFAULT 1, note TEXT)"
                )
                conn.execute(
                    f"INSERT INTO {LEDGER_TABLE} (ts, amount, pending, currency, scope, verified) "
                    "VALUES (:ts, :amount, :pending, :currency, :scope, :verified)",
                    entry,
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:
            logger.warning(f"[PROFIT_SWEEP] ledger append failed: {exc}")
            return False
        return True

    # ==================== 主流程 ====================

    def sweep_once(self) -> Dict[str, Any]:
        """执行一次落袋判定（同步，供调度器线程池调用；异常不外抛）。"""
        result: Dict[str, Any] = {"action": "skip", "pending": 0.0, "transferred": 0.0,
                                  "verified": None}
        if not self._enabled:
            return result
        transfer = getattr(self._okx, "transfer_to_funding", None)
        if not callable(transfer):
            result["action"] = "unsupported"
            return result
        total = self.realized_profit()
        if total is None:
            return result

        baseline = self._state.get("baseline_pnl")
        if baseline is None:
            self._state["baseline_pnl"] = round(total, 4)
            self._save_state()
            logger.info(f"[PROFIT_SWEEP] baseline captured: {total:.4f} (存量盈亏不计入落袋)")
            result["action"] = "baseline"
            return result

        pending = total - _f(baseline) - self._resolve_banked()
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

        before_funding = self._funding_balance()
        if not transfer(self._currency, amount):
            result["action"] = "failed"
            return result

        arrived = self._confirm_arrival(before_funding, amount)
        self._append_ledger(amount, pending, arrived is not False)
        self._state["swept_total"] = round(_f(self._state.get("swept_total")) + amount, 4)
        self._state["last_transfer_ts"] = time.time()
        history = list(self._state.get("history") or [])
        history.append({
            "ts": datetime.now().isoformat(), "amount": amount,
            "pending": round(pending, 4), "verified": arrived,
        })
        self._state["history"] = history[-20:]
        self._save_state()
        if self._adjust_capital:
            tighten_tradable_capital(self._config, amount)
        result.update(action="transferred", transferred=amount,
                      verified=None if arrived is None else bool(arrived))
        logger.info(
            f"[PROFIT_SWEEP] 已划转 {amount:.2f} {self._currency} 到资金账户 "
            f"(pending={pending:.4f}, ratio={self._ratio:.0%}, verified={result['verified']})"
        )
        return result

    def status(self) -> Dict[str, Any]:
        """只读快照（不触发任何划转），供监控/面板确认落袋链路是否真的可用。"""
        total = self.realized_profit()
        raw_baseline = self._state.get("baseline_pnl")
        banked_ledger = self.banked_total()
        banked = self._resolve_banked()
        pending = None if total is None or raw_baseline is None else round(total - _f(raw_baseline) - banked, 4)
        return {
            "enabled": self._enabled,
            "scope": self._scope,
            "currency": self._currency,
            "threshold_usdt": self._threshold,
            "transfer_ratio": self._ratio,
            "realized_profit": None if total is None else round(total, 4),
            "baseline_pnl": None if raw_baseline is None else round(_f(raw_baseline), 4),
            "banked_total": round(banked, 4),
            "banked_ledger": None if banked_ledger is None else round(banked_ledger, 4),
            "banked_state": round(_f(self._state.get("swept_total")), 4),
            "unverified_total": self.unverified_total(),
            "pending": pending,
            "last_transfer_ts": _f(self._state.get("last_transfer_ts")),
            "transfers": len(self._state.get("history") or []),
        }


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
    engine = ProfitSweepEngine(
        scheduler.config,
        getattr(scheduler, "okx_client", None),
        sqlite_storage=getattr(scheduler, "sqlite_storage", None),
    )
    scheduler.profit_sweep = engine
    if engine.enabled:
        logger.info(f"[PROFIT_SWEEP] attached, 当前口径快照: {engine.status()}")
    return profit_sweep_loop(engine)
