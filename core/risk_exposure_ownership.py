"""持仓敞口的归属拆分（#229）——「谁的钱」与「要不要为它冻结算」的共享判据。

**Why**：2026-11-21 03:14:36，引擎把自己冻死了。触发者是一笔用户手动 UP-USDT-SWAP 多单
（144 张、名义 353.90 ≥ 权益 145.28）：它先被 `Orphan position tracked` Adopt 进
`get_all_positions()`，再进 `core/risk_monitor.py:395 _check_direction_risk`——那里**没有**
归属过滤，而 #145 的 `exposure_scale=min(1, 名义/权益)` 让「一笔 ≥ 权益的单边仓」必然得
1.00 ⇒ direction emergency ⇒ `risk_mitigation.py:249 enable_kill_switch` ⇒ L0 冻结
17h18m44s、1623 次 `RiskGate BLOCKED`、43 条送不达的 CRITICAL。

问题的本质不是算错，而是**动作与能力不对称**：冻住引擎开仓降不了主要由用户持仓构成的账户
风险，只会把「处置」变成「僵住」；手动仓不消失，L0 就不会自己解除。

口径（决策 ⑨，第 51 轮）：**拦武装，不拦判据**。
- 评分不动：框架外名义继续进 direction/volatility/concentration/correlation，继续报 CRITICAL。
  把它从评分里摘掉（口径 A）等于让账户真实风险从看板和账本上一起消失，而
  `strategy_name == ""` 并不能证明仓不是引擎的（#86）——那是系统性少保护。
- 只在唯一正门（持仓驱动的 `enable_kill_switch`）前加归属前提：引擎自有名义占比
  < 15% 就不武装。15% 沿用 `_check_direction_risk` 里「名义 < 权益×15% 不算实质风险」
  同一把尺子，不新造量纲。
- **只对名义占比族维度生效**（`NOTIONAL_SHARE_DIMENSIONS`＝direction/concentration/
  correlation）：margin/drawdown/liquidity 量的是账户级资金状态，volatility/leverage 取的是
  持仓的 max，都与「这笔名义是谁开的」无关；把它们一起拦下来等于凭空削掉一条防线——
  那是比 03:14:36 更坏的方向。
- **r117d 起豁免表即外部**：交易所按 instId 聚合持仓，策略归属拆不出引擎份额（12-05 22:33
  跟单 ETH 9,455 名义被整笔记成 ema_trend ⇒ L0 误武装）；与 foreign_upl 的 OR 同尺。
- `sync` 占位行**不是**正面证据（它就是「交易所存在、账本原本没有」的外仓，#116 D5）。
- **自有需要正面证据（r117d）**：未登记 symbol 必须带真实策略署名才算自有；空/sync/unknown/
  manual_override 一律判外部（与 `foreign_upl` 同尺）。`strategy_name == ""` 的引擎仓（#86 回查
  失败）因此也会被当外部——孤儿行与跟单仓结构上不可区分，宁可少冻一次也不重演 17h 停摆。

判据放这里、动作留在 `RiskMitigationMixin`，是为了让「谁的钱」这件事可单测：不碰交易所、
不碰数据库、输入输出全显式（同 `risk/p7_4_adoption.py`、`risk/margin_attribution.py`）。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, Iterable, NamedTuple, Optional, Set, Tuple

from loguru import logger

from kernel.manual_override_scope import protected_symbols

# 引擎自有名义至少要占到这个比例，才允许因「敞口饱和」自武装 L0。
ENGINE_OWNED_MIN_SHARE_TO_ARM = 0.15

# 分数就是「名义占权益之比」这一族维度——#229 门禁的作用域。
# RiskDimension.value 的字符串形态，避免为了一条常量引入 core.risk_monitor（循环导入）。
# 为什么只拦这一族：#145 的 exposure_scale=min(1, 名义/权益) 让「一笔 ≥ 权益的仓」**必然**
# 得 1.00，而它是不是引擎自己开的完全不参与计算——框架外名义因此可以机械地把引擎锁死。
# volatility/leverage 取的是持仓的 max(atr%)、max(leverage)，语义是「账户正拿着高波动/
# 高杠杆的合约」，冻结算自己仍是有效回应；margin/drawdown/liquidity 量的是账户级资金状态，
# 与归属无关。把这些一起拦下来等于凭空削掉防线，方向比 03:14:36 更坏。
NOTIONAL_SHARE_DIMENSIONS = frozenset({"direction", "concentration", "correlation"})

# 不是「引擎自己开的」正面证据的策略署名：空（#86）、sync（#116 D5 外仓占位行）、unknown、
# manual_override（r117d #503 同义）。豁免表内 symbol 无论署名如何一律判外部。
_NON_ENGINE_STRATEGIES = ("", "sync", "unknown", "manual_override")

# 拦截提示限频：direction 在饱和簿上每 60s 触发一次，无限频就会把 WARNING 通道变成
# 第二个 #232（≈3080 行/日的 CRITICAL 噪声让真信号失去权重）。回执每次都落账本。
_NOTICE_INTERVAL_SEC = 300.0
_notice_ts: Dict[str, float] = {}


class ExposureOwnership(NamedTuple):
    """一次归属拆分的结论（名义均为 USDT，取数口径由调用方的 `_position_notional` 决定）。"""

    own_notional: float
    foreign_notional: float
    total_notional: float
    foreign_symbols: Tuple[str, ...]

    def allow_emergency_stop_arm(
        self, min_share: float = ENGINE_OWNED_MIN_SHARE_TO_ARM
    ) -> Tuple[bool, str]:
        """这笔饱和敞口里，引擎自己的部分够不够格让引擎冻结算自己。

        返回 `(是否允许武装, 取证说明)`。说明里带绝对数，账本/日志才可证伪（#210/#217）。
        """
        share = (self.own_notional / self.total_notional) if self.total_notional > 0 else 1.0
        detail = (
            f"own={self.own_notional:.2f} foreign={self.foreign_notional:.2f} "
            f"share={share:.3f} min={min_share:.2f} foreign_symbols={list(self.foreign_symbols)}"
        )
        if self.total_notional <= 0:
            # 空簿没有「外部敞口」可谈：门禁不得反向变成永不冻结的死开关（drawdown/margin
            # 这类账户级饱和本来就不在持仓归属范围内）。
            return True, f"empty book ({detail})"
        return share >= min_share, detail


def classify_exposure_ownership(positions: Iterable[Any], *,
                                notional_of: Callable[[Any], float],
                                protected: Optional[Set[str]]) -> ExposureOwnership:
    """把持仓名义拆成「引擎自有」与「框架外手动」两桶。

    `protected` 为 `None` 视为空集（＝没有任何已登记的手动仓 ⇒ 全部算自有，行为与改前一致）。
    判定只看快照字段，不发 REST、不改账本。
    """
    protected_keys = {str(s) for s in (protected or ())}
    own = 0.0
    foreign = 0.0
    foreign_symbols: Set[str] = set()

    for pos in positions or ():
        try:
            notional = abs(float(notional_of(pos) or 0.0))
        except (TypeError, ValueError):
            notional = 0.0
        if notional <= 0:
            continue
        symbol = str(getattr(pos, "symbol", "") or "")
        strategy = str(getattr(pos, "strategy_name", "") or "").strip().lower()
        if symbol in protected_keys or strategy in _NON_ENGINE_STRATEGIES:
            foreign += notional
            if symbol:
                foreign_symbols.add(symbol)
        else:
            own += notional

    return ExposureOwnership(
        own_notional=own,
        foreign_notional=foreign,
        total_notional=own + foreign,
        foreign_symbols=tuple(sorted(foreign_symbols)),
    )


def emergency_arm_allowed(position_manager: Any, *, notional_of: Callable[[Any], float],
                          quantity_of: Callable[[Any], float]) -> Tuple[bool, str]:
    """武装 L0 之前先问「这簿名义有多少是引擎自己的」；说不清就照旧武装。

    fail-open 的方向是「多做一次保护」：持仓管理器缺失或读取异常时归属无从判断，此时**不**能
    把一条从未被归属过滤过的防线改成不冻——那才是真的削弱资金安全。原因必须进返回值，
    不留静默。
    """
    if position_manager is None:
        return True, "归属未知: position_manager 未注入（保守放行，照旧武装）"
    try:
        book = [pos for pos in position_manager.get_all_positions() if abs(quantity_of(pos)) > 0]
    except Exception as exc:
        return True, f"归属未知: 持仓读取失败 {type(exc).__name__}（保守放行，照旧武装）"
    ownership = classify_exposure_ownership(
        book, notional_of=notional_of, protected=protected_symbols())
    return ownership.allow_emergency_stop_arm()


def note_emergency_arm_suppressed(context: str, detail: str, *,
                                  now: Optional[float] = None) -> bool:
    """拦下自武装必须可见（少做一次保护比误动更危险），但同一语境每 300s 最多一条 WARNING。

    返回本次是否真的落了一条日志——调用方的诚实回执（`mitigation_result`）不受限频影响。
    """
    stamp = time.time() if now is None else float(now)
    if stamp - _notice_ts.get(context, 0.0) < _NOTICE_INTERVAL_SEC:
        return False
    _notice_ts[context] = stamp
    logger.warning(f"Mitigation NOT executed: {context} -> {detail}；框架外名义未冻结开仓")
    return True
