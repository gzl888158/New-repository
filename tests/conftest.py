import pytest
import asyncio
import glob
import json
import os
import sys
import threading
import warnings
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
_STATE_SNAPSHOT = {}

# 存活通道：只允许实盘进程写。回写或删除它，watchdog 就会把"心跳时间戳倒退"读成"心跳过期"。
# 2026-11-14 15:25 全量回归把会话开始时快照的 heartbeat.json 原样回写，last_update 倒退 366s，
# watchdog_2026-11-14.log 随即 "Heartbeat expired ... age=366s > 60s" →
# "Force restarting due to heartbeat failure (attempt 2/10)"，凭空强杀了一次真金实盘。
_NEVER_TOUCH = {"heartbeat.json"}
_HEARTBEAT_LIVE_WINDOW = 180.0  # 心跳年龄小于此值 => 判定实盘栈正在运行
_LIVE_SAMPLE_INTERVAL = 1.0     # 会话期间每秒采样 mtime，改过 >=2 次判为实盘持续落盘


def _data_json_paths(data_dir: str) -> list:
    return sorted(glob.glob(os.path.join(data_dir, "*.json")))


def _read_blob(path: str):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _heartbeat_state(data_dir: str = _DATA_DIR) -> tuple:
    """返回 (心跳年龄秒或 None, 进程标识 (pid, start_time))。

    年龄 None = 文件缺失/损坏/status=stopped；标识用于发现"会话期间实盘重启过"——
    此时实盘状态比测试会话开始时的快照更新，任何回写都是在覆盖真实状态。
    """
    raw = _read_blob(os.path.join(data_dir, "heartbeat.json"))
    if raw is None:
        return None, None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, None
    if not isinstance(payload, dict):
        return None, None
    age = None
    if payload.get("status") != "stopped":
        try:
            stamp = datetime.fromisoformat(str(payload.get("last_update")))
            if stamp.tzinfo is not None:
                stamp = stamp.astimezone().replace(tzinfo=None)
            age = (datetime.now() - stamp).total_seconds()
        except (TypeError, ValueError):
            age = None
    return age, (payload.get("pid"), payload.get("start_time"))


def _live_stack_active(data_dir: str = _DATA_DIR) -> bool:
    age, _stamp = _heartbeat_state(data_dir)
    return age is not None and 0 <= age <= _HEARTBEAT_LIVE_WINDOW


def _snapshot_state_dir(data_dir: str = _DATA_DIR) -> dict:
    """快照 data/*.json 内容与时戳（_NEVER_TOUCH 一律不快照，因而永不被回写/删除）。"""
    snapshot = {}
    never = {os.path.join(data_dir, n) for n in _NEVER_TOUCH}
    for path in _data_json_paths(data_dir):
        if path in never:
            continue
        blob = _read_blob(path)
        if blob is None:
            continue
        try:
            stat = os.stat(path)
        except OSError:
            continue
        snapshot[path] = (blob, stat.st_atime_ns, stat.st_mtime_ns)
    return snapshot


class _LiveWriteSampler:
    """会话期间每秒统计 data/*.json 的 mtime 变化，改过 >=2 次的文件判定为实盘持续落盘。

    测试对某个状态文件一般只写一次，实盘按自己的周期反复落盘（心跳 10s、风控/监控/审计链
    几十秒），所以"变化次数"是比"开始那 12 秒有没有动"可靠得多的归属信号。
    判错两个方向都不影响资金安全——实盘模式下本来就零写入：漏判只是告警清单多列一个文件，
    误判（某个用例把同一文件写了两次）只是让该文件不进 dirty，内容照样原样留着等人复核。
    """

    def __init__(self, data_dir: str, interval: float = 1.0):
        self._dir = data_dir
        self._interval = interval
        self._counts = {}
        self._last = {}
        self._stop = threading.Event()
        self._thread = None

    def _snap_mtimes(self) -> dict:
        out = {}
        for path in _data_json_paths(self._dir):
            try:
                out[path] = os.stat(path).st_mtime_ns
            except OSError:
                pass
        return out

    def _run(self):
        while not self._stop.wait(self._interval):
            try:
                current = self._snap_mtimes()
            except Exception:  # 采样线程绝不能拖垮测试会话
                continue
            previous, self._last = self._last, current
            for path, mtime_ns in current.items():
                seen = previous.get(path)
                if seen is not None and seen != mtime_ns:
                    self._counts[path] = self._counts.get(path, 0) + 1

    def start(self):
        self._last = self._snap_mtimes()
        self._thread = threading.Thread(target=self._run, name="state-guard-sampler", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> set:
        if self._thread is not None:
            self._stop.set()
            self._thread.join(timeout=max(2.0, self._interval * 3))
        return {p for p, n in self._counts.items() if n >= 2}


def _read_current_state(data_dir: str, snapshot: dict) -> tuple:
    """读取会话结束时 data/*.json 的内容与 mtime，供 _plan_guard 判定归属。"""
    blobs, mtimes = {}, {}
    for path in list(snapshot) + _data_json_paths(data_dir):
        blobs[path] = _read_blob(path)
        try:
            mtimes[path] = os.stat(path).st_mtime_ns
        except OSError:
            mtimes[path] = None
    return blobs, mtimes


def _plan_guard(snapshot: dict, current: dict, mtimes: dict, *, live: bool,
                live_owned=frozenset()) -> dict:
    """纯函数：决定会话结束时哪些文件回写、哪些只补时戳、哪些删除、哪些只留痕。

    两种模式，按"实盘资金安全 > 系统稳定性 > 策略收益"取舍：
    - 实盘未跑（心跳陈旧/缺失/stopped）：测试污染会一路留到下次重启并毒化基线
      （2026-11-12 的 risk_status.json 事故），所以沿用全量快照回写 + 清理测试新建文件。
    - 实盘在跑：一律不写 data/。此时无法区分"这版内容是测试写的"还是"实盘刚写的"，
      而 kill_switch_state.json / profit_lock_state.json / stop_loss_state.json 这类
      事件驱动文件只在真事件时落盘，一次回写就把真实的停机/锁盈/止损状态倒退到
      会话开始那一刻。所以只归类：整场会话里被反复改写（>=2 次 mtime 前进）的文件记
      live_owned（污染会被实盘下一轮自己刷掉）；对不上快照的低频文件记进 dirty，
      交给 warnings 留痕，由人确认。宁可留脏，也不拿实盘状态做赌注。
    """
    live_owned = live_owned or set()
    plan = {"restore": [], "utime": [], "delete": [], "skip": {}, "dirty": {}}
    for path, (blob, _atime_ns, mtime_ns) in snapshot.items():
        if os.path.basename(path) in _NEVER_TOUCH:
            plan["skip"][path] = "never_touch"
        elif live:
            if path in live_owned:
                plan["skip"][path] = "live_owned"  # 实盘在持续改写，污染会自愈
            elif current.get(path) is None:
                plan["dirty"][path] = "deleted_not_restored"
            elif current[path] != blob:
                plan["dirty"][path] = "polluted_not_restored"
            else:
                plan["skip"][path] = "unchanged"
        elif current.get(path) is None:
            plan["restore"].append(path)
        elif current[path] != blob:
            plan["restore"].append(path)
        elif mtimes.get(path) != mtime_ns:
            plan["utime"].append(path)
        else:
            plan["skip"][path] = "unchanged"
    for path in current:
        if path in snapshot:
            continue
        if os.path.basename(path) in _NEVER_TOUCH:
            plan["skip"][path] = "never_touch"
        elif live:
            plan["dirty"][path] = "created_not_removed"
        else:
            plan["delete"].append(path)
    return plan


def _apply_guard(plan: dict, snapshot: dict) -> None:
    """执行 _plan_guard 的决策：先清理测试新建文件，再回写被污染的状态。"""
    for path in plan["delete"]:
        try:
            os.remove(path)
        except OSError:
            pass
    for path in plan["restore"] + plan["utime"]:
        blob, atime_ns, mtime_ns = snapshot[path]
        try:
            if path in plan["restore"]:
                with open(path, "wb") as fh:
                    fh.write(blob)
            # 还原 mtime，避免"文件被重写"被就绪/新鲜度检查误判为最新状态
            os.utime(path, ns=(atime_ns, mtime_ns))
        except OSError:
            pass


def _guard_start(data_dir: str = _DATA_DIR, snapshot: dict = None,
                 sample_interval: float = _LIVE_SAMPLE_INTERVAL,
                 owned: set = None) -> dict:
    """会话开始：判定实盘是否在跑，快照 data/*.json，并起一个归属采样线程。

    sample_interval <= 0 用于单测：不起采样线程，归属靠 owned 注入。
    """
    age, stamp = _heartbeat_state(data_dir)
    live = age is not None and 0 <= age <= _HEARTBEAT_LIVE_WINDOW
    target = _STATE_SNAPSHOT if snapshot is None else snapshot
    target.clear()
    target.update(_snapshot_state_dir(data_dir))
    return {
        "data_dir": data_dir,
        "live_at_start": live,
        "stamp_at_start": stamp,
        "live_owned": set(owned) if owned else set(),
        "sampler": (_LiveWriteSampler(data_dir, sample_interval).start()
                    if live and sample_interval > 0 else None),
        "snapshot": target,
    }


def _guard_end(started: dict) -> dict:
    """会话结束：实盘在跑就只留痕告警，实盘没跑才按快照回写/清理。返回 plan 便于断言。"""
    data_dir = started["data_dir"]
    snapshot = started["snapshot"]
    age, stamp = _heartbeat_state(data_dir)
    live = started["live_at_start"] or (age is not None and 0 <= age <= _HEARTBEAT_LIVE_WINDOW)
    started_stamp = started.get("stamp_at_start")
    sampler = started.get("sampler")
    live_owned = set(started.get("live_owned") or set())
    if sampler is not None:
        live_owned |= sampler.stop()
    blobs, mtimes = _read_current_state(data_dir, snapshot)
    plan = _plan_guard(snapshot, blobs, mtimes, live=live, live_owned=live_owned)
    _apply_guard(plan, snapshot)
    if started_stamp and stamp and started_stamp != stamp:
        plan["restarted"] = True
    if plan["dirty"]:
        warnings.warn(
            "[state-guard] 实盘在运行，%d 个 data/*.json 与快照不一致但未回写/未清理"
            "（宁可留脏也不倒退实盘状态，请人工确认）: %s"
            % (len(plan["dirty"]),
               ", ".join("%s<-%s" % (os.path.basename(p), c)
                         for p, c in sorted(plan["dirty"].items())[:12])),
            RuntimeWarning, stacklevel=1,
        )
    return plan


@pytest.fixture(scope="session", autouse=True)
def _guard_production_state():
    """保护实盘状态文件不被测试覆盖，同时绝不把实盘刚写入的状态倒退回去。

    部分生产组件（GlobalRiskControl、PositionManager、OrderPersistence 等）默认把状态写到
    ./data/*.json，测试实例化时会真实落盘。2026-11-12 全量回归曾把 risk_status.json 覆盖为
    equity=96.5/initial_capital=44 的测试值，重启会按脏基线误判回撤——所以会话开始时快照、
    结束时原样回写，并清理测试新产生的状态文件。

    但回写本身也有代价：2026-11-14 同一段代码把 heartbeat.json 回写成会话开始时的旧值，
    watchdog 读到的 last_update 倒退 366s，判定心跳过期并强杀重启了实盘栈（真金实盘，非计划）。
    所以现在的规则是：实盘在跑（心跳新鲜）⇒ 对 data/ 零写入，只归类 + warnings 告警留痕；
    实盘没跑 ⇒ 才恢复 2026-11-12 那套全量快照回写，因为此时污染才会真的留到下次重启。
    heartbeat.json 这类只属于实盘的存活通道在任何模式下都不碰。行为契约见
    tests/unit/test_state_guard.py。

    dirty 清单允许假阳性：落盘周期接近或长于一场回归的文件（300s 一次的
    grid_adaptive_state / enterprise_sync_state，以及 376s 里只被写过一次的
    agi_decision_lineage / metrics_latest / startup_status）无法证明那一次是测试写的——
    2026-11-14 16:09 那次回归留下的 5 个文件逐个核对过（时间戳都在会话区间内，pid 21608、
    AGI cycle 420 与实盘进程连续），就算其中某个真被测试写过，实盘下一轮落盘也会自己刷回来。
    想用"再回写一次"把清单清零就是把事故重演一遍，宁可留着等人看。
    """
    started = _guard_start()
    yield
    _guard_end(started)

@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()

@pytest.fixture
def mock_okx_client():
    client = AsyncMock()
    client.get_account_info = AsyncMock(return_value={
        "code": "0",
        "data": [{
            "totalEq": "1000",
            "availableBalance": "800",
            "usedMargin": "200"
        }]
    })
    client.get_positions = AsyncMock(return_value={
        "code": "0",
        "data": []
    })
    client.get_ticker = AsyncMock(return_value={
        "code": "0",
        "data": [{
            "instId": "BTC-USDT-SWAP",
            "last": "60000",
            "ask": "60001",
            "bid": "59999",
            "vol24h": "1000"
        }]
    })
    client.place_order = AsyncMock(return_value={
        "code": "0",
        "data": [{
            "ordId": "test_order_id",
            "sCode": "0"
        }]
    })
    client.cancel_order = AsyncMock(return_value={
        "code": "0",
        "data": [{
            "ordId": "test_order_id"
        }]
    })
    client.get_order = AsyncMock(return_value={
        "code": "0",
        "data": [{
            "ordId": "test_order_id",
            "state": "filled",
            "avgPx": "60000",
            "fillSz": "0.01"
        }]
    })
    client.get_bills = AsyncMock(return_value={
        "code": "0",
        "data": []
    })
    return client

@pytest.fixture
def mock_redis_cache():
    cache = MagicMock()
    cache.get = MagicMock(return_value=None)
    cache.set = MagicMock(return_value=True)
    cache.delete = MagicMock(return_value=True)
    cache.keys = MagicMock(return_value=[])
    return cache

@pytest.fixture
def mock_sqlite_storage():
    storage = MagicMock()
    storage.get_trade_by_id = MagicMock(return_value=None)
    storage.save_trade = MagicMock(return_value=True)
    storage.get_open_positions = MagicMock(return_value=[])
    storage.get_account_history = MagicMock(return_value=[])
    storage.update_position = MagicMock(return_value=True)
    return storage

@pytest.fixture
def mock_trade_journal():
    journal = MagicMock()
    journal.record_trade = MagicMock(return_value=True)
    journal.update_trade_record = MagicMock(return_value=True)
    journal.get_trade_history = MagicMock(return_value=[])
    journal.get_open_trades = MagicMock(return_value=[])
    return journal

@pytest.fixture
def mock_account_manager():
    manager = MagicMock()
    manager.get_total_equity = MagicMock(return_value=1000.0)
    manager.get_available_balance = MagicMock(return_value=800.0)
    manager.get_used_margin = MagicMock(return_value=200.0)
    manager.allocate_margin = MagicMock(return_value=100.0)
    return manager

@pytest.fixture
def config():
    """Load full config from config.yaml for integration tests"""
    from configs.settings import load_config
    return load_config()

@pytest.fixture
def basic_config():
    return {
        "system": {
            "log_level": "INFO",
            "trading_enabled": True
        },
        "trading": {
            "risk_per_trade": 0.02,
            "max_concurrent_positions": 6,
            "default_leverage": 6,
            "min_margin": 0.5,
            "min_notional": 15.0,
            "min_profit_cost_ratio": 2.0,
            "min_hold_seconds": 300,
            "grid_allocation": 0.10,
            "spot_grid_allocation": 0.15,
            "spot_martingale_allocation": 0.10,
            "trend_allocation": 0.30,
            "scalping_allocation": 0.20,
            "arbitrage_allocation": 0.15,
            "max_total_leverage": 20,
            "max_drawdown": 0.25,
            "daily_max_loss": 0.10,
            "hourly_max_loss": 0.05,
            "max_consecutive_losses": 5,
            "max_daily_trades_per_symbol": 50,
            "total_capital": 1000,
            "trading_capital_ratio": 0.8
        },
        "strategies": {
            "grid": {
                "enabled": True,
                "min_signal_quality": 0.35,
                "martingale_layers": 5
            },
            "trend": {
                "enabled": True,
                "min_signal_quality": 0.35,
                "max_additions": 4
            },
            "scalping": {
                "enabled": True,
                "min_signal_quality": 0.20,
                "run_hours_start": 8,
                "run_hours_end": 24
            },
            "arbitrage": {
                "enabled": True
            },
            "spot_grid": {
                "enabled": True,
                "min_signal_quality": 0.25
            },
            "spot_martingale": {
                "enabled": True,
                "min_signal_quality": 0.25
            }
        },
        "risk": {
            "circuit_breaker": {
                "enabled": True,
                "max_daily_loss": 0.10,
                "max_hourly_loss": 0.05
            },
            "margin_call_threshold": 0.5,
            "margin_warning_threshold": 0.8,
            "position_loss_threshold": 0.5,
            "full_close_threshold": 0.8,
            "circuit_breakers": {
                "btc_movement_threshold": 0.05,
                "btc_movement_window": 3600,
                "liquidation_volume_threshold": 50,
                "liquidation_window": 300,
                "rapid_drawdown_threshold": 0.05,
                "rapid_drawdown_window": 3600,
                "drawdown_acceleration_threshold": 0.02,
                "volatility_surge_threshold": 0.03,
                "volatility_surge_window": 300,
                "order_rejection_rate": 0.3,
                "api_timeout": 30,
                "network_timeout": 60
            }
        },
        "currencies": {
            "tier1_symbols": ["BTC", "ETH"],
            "tier2_symbols": ["BNB", "SOL", "XRP", "ADA", "DOGE"],
            "tier3_symbols": ["DOT", "AVAX", "MATIC", "LINK", "ATOM"],
            "tier1_settings": {
                "slippage": 0.001,
                "position_limit": 0.30,
                "leverage_max": 20,
                "leverage_min": 1
            },
            "tier2_settings": {
                "slippage": 0.002,
                "position_limit": 0.40,
                "leverage_max": 10,
                "leverage_min": 1
            },
            "tier3_settings": {
                "slippage": 0.005,
                "position_limit": 0.50,
                "leverage_max": 5,
                "leverage_min": 1
            }
        },
        "sqlite": {
            "db_path": ":memory:"
        },
        "hardware": {
            "high_priority_cores": [0, 1]
        }
    }