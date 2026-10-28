# -*- coding: utf-8 -*-
"""ParameterWriteGateway 单元测试：白名单 + 幂等 + 冷却 + 强制基线 + 审计。"""
import json
import os
from unittest.mock import AsyncMock

import pytest

from core.parameter_write_gateway import (
    DEFAULT_PARAM_WHITELIST, ParameterWriteGateway,
)


class _FakeManager:
    """最小 StrategyManager 替身：仅暴露 gateway 所需的两个方法。"""

    def __init__(self, config=None):
        self.config = config or {"strategies": {"grid": {"leverage": 1.0}}}
        self.hot_reload_config = AsyncMock(return_value=True)

    def get_strategy_config(self, name):
        return self.config.get("strategies", {}).get(name, {})


def _audit_records(audit_path):
    if not os.path.exists(audit_path):
        return []
    out = []
    with open(audit_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def _make_gateway(tmp_path, cooldown=300.0, config=None):
    audit = str(tmp_path / "param_audit.jsonl")
    mgr = _FakeManager(config)
    gw = ParameterWriteGateway(mgr, audit_path=audit, cooldown_seconds=cooldown)
    return gw, mgr, audit


# ---------- 白名单 ----------

@pytest.mark.asyncio
async def test_whitelist_rejects_unknown_param(tmp_path):
    gw, mgr, audit = _make_gateway(tmp_path)
    res = await gw.write("grid", "not_a_real_param", 1.0, source="t")
    assert res["status"] == "rejected" and res["reason"] == "not_whitelisted"
    mgr.hot_reload_config.assert_not_called()
    recs = _audit_records(audit)
    assert recs and recs[-1]["result"] == "rejected_whitelist"


@pytest.mark.asyncio
async def test_whitelist_allows_known_param(tmp_path):
    gw, mgr, audit = _make_gateway(tmp_path)
    res = await gw.write("grid", "leverage", 2.0, source="t")
    assert res["status"] == "applied"
    mgr.hot_reload_config.assert_awaited_once_with(
        "grid", {"leverage": 2.0}, reason="t", trigger_validation=True
    )


# ---------- 幂等：值未变跳过 ----------

@pytest.mark.asyncio
async def test_unchanged_value_skipped_no_audit(tmp_path):
    gw, mgr, audit = _make_gateway(tmp_path, config={"strategies": {"grid": {"leverage": 1.0}}})
    res = await gw.write("grid", "leverage", 1.0, source="t")
    assert res["status"] == "skipped" and res["reason"] == "value_unchanged"
    mgr.hot_reload_config.assert_not_called()
    assert _audit_records(audit) == []


# ---------- 冷却 ----------

@pytest.mark.asyncio
async def test_cooldown_rejects_second_write(tmp_path):
    gw, mgr, audit = _make_gateway(tmp_path, cooldown=300.0)
    r1 = await gw.write("grid", "leverage", 2.0, source="t")
    assert r1["status"] == "applied"
    r2 = await gw.write("grid", "leverage", 3.0, source="t")
    assert r2["status"] == "rejected" and r2["reason"] == "cooldown"
    assert mgr.hot_reload_config.await_count == 1


@pytest.mark.asyncio
async def test_cooldown_per_param_isolated(tmp_path):
    gw, mgr, audit = _make_gateway(tmp_path, cooldown=300.0,
                                   config={"strategies": {"grid": {"leverage": 1.0, "grid_spacing": 0.01}}})
    assert (await gw.write("grid", "leverage", 2.0, source="t"))["status"] == "applied"
    assert (await gw.write("grid", "grid_spacing", 0.02, source="t"))["status"] == "applied"
    assert mgr.hot_reload_config.await_count == 2


@pytest.mark.asyncio
async def test_cooldown_zero_allows_rapid_writes(tmp_path):
    gw, mgr, audit = _make_gateway(tmp_path, cooldown=0.0)
    assert (await gw.write("grid", "leverage", 2.0, source="t"))["status"] == "applied"
    assert (await gw.write("grid", "leverage", 3.0, source="t"))["status"] == "applied"
    assert mgr.hot_reload_config.await_count == 2


# ---------- 强制基线 + 回滚 ----------

@pytest.mark.asyncio
async def test_baseline_snapshot_and_rollback(tmp_path):
    gw, mgr, audit = _make_gateway(tmp_path, cooldown=0.0,
                                   config={"strategies": {"grid": {"leverage": 1.0}}})
    res = await gw.write("grid", "leverage", 2.0, source="t")
    assert res["status"] == "applied"
    assert res["record"]["baseline"]["value"] == 1.0
    assert gw.has_baseline("grid", "leverage")

    rb = await gw.rollback("grid", "leverage", source="manual")
    assert rb["status"] == "rolled_back"
    args = mgr.hot_reload_config.call_args_list[-1]
    assert args.kwargs.get("trigger_validation") is False
    assert args.args[1] == {"leverage": 1.0}


@pytest.mark.asyncio
async def test_rollback_without_baseline_rejected(tmp_path):
    gw, mgr, audit = _make_gateway(tmp_path, cooldown=0.0)
    rb = await gw.rollback("grid", "leverage")
    assert rb["status"] == "rejected" and rb["reason"] == "no_baseline"


# ---------- 审计落盘 ----------

@pytest.mark.asyncio
async def test_audit_logs_applied_write(tmp_path):
    gw, mgr, audit = _make_gateway(tmp_path, cooldown=0.0)
    await gw.write("grid", "leverage", 2.0, source="agi", request_id="req-1")
    recs = _audit_records(audit)
    assert len(recs) == 1
    r = recs[0]
    assert r["strategy"] == "grid" and r["param"] == "leverage"
    assert r["value"] == 2.0 and r["result"] == "applied"
    assert r["source"] == "agi" and r["request_id"] == "req-1"
    assert r["baseline"]["value"] == 1.0


# ---------- 跨重启回放 ----------

@pytest.mark.asyncio
async def test_replay_restores_cooldown_and_baseline(tmp_path):
    audit = str(tmp_path / "audit.jsonl")
    mgr1 = _FakeManager({"strategies": {"grid": {"leverage": 1.0}}})
    gw1 = ParameterWriteGateway(mgr1, audit_path=audit, cooldown_seconds=300.0)
    await gw1.write("grid", "leverage", 2.0, source="t")

    mgr2 = _FakeManager({"strategies": {"grid": {"leverage": 2.0}}})
    gw2 = ParameterWriteGateway(mgr2, audit_path=audit, cooldown_seconds=300.0)
    assert gw2.has_baseline("grid", "leverage")
    r = await gw2.write("grid", "leverage", 3.0, source="t")
    assert r["status"] == "rejected" and r["reason"] == "cooldown"
