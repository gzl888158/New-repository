import asyncio
import json

from services.trading_recovery import RecoveryStatus, TradingRecoveryService


def test_reset_drawdown_does_not_issue_or_overwrite_global_pause_control(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    strategy_dir = tmp_path / "data" / "strategy_state"
    strategy_dir.mkdir(parents=True)
    state_path = strategy_dir / "grid.json"
    state_path.write_text(json.dumps({"current_drawdown": 0.2}), encoding="utf-8")
    control_path = tmp_path / "data" / "risk_control.json"
    control = {"action": "reset_peak", "new_peak": 150.0}
    control_path.write_text(json.dumps(control), encoding="utf-8")

    service = TradingRecoveryService(config={})
    asyncio.run(service._action_reset_drawdown({}))

    updated_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert updated_state["current_drawdown"] == 0.0
    assert json.loads(control_path.read_text(encoding="utf-8")) == control


def test_reset_drawdown_does_not_create_global_pause_control(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "strategy_state").mkdir(parents=True)
    control_path = tmp_path / "data" / "risk_control.json"

    service = TradingRecoveryService(config={})
    asyncio.run(service._action_reset_drawdown({}))

    assert not control_path.exists()


def test_recovery_verification_fails_when_drawdown_is_unavailable(monkeypatch):
    service = TradingRecoveryService(config={})

    async def unavailable_drawdown():
        return None

    async def no_remaining_problems():
        return []

    monkeypatch.setattr(service, "_get_current_drawdown", unavailable_drawdown)
    monkeypatch.setattr(service, "_detect_problems", no_remaining_problems)

    asyncio.run(service._verify_recovery())

    assert service._status is RecoveryStatus.FAILED
