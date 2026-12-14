# -*- coding: utf-8 -*-
"""r177（T2.2）：多币候选池——聚焦 symbol 门的显式白名单（默认关，fail-closed）。

方案：docs/ops/_r177_t22_candidate_pool_plan.md（Phase 0 重放基线
docs/ops/_r177_pool_replay_20261214.json）。

背景：`CapitalAdaptiveAllocator._evaluate_open_core` 的 symbol 门把非聚焦币一律
`symbol_not_focused` 拒绝（生产 `focus_symbol: XRP` 硬锁）；XRP 无信号时段唯一仓位
空转。候选池把该门放宽为「聚焦币优先 + 显式池白名单」，策略焦点 / single_position /
死锁防御 / 全部下游闸门不变。

纪律：
- 默认关闭（`candidate_pool_mode: false`）：关闭 / 空池 / 解析异常时 `allows()` 恒
  False，调用方行为与旧实现逐字节一致；
- 池成员每次调用**活取**黑名单（提供器经 lambda 注入，后置 set_blacklist_provider
  立即生效）；黑名单提供器异常 → 拒绝池路径（fail-closed，聚焦币不受影响）；
- 纯判定模块，任何异常不得外溢到交易主链。
"""
from typing import Any, Callable, Iterable, Optional, Set

from loguru import logger


def _base(symbol: Any) -> str:
    """裸币名归一：`XRP-USDT-SWAP` -> `XRP`（与 allocator._base_symbol 同义）。"""
    return str(symbol or "").strip().upper().split("-")[0]


class CandidatePool:
    """候选池策略：enabled + 池集合 + 实时黑名单。"""

    def __init__(self, enabled: bool, bases: Set[str],
                 provider_getter: Optional[Callable[[], Optional[Callable[[], Iterable[str]]]]] = None) -> None:
        self._enabled = bool(enabled) and bool(bases)
        self._bases = set(bases)
        self._provider_getter = provider_getter

    @classmethod
    def from_config(
        cls, cfg: Optional[dict],
        provider_getter: Optional[Callable[[], Optional[Callable[[], Iterable[str]]]]] = None,
    ) -> "CandidatePool":
        """解析 focused_allocation 段；任何异常回退为关闭（旧行为）。"""
        try:
            cfg = cfg or {}
            enabled = bool(cfg.get("candidate_pool_mode", False))
            raw = cfg.get("candidate_pool") or []
            if isinstance(raw, str):
                raw = [raw]
            bases = {_base(s) for s in raw if _base(s)}
            if enabled and not bases:
                logger.warning(
                    "candidate_pool_mode=true but candidate_pool empty -> pool disabled")
            return cls(enabled, bases, provider_getter)
        except Exception as e:
            logger.warning(f"CandidatePool config parse failed, pool disabled: {e}")
            return cls(False, set(), provider_getter)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _blocked_bases(self) -> Set[str]:
        """实时黑名单裸币集；提供器异常向上抛（由 allows 转 fail-closed）。"""
        getter = self._provider_getter
        provider = getter() if getter is not None else None
        if provider is None:
            return set()
        return {_base(s) for s in (provider() or ())}

    def allows(self, base_symbol: Any) -> bool:
        """池放行判定：关闭 / 池外 / 黑名单 / 黑名单不可知 -> False。"""
        if not self._enabled:
            return False
        base = _base(base_symbol)
        if not base or base not in self._bases:
            return False
        try:
            return base not in self._blocked_bases()
        except Exception as e:
            logger.debug(f"CandidatePool blacklist unavailable, pool path rejected: {e}")
            return False
