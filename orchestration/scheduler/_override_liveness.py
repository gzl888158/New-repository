"""#129 正解A 的调度侧接线：把「豁免时效」判据接入 scheduler，而不加长任何存量函数。

判据本体在 `kernel/manual_override_liveness.py`（纯计算、零 I/O）。本模块只负责三件事：

1. `tracker_for` —— 进程内懒构造唯一判据器（配置来自 `risk_monitor.manual_override_liveness`）；
2. `published_symbols` —— 豁免表发布点用它把「交易所连续确认已无持仓」的 symbol 摘掉，
   **未上膛（enabled=false）时恒等于原集合**，与第 25 轮回退批（`0323fe8`）逐 symbol 等价；
3. `liveness_loop` + `ensure_liveness_task` —— 定期查询交易所并推进判据。

为什么不塞进 `position_risk_monitor` 那条 5 秒循环，也不写进 `TradingScheduler.start()`：

- `_risk_monitor.py::_position_risk_monitor_loop` 改前 149 行、复杂度门禁上限 150 行，
  任何内联都会直接把 [C] 项做红；`start()` 同理（292/294 已经贴顶）。
- 每 5 秒问一次「这仓还在不在」毫无收益：一笔仓不会只在 5 秒内不存在，而 REST 调用会
  叠在 `patrol_api_failed`（#62）与 5s 循环家族已有的负载上。默认 60 秒一询。
- 循环只用 `get_positions_checked()`：它是唯一能区分「问失败 = None」与「确认空仓 = []」
  的原语。用 `get_positions()` 判失效＝把一次网络抖动读成「仓没了」，正是当年误放开的成因。
- REST 一律走 `asyncio.to_thread`（#56/#64/#69/#140 家族红线：同步 REST 留在事件循环上
  会造成交易停摆）。

上膛口径：代码**默认** `enabled=false`（只出 `would_release` 与限频日志，一个 symbol 都不放开），
放开须显式改配置——第 50 轮据只读取证把 shipped config 上膛（#224：关档＝陈旧豁免永不放开）。
"""

import asyncio
from typing import Iterable, Optional, Set

from loguru import logger

from kernel.manual_override_liveness import (
    OverrideLiveness,
    filter_positions_for_manual_liveness,
    liveness_from_config,
)

# 配置写错（1s、0s）不许把 `/account/positions` 打成洪水；这条循环本就只需要分钟级。
MIN_LOOP_INTERVAL_SEC = 10.0


def config_block(scheduler) -> dict:
    """读 `risk_monitor.manual_override_liveness`；缺块＝走默认（不上膛）。"""
    cfg = getattr(scheduler, "config", None) or {}
    return ((cfg.get("risk_monitor") or {}).get("manual_override_liveness")) or {}


def tracker_for(scheduler) -> OverrideLiveness:
    """进程内懒构造判据器（纯内存计数、零 I/O，构造本身不做任何放开动作）。"""
    tracker = getattr(scheduler, "_override_liveness_tracker", None)
    if tracker is None:
        tracker = liveness_from_config(getattr(scheduler, "config", None))
        scheduler._override_liveness_tracker = tracker
        logger.warning(
            f"#129 正解A liveness 构造: enabled={tracker.enabled} "
            f"min_absent_hits={tracker.min_hits} —— enabled=false 时只算不放开，"
            f"保护集合与回退批（0323fe8）逐 symbol 等价"
        )
    return tracker


def published_symbols(scheduler, symbols: Iterable[str]) -> Set[str]:
    """scheduler 侧发布点的改道处：只摘掉「连续确认已无持仓且已上膛」的 symbol。#225：执行器 `_reconciliation.py:365` 另有一条未过滤的即时发布旁路（新登记外部持仓时写全量集合，方向＝瞬时多保护，≤60s 被 liveness 循环纠正）。"""
    result = set(symbols or ())
    dropped = result & set(tracker_for(scheduler).released_symbols())
    # #226：本函数挂在 `_risk_monitor.py:297` 的 ~5s 循环上，逐轮重报同一条 CRITICAL＝上膛后约 720 条/小时
    prev = getattr(scheduler, "_published_dropped", None)
    scheduler._published_dropped = dropped
    if dropped and dropped != prev:
        logger.critical(f"#129 正解A: 本次豁免发布摘除 {len(dropped)} 个 symbol 的保护 {sorted(dropped)}"
                        f"（判据＝交易所连续确认无持仓，与登记年龄无关；同一集合只报一次，变化才报——#149/#210）")
    if dropped:
        result = result - dropped
    return result


def ensure_liveness_task(scheduler) -> None:
    """首次豁免发布时把循环挂进 `_tasks`（与 start() 里注册同一取消/看门狗语义）。

    刻意不写进 `TradingScheduler.start()`：那条函数已 292 行（门禁 [C] 存量），而且这条
    循环的正确性不依赖它几点启动——第一次发布豁免表时挂上即可。没有运行中的事件循环时
    不报错、下次再试（fail-safe：宁可不放开，也不许因为接线失败而拖垮调用方）。
    """
    if getattr(scheduler, "_override_liveness_task", None) is not None:
        return
    coro = liveness_loop(scheduler)
    try:
        scheduler._override_liveness_task = scheduler._register_task(
            "manual_override_liveness", coro)
    except RuntimeError as e:
        # 装配期（`_config_builder.py:395` 那次预置）没有运行中的循环：协程对象必须显式
        # close，否则它一被回收就甩 "coroutine was never awaited"，每次开机一条噪声。
        coro.close()
        logger.debug(f"#129 正解A: 暂无运行中的事件循环，下轮发布时再挂循环 ({e})")


def loop_interval(scheduler) -> float:
    """生效查询周期：取配置值并夹到 `MIN_LOOP_INTERVAL_SEC` 以上（配置写错不成洪水）。"""
    return max(MIN_LOOP_INTERVAL_SEC, float(config_block(scheduler).get("interval_sec", 60.0)))


async def liveness_loop(scheduler, *, interval: Optional[float] = None) -> None:
    """定期用交易所持仓查询推进「豁免登记对应的持仓是否还在」的判据。

    `interval` 是单测注入口（真机走配置 + 下限夹取），生产路径不传。
    r179/P1-a：先查一轮再 sleep——重启后首轮 t≈0，过护窗 120s→约一个周期。
    """
    interval = float(interval) if interval is not None else loop_interval(scheduler)
    logger.info(f"#129 正解A liveness loop started (interval={interval:.0f}s)")
    while True:
        try:
            raw_positions = await asyncio.to_thread(scheduler.okx_client.get_positions_checked)
            positions = positions_for_liveness(scheduler, raw_positions)
            if isinstance(raw_positions, list) and isinstance(positions, list) and len(raw_positions) != len(positions):
                logger.debug(
                    f"#129/r239 liveness忽略 {len(raw_positions) - len(positions)} 行引擎自持反向仓"
                    "（不等于手动豁免在场）")
            receipt = tracker_for(scheduler).observe(
                positions=positions, symbols=symbols_of(scheduler))
            if receipt.get("cannot_ask"):
                # fail-closed：本轮不推进判据，也不重发布（保护集合维持上一轮）
                logger.warning(f"#129 正解A: 交易所持仓查询不可得（{receipt.get('reason') or 'None'}）"
                               f"⇒ fail-closed，豁免保护不做任何放开")
            else:
                scheduler._sync_manual_override_to_risk_gate()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"#129 正解A liveness cycle failed (fail-closed): "
                           f"{type(e).__name__}: {e}")
        await asyncio.sleep(interval)


def symbols_of(scheduler) -> set:
    """本轮要问交易所的豁免 symbol 全集（取当前发布口径，不额外读盘）。"""
    try:
        return set(scheduler._manual_override_symbols() or ())
    except Exception as e:
        logger.debug(f"#129 正解A: 取豁免集合失败（本轮跳过，fail-closed）: {e}")
        return set()


def positions_for_liveness(scheduler, positions):
    """r239：引擎自开反向仓不算手动登记在场；无法确认归属时原样保留。"""
    try:
        executor = getattr(scheduler, "order_executor", None)
        entries = getattr(executor, "_manual_override_positions", None) or {}
        sides = {}
        for key, val in entries.items():
            if not isinstance(val, dict):
                continue
            sym = str(val.get("symbol") or str(key).split(":")[0]).strip()
            side = str(val.get("side") or str(key).rsplit(":", 1)[-1]).strip().lower()
            if sym and side in ("long", "short"):
                sides.setdefault(sym, set()).add(side)
        global_risk = getattr(scheduler, "global_risk", None)
        provider = getattr(global_risk, "engine_book_symbols", None)
        engine_symbols = provider() if callable(provider) else None
        return filter_positions_for_manual_liveness(
            positions, registered_sides=sides, engine_symbols=engine_symbols)
    except Exception as e:
        logger.debug(f"#129/r239: 识别引擎自持反向仓失败，保留原保护口径: {e}")
        return positions
