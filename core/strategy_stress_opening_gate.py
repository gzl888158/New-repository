"""#467 账户级压力门禁的「只封新增开仓」语义（StressOpeningGateMixin）。

现场（2026-11-27 15:15 装载窗，r103）：`check_prelaunch_gate` 的门禁 4 用账户级压测结果
（poor/0.43/失败 4）否决了 `start_strategy`，六个策略（含持有真金的 spot_grid/grid/ema_trend）
在 PREPARED 停了 344 秒，策略进程内的软件止盈止损随之停摆；门禁自己的文档写的却是
「应阻止新增开仓」。所以把两件事拆成两把尺：

1) 生命周期（启动/恢复）不再被账户级压测否决——对既有持仓的管理永远继续；
2) 新增开仓由本模块的 `_stress_opening_blocks` 表 + `services/signal_opening_block.py`
   在信号漏斗处逐条拒绝（平仓/减仓/现货卖出穿透），压测恢复通过后由 60 秒健康循环解除。

口径冻结（本轮不动）：评级词表、min_score、缓存 TTL(300 s)、压测输入（equity/positions 取数）、
以及「判词是否可信」——后者是 #467 的另一半，另行取证。已知边界：合约网格的阶梯卖出未带
reduce_only 标记，压测窗内会按「新增敞口」被拦；改前是整策略停摆，故仍是纯改善。
"""

import asyncio
import time
from typing import Any, Dict, Optional

from loguru import logger


class StressOpeningGateMixin:
    """维护「哪些策略的新增开仓被账户级压测封锁」，并定期复核解除。"""

    def _opening_blocks(self) -> Dict[str, Dict[str, Any]]:
        blocks = getattr(self, "_stress_opening_blocks", None)
        if blocks is None:
            blocks = {}
            self._stress_opening_blocks = blocks
        return blocks

    def _apply_stress_gate_semantics(self, name: str, stress_check: Dict[str, Any]) -> None:
        """把一次压测结果折算成该策略「能否新增开仓」；不影响启动/恢复。"""
        blocks = self._opening_blocks()
        if stress_check.get("blocked"):
            reason = str(stress_check.get("reason") or "压测未通过")
            entry = blocks.get(name)
            if entry is None:
                entry = {"since": time.time()}
                blocks[name] = entry
            entry.update({
                "reason": reason,
                "rating": stress_check.get("rating"),
                "score": stress_check.get("score"),
                "max_drawdown": stress_check.get("max_drawdown"),
            })
            if entry.get("_logged") != reason:
                entry["_logged"] = reason
                logger.warning(
                    f"[STRESS-OPEN-BLOCK] strategy={name} 压测未通过（{reason}）——"
                    f"只封锁新增开仓，策略照常启动以维持既有持仓的止盈止损（#467）"
                )
            return
        entry = blocks.pop(name, None)
        if entry is not None:
            held = max(0.0, time.time() - float(entry.get("since") or time.time()))
            logger.info(
                f"[STRESS-OPEN-RELEASE] strategy={name} 压测恢复通过，解除开仓封锁"
                f"（held={held:.0f}s，#467）"
            )

    def get_opening_block_reason(self, name: str) -> Optional[str]:
        """信号漏斗用：返回该策略当前的开仓封锁原因；None 表示可开仓。"""
        entry = self._opening_blocks().get(str(name or ""))
        return str(entry.get("reason") or "压测未通过") if entry else None

    def get_opening_blocks_snapshot(self) -> Dict[str, Dict[str, Any]]:
        """对外快照（剔除内部去重字段）。"""
        return {
            name: {k: v for k, v in entry.items() if not k.startswith("_")}
            for name, entry in self._opening_blocks().items()
        }

    def _collect_stress_gate_inputs(self) -> Dict[str, Any]:
        """#466：压测的**只读取数**（同步；只由 _prefetch_stress_gate_inputs 经 to_thread 调用）。

        两个 getter 自己吞异常并回退（equity→config、positions→None），所以这里不抛。
        """
        return {
            "equity": self._get_equity_for_stress_test(),
            "positions": self._get_positions_for_stress_test(),
        }

    async def _prefetch_stress_gate_inputs(self) -> Optional[Dict[str, Any]]:
        """#466：把只读取数挪出事件循环，供 check_prelaunch_gate 注入。

        门禁本体写共享状态，必须留在循环线程上（blocking_rest_guard 头部的显式决策），
        所以**只**卸载取数。返回 None ＝ 本次不需要取数（未启用／引擎未注入／缓存命中），
        调用方走原路径、不新增 REST。取数异常返回空输入让门禁 fail-open 跳过，
        **不**回退成就地重取（那正是 #464 的形状）。
        """
        if not self._stress_gate_enabled or self._stress_test_engine is None:
            return None
        cache = self._stress_gate_cache
        if cache["result"] is not None and (time.time() - cache["ts"]) < self._stress_gate_cache_ttl:
            return None
        try:
            return await asyncio.to_thread(self._collect_stress_gate_inputs)
        except Exception as exc:
            logger.error(f"Stress gate input prefetch failed: {type(exc).__name__}: {exc}")
            return {"equity": 0.0, "positions": None}

    async def _refresh_opening_blocks_async(self) -> None:
        """60 秒健康循环钩子：只在存在封锁时复核；压测读不到（skipped）就维持现状。"""
        blocks = self._opening_blocks()
        if not blocks:
            return
        try:
            result = await asyncio.to_thread(self._run_stress_gate)
        except Exception as exc:
            logger.error(f"Opening-block refresh failed: {type(exc).__name__}: {exc}")
            return
        if not isinstance(result, dict) or result.get("skipped"):
            return
        for name in list(blocks):
            self._apply_stress_gate_semantics(name, result)