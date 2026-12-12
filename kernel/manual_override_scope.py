"""手动开单（manual_override）持仓的进程级豁免登记表。

**Why**：本系统对「非自己下的单」不撤、不改、不碰。但持仓侧的自动处置分散在 7+ 条独立
定时器里（全局风控、孤儿止损、账户杠杆减仓、回撤减仓、条件单心跳、自适应孤儿清理、
相关性减仓、黑天鹅全平），它们各自 `get_positions()` 遍历交易所全部持仓，历史上都不查
归属。实盘 2026-11-16 全局风控就是靠 `_check_position_risk` 每 30s 对用户手动开的
AZTEC-USDT-SWAP 多单发 50% 减仓单，把 527 张吃到 503 张。
逐个组件加 setter + scheduler 逐个同步，新增循环一定会漏；这里做一处共享判据，
scheduler 每轮写入，所有自动处置在动作前问一句 `is_protected_symbol(symbol)`。

**How to apply**：
- 只用于「自动触发的风险处置」路径。操作者显式下达的干预（看板全平/按币种撤单）不走这里，
  但要看到被豁免的仓位——`protected_symbols()` 给调用方做可见性提示。
- 粒度是 symbol（不是 `{symbol}:{side}`）：手动仓所在合约整体不碰，保守侧漏不误伤。
- 未登记（默认空集）时行为与修复前完全一致，不改变任何风控语义。
"""
from loguru import logger
import os
import time
from typing import FrozenSet, Iterable, Set

# r169/R1-4：整集替换，不 clear()+update()。实盘 08:44:27 的 risk_l3 单在提交出口
# 复核时正好撞上 5s 同步循环的 clear/update 窗口，读到空集后放行（AT 已在 08:44:22
# 回到保护集合）。改成不可变 frozenset 的原子引用赋值后，读侧只会看到旧集或新集。
_protected: FrozenSet[str] = frozenset()
_notice_ts: dict = {}
_NOTICE_INTERVAL_SEC = 300.0

_WHITELIST_FILENAME = "manual_override_positions.json"


def manual_override_whitelist_path() -> str:
    """手动开单白名单的唯一权威路径：项目根 ``data/manual_override_positions.json``。

    **Why**：这个路径曾在 ``OrderExecutor.__init__`` 里被算成两级 dirname，落到
    ``execution/data/manual_override_positions.json``——那里躺着一份 2026-11-16 17:12 的
    1 符号旧副本，且是 `:net` 旧键格式。实盘的豁免表因此整日近乎为空，孤儿止损循环
    2026-11-17 一天内对用户手动 XRP-USDT-SWAP 多单下了 29 次 Conditional 平仓止损单。
    任何读取方都用本函数，不要再各自拼路径。
    """
    # kernel/manual_override_scope.py -> kernel/ -> 仓库根
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(project_root, "data", _WHITELIST_FILENAME)


def set_protected_symbols(symbols: Iterable[str]) -> None:
    """全量替换豁免集合（空输入 = 清空，风控恢复正常处置）。

    r169：不要改回 clear()+update()。发布点每 5s 全量重写一次，而提交出口在另一个
    线程/task 上读；两步之间被调度就会读到空集，从而把本应豁免的账户级风控单放出去。
    """
    global _protected
    try:
        _protected = frozenset(str(s) for s in (symbols or ()))
    except TypeError:
        logger.warning(f"[manual-override-scope] 不可迭代的豁免集合实参: {symbols!r}")


def protected_symbols() -> Set[str]:
    return set(_protected)


def guard_skip_receipt(symbol: str, context: str) -> None:
    """#237: 逐条处置回执——每次豁免守卫跳过都必须留痕，不限频。

    `is_protected_symbol` 的 CRITICAL 按 symbol 300s 限频，数量级对不上实盘动作频次。
    每个调用点在跳过时调用本函数，WARNING 级别、不限频、格式统一，供审计扫描。
    """
    logger.warning(f"[guard-disposition] {context} skipped {symbol}: manual_override 白名单持仓")


def is_protected_symbol(symbol: str, context: str = "") -> bool:
    """该 symbol 是否为手动开单持仓（自动风险处置必须绕行）。

    跳过是"少做一次风控"，静默跳过比误平更危险，所以按 symbol 限频留痕。
    """
    if symbol not in _protected:
        return False
    now = time.time()
    if now - _notice_ts.get(symbol, 0.0) >= _NOTICE_INTERVAL_SEC:
        _notice_ts[symbol] = now
        logger.critical(
            f"[manual-override-scope] {context or '自动风险处置'} 已跳过 {symbol}："
            f"手动开单白名单持仓，本系统不撤/不改/不碰，该仓风险由操作者自担"
        )
    return True


# 按交易所全量持仓做减仓/平仓的账户级下单方（历史上都不查归属：#96/#98/#115/#124/#166）。
# 策略自身的开平仓不在表内：它平的是本系统账本里的仓，同合约有手动仓时也必须能出场。
# "system" 是 `_emergency_close_all` / 缩仓30% 两条链的署名（`_task_infra.py`、
# `_signal_pipeline.py`），数量直接取交易所全量持仓 ⇒ 与 risk_l3 同类，必须进表。
ACCOUNT_RISK_STRATEGIES = frozenset({
    "risk_l3", "global_risk", "profit_lock", "correlation_risk", "blacklist", "agi_profit_take",
    # #166：`_emergency_close_all` / `_on_risk_reduce_size` 署名的就是 "system"——唯一会
    # "平掉交易所全量持仓"的两条链原先不在这张表里，`is_unowned_risk_order()` 对它们恒 False，
    # 于是 #124 的提交出口复核对这条路径结构性失明。
    "system",
    # #164：`TradingSessionManager._drain_positions` 的署名（`strategy_name="session_drain"`）。
    # 本类实盘未构造，但它一旦接线就是"300s 内每 5s 把整簿再平一遍"，同属账户级处置。
    "session_drain",
    # #190：`services/trading_recovery.py` 的减仓/全平直接 `okx_client.place_order`，绕开
    # 执行器 ⇒ #124 的提交出口复核对它结构性失明。它按交易所全量持仓取数，与 risk_l3 同类。
    "trading_recovery",
})


def is_unowned_risk_order(strategy_name: str, symbol: str) -> bool:
    """下单出口的最后一次归属复核：判据在决策循环里问过，但决策到提交隔着队列（实盘 13s），豁免可能刚登记。"""
    if str(strategy_name or "") not in ACCOUNT_RISK_STRATEGIES:
        return False
    return is_protected_symbol(symbol, f"{strategy_name} 下单出口")
