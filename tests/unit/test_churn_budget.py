"""换手预算（decision/churn_budget.py）单元测试。

覆盖三条关键口径：账本优先、账本不可用时退回内存计数（不能当成零换手放行）、
以及"只拦开仓、永不拦平仓"。
"""
import sqlite3
import time
from types import SimpleNamespace

import pytest

from decision.churn_budget import (
    PSEUDO_SOURCES,
    ChurnBudget,
    ChurnLimits,
    is_close_signal,
    make_churn_validator,
)
from decision.validator_factory import build_decision_validator


class _FakeDecision:
    def __init__(self, data, source="grid"):
        self.data = data
        self.source = source
        self.decision_type = SimpleNamespace(value="signal")


class _StubModel:
    """替代 RoundtripCostModel：只暴露 churn_budget 用到的两个接口。"""

    def __init__(self, counts=None, db_path="", fail=False):
        self.counts = counts or {}
        self.db_path = db_path
        self.fail = fail
        self.calls = []

    def round_trips(self, symbol="", strategy_name="*", hours=24.0, ttl_sec=60.0):
        self.calls.append((symbol, strategy_name, hours))
        if self.fail:
            return -1
        return int(self.counts.get((symbol, hours), 0))


def _limits(**kw):
    base = dict(enabled=True, daily_per_bucket=8, hourly_per_bucket=4,
                hourly_system=8, day_window_hours=24.0, hour_window_hours=1.0)
    base.update(kw)
    return ChurnLimits(**base)


def _budget(counts=None, limits=None, fail=False, db_path="", system=None):
    model = _StubModel(counts=counts or {}, db_path=db_path, fail=fail)
    system_counter = None
    if system is not None:
        system_counter = lambda _hours: -1 if fail else int(system)
    return (ChurnBudget(config={}, limits=limits or _limits(), model=model,
                        system_counter=system_counter), model)


# ── 平仓判定 ────────────────────────────────────────────────

@pytest.mark.parametrize("data", [
    {"signal_type": "close"},
    {"signal_type": "stop_loss"},
    {"signal_type": "take_profit"},
    {"signal_type": "liquidation"},
    {"signal_type": "exit"},
    {"direction": "close"},
    {"reduce_only": True, "signal_type": "grid_open"},
])
def test_close_signals_are_recognized(data):
    assert is_close_signal(data) is True


@pytest.mark.parametrize("data", [
    {"signal_type": "open", "direction": "buy"},
    {"signal_type": "grid_buy", "direction": "long"},
    {},
])
def test_open_signals_are_not_close(data):
    assert is_close_signal(data) is False


# ── 预算判定 ────────────────────────────────────────────────

def test_under_budget_allows():
    budget, _ = _budget(counts={("XRP-USDT-SWAP", 1.0): 1, ("XRP-USDT-SWAP", 24.0): 3}, system=2)
    verdict = budget.verdict("XRP-USDT-SWAP", "grid")
    assert verdict.allow is True
    assert (verdict.bucket_day, verdict.bucket_hour, verdict.system_hour) == (3, 1, 2)
    assert verdict.source == "ledger"


def test_hourly_bucket_breach_blocks_with_error_severity():
    budget, _ = _budget(counts={("XRP-USDT-SWAP", 1.0): 4, ("XRP-USDT-SWAP", 24.0): 4}, system=0)
    verdict = budget.verdict("XRP-USDT-SWAP", "grid")
    assert verdict.allow is False
    assert verdict.code == "CHURN_BUDGET_BUCKET_HOUR"
    assert "grid/XRP-USDT-SWAP" in verdict.message


def test_daily_bucket_breach_blocks():
    budget, _ = _budget(counts={("SUI-USDT-SWAP", 1.0): 1, ("SUI-USDT-SWAP", 24.0): 8}, system=1)
    verdict = budget.verdict("SUI-USDT-SWAP", "grid")
    assert verdict.allow is False
    assert verdict.code == "CHURN_BUDGET_BUCKET_DAY"


def test_system_breach_blocks():
    budget, _ = _budget(counts={("ARB-USDT-SWAP", 1.0): 1, ("ARB-USDT-SWAP", 24.0): 2}, system=8)
    verdict = budget.verdict("ARB-USDT-SWAP", "grid")
    assert verdict.allow is False
    assert verdict.code == "CHURN_BUDGET_SYSTEM_HOUR"
    assert PSEUDO_SOURCES[0] in verdict.message


def test_disabled_config_allows_everything():
    budget, _ = _budget(counts={("XRP-USDT-SWAP", 24.0): 999}, limits=_limits(enabled=False))
    verdict = budget.verdict("XRP-USDT-SWAP", "grid")
    assert verdict.allow is True
    assert verdict.source == "disabled"


def test_limits_from_config_reads_anti_harvest_block():
    cfg = {"anti_harvest": {"churn_budget": {"enabled": True, "daily_per_bucket": 3,
                                             "hourly_per_bucket": 2, "hourly_system": 5}}}
    limits = ChurnLimits.from_config(cfg)
    assert (limits.daily_per_bucket, limits.hourly_per_bucket, limits.hourly_system) == (3, 2, 5)
    assert ChurnLimits.from_config({}).daily_per_bucket == 8
    assert ChurnLimits.from_config({"anti_harvest": {"churn_budget": "junk"}}).hourly_system == 8


# ── 账本不可用 → 内存兜底，不能当成零换手 ──────────────────

def test_memory_fallback_when_ledger_unavailable():
    budget, model = _budget(counts={}, fail=True, limits=_limits(hourly_per_bucket=2))
    assert model.round_trips("X", "grid", hours=1.0) == -1
    for _ in range(3):
        budget.note_signal("X-USDT-SWAP", "grid")
    verdict = budget.verdict("X-USDT-SWAP", "grid")
    assert verdict.allow is False
    assert verdict.source == "memory"
    assert "in-memory fallback" in verdict.message


def test_memory_fallback_counts_system_window_too():
    budget, _ = _budget(fail=True, limits=_limits(hourly_per_bucket=99, hourly_system=2))
    for _ in range(3):
        budget.note_signal("A-USDT-SWAP", "grid")
    verdict = budget.verdict("B-USDT-SWAP", "grid")
    assert verdict.allow is False
    assert verdict.code == "CHURN_BUDGET_SYSTEM_HOUR"


# ── 系统级计数：排除对账写入的伪来源 ───────────────────────

def _make_db(path):
    conn = sqlite3.connect(str(path))
    conn.execute("""CREATE TABLE trade_records (id TEXT PRIMARY KEY, symbol TEXT,
                    strategy_name TEXT, status TEXT, close_time TEXT)""")
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    rows = [
        ("1", "XRP-USDT-SWAP", "grid", "closed", now),
        ("2", "XRP-USDT-SWAP", "grid", "closed", now),
        ("3", "XRP-USDT-SWAP", "bill_backfill", "closed", now),
        ("4", "XRP-USDT-SWAP", "sync", "closed", now),
        ("5", "SUI-USDT-SWAP", "grid", "open", now),
        ("6", "SUI-USDT-SWAP", "", "closed", now),
    ]
    conn.executemany("INSERT INTO trade_records VALUES (?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def test_system_count_excludes_pseudo_sources(tmp_path):
    db = tmp_path / "ledger.db"
    _make_db(db)
    budget, _ = _budget(db_path=str(db))
    assert budget._system_count(24.0) == 3  # 两条 grid + 一条空策略名；排除 backfill/sync/open


def test_system_count_unreadable_db_returns_minus_one(tmp_path):
    budget, _ = _budget(db_path=str(tmp_path / "missing.db"))
    assert budget._system_count(24.0) == -1
    assert budget.last_error


def test_system_count_cached_within_ttl(tmp_path):
    db = tmp_path / "ledger.db"
    _make_db(db)
    budget, _ = _budget(db_path=str(db))
    assert budget._system_count(24.0) == 3
    budget._cache[f"sys|24"] = (time.time(), 99)
    assert budget._system_count(24.0) == 99  # 命中缓存，未查库


# ── 注册进决策层的闭包行为 ────────────────────────────────

@pytest.mark.asyncio
async def test_validator_blocks_open_and_leaves_close_untouched():
    budget, model = _budget(counts={("XRP-USDT-SWAP", 1.0): 9}, system=0)
    validator = make_churn_validator({}, budget=budget)
    errors = await validator(_FakeDecision({"symbol": "XRP-USDT-SWAP", "direction": "buy",
                                            "signal_type": "open", "strategy_name": "grid"}))
    assert len(errors) == 1
    assert errors[0].severity == "error"          # 只有 error 才会真正拦单
    assert errors[0].code == "CHURN_BUDGET_BUCKET_HOUR"

    model.calls.clear()
    closed = await validator(_FakeDecision({"symbol": "XRP-USDT-SWAP", "direction": "sell",
                                            "signal_type": "stop_loss", "strategy_name": "grid"}))
    assert closed == []
    assert model.calls == []                      # 平仓信号完全不进预算判定


@pytest.mark.asyncio
async def test_validator_fail_open_on_internal_error():
    class _Boom:
        db_path = ""

        def round_trips(self, *a, **kw):
            raise RuntimeError("boom")

    budget = ChurnBudget(config={}, limits=_limits(), model=_Boom())
    validator = make_churn_validator({}, budget=budget)
    assert await validator(_FakeDecision({"symbol": "X-USDT-SWAP", "signal_type": "open"})) == []


@pytest.mark.asyncio
async def test_validator_ignores_signals_without_symbol():
    budget, model = _budget(counts={("", 1.0): 999})
    validator = make_churn_validator({}, budget=budget)
    assert await validator(_FakeDecision({"direction": "buy", "signal_type": "open"})) == []
    assert model.calls == []


def test_veto_logging_is_rate_limited():
    budget, _ = _budget(counts={("X-USDT-SWAP", 1.0): 9})
    verdict = budget.verdict("X-USDT-SWAP", "grid")
    assert budget.log_veto("X-USDT-SWAP", "grid", verdict) is None
    key = "grid|X-USDT-SWAP"
    assert key in budget._last_log
    first = budget._last_log[key]
    budget.log_veto("X-USDT-SWAP", "grid", verdict)
    assert budget._last_log[key] == first


# ── 装配工厂 ───────────────────────────────────────────────

def test_factory_registers_churn_gate_when_enabled():
    cfg = {"risk": {"max_position_size": 900}, "anti_harvest": {"churn_budget": {"enabled": True}}}
    validator = build_decision_validator(cfg, okx_client=None)
    assert validator._risk_limits["max_position_size"] == 900.0
    assert validator._risk_limits["max_leverage"] == 20        # 与原内联装配等价
    assert len(validator._validators) == 1
    assert validator._validators[0].__name__ == "churn_validator"  # add_validator 会读 __name__


def test_factory_skips_churn_gate_when_disabled():
    cfg = {"anti_harvest": {"churn_budget": {"enabled": False}}}
    validator = build_decision_validator(cfg, okx_client=None)
    assert validator._validators == []
