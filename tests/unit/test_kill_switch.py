"""P0 企业级升级：持久化全局 Kill Switch 单元测试。

覆盖：
1. KillSwitch enable/disable/is_enabled 基本语义
2. KillSwitch 持久化（fail-closed：重启后保持 enabled）
3. KillSwitch 无状态文件时**武装**（#370：删文件不得等于解除 L0）
4. RiskGate L0 集成：开仓信号被 L0 拦截，且不误伤平仓信号
"""

import pytest

from core.kill_switch import KillSwitch
from utils.operator_authorization import RECEIPT_APPLIED_PROOF as PROOF
from core.risk_gate import RiskGate, RiskLayer, RiskAction


class TestKillSwitch:
    def test_missing_file_arms_l0_370(self, tmp_path):
        # 旧判据是「无文件＝默认 disabled」，那正是 #370 的第四条无身份解除通道。
        ks = KillSwitch(state_file=str(tmp_path / "ks.json"))
        assert ks.is_enabled() is True

    def test_enable_disable_roundtrip(self, tmp_path):
        ks = KillSwitch(state_file=str(tmp_path / "ks.json"))
        ks.enable(reason="手动暂停", by="ops")
        assert ks.is_enabled() is True
        assert "暂停" in ks.get_reason()
        assert ks.disable(reason="恢复", receipt=PROOF) is True
        assert ks.is_enabled() is False

    def test_persistence_fail_closed_restore(self, tmp_path):
        path = str(tmp_path / "ks.json")
        ks1 = KillSwitch(state_file=path)
        ks1.enable(reason="市场异常暂停", by="auto")

        # 模拟进程重启：新实例从磁盘恢复，必须保持 enabled（fail-closed）
        ks2 = KillSwitch(state_file=path)
        assert ks2.is_enabled() is True
        assert "市场异常" in ks2.get_reason()

    def test_disable_persists(self, tmp_path):
        path = str(tmp_path / "ks.json")
        ks1 = KillSwitch(state_file=path)
        ks1.enable(reason="x")
        ks1.disable(reason="恢复", receipt=PROOF)
        ks2 = KillSwitch(state_file=path)
        assert ks2.is_enabled() is False

    def test_history_recorded_on_enable_disable(self, tmp_path):
        ks = KillSwitch(state_file=str(tmp_path / "ks.json"))
        ks.enable(reason="市场异常", by="auto")
        ks.disable(reason="恢复交易", by="ops", receipt=PROOF)

        history = ks.get_history()
        # 首条是构造时的 #370 fail-closed 武装行（状态文件当时不存在），它本身就是审计内容。
        assert [h["by"] for h in history] == ["boot:file_missing", "auto", "ops"]
        assert [h["action"] for h in history] == ["enable", "enable", "disable"]
        assert "#370" in history[0]["reason"]
        assert "市场异常" in history[1]["reason"]

    def test_history_persisted(self, tmp_path):
        path = str(tmp_path / "ks.json")
        ks1 = KillSwitch(state_file=path)
        ks1.enable(reason="auto_trip", by="auto")

        ks2 = KillSwitch(state_file=path)
        # ks1 建立时先落一条 #370 武装行，再被 enable 记一条 ⇒ 重启后两条都在。
        assert [h["action"] for h in ks2.get_history()] == ["enable", "enable"]
        assert ks2.get_history()[-1]["reason"] == "auto_trip"

    def test_history_fifo_bounded(self, tmp_path):
        ks = KillSwitch(state_file=str(tmp_path / "ks.json"))
        # 触发 60 次，历史应截断到 _MAX_HISTORY（50）
        for i in range(60):
            ks.enable(reason=f"r{i}")
            ks.disable(reason=f"d{i}", receipt=PROOF)
        history = ks.get_history()
        assert len(history) == 50
        assert history[0]["action"] == "enable"
        # 最早的动作（enable r0）应已被挤出
        assert history[0]["reason"] != "r0"


class TestRiskGateKillSwitchIntegration:
    def _make_risk_gate(self, tmp_path):
        rg = RiskGate(config={})
        rg.set_kill_switch(KillSwitch(state_file=str(tmp_path / "ks.json")))
        return rg

    def test_open_signal_blocked_by_l0(self, tmp_path):
        rg = self._make_risk_gate(tmp_path)
        rg.enable_kill_switch(reason="测试暂停")

        signal = {"symbol": "ETH-USDT-SWAP", "signal_type": "grid_open", "direction": "long"}
        result = rg.validate(signal)

        assert result.passed is False
        assert result.blocked_layer == RiskLayer.L0_KILL_SWITCH
        assert result.action == RiskAction.FREEZE
        assert "Kill" in result.summary or "Kill" in result.summary.lower()

    def test_close_signal_not_blocked_by_l0(self, tmp_path):
        rg = self._make_risk_gate(tmp_path)
        rg.enable_kill_switch(reason="测试暂停")

        # 平仓/减仓信号必须穿透 L0（降低风险路径永不阻断）
        close_signal = {"symbol": "ETH-USDT-SWAP", "signal_type": "stop_loss", "direction": "close", "reduce_only": True}
        result = rg.validate(close_signal, is_close=True)

        assert result.blocked_layer != RiskLayer.L0_KILL_SWITCH

    def test_disabled_does_not_block_l0(self, tmp_path):
        rg = self._make_risk_gate(tmp_path)
        rg.enable_kill_switch(reason="先武装")
        assert rg.disable_kill_switch(reason="授权解除", receipt=PROOF) is True
        assert rg.is_kill_switch_enabled() is False

        signal = {"symbol": "ETH-USDT-SWAP", "signal_type": "grid_open", "direction": "long"}
        result = rg.validate(signal)

        assert result.blocked_layer != RiskLayer.L0_KILL_SWITCH

    def test_emergency_triggered_default_false(self, tmp_path):
        rg = self._make_risk_gate(tmp_path)
        # 未手动/自动触发 L5 时，紧急熔断未触发（自适应联动信号源为 False）
        assert rg.is_emergency_triggered() is False