"""现货长持的**可收 carry** 读数（把交易所费率换算成底仓能用的那一个数）。

为什么要有这一层：`SpotTrendHoldPolicy` 的底仓加码会因「carry 好看」而**少卖现货**，
所以它只能消费「空头短腿真能收到钱」的读数，不能消费毛费率。本模块是这条链上唯一的
取数点，把三件事收敛成一个 float：

1. 近 N 期**已结算**费率均值 + 当期读数 → `decide_funding_hedge()` 的六道经济闸；
2. 短腿往返成本由调用方**注入**真账本口径的成本模型（样本不足回退先验）——本层不 import
   `core`，因为 `core` 已依赖 `services`，反向 import 会当场造出包级双向环；
3. 判定 `should_hedge=False`（费率不达标/迟滞带/成本不可得/符号不稳/扣不动成本）
   → 返回 **0.0**，底仓不因此加码。

安全边界：
- **默认零取数**：开关没全开或调用方没给成本模型时 `active=False`，一次 REST/DB 都不碰，
  调用方可以直接 await。
- **不在事件循环上做阻塞 I/O**：成本模型要读 `data/trading.db`（只读 URI），
  已按 #56/#64/#65 的教训放进 `asyncio.to_thread`。
- **一切异常退化成 0.0**：拿不到费率就等于没有额外收入，绝不伪造。
"""
from __future__ import annotations

import asyncio
import math
import time
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from services.spot_funding_arb import (
    FundingArbConfig,
    decide_funding_hedge,
    funding_arb_block,
)

DEFAULT_TTL_SECONDS = 3600.0
DEFAULT_HISTORY_LIMIT = 30


class SpotCarryCache:
    """按 symbol 缓存「可收年化净 carry」，供趋势底仓消费。"""

    def __init__(self, config: Optional[Dict[str, Any]], okx_client: Any, *,
                 enabled: bool, cost_model: Any = None,
                 ttl_seconds: float = DEFAULT_TTL_SECONDS,
                 history_limit: int = DEFAULT_HISTORY_LIMIT) -> None:
        self.config = config or {}
        self.okx_client = okx_client
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.history_limit = max(1, int(history_limit))
        # 短腿往返成本模型由调用方注入（strategies 层用 core.roundtrip_cost 构造）
        self.cost_model = cost_model
        self.cfg = FundingArbConfig.from_config(funding_arb_block(self.config))
        # 两层开关都要开、成本模型还得到位：任一不满足，这条链就给不出可信的净 carry，
        # 那就不该为它发一次请求（funding_arb 关掉时整体不取数，enabled=False 亦然）。
        self.active = bool(enabled and self.cfg.enabled and okx_client is not None
                           and cost_model is not None)
        self._cache: Dict[str, Tuple[float, float]] = {}
        if self.active:
            # 开关键位静默失效是本系统反复踩过的坑（#117），启用了就留下痕迹
            logger.info(f"[SPOT_CARRY] 底仓资金费率加码已启用：TTL {self.ttl_seconds:.0f}s，"
                        f"取近 {self.history_limit} 期已结算费率")

    async def carry_annualized(self, symbol: str) -> float:
        """可收的年化净 carry（0.0 = 不该因资金费率多守仓）。永不抛异常。"""
        if not self.active or not symbol:
            return 0.0
        hit = self._cache.get(symbol)
        if hit and time.time() - hit[1] < self.ttl_seconds:
            return hit[0]
        try:
            value = await self._compute(symbol)
        except Exception as exc:                      # fail-closed：没有读数就没有加码
            logger.debug(f"[SPOT_CARRY] {symbol} carry unavailable: {exc}")
            value = 0.0
        self._cache[symbol] = (value, time.time())
        return value

    async def _compute(self, symbol: str) -> float:
        current, history = await self._fetch_rates(symbol)
        if current is None and not history:
            return 0.0
        cost = await self._fetch_cost_rate(symbol)
        if not math.isfinite(cost) or cost < 0.0:
            return 0.0
        decision = decide_funding_hedge(current, history, cost, config=self.cfg)
        if not decision.should_hedge:
            logger.debug(f"[SPOT_CARRY] {symbol} no carry credit: {decision.reason}")
            return 0.0
        annualized = decision.annualized_yield
        return annualized if math.isfinite(annualized) and annualized > 0.0 else 0.0

    async def _fetch_rates(self, symbol: str) -> Tuple[Optional[float], List[float]]:
        """当期费率 + 近 N 期已结算费率（保持交易所的**新→旧**顺序，决策层按此取 lookback）。"""
        current: Optional[float] = None
        try:
            data = await self.okx_client.get_funding_rate_async(symbol)
            if isinstance(data, dict) and data.get("fundingRate") is not None:
                value = float(data["fundingRate"])
                current = value if math.isfinite(value) else None
        except Exception as exc:
            logger.debug(f"[SPOT_CARRY] {symbol} current rate failed: {exc}")
        history: List[float] = []
        try:
            rows = await self.okx_client.get_funding_rate_history_async(symbol, limit=self.history_limit)
            for row in rows or []:
                if isinstance(row, dict) and row.get("fundingRate") is not None:
                    value = float(row["fundingRate"])
                    if math.isfinite(value):
                        history.append(value)
        except Exception as exc:
            logger.debug(f"[SPOT_CARRY] {symbol} history failed: {exc}")
        return current, history

    async def _fetch_cost_rate(self, symbol: str) -> float:
        """短腿往返成本率：注入模型要读 data/trading.db，故离线线程执行（#56/#64/#65）。"""
        return await asyncio.to_thread(self.cost_model.cost_rate, symbol)
