# -*- coding: utf-8 -*-
"""fail-open 收口回归测试（项 4）：
- L5 网络断开熔断的持仓判断：价格流活性代理 → 真实持仓计数（provider），
  查询失败/None fail-closed 视为有持仓
- 组合总敞口：equity<=0 时 fail-closed 拒绝新增敞口（历史 no_equity_no_limit 恒放行）
- RiskGate facade 接线：L5 provider 已注入真实持仓计数
"""
import time

from core.risk_gate import EmergencyCircuitBreaker, RiskGate
from risk.portfolio_rebalancer import PortfolioRebalancer


# ============================================================
# L5 _has_active_positions：改查真实持仓
# ============================================================

def test_l5_no_provider_falls_back_to_price_proxy():
    cb = EmergencyCircuitBreaker({})
    assert cb._has_active_positions() is False          # 无价格数据 → False
    cb.update_price("BTC-USDT-SWAP", 100.0)
    assert cb._has_active_positions() is True           # 最近价格 → True（旧代理兼容）


def test_l5_provider_queries_real_positions():
    cb = EmergencyCircuitBreaker({})
    cb.set_position_count_provider(lambda: 2)
    assert cb._has_active_positions() is True           # 有真实持仓（无价格流也判 True）
    cb.set_position_count_provider(lambda: 0)
    cb.update_price("BTC-USDT-SWAP", 100.0)
    assert cb._has_active_positions() is False          # 真实无持仓（价格流活性不再误判）


def test_l5_provider_failure_is_fail_closed():
    cb = EmergencyCircuitBreaker({})
    cb.set_position_count_provider(lambda: None)        # 查询失败（None=未知）
    assert cb._has_active_positions() is True           # fail-closed 视为有持仓

    def _raise():
        raise RuntimeError("api down")
    cb.set_position_count_provider(_raise)
    assert cb._has_active_positions() is True           # 异常同样 fail-closed


def test_riskgate_facade_wires_position_provider():
    gate = RiskGate({})
    provider = gate._l5._position_count_provider
    assert provider is not None
    assert getattr(provider, "__self__", None) is gate  # 绑定到 facade 的真实持仓计数
    assert getattr(provider, "__func__", None) is RiskGate.get_active_position_count


# ============================================================
# 组合总敞口：equity<=0 拒绝
# ============================================================

def _rebalancer(max_pct: float = 2.0, gross: float = 0.0) -> PortfolioRebalancer:
    rb = object.__new__(PortfolioRebalancer)
    rb._max_total_exposure_pct = max_pct
    rb._current_gross_exposure = gross
    rb._total_equity = 0.0
    return rb


def test_exposure_zero_equity_rejects():
    rb = _rebalancer()
    result = rb.check_exposure_limit(10.0, equity=0.0)
    assert result["allowed"] is False
    assert result["reason"] == "no_equity_reject_open_blocked"


def test_exposure_default_equity_without_sync_rejects():
    rb = _rebalancer()                                   # _total_equity 未同步（0.0）
    result = rb.check_exposure_limit(10.0)               # 调用方未传 equity（历史调用方式）
    assert result["allowed"] is False                    # 不再恒放行


def test_exposure_within_limit_allows():
    rb = _rebalancer(max_pct=2.0)
    assert rb.check_exposure_limit(150.0, equity=100.0)["allowed"] is True


def test_exposure_over_limit_rejects():
    rb = _rebalancer(max_pct=2.0, gross=190.0)
    result = rb.check_exposure_limit(20.0, equity=100.0)
    assert result["allowed"] is False
    assert "exposure_limit_exceeded" in result["reason"]
