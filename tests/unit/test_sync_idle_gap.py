"""#70 改前必红：空仓时 position_ws 的静默不是同步缺口。

实盘 2026-11-18 取证（logs/trading_2026-11-18.log）：
  position_ws 缺口 15893 条 vs position_rest 363 条（占 97.8%）；
  total_gaps_detected=20798、total_syncs=26124、total_recoveries=0。
  按时长分桶：<60s 占 63.8%（中位 3.3s），>=1min 占 36.1%（最大 10461s≈2.9h）。

⇒ 病灶有两个，本测试只覆盖 (b)：
  (a) expected_interval=1.0 对事件驱动频道标定错误——持仓期间推送间隔实测数秒，
      故非空仓也恒报小缺口（63.8%）。改标定＝降低监控灵敏度＝放宽护栏，须签核，不在此自行改。
  (b) 空仓时 OKX 本就不推 ⇒ last_sync 永久冻结 ⇒ 缺口无限增长且 recovered 永不置真
      （position_ws 无 recovery_callback，attempt_recovery 恒 False）。
      _gaps 上限 50 ⇒ 空仓洪水把 position_rest 的真实缺口挤出榜单（信号被摧毁，不只是噪声）。

修复口径：handler 可选协议 is_sync_idle(channel)，每周期现读（不缓存）。
两条安全边界，缺一不可：
  1. **只对事件驱动通道生效**。position_rest 与 position_ws 注册的是同一个 PositionManager，
     若不按通道区分，空仓时会连轮询通道的缺口一起抑制——而 position_rest 空仓也照常拉取，
     停拉就是真故障，且它带 recovery_callback，抑制它等于关掉自愈。
  2. **fail-closed**。本地空仓 且 最近 REST 同步成功 且 快照未标脏，才承认静默正常；
     REST 失败或解析失败时一律继续检测，否则会把真断连当成空仓静默吞掉。
未实现该协议的 handler 保持原行为，不削弱任何既有通道。
"""
from __future__ import annotations

import time

from core.position_manager import PositionManager
from kernel.enterprise_sync import EnterpriseSyncEngine


class _Handler:
    def __init__(self, idle):
        self._idle = idle

    def is_sync_idle(self, channel):
        return self._idle


def _engine(tmp_path):
    return EnterpriseSyncEngine({"enterprise_sync": {
        "persist_path": str(tmp_path / "sync_state.json"),
        "auto_recovery_enabled": False,
    }})


def _age(engine, channel, seconds):
    engine._channels[channel]["last_sync"] = time.time() - seconds


def _fresh(engine, channel):
    engine._channels[channel]["last_sync"] = time.time()


def _pm(positions, fail_streak=0, data_stale=False):
    """只测谓词本身，绕开 PositionManager 的重型 __init__。"""
    pm = PositionManager.__new__(PositionManager)
    pm._positions = positions
    pm._sync_fail_streak = fail_streak
    pm._data_stale = data_stale
    return pm


def test_flat_event_channel_does_not_accumulate_gaps(tmp_path):
    eng = _engine(tmp_path)
    eng.register_channel("position_ws", _Handler(idle=True), expected_interval=1.0)
    _age(eng, "position_ws", 3600)
    for _ in range(60):
        eng._detect_gaps()
    assert eng._stats["total_gaps_detected"] == 0, (
        f"空仓静默被当成缺口，累计 {eng._stats['total_gaps_detected']} 次")
    assert eng.recovery_manager.get_active_gaps() == []


def test_nonflat_event_channel_still_detects_gap(tmp_path):
    """真阳性必须保留：有持仓时 WS 停推是真缺口。"""
    eng = _engine(tmp_path)
    eng.register_channel("position_ws", _Handler(idle=False), expected_interval=1.0)
    _age(eng, "position_ws", 3600)
    eng._detect_gaps()
    assert eng._stats["total_gaps_detected"] == 1
    gaps = eng.recovery_manager.get_active_gaps()
    assert len(gaps) == 1 and gaps[0]["channel"] == "position_ws"


def test_handler_without_protocol_keeps_original_behavior(tmp_path):
    eng = _engine(tmp_path)
    eng.register_channel("position_rest", object(), expected_interval=5.0)
    _age(eng, "position_rest", 600)
    eng._detect_gaps()
    assert eng._stats["total_gaps_detected"] == 1


def test_real_gap_not_evicted_by_idle_channel_flood(tmp_path):
    """50 条上限不得被空仓通道的假缺口占满。

    判别力要点：position_rest 入榜后必须**保持新鲜**，否则它自己每周期也重新产生
    缺口、与洪水交替占位，就测不出驱逐（本测试第一版即因此假通过）。
    """
    eng = _engine(tmp_path)
    eng.register_channel("position_ws", _Handler(idle=True), expected_interval=1.0)
    eng.register_channel("position_rest", object(), expected_interval=5.0)
    _age(eng, "position_rest", 600)
    eng._detect_gaps()                       # 真实缺口只入榜这一次
    for _ in range(200):                     # 空仓通道反复巡检
        _fresh(eng, "position_rest")         # REST 正常刷新，不再产生新缺口
        _age(eng, "position_ws", 3600)
        eng._detect_gaps()
    channels = [g["channel"] for g in eng.recovery_manager.get_active_gaps()]
    assert "position_rest" in channels, f"真实缺口被挤出榜单，只剩 {channels}"


def test_idle_flag_is_read_per_cycle_not_cached(tmp_path):
    """开仓后必须立刻恢复检测能力（空仓判定不得被缓存）。"""
    eng = _engine(tmp_path)
    h = _Handler(idle=True)
    eng.register_channel("position_ws", h, expected_interval=1.0)
    _age(eng, "position_ws", 3600)
    eng._detect_gaps()
    assert eng._stats["total_gaps_detected"] == 0
    h._idle = False                          # 现在有持仓了
    eng._detect_gaps()
    assert eng._stats["total_gaps_detected"] == 1


def test_idle_predicate_truth_table():
    """fail-closed + 通道限定：只有「position_ws + 空仓 + REST 成功 + 未标脏」才承认静默。"""
    assert _pm({}).is_sync_idle("position_ws") is True
    assert _pm({}, fail_streak=1).is_sync_idle("position_ws") is False, "REST 失败时不得声称空仓"
    assert _pm({}, data_stale=True).is_sync_idle("position_ws") is False, "解析失败时快照不可信"
    assert _pm({"ETH-USDT-SWAP:long": object()}).is_sync_idle("position_ws") is False


def test_polling_channel_never_suppressed_even_when_flat(tmp_path):
    """安全边界①：轮询通道空仓也照常拉取，停拉是真故障，不得被 idle 短路抑制。

    position_rest 与 position_ws 共用同一个 PositionManager handler，
    谓词若不按通道区分就会连它一起抑制，等于关掉带 recovery_callback 的自愈。
    """
    eng = _engine(tmp_path)
    flat = _pm({})
    eng.register_channel("position_rest", flat, expected_interval=5.0)
    _age(eng, "position_rest", 600)
    eng._detect_gaps()
    assert eng._stats["total_gaps_detected"] == 1, "轮询通道的真实缺口被空仓判据吞掉了"
    assert flat.is_sync_idle("position_rest") is False


def test_rest_failure_keeps_detection_even_when_flat(tmp_path):
    """安全边界②端到端：本地空仓但 REST 连续失败 ⇒ 仍须报缺口。"""
    eng = _engine(tmp_path)
    eng.register_channel("position_ws", _pm({}, fail_streak=2), expected_interval=1.0)
    _age(eng, "position_ws", 3600)
    eng._detect_gaps()
    assert eng._stats["total_gaps_detected"] == 1


def test_real_manager_flat_and_fresh_suppresses_gap(tmp_path):
    """端到端正例：真实 PositionManager 谓词空仓且新鲜 ⇒ 不报缺口。"""
    eng = _engine(tmp_path)
    eng.register_channel("position_ws", _pm({}), expected_interval=1.0)
    _age(eng, "position_ws", 3600)
    for _ in range(20):
        eng._detect_gaps()
    assert eng._stats["total_gaps_detected"] == 0