"""#232 紧急 regime 告警：边沿触发 + 持仓前提（第55轮）。

实盘基线（探针 docs/ops/_r55_emergency_probe.txt，读取时刻 10:38:38）：
- 11-21 4107 条＝当日 CRITICAL 的 96.0%；11-22 7982 条＝95.5%；11-23 至 10:38 891 条＝97.4%；
- 同 symbol 相邻间隔 p50=11s、min=10s、<60s 占 99.9%，单分钟最多 6 条 ⇒ 电平触发而非状态跳变；
- 发射标的只有 BTC-USDT-SWAP：trade_records 全史 0 笔、orders.db 全史 0 单、position_state.json
  positions=0/position_count=0 ⇒ 「建议立即检查已有持仓并评估人工减仓」没有持仓前提。

本文件只断言告警面（级别/条数/文案），闸门行为（grid/trend 停用、SCALPING ONLY 权重）不在此范围。
"""
import json
from datetime import datetime, timedelta

import pytest
from loguru import logger

from core.intelligent_agent import IntelligentTradingAgent


SYMBOL = "BTC-USDT-SWAP"
DETECTED = "EMERGENCY REGIME DETECTED"
CONTINUES = "EMERGENCY REGIME 持续"


def _make_agent(tmp_path, heartbeat_sec=3600.0, probe_sec=300.0, stale_sec=180.0):
    """按生产形态构造：只给 _config 与 _state_path，其余状态由惰性初始化建立。"""
    agent = object.__new__(IntelligentTradingAgent)
    agent._state_path = tmp_path / "intelligent_agent_state.json"
    agent._config = {
        "emergency_alert_heartbeat_sec": heartbeat_sec,
        "emergency_pos_probe_sec": probe_sec,
        "emergency_pos_snapshot_stale_sec": stale_sec,
    }
    return agent


def _write_position_snapshot(tmp_path, positions, stamp=None):
    payload = {
        "positions": positions,
        "account_risk": {"position_count": len(positions)},
        "timestamp": (stamp or datetime.now()).isoformat(),
    }
    (tmp_path / "position_state.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


class _Capture:
    """收集 loguru 记录（级别 + 文本），用于数条数而非只看有没有。"""

    def __init__(self):
        self.records = []
        self._id = None

    def __enter__(self):
        self._id = logger.add(
            lambda m: self.records.append((m.record["level"].name, str(m))),
            level="DEBUG",
        )
        return self

    def __exit__(self, *exc):
        try:
            logger.remove(self._id)
        except ValueError:
            pass
        return False

    def count(self, level, needle):
        return sum(1 for lv, text in self.records if lv == level and needle in text)

    def lines(self, needle):
        return [(lv, text) for lv, text in self.records if needle in text]


class TestNoPositionIsNotCritical:
    def test_first_emission_without_position_is_warning(self, tmp_path):
        """无在管持仓时不得发 CRITICAL：无仓可减，人工介入建议不成立。"""
        _write_position_snapshot(tmp_path, {})
        agent = _make_agent(tmp_path)
        with _Capture() as cap:
            agent._log_emergency_switch(SYMBOL, "extreme_volatility")
        assert cap.count("WARNING", DETECTED) == 1, cap.lines(DETECTED)
        assert cap.count("CRITICAL", DETECTED) == 0, cap.lines(DETECTED)
        assert "无需人工减仓" in cap.lines(DETECTED)[0][1]

    def test_stale_snapshot_fails_closed_to_critical(self, tmp_path):
        """快照过期 ⇒ 持仓未知，必须按有仓处理（绝不因探测失败弱化告警）。"""
        _write_position_snapshot(tmp_path, {}, stamp=datetime.now() - timedelta(seconds=600))
        agent = _make_agent(tmp_path, stale_sec=180.0)
        with _Capture() as cap:
            agent._log_emergency_switch(SYMBOL, "extreme_volatility")
        assert cap.count("CRITICAL", DETECTED) == 1, cap.lines(DETECTED)

    def test_missing_snapshot_fails_closed_to_critical(self, tmp_path):
        """快照文件不存在同样按有仓处理。"""
        agent = _make_agent(tmp_path)
        with _Capture() as cap:
            agent._log_emergency_switch(SYMBOL, "funding_crush")
        assert cap.count("CRITICAL", DETECTED) == 1, cap.lines(DETECTED)

    def test_open_position_keeps_critical_and_advice(self, tmp_path):
        """有在管持仓时保持 deep3 原语义：CRITICAL＋人工减仓建议。"""
        _write_position_snapshot(tmp_path, {
            f"{SYMBOL}:long": {"symbol": SYMBOL, "quantity": 0.01, "status": "active"},
        })
        agent = _make_agent(tmp_path)
        with _Capture() as cap:
            agent._log_emergency_switch(SYMBOL, "extreme_volatility")
        assert cap.count("CRITICAL", DETECTED) == 1, cap.lines(DETECTED)
        assert "建议立即检查" in cap.lines(DETECTED)[0][1]

    def test_closed_position_row_is_not_a_position(self, tmp_path):
        """status=closed 的残留行不算持仓。"""
        _write_position_snapshot(tmp_path, {
            f"{SYMBOL}:long": {"symbol": SYMBOL, "quantity": 0.01, "status": "closed"},
        })
        agent = _make_agent(tmp_path)
        with _Capture() as cap:
            agent._log_emergency_switch(SYMBOL, "extreme_volatility")
        assert cap.count("WARNING", DETECTED) == 1, cap.lines(DETECTED)


class TestEdgeTriggeredDedup:
    def test_persistent_state_emits_once_not_once_per_cycle(self, tmp_path):
        """实盘每 ~11s 调一次：100 次调用只允许 1 条 DETECTED（原实现＝100 条）。"""
        _write_position_snapshot(tmp_path, {})
        agent = _make_agent(tmp_path)
        with _Capture() as cap:
            for _ in range(100):
                agent._log_emergency_switch(SYMBOL, "extreme_volatility")
        assert len(cap.lines(DETECTED)) == 1, f"抑制失败：{len(cap.lines(DETECTED))} 条"
        assert agent._emergency_alert_state[SYMBOL]["suppressed"] == 99

    def test_regime_change_is_a_new_edge(self, tmp_path):
        """regime 变化是真状态跳变 ⇒ 必须再发一条。"""
        _write_position_snapshot(tmp_path, {})
        agent = _make_agent(tmp_path)
        with _Capture() as cap:
            agent._log_emergency_switch(SYMBOL, "extreme_volatility")
            agent._log_emergency_switch(SYMBOL, "extreme_volatility")
            agent._log_emergency_switch(SYMBOL, "liquidity_crisis")
        assert len(cap.lines(DETECTED)) == 2, cap.lines(DETECTED)

    def test_position_appearing_during_persistence_re_emits_critical(self, tmp_path):
        """持续紧急期内新开仓 ⇒ 探测到持仓出现必须升回 CRITICAL（否则保护性提示被去重吞掉）。"""
        _write_position_snapshot(tmp_path, {})
        agent = _make_agent(tmp_path, probe_sec=0.0)  # 每次都重新探测
        with _Capture() as cap:
            agent._log_emergency_switch(SYMBOL, "extreme_volatility")
            for _ in range(20):
                agent._log_emergency_switch(SYMBOL, "extreme_volatility")
            assert cap.count("CRITICAL", DETECTED) == 0
            _write_position_snapshot(tmp_path, {
                f"{SYMBOL}:short": {"symbol": SYMBOL, "quantity": -0.02, "status": "active"},
            })
            for _ in range(20):
                agent._log_emergency_switch(SYMBOL, "extreme_volatility")
        assert cap.count("CRITICAL", DETECTED) == 1, cap.lines(DETECTED)
        assert len(cap.lines(DETECTED)) == 2, cap.lines(DETECTED)

    def test_position_probe_is_throttled(self, tmp_path):
        """探测节流：_emergency_pos_probe_sec 内不得重复落 I/O。"""
        _write_position_snapshot(tmp_path, {})
        agent = _make_agent(tmp_path, probe_sec=300.0)
        calls = []
        agent._emergency_has_open_position = lambda sym: calls.append(sym) or False
        with _Capture():
            for _ in range(50):
                agent._log_emergency_switch(SYMBOL, "extreme_volatility")
        assert len(calls) == 1, f"持仓探测未被节流：{len(calls)} 次"


class TestHeartbeatWhilePersisting:
    def test_lazy_init_from_config_only(self, tmp_path):
        """状态惰性建立（第55轮把初始化从 __init__ 挪进 mixin）：未预置属性也必须可用并读到默认值。"""
        _write_position_snapshot(tmp_path, {})
        agent = object.__new__(IntelligentTradingAgent)
        agent._state_path = tmp_path / "intelligent_agent_state.json"
        agent._config = {}
        with _Capture() as cap:
            for _ in range(30):
                agent._log_emergency_switch(SYMBOL, "extreme_volatility")
        assert len(cap.lines(DETECTED)) == 1, cap.lines(DETECTED)
        assert agent._emergency_alert_heartbeat_sec == 3600.0
        assert agent._emergency_pos_probe_sec == 300.0
    def test_heartbeat_reports_suppressed_count_at_info(self, tmp_path):
        """无持仓持续态：心跳走 INFO，并把抑制条数写进文案（证据可数）。"""
        _write_position_snapshot(tmp_path, {})
        agent = _make_agent(tmp_path, heartbeat_sec=0.0)
        with _Capture() as cap:
            agent._log_emergency_switch(SYMBOL, "extreme_volatility")
            for _ in range(10):
                agent._log_emergency_switch(SYMBOL, "extreme_volatility")
        assert cap.count("INFO", CONTINUES) >= 1, cap.lines(CONTINUES)
        assert cap.count("CRITICAL", CONTINUES) == 0, cap.lines(CONTINUES)
        assert "抑制" in cap.lines(CONTINUES)[0][1]

    def test_heartbeat_stays_critical_when_position_held(self, tmp_path):
        """有仓持续态：心跳必须仍是 CRITICAL，不能降成 routine INFO。"""
        _write_position_snapshot(tmp_path, {
            f"{SYMBOL}:long": {"symbol": SYMBOL, "quantity": 0.01, "status": "active"},
        })
        agent = _make_agent(tmp_path, heartbeat_sec=0.0)
        with _Capture() as cap:
            agent._log_emergency_switch(SYMBOL, "extreme_volatility")
            agent._log_emergency_switch(SYMBOL, "extreme_volatility")
        assert cap.count("CRITICAL", DETECTED) == 1, cap.lines(DETECTED)
        assert cap.count("CRITICAL", CONTINUES) == 1, cap.lines(CONTINUES)

    def test_no_heartbeat_before_window_elapses(self, tmp_path):
        """心跳窗未到 ⇒ 一条都不发（这才是把 7982 条/日压下来的机制）。"""
        _write_position_snapshot(tmp_path, {})
        agent = _make_agent(tmp_path, heartbeat_sec=3600.0)
        with _Capture() as cap:
            for _ in range(500):
                agent._log_emergency_switch(SYMBOL, "extreme_volatility")
        assert len(cap.lines(DETECTED)) == 1
        assert len(cap.lines(CONTINUES)) == 0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
