"""事件循环卡顿监控（loop lag monitor）——只观测，不干预交易。

起因：2026-11-14 13:18:46 生产日志中一个 5s 的 asyncio.wait_for 定时器晚了 1.1s 才触发，而同期
SQL 与锁等待均为 0ms，即事件循环被同步代码阻塞——停摆期间下单/巡检/闸门协程全部冻结，属实盘资金
安全的系统性风险；此前库内无 loop 卡顿观测手段，只剩"超时"这种无法归因的二手症状（证据与判读见
tests/unit/test_loop_lag_monitor.py 首行注释）。机制：loop 侧任务按 tick_interval 写入单调时钟，
线程侧按 check_interval 比对 now-last_tick，超阈值即计账并抓全线程栈指认阻塞点（限频防日志风暴）。
安全边界：不取消任务、不动闸门、不写库；监控自身异常一律降级 debug——观测代码不允许影响实盘。
"""
import asyncio
import contextlib
import sys
import threading
import time
import traceback

from loguru import logger

DEFAULT_THRESHOLD_SECONDS = 2.0
DEFAULT_TICK_INTERVAL = 0.05
DEFAULT_CHECK_INTERVAL = 1.0
DEFAULT_DUMP_MIN_INTERVAL = 30.0
SEVERE_LAG_SECONDS = 10.0     # 达到此秒数即升级 ERROR 并强制留栈
MAX_FRAMES_PER_THREAD = 30   # #400：15 帧在 urllib3/ssl 内截断，外层协程帧取不到


class _LagState:
    """监控共享状态：loop 线程只写 last_tick，观测线程读它并计账其余字段。"""

    __slots__ = ("threshold_seconds", "tick_interval", "check_interval", "dump_min_interval",
                 "last_tick", "last_dump", "stall_count", "blocked_seconds", "max_lag_seconds",
                 "last_lag_seconds", "running", "loop", "ticker")

    def __init__(self):
        self.threshold_seconds, self.tick_interval = DEFAULT_THRESHOLD_SECONDS, DEFAULT_TICK_INTERVAL
        self.check_interval, self.dump_min_interval = DEFAULT_CHECK_INTERVAL, DEFAULT_DUMP_MIN_INTERVAL
        self.last_tick = self.last_dump = self.blocked_seconds = self.max_lag_seconds = self.last_lag_seconds = 0.0
        self.stall_count, self.running, self.loop, self.ticker = 0, False, None, None

    def mark_tick(self):
        self.last_tick = time.monotonic()

    def check(self, now=None):
        """返回本轮新增卡顿时长（秒），未超阈值返回 None；计账后推进 last_tick 防重复累加。"""
        now = time.monotonic() if now is None else now
        if self.last_tick <= 0.0:
            return None
        lag = now - self.last_tick
        if lag < self.threshold_seconds:
            return None
        self.last_tick, self.stall_count = now, self.stall_count + 1
        self.last_lag_seconds, self.blocked_seconds = lag, self.blocked_seconds + lag
        self.max_lag_seconds = max(self.max_lag_seconds, lag)
        return lag


_state = _LagState()
_stop_event = threading.Event()
_thread = None


def dump_stacks(limit_per_thread: int = MAX_FRAMES_PER_THREAD) -> str:
    """抓取全部 Python 线程栈，用于归因"谁把 loop 卡住了"。"""
    #484：`sys._current_frames()` 与逐帧 `f_lineno` 读取不是原子操作；目标线程可在两步之间
    # 继续运行。纯 Python 在不挂起交易线程、不改全局线程切换间隔的前提下无法消除该竞态，
    # 因此输出首行明确证据契约：函数名链为准、行号仅辅助、抓取顺序由内向外，并给出抓取耗时。
    started_ns = time.monotonic_ns()
    names = {t.ident: t.name for t in threading.enumerate() if t.ident}
    captured = [
        (tid, names.get(tid, '?'), traceback.extract_stack(frame, limit_per_thread))
        for tid, frame in sorted(sys._current_frames().items())
    ]
    duration_us = (time.monotonic_ns() - started_ns) // 1000
    frame_count = sum(len(frames) for _tid, _name, frames in captured)
    receipt = (f"#484 capture=non-atomic authoritative=function-chain line-numbers=advisory "
               f"capture-order=inner-to-outer frames={frame_count} capture-duration-us={duration_us}")
    sections = [
        f"--- thread {name}#{tid} ---\n" + "\n".join(
            f"    {fs.filename}:{fs.lineno} in {fs.name}" for fs in frames)
        for tid, name, frames in captured
    ]
    return "\n".join([receipt, *sections])


def _report_stall(lag_seconds: float):
    severe = lag_seconds >= SEVERE_LAG_SECONDS
    log = logger.error if severe else logger.warning
    summary = (f"Event loop blocked: lag={lag_seconds:.2f}s threshold={_state.threshold_seconds:.2f}s"
               f" stalls={_state.stall_count} blocked_total={_state.blocked_seconds:.1f}s")
    now = time.monotonic()
    if severe or now - _state.last_dump >= _state.dump_min_interval:
        _state.last_dump = now
        summary += "\n" + dump_stacks()
    log(summary)


async def _ticker(stop_event: threading.Event):
    while not stop_event.is_set():
        try:
            _state.mark_tick()
            await asyncio.sleep(_state.tick_interval)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.debug(f"Loop lag ticker skipped a beat: {e}")


def _install_ticker(loop):
    _state.ticker = loop.create_task(_ticker(_stop_event))  # create_task 须在目标循环内执行


def _watchdog_loop(stop_event: threading.Event):
    while not stop_event.wait(_state.check_interval):
        try:
            lag = _state.check()
            if lag is not None:
                _report_stall(lag)
        except Exception as e:
            logger.debug(f"Loop lag monitor check failed: {e}")


def start_loop_lag_monitor(threshold_seconds: float = DEFAULT_THRESHOLD_SECONDS,
                           tick_interval: float = DEFAULT_TICK_INTERVAL,
                           check_interval: float = DEFAULT_CHECK_INTERVAL,
                           dump_min_interval: float = DEFAULT_DUMP_MIN_INTERVAL,
                           loop=None) -> bool:
    """启动监控，须在事件循环内（或显式传入 loop）调用；重复调用为 no-op。"""
    global _thread
    if _state.running:
        return False
    try:
        loop = loop or asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("Loop lag monitor not started: no running event loop")
        return False
    (_state.threshold_seconds, _state.tick_interval,
     _state.check_interval, _state.dump_min_interval) = (threshold_seconds, tick_interval, check_interval, dump_min_interval)
    _state.loop, _state.running = loop, True
    _stop_event.clear()
    _state.mark_tick()
    try:
        loop.call_soon_threadsafe(_install_ticker, loop)
    except RuntimeError as e:
        _state.running = False
        logger.debug(f"Loop lag monitor not started: loop unavailable ({e})")
        return False
    _thread = threading.Thread(target=_watchdog_loop, args=(_stop_event,),
                               name="loop-lag-monitor", daemon=True)
    _thread.start()
    logger.info(f"Event loop lag monitor started (threshold={threshold_seconds:.2f}s, "
                f"tick={tick_interval:.3f}s, check={check_interval:.2f}s)")
    return True


def stop_loop_lag_monitor(timeout: float = 3.0) -> bool:
    if not _state.running:
        return False
    _state.running = False
    _stop_event.set()
    if _state.ticker is not None and _state.loop is not None:
        with contextlib.suppress(RuntimeError):
            _state.loop.call_soon_threadsafe(_state.ticker.cancel)
    if _thread is not None:
        _thread.join(timeout=timeout)
    _state.loop, _state.ticker = None, None
    return True


def get_loop_lag_stats() -> dict:
    """给仪表盘/自诊断读取的只读快照。"""
    return {"running": _state.running, "threshold_seconds": _state.threshold_seconds,
            "stall_count": _state.stall_count,
            "blocked_seconds": round(_state.blocked_seconds, 3),
            "max_lag_seconds": round(_state.max_lag_seconds, 3), "last_lag_seconds": round(_state.last_lag_seconds, 3)}
