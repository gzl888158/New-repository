"""P7-4 对账「谁可以被框架接管」的纯判据（#116 D5）。

**Why**：P7-4 见到「交易所有、账本没有」的持仓就补一条 `strategy_name="sync"` 的 open 记录，
并给它挂保护性止损。对**用户手动开的仓**这两步都越界：

1. sync 行一旦落库就永久改变资金归属口径——它进策略额度、进 #111 保证金归属、进孤儿条件单
   清理循环，而被平掉的是用户的仓（2026-11-17 实盘：一天 32 次 `orphan stop loss placed`
   与 33 次条件单清理全打在同一只手动 XRP 多单上，最终演变成 #115 的越权平仓）。
2. 保护性止损触发 = 交易所替用户平仓。执行侧 `_submit_orphan_stop_order` 虽已查豁免表，
   但那道判据只在「动手那一瞬」拦得住；账本落库发生在更早的对账循环里，且每个周期都会
   为同一只手动仓白跑一组 REST（`get algo orders` + ticker + `contracts_to_coins`）。

判据放这里、循环只执行计划，是为了让「归属优先于对账」这条规则可单测：不碰交易所、不碰
数据库、输入输出全显式。

**日志限频**：豁免跳过属「少做一次风控」，静默比误动更危险（#115 的根因之一就是看不见
归属判据当时是否生效），所以按事件种类限频留痕，而不是每轮 60s 刷一条。
"""
from __future__ import annotations

import time
from typing import Dict, List, NamedTuple, Optional, Set

from loguru import logger

from .manual_margin_snapshot import exchange_position_margin

_NOTICE_INTERVAL_SEC = 300.0
_notice_ts: Dict[str, float] = {}


def _notice_once(kind: str, message: str) -> None:
    """同一类提示每 `_NOTICE_INTERVAL_SEC` 最多一条：既留痕又不刷屏。"""
    now = time.time()
    if now - _notice_ts.get(kind, 0.0) < _NOTICE_INTERVAL_SEC:
        return
    _notice_ts[kind] = now
    logger.warning(message)


class AdoptionPlan(NamedTuple):
    """P7-4 对本轮「账本外持仓」的处置计划（元素均为 `{symbol}:{side}` 键）。"""

    stop_recheck: List[str]          # 账本已有 sync 行 → 复查保护性止损
    to_sync: List[str]               # 交易所存在、账本缺失 → 允许补建 sync 行
    skipped_manual: List[str]        # 因归属用户手动开单而跳过（不造行、不挂单）
    skipped_managed: List[str]       # 因策略自管而跳过（等策略自身恢复归属）
    managed_lookup_available: bool   # False = 本调用点拿不到在管集合，守卫形同不存在
    # #233：被判定为手动开单那些仓的**交易所侧保证金占用**（同键）。不造 sync 行是对的
    # （#116 D5），但真金白银仍在账户里；把它随计划一起交出去，资金对账才不至于既不在
    # 策略桶、也不在外部桶 ⇒ 恒 fail-closed。键集合与 skipped_manual 严格同步。
    manual_margin: Dict[str, float] = {}


def _margin_of(position: object) -> float:
    """交易所持仓快照里的保证金占用；取数顺序与账户级汇总一致，口径见 `manual_margin_snapshot`。"""
    return exchange_position_margin(position)


def plan_unmanaged_adoption(okx_positions: Dict[str, object],
                            db_positions: Dict[str, dict], *,
                            managed_symbols: Optional[Set[str]],
                            protected: Optional[Set[str]]) -> AdoptionPlan:
    """拆出 P7-4 的接管计划。豁免仓一律不进计划；本函数不改账本、不发请求。

    `managed_symbols=None` 表示调用点没有在管 symbol 提供器（实盘 `AdaptiveController`
    正是这种状态，见 #120）：此时**不猜测**，按「守卫不可用」返回并留痕，行为与历史一致
    （仍会为策略自管持仓补行），但不再静默。
    """
    protected = {str(s) for s in (protected or ())}
    managed = {str(s) for s in managed_symbols} if managed_symbols is not None else set()
    manual_margin: Dict[str, float] = {}
    plan = AdoptionPlan(stop_recheck=[], to_sync=[], skipped_manual=[], skipped_managed=[],
                        managed_lookup_available=managed_symbols is not None,
                        manual_margin=manual_margin)

    def _skip_manual(key: str) -> None:
        """不接管，但把这笔占用的保证金登记进计划——#233：归属判据不能顺手把证据也丢掉。"""
        plan.skipped_manual.append(key)
        manual_margin[key] = _margin_of(okx_positions[key])

    for key in sorted(set(okx_positions).intersection(db_positions)):
        if (db_positions[key].get("strategy_name") or "") != "sync":
            continue
        if _symbol_of(key, okx_positions[key]) in protected:
            _skip_manual(key)
            continue
        plan.stop_recheck.append(key)

    for key in sorted(k for k in okx_positions if k not in db_positions):
        symbol = _symbol_of(key, okx_positions[key])
        if symbol in protected:
            _skip_manual(key)
            continue
        if symbol in managed:
            plan.skipped_managed.append(key)
            continue
        plan.to_sync.append(key)

    if plan.skipped_manual:
        _notice_once("p7_4_skip_manual",
                     f"P7-4: {len(plan.skipped_manual)} 个持仓已登记为手动开单，不补 sync 行、"
                     f"不挂保护性止损: {plan.skipped_manual}")
    if not plan.managed_lookup_available and plan.to_sync:
        _notice_once("p7_4_managed_guard_dead",
                     "P7-4: 本调用点取不到「策略在管 symbol」集合，重复 open 记录守卫形同不存在"
                     "（已登记 #120）；本轮仍会补建 sync 占位行")
    return plan


def read_managed_symbols(owner: object) -> Optional[Set[str]]:
    """尽力读取「策略在管 symbol」集合；拿不到就返回 `None`，交给判据层显式记成守卫不可用。

    提供器 `_get_managed_position_symbols` 只在模拟执行器侧存在，实盘的 `AdaptiveController`
    并没有它（#120）。旧写法在对账循环里 `try/except AttributeError` + `logger.debug`，于是
    「守卫形同不存在」这件事永远看不见；现在读不到集合这件事本身成为计划里的一个事实，
    由 `plan_unmanaged_adoption` 在真会补行时限频告警。返回 `None` 不代表集合为空。
    """
    lookup = getattr(owner, "_get_managed_position_symbols", None)
    if lookup is None:
        return None
    try:
        return {str(symbol) for symbol in lookup()}
    except Exception as exc:
        logger.debug(f"P7-4: managed symbols lookup failed: {exc}")
        return None


def _symbol_of(key: str, position: object) -> str:
    """优先用解析后的持仓对象，退回键前缀：键格式是 `{symbol}:{side}`（`_position_record_key`）。"""
    symbol = str(getattr(position, "symbol", "") or "")
    if symbol:
        return symbol
    text = str(key)
    return text.rsplit(":", 1)[0] if ":" in text else text
