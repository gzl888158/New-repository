import pytest
import asyncio
import builtins
import glob
import io
import json
import loguru
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import warnings
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
_LIVE_WRITE_BLOCKED = []
_LIVE_WRITE_BARRIER_DEPTH = 0


class LiveDataWriteBlocked(RuntimeError):
    """实盘运行时测试进程试图写仓库 data/ 被写屏障拦截（不能用 PermissionError：tempfile 在
    Windows 上会把 PermissionError 当重名重试，TMP_MAX 次空转成 60s 超时）。"""


def _under_live_data(path, data_dir=_DATA_DIR):
    try:
        if isinstance(path, int):
            return False
        p = os.path.abspath(os.fspath(path))
    except Exception:
        return False
    root = os.path.abspath(data_dir)
    return p == root or p.startswith(root + os.sep)


def _record_live_write(op, path):
    test = os.environ.get("PYTEST_CURRENT_TEST", "?").split(" ")[0]
    key = (test, op, os.fspath(path))
    if key in _LIVE_WRITE_BLOCKED:
        return
    _LIVE_WRITE_BLOCKED.append(key)
    warnings.warn(
        "[live-write-guard] pytest 进程禁止写实盘 data: test=%s op=%s path=%s"
        % (test, op, path),
        RuntimeWarning, stacklevel=3,
    )


def _install_live_data_write_barrier(data_dir=_DATA_DIR):
    """实盘运行时在测试进程内安装写保护：任何写/删/改名 data/ 的尝试都抛 LiveDataWriteBlocked。

    只拦本进程；实盘引擎是另一进程不受影响。测试用 tmp_path 或重定向目录不受影响。
    """
    global _LIVE_WRITE_BARRIER_DEPTH
    originals = {
        "builtins.open": builtins.open, "io.open": io.open, "os.open": os.open,
        "os.replace": os.replace, "os.rename": os.rename,
        "os.remove": os.remove, "os.unlink": os.unlink,
        "os.mkdir": os.mkdir, "os.rmdir": os.rmdir,
        "os.makedirs": os.makedirs, "shutil.rmtree": shutil.rmtree,
    }

    def _guard_path(path, op):
        if _under_live_data(path, data_dir):
            _record_live_write(op, path)
            raise LiveDataWriteBlocked(
                f"[live-write-guard] {op} 写实盘 data 被测试隔离拦截: {path}"
            )

    def _open(file, mode="r", *args, **kwargs):
        if isinstance(mode, str) and any(c in mode for c in "wax+") and _under_live_data(file, data_dir):
            _guard_path(file, "open")
        return originals["builtins.open"](file, mode, *args, **kwargs)

    def _io_open(file, mode="r", *args, **kwargs):
        if isinstance(mode, str) and any(c in mode for c in "wax+") and _under_live_data(file, data_dir):
            _guard_path(file, "io.open")
        return originals["io.open"](file, mode, *args, **kwargs)

    def _os_open(path, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            if _under_live_data(path, data_dir):
                _guard_path(path, "os.open")
        return originals["os.open"](path, flags, *args, **kwargs)

    def _replace(src, dst, *args, **kwargs):
        _guard_path(dst, "os.replace")
        _guard_path(src, "os.replace_src")
        return originals["os.replace"](src, dst, *args, **kwargs)

    def _rename(src, dst, *args, **kwargs):
        _guard_path(dst, "os.rename")
        _guard_path(src, "os.rename_src")
        return originals["os.rename"](src, dst, *args, **kwargs)

    def _remove(path, *args, **kwargs):
        _guard_path(path, "os.remove")
        return originals["os.remove"](path, *args, **kwargs)

    def _unlink(path, *args, **kwargs):
        _guard_path(path, "os.unlink")
        return originals["os.unlink"](path, *args, **kwargs)

    def _mkdir(path, *args, **kwargs):
        if not os.path.isdir(path):
            _guard_path(path, "os.mkdir")
        return originals["os.mkdir"](path, *args, **kwargs)

    def _rmdir(path, *args, **kwargs):
        _guard_path(path, "os.rmdir")
        return originals["os.rmdir"](path, *args, **kwargs)

    def _makedirs(name, *args, **kwargs):
        if _under_live_data(name, data_dir) and not os.path.isdir(name):
            _guard_path(name, "os.makedirs")
        return originals["os.makedirs"](name, *args, **kwargs)

    def _rmtree(path, *args, **kwargs):
        _guard_path(path, "shutil.rmtree")
        return originals["shutil.rmtree"](path, *args, **kwargs)

    builtins.open = _open
    io.open = _io_open
    os.open = _os_open
    os.replace = _replace
    os.rename = _rename
    os.remove = _remove
    os.unlink = _unlink
    os.mkdir = _mkdir
    os.rmdir = _rmdir
    os.makedirs = _makedirs
    shutil.rmtree = _rmtree
    _LIVE_WRITE_BARRIER_DEPTH += 1
    return originals


def _uninstall_live_data_write_barrier(originals):
    global _LIVE_WRITE_BARRIER_DEPTH
    if not originals:
        return
    builtins.open = originals["builtins.open"]
    io.open = originals["io.open"]
    os.open = originals["os.open"]
    os.replace = originals["os.replace"]
    os.rename = originals["os.rename"]
    os.remove = originals["os.remove"]
    os.unlink = originals["os.unlink"]
    os.mkdir = originals["os.mkdir"]
    os.rmdir = originals["os.rmdir"]
    os.makedirs = originals["os.makedirs"]
    shutil.rmtree = originals["shutil.rmtree"]
    _LIVE_WRITE_BARRIER_DEPTH = max(0, _LIVE_WRITE_BARRIER_DEPTH - 1)


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    """会话级门禁：本场只要有测试写实盘 data/ 被拦截，整场回归判失败并列出肇事用例。"""
    if _LIVE_WRITE_BLOCKED and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    if not _LIVE_WRITE_BLOCKED:
        return
    terminalreporter.section("live-write-guard 拦截明细")
    for test, op, path in _LIVE_WRITE_BLOCKED:
        terminalreporter.write_line(f"{test} :: {op} :: {path}")

# #196: state-guard 只快照 data/*.json，管不住 loguru 的文件 sink。StructuredLogger 一被构造就
# 往 CWD 相对的 data/logs/system_*.log 追加，而实盘引擎写的是同一个文件——测试行和引擎行混在
# 一起，运维取证窗口就失去分辨力（2026-11-20 第41轮"减仓链今天触发 24 次"的计数因此作废）。
# 会话启动即把 sink 目录改指 tmp；实盘进程不读本变量，日志路径与历史完全一致。
# #208 追加：光设目录不够——"调用方 shell 里残留 OKQUANT_LOG_DIR"就能把实栈日志搬出仓库
# （第44轮实盘真发生：data/logs 停在 16:48:14，之后的引擎行只在 %TEMP% 里）。
# 于是覆盖改成"必须同时显式自证是测试会话"才生效，本文件负责写下这个自证。
os.environ["OKQUANT_TEST_SESSION"] = "1"
os.environ["OKQUANT_LOG_DIR"] = os.path.join(
    tempfile.gettempdir(), f"okq_test_logs_{os.getpid()}"
)
# #285（第71轮）：同一个洞在 `data/regime_arbiter/conflicts.jsonl` 上重演——state-guard 只
# 快照 data/*.json，这份 JSONL 全盲；第70轮回归的测试进程不但追加了伪造行，还因 #269 的
# 有界轮转把实盘 334 MB 冲突史整体搬成 `.1`（11-24 08:07:42 的 mtime 就是那次）。
# 判据在 `RegimeArbiter._resolve_conflict_log` 里：解析进仓库 data/ 即 fail-loud 抛错。
os.environ["OKQUANT_REGIME_CONFLICT_DIR"] = os.path.join(
    tempfile.gettempdir(), f"okq_test_conflicts_{os.getpid()}"
)
# #r155：`configs/settings.py` 顶部 load_dotenv() 会把仓库 .env 灌进测试进程。生产 .env
# 自 2026-12-10 起含 OKXQT_SHADOW_MIRROR=shadow，executor 会被 [shadow] suppressed 静默
# 拦单——契约/terminal/latency 共 12 个用例必红（r154 隔离回归首跑实证 12F，日志见
# docs/ops/_r154_regression_full_envleak.out）。与 OKQUANT_LOG_DIR 同法：会话启动即置
# 空串，dotenv 不覆盖已存在键，load_shadow_mirror 对空串按未设置处理；需要影子语义的
# 用例自行 monkeypatch.setenv，不受影响。
os.environ["OKXQT_SHADOW_MIRROR"] = ""

# #209：上面两行只回答"测试日志该写哪儿"，没有回答"测试进程有没有能力打开实盘那个文件"。
# 第45轮的 A4 用例删掉标记后调用未打桩的 StructuredLogger._register_file_sink()，loguru 就真的
# 在 pytest 进程里打开了 data/logs/system_2026-11-20.log：一场回归写出 2537 行带引擎签名的伪造行
# （18 CRITICAL / 36 ERROR，含 `Closing blacklisted position ETH … size=503.0`）。权威日志行里
# 没有 PID/角色字段（#210），运维事后无法把伪造行和真引擎行分开——污染的是所有人的取证面。
# #196 修目录、#208 修"谁能改写目录"，能力本身一直写在注释里；这里把它改成门禁：
# 解析到实盘日志目录的字符串 sink 一律 fail-closed 抛错，让肇事用例自己变红、自己署名。
_real_logger_add = loguru.logger.add


def _live_log_dirs():
    """本进程一旦写入就会污染取证面的目录：仓库 `data/logs`、仓库 `logs`，以及 CWD 相对的
    `data/logs`——`StructuredLogger._default_log_dir` 是个相对字面量，污染的机制就是它。"""
    return {
        os.path.normpath(os.path.join(_DATA_DIR, "logs")).lower(),
        os.path.normpath(os.path.join(os.path.dirname(_DATA_DIR), "logs")).lower(),
        os.path.normpath(os.path.abspath(os.path.join("data", "logs"))).lower(),
    }


def _resolves_to_live_log_dir(sink):
    if not isinstance(sink, str):
        return False
    parent = os.path.normpath(os.path.abspath(os.path.dirname(sink.replace("\\", os.sep))))
    return parent.lower() in _live_log_dirs()


def _guarded_logger_add(sink, *args, **kwargs):
    if _resolves_to_live_log_dir(sink):
        raise RuntimeError(
            "#209 测试会话禁止注册实盘日志 sink：%s。"
            "该目录只有实盘进程可写，测试行一旦混入就永久无法归属（#210）。"
            "把 sink 改到 tmp_path，或打桩 loguru 的 add 只断言路径。" % sink
        )
    return _real_logger_add(sink, *args, **kwargs)


loguru.logger.add = _guarded_logger_add

# #211：#209 关掉的是"测试写实盘日志"的能力，同一形状的空洞在 data/*.db 上一直没关——
# state-guard 只快照 data/*.json，SQLite 文件全盲。后果有先例：#135 在实盘 trading.db 里建出
# long_hold_core_floor 表；test_dashboard_v3.db（26 处硬编码）实盘 mtime 每场回归都在前进，
# 而它不在 scripts/ops/backup_state.py 的 DEFAULT_DBS 口径里 ⇒ 测试写进去的东西事后不可还原、
# 也没人备份。这里同样按"能力"而非"建议"处理：解析到仓库 data/ 的连接，测试名（*test*）改指
# 会话 tmp 并一次性告警，其余（trading.db / orders.db 等实盘账本）fail-closed 直接拒绝打开。
_REAL_SQLITE_CONNECT = sqlite3.connect
_TEST_DB_DIR = os.path.join(tempfile.gettempdir(), f"okq_test_dbs_{os.getpid()}")
_redirected_test_dbs = set()


def _sqlite_target(database):
    """sqlite 首参 → 绝对路径；内存库与无法解析的形态返回 None（不拦）。"""
    text_ = str(database)
    if text_.startswith("file:"):
        text_ = text_[len("file:"):].split("?", 1)[0]
    if not text_ or text_ == ":memory:" or text_.lower().startswith("mode=memory"):
        return None
    try:
        return os.path.normpath(os.path.abspath(text_))
    except (OSError, ValueError):
        return None


def _under_live_data_dir(target):
    roots = (
        os.path.normpath(_DATA_DIR).lower() + os.sep,
        os.path.normpath(os.path.abspath("data")).lower() + os.sep,  # 相对字面量：#209 同款机制
    )
    return target.lower().startswith(roots)


def _guarded_sqlite_connect(database, *args, **kwargs):
    target = _sqlite_target(database)
    if target is None or not _under_live_data_dir(target):
        return _REAL_SQLITE_CONNECT(database, *args, **kwargs)
    name = os.path.basename(target)
    if "test" in name.lower():
        os.makedirs(_TEST_DB_DIR, exist_ok=True)
        fresh = os.path.join(_TEST_DB_DIR, name)
        if name not in _redirected_test_dbs:
            _redirected_test_dbs.add(name)
            warnings.warn(
                "[#211] 测试库 %s 已改指会话 tmp：%s（实盘 data/ 只有实盘进程可写）" % (name, fresh),
                RuntimeWarning,
            )
        return _REAL_SQLITE_CONNECT(fresh, *args, **kwargs)
    raise RuntimeError(
        "#211 测试会话禁止打开实盘账本：%s。"
        "state-guard 只快照 data/*.json，测试写进 .db 的表与行事后不可还原、不在备份口径内"
        "（#135 先例）。改用 tmp_path，或打桩只断言路径。" % target
    )


sqlite3.connect = _guarded_sqlite_connect
# SQLAlchemy 的 pysqlite 方言经 sqlite3.dbapi2（即本模块）取连接，故一并受管控。

# 存活通道：只允许实盘进程写。回写或删除它，watchdog 就会把"心跳时间戳倒退"读成"心跳过期"。
# 2026-11-14 15:25 全量回归把会话开始时快照的 heartbeat.json 原样回写，last_update 倒退 366s，
# watchdog_2026-11-14.log 随即 "Heartbeat expired ... age=366s > 60s" →
# "Force restarting due to heartbeat failure (attempt 2/10)"，凭空强杀了一次真金实盘。
_NEVER_TOUCH = {
    "heartbeat.json",              # 看门狗心跳：回写会倒退 last_update 触发强杀（2026-11-14 事故）
    # #123：实盘运行态文件，boot 后即被周期覆写、非跨 boot 有意义状态。低频（会话内只前进
    # 一次）会误报 polluted_not_restored，造成告警疲劳、淹没真污染。
    "monitor_status.json",
    "enterprise_sync_state.json",
    "startup_status.json",
    "metrics_latest.json",
}
_HEARTBEAT_LIVE_WINDOW = 180.0  # 心跳年龄小于此值 => 判定实盘栈正在运行
_LIVE_SAMPLE_INTERVAL = 1.0     # 会话期间每秒采样 mtime，改过 >=2 次判为实盘持续落盘
_MAX_TEST_DELETES = 10          # 单场会话"测试新建"文件的可信上限，再多的删除依据就是快照对不上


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


# ── 跨会话日志（#97）：会话被中途杀死时的快照恢复入口 ─────────────────────────
# pytest-timeout 用 thread 方法杀会话时，fixture 的 teardown 根本不跑：内存快照随之
# 消失，脏 data/*.json 原样留给下一次重启（2026-11-16 17:50–18:12 分片回归里
# agi_orchestrator_state.json 被写成 cycle=706/equity=1000.0 并丢 4 个真实键，5 个文件
# 与快照 DIFF，只能靠人工从 backup/ 逐个比对后恢复）。
# 正解不是"再多注册几个 atexit"——TerminateProcess/SIGKILL 同样不跑 atexit。改为：
# 会话开始时把快照镜像到临时目录并留下日志，由**下一场会话**在判定实盘未运行时恢复。

_JOURNAL_PREFIX = "journal_"
_MIRROR_DIR_NAME = "okxqt_state_guard_mirror"
_JOURNAL_TTL_SEC = 86400.0


def _guard_tmp_dir() -> str:
    return os.path.join(tempfile.gettempdir(), _MIRROR_DIR_NAME)


def _session_key() -> str:
    """同一临时目录里区分各场会话：并行分片不能互相覆盖日志，也不能互删镜像。"""
    return "pid%d_t%d" % (os.getpid(), int(time.time() * 1000))


def _journal_path(tmp_dir: str, key: str) -> str:
    return os.path.join(tmp_dir, "%s%s.json" % (_JOURNAL_PREFIX, key))


def _journals(tmp_dir: str) -> list:
    try:
        return sorted(glob.glob(os.path.join(tmp_dir, _JOURNAL_PREFIX + "*.json")))
    except OSError:
        return []


def _pid_alive_windows(pid: int) -> bool:
    """Windows 判活：只 OpenProcess 查退出码，绝不投递信号。

    #487（2026-12-04 实证）：原实现用 `os.kill(pid, 0)` 当作 POSIX 式存在性检查，
    这在 Windows 上不成立——CPython 对 sig=0 没有 null-signal 语义（旧版本直接
    `TerminateProcess(handle, 0)`＝以退出码 0 静默杀死目标；3.12 虽改为查句柄，
    但对已回收 pid 会抛 WinError 87 并以"双异常"形态把异常状态泄漏给下一个
    `dict.get`，导致整场会话所有 fixture setup error）。今天一整轮的"外部杀手"
    悬案（pytest 进程 rc=0、输出截断、无 traceback）就是它：任何新 pytest 会话
    启动时的 `_guard_start` 都会对孤儿 journal 里的 pid 逐个判活。
    现在改为 OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION) + GetExitCodeProcess，
    拿不到句柄＝进程不存在（或无权限，本就不该动它的镜像）⇒ 判死。
    """
    import ctypes
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def _pid_alive(pid) -> bool:
    """日志属主进程是否还活着（还活着就不是孤儿日志，绝不能动它正在用的镜像）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError, SystemError, OverflowError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)  # POSIX：signal 0 是纯存在性检查
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, SystemError):
        return False
    return True


def _journal_write(path: str, payload: dict) -> None:
    """先写 .tmp 再 replace：半截日志不会被下一场会话当成有效快照。"""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, sort_keys=True)
        os.replace(path + ".tmp", path)
    except OSError:
        pass


def _journal_read(path: str) -> dict:
    raw = _read_blob(path)
    if raw is None:
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _mirror_snapshot(snapshot: dict, mirror_dir: str) -> list:
    """把快照内容逐文件镜像到会话专属目录，返回 [{dest, name}] 供恢复时定位。"""
    entries = []
    try:
        os.makedirs(mirror_dir, exist_ok=True)
    except OSError:
        return entries
    for path, (blob, _atime_ns, _mtime_ns) in snapshot.items():
        name = os.path.basename(path)
        if name in _NEVER_TOUCH or blob is None:
            continue
        try:
            with open(os.path.join(mirror_dir, name), "wb") as fh:
                fh.write(blob)
        except OSError:
            continue
        entries.append({"dest": path, "name": name})
    return entries


def _journal_age(payload: dict) -> float:
    try:
        stamp = datetime.fromisoformat(str(payload.get("started_at")))
    except (TypeError, ValueError):
        return float("inf")
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone().replace(tzinfo=None)
    return (datetime.now() - stamp).total_seconds()


def _drop_mirror(mirror_dir: str) -> None:
    if not mirror_dir:
        return
    try:
        shutil.rmtree(mirror_dir, ignore_errors=True)
    except OSError:
        pass


def _recover_orphan_journals(tmp_dir: str, data_dir: str) -> tuple:
    """恢复上一场被杀死会话留下的镜像；返回 (恢复文件名, 只留痕不写盘的孤儿日志)。

    恢复条件与内存路径同一口径：实盘在跑就一律不写 data/（宁可留脏，也不能把实盘刚
    落盘的停机/锁盈/止损状态倒退到别人会话的开始时刻），只把孤儿日志报出来留痕；
    实盘没跑才逐文件写回。只处理 ended=False、属主进程已消失、且未超 TTL 的日志；
    日志里的目标路径必须落在本 data_dir 内，否则视为被人改过，直接丢弃镜像。
    """
    restored, held = [], []
    want_dir = os.path.abspath(data_dir)
    for path in _journals(tmp_dir):
        payload = _journal_read(path)
        key = os.path.basename(path)[len(_JOURNAL_PREFIX):-len(".json")]
        mirror_dir = os.path.join(tmp_dir, key)
        files = [f for f in payload.get("files", []) if isinstance(f, dict)]
        if payload.get("ended") or not files:
            _drop_mirror(mirror_dir)  # 正常收口的会话：内存路径已经处理过，镜像没有价值
            try:
                os.remove(path)
            except OSError:
                pass
            continue
        if _pid_alive(payload.get("pid")) or _journal_age(payload) > _JOURNAL_TTL_SEC:
            if not _pid_alive(payload.get("pid")):
                _drop_mirror(mirror_dir)  # 陈旧孤儿：过期后不再当作可恢复快照
            continue
        if _live_stack_active(data_dir):
            held.append(path)
            continue
        ours = [item for item in files
                if item.get("name")
                and os.path.dirname(os.path.abspath(str(item.get("dest") or ""))) == want_dir]
        if len(ours) != len(files):
            continue  # 日志里混着别的目录的路径：整份不动，免得误删别人的恢复数据
        for item in ours:
            dest, name = item["dest"], item["name"]
            src = os.path.join(mirror_dir, name)
            if not os.path.isfile(src):
                continue
            try:
                with open(src, "rb") as fh:
                    blob = fh.read()
            except OSError:
                continue
            if _read_blob(dest) == blob:
                continue
            try:
                with open(dest, "wb") as fh:
                    fh.write(blob)
                restored.append(name)
            except OSError:
                continue
        _drop_mirror(mirror_dir)
        try:
            os.remove(path)
        except OSError:
            pass
    return restored, held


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
    if plan["delete"] and (not snapshot or len(plan["delete"]) > _MAX_TEST_DELETES):
        # 删除的唯一依据是"快照里没有 ⇒ 是本场测试新建的"。快照为空或与本目录对不上时
        # 这条依据不成立，照删就是清空实盘状态（2026-11-17 09:17 一次删掉 41 个 data/*.json）。
        # 所以整批取消清理，只留痕：宁可留几个测试垃圾，也不拿真金的状态文件做赌注。
        for path in plan["delete"]:
            plan["dirty"][path] = "delete_suppressed"
        plan["delete"] = []
        plan["snapshot_lost"] = True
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
                 owned: set = None, tmp_dir: str = None) -> dict:
    """会话开始：先恢复上一场被杀死会话留下的镜像，再判定实盘是否在跑、快照并起采样线程。

    sample_interval <= 0 用于单测：不起采样线程，归属靠 owned 注入。
    tmp_dir 用于单测：镜像/日志全部落在注入的隔离目录，不碰系统临时目录。
    """
    tmp_dir_arg = tmp_dir
    tmp_dir = _guard_tmp_dir() if tmp_dir is None else tmp_dir
    age, stamp = _heartbeat_state(data_dir)
    live = age is not None and 0 <= age <= _HEARTBEAT_LIVE_WINDOW
    # 快照必须是本场调用私有的字典。以前复用模块级 _STATE_SNAPSHOT，于是
    # _guard_start(data_dir=<tmp>) 一句 .clear() 就把真会话（实盘 data/）的快照换成 tmp 路径，
    # 会话结束时 41 个 data/*.json 全部"不在快照里"→ 被判成测试新建 → 整目录清空
    # （2026-11-17 09:17 自伤事故，见 tests/unit/test_state_guard.py 的隔离契约）。
    target = {} if snapshot is None else snapshot
    # 镜像/日志只在真会话里开：单元测试注入隔离 data_dir 时不写系统临时目录，否则会去
    # 清理另一场真会话的孤儿镜像，恢复数据就这么丢了。显式注入 tmp_dir 的用例例外。
    journaling = tmp_dir_arg is not None or os.path.abspath(data_dir) == os.path.abspath(_DATA_DIR)
    # 恢复必须排在快照之前：先脏后拍，本场会话的"原始状态"就会是被污染的那一版。
    recovered, held = _recover_orphan_journals(tmp_dir, data_dir) if journaling else ([], [])
    target.clear()
    target.update(_snapshot_state_dir(data_dir))
    key = _session_key() if journaling else ""
    mirror_dir = os.path.join(tmp_dir, key) if journaling else ""
    journal = _journal_path(tmp_dir, key) if journaling else ""
    if journaling:
        _journal_write(journal, {
            "pid": os.getpid(),
            "started_at": datetime.now().isoformat(),
            "live": live,
            "ended": False,
            "files": _mirror_snapshot(target, mirror_dir),
        })
    if recovered:
        warnings.warn(
            "[state-guard] 上一场测试会话未正常收口，已从其快照镜像恢复 %d 个 data/*.json：%s"
            % (len(recovered), ", ".join(sorted(recovered)[:12])),
            RuntimeWarning, stacklevel=1,
        )
    if held:
        warnings.warn(
            "[state-guard] 实盘在运行，%d 份未收口的会话镜像未回写（宁可留脏也不倒退实盘状态，"
            "请人工确认）: %s" % (len(held), ", ".join(os.path.basename(p) for p in held[:6])),
            RuntimeWarning, stacklevel=1,
        )
    return {
        "data_dir": data_dir,
        "live_at_start": live,
        "stamp_at_start": stamp,
        "live_owned": set(owned) if owned else set(),
        "sampler": (_LiveWriteSampler(data_dir, sample_interval).start()
                    if live and sample_interval > 0 else None),
        "snapshot": target,
        "tmp_dir": tmp_dir,
        "journal": journal,
        "mirror_dir": mirror_dir,
        "recovered": recovered,
        "orphan_held": held,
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
    # 镜像只在会话进行中有价值：走到这里说明内存回写已经跑过，日志与镜像都可以撤掉。
    journal, mirror_dir = started.get("journal"), started.get("mirror_dir")
    if journal:
        payload = _journal_read(journal)
        payload["ended"] = True
        payload["files"] = []
        _journal_write(journal, payload)
        _drop_mirror(mirror_dir)
        try:
            os.remove(journal)
        except OSError:
            pass
    if started_stamp and stamp and started_stamp != stamp:
        plan["restarted"] = True
    suppressed = sorted(p for p, c in plan["dirty"].items() if c == "delete_suppressed")
    if suppressed:
        warnings.warn(
            "[state-guard] 快照缺失或与 %s 对不上，%d 个 data/*.json 的\"测试新建\"判定不可信，"
            "已取消清理（宁可留脏也不误删实盘状态，请人工确认）: %s"
            % (data_dir, len(suppressed),
               ", ".join(os.path.basename(p) for p in suppressed[:12])),
            RuntimeWarning, stacklevel=1,
        )
    dirty_live = {p: c for p, c in plan["dirty"].items() if c != "delete_suppressed"}
    if dirty_live:
        warnings.warn(
            "[state-guard] 实盘在运行，%d 个 data/*.json 与快照不一致但未回写/未清理"
            "（宁可留脏也不倒退实盘状态，请人工确认）: %s"
            % (len(dirty_live),
               ", ".join("%s<-%s" % (os.path.basename(p), c)
                         for p, c in sorted(dirty_live.items())[:12])),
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

    2026-11-17 09:17 第三次自伤（本次修复的对象）：一个单元用例调用
    _guard_start(data_dir=<tmp>) 时没传 snapshot，而快照用的是模块级共享字典，一句 .clear()
    就把真会话对实盘 data/ 的快照换成了 tmp 路径；会话结束时 41 个 data/*.json 全部"不在快照里"
    → 判成测试新建 → 整目录清空，只能再从 backup/ 恢复。所以现在两条硬约束：
    快照是每场调用私有的字典（用例之间、用例与会话之间永不串用），删除前还要过
    "快照非空 + 批次 <= _MAX_TEST_DELETES"这道闸，依据不成立就整批取消清理、只告警留痕。
    """
    started = _guard_start()
    barrier = _install_live_data_write_barrier(_DATA_DIR) if started.get("live_at_start") else None
    yield
    if barrier is not None:
        _uninstall_live_data_write_barrier(barrier)
        if _LIVE_WRITE_BLOCKED:
            warnings.warn(
                "[live-write-guard] 本场测试共拦截 %d 次实盘 data 写入: %s"
                % (len(_LIVE_WRITE_BLOCKED),
                   ", ".join(f"{t}:{op}:{os.path.basename(p)}" for t, op, p in _LIVE_WRITE_BLOCKED[:12])),
                RuntimeWarning, stacklevel=1,
            )
    _guard_end(started)


@pytest.fixture(autouse=True)
def _process_identity_is_not_shared_between_tests():
    """#302：`StructuredLogger` 的进程身份是**类级可变全局**，用例改完不还原就会串到后面。

    第 72 轮全量回归实测：`test_210_log_process_identity.py::test_process_identity_configuration`
    直接 `configure_process_identity("test_role", 99999)`、
    `test_251_tuning_ledger_closure.py::..._claim_only_applies_for_the_matching_entry_script`
    走到 `claim_process_identity(...) is True` 那一支——两处都只靠 `monkeypatch` 还原 `sys.argv`，
    没有一个还原 `_identity_role/_identity_pid/_identity_claimed`。于是 #298/#284 的
    「单测进程从未认领 ⇒ `claimed is False` 是有效结论」在同一会话里读到 `True`（5 failed 里的 3 个），
    单独跑就绿——**判据随执行顺序变红变绿，正是 #210/#227 那一族**。

    这里按「谓词而不是约定」收口：身份三元组在每个用例前后成对快照/还原，任何用例的泄漏
    都只影响它自己。loguru 的 `logger.configure(extra=...)` 同样是整进程全局，但它没有可读回
    的公开快照接口，硬还原要碰私有 `_core`，属安全削弱类改动 ⇒ 只登记（#302 附带项），
    所以消费身份的判据一律写成「与 `process_identity()` 当场返回值一致」，不写环境态断言。
    """
    try:
        from kernel.unified_layer import StructuredLogger
    except Exception:
        yield
        return
    keys = ("_identity_role", "_identity_pid", "_identity_claimed")
    before = {k: getattr(StructuredLogger, k, None) for k in keys}
    yield
    for key, value in before.items():
        setattr(StructuredLogger, key, value)


@pytest.fixture(autouse=True)
def _reset_r187_inflight_registries():
    """r187：在途开仓意图 / 止损在途登记表是进程级单例，用例间必须清空——
    否则某用例 `_route_signal` 留下的意图会让后续用例的容量/并发门多算在途数（判据随执行顺序漂移）。"""
    try:
        from kernel.open_intent_registry import get_open_intent_registry
        from kernel.sl_inflight_registry import get_sl_inflight_registry
    except Exception:
        yield
        return
    get_open_intent_registry().clear()
    get_sl_inflight_registry().clear()
    try:
        yield
    finally:
        get_open_intent_registry().clear()
        get_sl_inflight_registry().clear()


@pytest.fixture(autouse=True, scope="module")
def _no_test_write_to_live_notification_ledger(request):
    """#148：`data/notification_log.jsonl` 在生产侧没有任何写入者，所以它可以当硬门禁。

    取证（2026-11-19 只读）：账本 11082 行只有 13 种 title、且各出现恰好 792 次（＝每场跑一遍固定
    fixture 的指纹），0 条真实投递；今日 3 次 boot 的 `NotificationDispatcher initialized` 日志 0 条；
    全仓除模块自身工厂外没有 `notification_dispatcher=` 注入点 ⇒ 实盘从不构造它。
    于是"这个文件在测试模块执行期间增长"只有一种解释：那个测试模块自己写的。

    为什么需要它：state-guard 只快照 `data/*.json`，append-only 的 `.jsonl` 完全不在守护面内
    （#147 正是因为这个盲区隐身的），而 append-only 账本又不能像 json 那样"回写复原"——
    实盘进程正打开着它，重写＝丢记录。所以这里只做检测、不做恢复。
    若将来真把实盘投递接上，请把本门禁改成按写入方归属，而不是直接删掉。
    """
    ledger = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "data", "notification_log.jsonl")

    def _size():
        try:
            return os.path.getsize(ledger)
        except OSError:
            return 0

    before = _size()
    yield
    after = _size()
    if after > before:
        pytest.fail(
            "测试模块 %s 往实盘投递账本 data/notification_log.jsonl 追加了 %dB（生产侧无写入者，"
            "只能是测试写的）。给 NotificationDispatcher 传显式的 system.data_dir 临时目录。"
            % (getattr(request.node, "name", "?"), after - before)
        )


@pytest.fixture(scope="session", autouse=True)
def _alert_ledgers_redirect_when_unconfigured():
    """#241：AlertManager 未声明 system.data_dir 时，落盘目录改指会话 tmp。

    第 53 轮给告警接通持久投递回执后，`test_alert_manager.py` 里 60+ 个
    「随手 `AlertManager(config)`、config 不带 system.data_dir」的既有用例立刻开始往实盘
    `data/alert_delivery.jsonl` 追加——一次定向跑就写进 5.3KB，并被下一条按 pid 的门禁当场抓到
    （teardown ERROR，判据有效）。逐个补 data_dir 比全局重定向更容易漏，所以在测试进程里
    把「未声明目录」的缺省值从 CWD 相对的 `data` 换成会话 tmp；
    显式传目录的用例（含 #241 的沙箱断言）走原函数，行为不变。
    """
    import monitoring.alert_manager as _am

    _orig = _am.resolve_data_dir
    tmp = os.path.join(tempfile.gettempdir(), "okq_test_alert_ledger_%d" % os.getpid())
    os.makedirs(tmp, exist_ok=True)

    def _patched(config, component: str = "") -> str:
        try:
            if ((config or {}).get("system") or {}).get("data_dir"):
                return _orig(config, component=component)
        except Exception:
            pass
        return tmp

    _am.resolve_data_dir = _patched
    yield tmp
    _am.resolve_data_dir = _orig


@pytest.fixture(scope="session", autouse=True)
def _strategy_audit_log_redirect():
    """策略生命周期审计日志缺省路径在测试进程内改指会话 tmp。

    实盘 `data/strategy_manager/audit.jsonl` 有引擎进程持续追加；测试里默认构造的
    StrategyAuditLogger（如 IntelligentTradingAgent 的 pause/exit 用例）路径是 CWD
    相对的实盘文件，fixture 行会插入实盘哈希链并与引擎内存链状态分叉 ⇒ 重复
    event_id + 哈希链断裂，看板显示「被篡改」。显式传 log_path 的用例不受影响。
    """
    import kernel.strategy_audit as _sa

    tmp = os.path.join(tempfile.gettempdir(), "okq_test_strategy_audit_%d" % os.getpid())
    os.makedirs(tmp, exist_ok=True)
    audit_path = os.path.join(tmp, "audit.jsonl")
    prev_env = os.environ.get("OKQ_STRATEGY_AUDIT_LOG")
    os.environ["OKQ_STRATEGY_AUDIT_LOG"] = audit_path
    _sa._audit_logger_instance = None
    yield audit_path
    if prev_env is None:
        os.environ.pop("OKQ_STRATEGY_AUDIT_LOG", None)
    else:
        os.environ["OKQ_STRATEGY_AUDIT_LOG"] = prev_env
    _sa._audit_logger_instance = None


@pytest.fixture(autouse=True, scope="module")
def _no_test_write_to_live_alert_delivery_ledger(request):
    """#148 接通生产投递回执后，「增长即失败」不再适用 ⇒ 改成按写入方（pid）归因。

    上一条门禁的依据是「`notification_log.jsonl` 生产侧没有写入者」。第 53 轮起
    `data/alert_delivery.jsonl` 与 `data/alerts_failed/alerts_<日>.jsonl` **都有实盘写入者**
    （引擎/看板进程正在追加），所以尺寸增长本身不再是证据——把它当门禁会每场回归误报。
    两条记录都带 `pid`：`pid == 本测试进程` 只可能是测试写的，于是判据仍然硬，只是换了归因维度。
    这是 #148 当时写下的后续要求：「若将来真把实盘投递接上，请把本门禁改成按写入方归属」。
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _candidate_files():
        out = [os.path.join(root, "data", "alert_delivery.jsonl")]
        out += glob.glob(os.path.join(root, "data", "alerts_failed", "*.jsonl"))
        return [p for p in out if os.path.exists(p)]

    def _signature(paths):
        sig = {}
        for p in paths:
            try:
                st = os.stat(p)
                sig[p] = (st.st_size, st.st_mtime)
            except OSError:
                pass
        return sig

    before_paths = {p for p in _candidate_files()}
    before_sig = _signature(list(before_paths))
    yield
    my_pid = os.getpid()
    offenders = []
    for path, (size, _mtime) in _signature(_candidate_files()).items():
        if path in before_paths and before_sig.get(path) == (size, _mtime):
            continue                      # 未变 ⇒ 不必打开（本会话有数百个模块，逐个全读不划算）
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        mine = 0
        for line in lines[-400:]:         # 只看尾部：测试写的行必然在最后
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("pid") == my_pid:
                mine += 1
        if mine:
            offenders.append("%s(+%d 行)" % (os.path.relpath(path, root), mine))
    if offenders:
        pytest.fail(
            "测试模块 %s 以 pid=%d 写实盘告警投递账本：%s。给 AlertManager 传显式的 "
            "system.data_dir 临时目录（#241 的成因就是缺省值为裸相对量 data/alerts_failed）。"
            % (getattr(request.node, "name", "?"), my_pid, ", ".join(offenders))
        )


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