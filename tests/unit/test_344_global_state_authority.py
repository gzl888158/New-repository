"""台账#344 改前红证：data/global_state.json 是「带活时间戳的化石」。

实盘形状（11-25 11:12:51 采样，docs/ops/_r79_account_align_probe.txt）：
文件每 30s 被 _scheduler.py:76 start_persistence 重写，timestamp 一直在动，
但 state 块里 system.uptime = 2026-07-22T13:23:00（比本次启动早 4 个月）、
trading.paused = false、account.* 全 0。机制两条：
① _config_builder.py:217 先 new 出默认态再 load_state()，把磁盘旧值整份盖回内存，
   于是 boot-scoped 的 uptime 被历史值复活并从此永远自我传承；
② 除 init 外没有任何生产写主更新过 trading.paused（全仓 grep 只有 state_manager.py:134），
   而真正的闸门是 global_risk._is_paused=true 与 risk_gate L4——三张暂停面互相矛盾，
   /api/global_state/summary 却对操作者印 trading_paused:false。
"""
import json
import os
import sys
from datetime import datetime

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from core.state_manager import GlobalStateManager, StateKey  # noqa: E402

FOSSIL_UPTIME = "2026-07-22T13:23:00.239363"


def _manager(tmp_path):
    mgr = GlobalStateManager({})
    mgr._persistence_path = str(tmp_path / "global_state.json")
    return mgr


def _seed_fossil(tmp_path, paused=False):
    path = tmp_path / "global_state.json"
    path.write_text(json.dumps({
        "state": {
            StateKey.SYSTEM_UPTIME: FOSSIL_UPTIME,
            StateKey.TRADING_PAUSED: paused,
            StateKey.ACCOUNT_EQUITY: 0.0,
        },
        "timestamp": FOSSIL_UPTIME,
        "version": "1.0",
    }), encoding="utf-8")
    return path


def test_load_does_not_resurrect_boot_scoped_uptime(tmp_path):
    """uptime 是本次启动的属性，磁盘旧值不得覆盖它（否则文件永远自我传承）。"""
    mgr = _manager(tmp_path)
    boot_uptime = mgr.get(StateKey.SYSTEM_UPTIME)
    assert boot_uptime and not boot_uptime.startswith("2026-07"), "判据不可用"
    _seed_fossil(tmp_path)
    mgr.load_state()
    assert mgr.get(StateKey.SYSTEM_UPTIME) == boot_uptime, \
        f"load_state 把 uptime 回退成了 {mgr.get(StateKey.SYSTEM_UPTIME)}（#344 未修）"


def test_pause_authority_overrides_init_default(tmp_path):
    """暂停必须由权威源派生，而不是 init 时写死的 False。"""
    mgr = _manager(tmp_path)
    assert hasattr(GlobalStateManager, "set_pause_authority"), \
        "没有权威源注入入口，trading.paused 只能永远是默认值（#344 未修）"
    mgr.set_pause_authority(lambda: True)
    assert mgr.get_system_summary()["trading_paused"] is True
    mgr.save_state()
    saved = json.loads((tmp_path / "global_state.json").read_text(encoding="utf-8"))
    assert saved["state"][StateKey.TRADING_PAUSED] is True, \
        "落盘仍印默认 False，与 global_risk 的绑定闸门相反（#344 未修）"


def test_unowned_key_is_not_asserted_as_fact(tmp_path):
    """无权威源时不得再 confident 地印 paused=false——要么 null，要么带 gap 标记。"""
    mgr = _manager(tmp_path)
    _seed_fossil(tmp_path)
    mgr.load_state()
    mgr.save_state()
    blob = json.loads((tmp_path / "global_state.json").read_text(encoding="utf-8"))
    state = blob.get("state", {})
    provenance = blob.get("provenance", {})
    unowned = set(provenance.get("never_written_by_live_code", [])) | set(
        provenance.get("gaps", []))
    assert state.get(StateKey.TRADING_PAUSED) is None or StateKey.TRADING_PAUSED in unowned, \
        "无写主的 trading.paused 仍以确定值落盘，读者无法知道它是化石（#344 未修）"
    assert StateKey.TRADING_PAUSED in unowned, \
        f"gaps/never_written 都没有点名 trading.paused：{provenance}"


def test_summary_in_authorityless_process_names_its_source(tmp_path):
    """仪表盘进程没有 global_risk：摘要要么明说不知道，要么给引擎快照并标明多旧，
    唯独不能沿用 init 的默认 False 冒充闸门真值。"""
    mgr = _manager(tmp_path)
    assert mgr.get_system_summary()["trading_paused"] is None, \
        "无权威源的进程仍在摘要里印确定的暂停态（#344 未修）"

    # 引擎已把派生值落盘（带活时间戳），只读进程应把它当快照读出并附来源
    engine_ts = datetime.now().isoformat()
    (tmp_path / "global_state.json").write_text(json.dumps({
        "state": {StateKey.TRADING_PAUSED: True},
        "timestamp": engine_ts,
        "version": "1.1",
    }), encoding="utf-8")
    summary = _manager(tmp_path).get_system_summary()
    assert summary["trading_paused"] is True, \
        f"引擎落盘的暂停快照没被读到：{summary}"
    assert summary.get("trading_paused_source") == "engine_snapshot", \
        f"快照没有自带来源标记，读者无法与实时权威区分：{summary}"

