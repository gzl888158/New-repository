"""#486 改前红证：boot 权益不可信时 global_risk 不得做破坏性处置。

事件（2026-11-28 18:15:05–18:15:20，r107 装载窗内）：
  boot 权益预取超时 ⇒ 资金使用 config 的陈旧 `total_capital: 52.0`，
  而回撤峰值从磁盘恢复 184.54 ⇒ 假回撤 71.82% ⇒ TIER3 减仓 60% + 紧急全平，
  真实市价卖出 1.8 张 SUI-USDT-SWAP（18:15:20 filled）。真实回撤 1.74%。

修法方向＝**纯收紧**：AccountManager 标记权益是否已由真实同步确认（`equity_verified`），
global_risk 在未确认期间**跳过一切破坏性处置**并 CRITICAL 留痕——
数据不可信时「不动手」，而不是「乱动手」。阈值一个不动。
"""
from __future__ import annotations

import ast
import asyncio
import io
import os
import types

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


@pytest.fixture(autouse=True)
def _tmp_risk_journals(tmp_path, monkeypatch):
    """暂停台账落 tmp，不写实盘 data/pause_journal.jsonl。"""
    import risk.global_risk as _gr_mod
    monkeypatch.setattr(_gr_mod, "PAUSE_JOURNAL_PATH", str(tmp_path / "pause_journal.jsonl"))
    monkeypatch.setattr(_gr_mod, "RISK_CONTROL_JOURNAL_PATH", str(tmp_path / "risk_control_journal.jsonl"))


def _read(*parts):
    with io.open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


def _func(tree, name, cls=None):
    scope = tree.body
    if cls:
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == cls:
                scope = node.body
                break
        else:
            raise AssertionError(f"class {cls} not found")
    for node in scope:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found")


def _src(*parts):
    return _read(*parts)


# ── [1] AccountManager 的可信度标记 ─────────────────────────────

def test_486_account_manager_has_verified_flag_initially_false():
    """实例初始必须是 unverified：构造参数里的 total_capital 只是 config 种子，不是账户读数。"""
    from core.account_manager import AccountManager

    cfg = {"trading": {"total_capital": 52.0, "trading_capital_ratio": 0.8,
                       "max_total_leverage": 3}}
    mgr = AccountManager(cfg, okx_client=None, redis_cache=None)
    assert hasattr(mgr, "is_equity_verified"), "#486: 必须提供 is_equity_verified() 给风控判定"
    assert mgr.is_equity_verified() is False
    assert mgr.get_total_equity() == pytest.approx(52.0)


def test_486_update_total_capital_marks_verified():
    from core.account_manager import AccountManager

    mgr = AccountManager({"trading": {"total_capital": 52.0, "trading_capital_ratio": 0.8,
                                      "max_total_leverage": 3}}, okx_client=None, redis_cache=None)
    mgr.update_total_capital(181.48)
    assert mgr.is_equity_verified() is True
    assert mgr.get_total_equity() == pytest.approx(181.48)


def test_486_sync_marks_verified_where_real_equity_applied():
    """`_update_account_status` 里把真实权益写进 _total_capital 的那一处，必须同时置可信标记。"""
    tree = ast.parse(_read("core", "account_manager.py"))
    fn = _func(tree, "_update_account_status", cls="AccountManager")
    src = ast.get_source_segment(_read("core", "account_manager.py"), fn) or ""
    lines = [l.strip() for l in src.splitlines() if l.strip()]
    idx = [i for i, l in enumerate(lines) if "_total_capital = float(account.total_equity)" in l]
    assert idx, "改前基线：真实权益写入点应存在"
    window = " ".join(lines[idx[0]: idx[0] + 3])
    assert "_equity_verified = True" in window, (
        "#486: 真实权益落地的同一分支必须置 _equity_verified = True（否则风控永远以为未可信）"
    )


# ── [2] global_risk：未可信时零破坏性处置 ──────────────────────

class _FakeAccountManager:
    def __init__(self, equity, verified):
        self._equity = float(equity)
        self._verified = bool(verified)
        self.calls = 0

    def get_total_equity(self):
        self.calls += 1
        return self._equity

    def get_total_unrealized_pnl(self):
        return 0.0

    def is_equity_verified(self):
        return self._verified


def _make_risk(account_manager):
    """最小 GlobalRiskControl 壳：只装 _check_account_risk 走到处置分支所需的属性。"""
    from kernel.external_flow import PeriodBaselineReanchor
    from risk.global_risk import GlobalRiskControl

    obj = object.__new__(GlobalRiskControl)
    obj._external_flow_reanchor = PeriodBaselineReanchor(0.5)
    obj._account_manager = account_manager
    obj._equity_initialized = True
    obj._effective_peak = 184.54
    obj._peak_equity = 184.54
    obj._is_paused = False
    obj._pause_reason = None
    obj._foreign_unrealized_pnl = 0.0
    obj._current_equity = 184.54
    obj._initial_equity = 184.54
    obj._last_known_equity = 0.0
    obj._last_known_upl = 0.0
    obj._transfer_detect_threshold = 0.5
    obj._daily_start_equity = 184.54
    obj._hourly_start_equity = 184.54
    obj._weekly_start_equity = 184.54
    obj._daily_pnl = 0.0
    obj._hourly_pnl = 0.0
    obj._weekly_pnl = 0.0
    obj._tier1_threshold = 0.10
    obj._tier2_threshold = 0.15
    obj._tier3_threshold = 0.20
    obj._max_drawdown = 0.12
    obj._daily_max_loss = 0.10
    obj._hourly_max_loss = 0.05
    obj._weekly_max_loss = 0.20
    obj._tier_triggered = {1: False, 2: False, 3: False}
    obj._tier_last_recovered = {1: 0.0, 2: 0.0, 3: 0.0}
    obj._tier_cooldown_for = lambda scope: 0.0
    obj._tier_fault_scope = "symbol"
    obj._alert_manager = None
    obj.okx_client = None
    obj._consecutive_losses = 0
    obj._adaptive_params = {}
    obj._equity_init_retry_at = 0.0
    obj._manual_seen_request_ids = set
    obj._export_risk_status = lambda: None
    obj._roll_period_baselines = lambda equity, now, adjustment=0.0: None
    obj._reduce_calls = []
    obj._liquidate_calls = 0

    async def _reduce_all_positions(ratio, tag):
        obj._reduce_calls.append((ratio, tag))

    async def _force_liquidation():
        obj._liquidate_calls += 1

    async def _refresh_tier_fault_scope():
        return None

    obj._reduce_all_positions = _reduce_all_positions
    obj._force_liquidation = _force_liquidation
    return obj


def test_486_unverified_equity_does_not_reduce_or_liquidate():
    """核心判据：config 种子 52.00 vs 峰值 184.54 ⇒ 假回撤 71.8%，可信度未知时不许动手。"""
    am = _FakeAccountManager(equity=52.0, verified=False)
    risk = _make_risk(am)
    asyncio.run(risk._check_account_risk())
    assert risk._reduce_calls == [], f"未可信权益不得触发减仓，实测 {risk._reduce_calls}"
    assert risk._liquidate_calls == 0, "未可信权益不得触发紧急全平"
    assert risk._tier_triggered[3] is False


def test_486_unverified_equity_logs_critical(caplog=None):
    """必须留痕：沉默跳过＝下一次没人知道风控这段时间是瞎的。"""
    src = _read("risk", "global_risk.py")
    tree = ast.parse(src)
    fn = _func(tree, "_check_account_risk", cls="GlobalRiskControl")
    seg = ast.get_source_segment(src, fn) or ""
    assert "is_equity_verified" in seg, "#486: _check_account_risk 必须询问可信度"
    assert "#486" in seg, "改点须带 #486 标记，便于日后取证"
    assert "critical" in seg, "未可信跳过必须 CRITICAL 留痕"


def test_486_verified_equity_still_triggers_reduce():
    """边界钉子：可信权益 + 真实回撤 71.8% 时，原处置必须照旧（不许借 #486 关掉真保护）。"""
    am = _FakeAccountManager(equity=52.0, verified=True)
    risk = _make_risk(am)
    asyncio.run(risk._check_account_risk())
    assert risk._reduce_calls, "可信权益下的真实回撤仍必须减仓（60%）"
    assert risk._liquidate_calls >= 1 or risk._tier_triggered[3] is True


def test_486_thresholds_unchanged():
    """边界钉子：阈值一个字都不许动。"""
    src = _read("risk", "global_risk.py")
    assert "self._tier1_threshold" in src and "self._tier2_threshold" in src
    assert "max_drawdown" in src
    cfg = _read("config.yaml")
    assert "drawdown_tier1" in cfg or "tier1" in cfg


# ── [3] 资金使用站点：{} 回落必须显式留痕 ─────────────────────

def test_486_capital_config_fallback_has_marker():
    src = _read("orchestration", "scheduler", "_config_builder.py")
    assert "[BOOT-EQUITY-NO-ACCOUNT] capital_config" in src, (
        "#486: 资金使用站点 boot 权益取不到时，必须显式留痕（改前只有一句 using configured value）"
    )


def test_486_timeout_fallback_wording_is_honest():
    src = _read("orchestration", "scheduler", "_boot_equity.py")
    assert "using configured value" in src
    assert "unverified" in src or "不可信" in src or "陈旧" in src, (
        "#486: 回落 config 时须说明这是未经验证的陈旧值，不是账户读数"
    )
