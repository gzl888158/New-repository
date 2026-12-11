"""r160：统一仓位器聚焦层零配额回退——非聚焦策略 5.55~6.00U 单点口径收口。

背景：focused_allocation 层对非聚焦策略返回 allocation=0.0，
`core/adaptive_position_sizer.py` 中 risk_fraction = kelly×乘数×allocation 恒 0
→ "below_min_notional: 0.0000 < 5.00" → fail-open 回策略内部 sizing，
单笔 2.9~3.2U 幸存信号全部死在执行器 5U 微单门。

本批变更（方案 A，用户签字）：
  ① `_risk_monitor._compute_unified_position_size`：解析层=focused_allocation 且
     allocation<=0 时回退 allocation=None（config trading.{strategy}_allocation）；
  ② config.yaml `adaptive_position_sizing`：min_risk_fraction 0.15→0.18、
     max_order_usdt 10.0→6.0（min_notional_usd 5.0 保持＝安全下限）。

验收：非聚焦/聚焦/组合层三路径的 allocation 传参正确；落单名义收敛 5.55~6.00U；
config 两键钉死防漂移。
"""
from __future__ import annotations

import pathlib
from types import SimpleNamespace

import pytest
import yaml

from core.adaptive_position_sizer import AdaptivePositionSizer
from orchestration.scheduler._risk_monitor import AllocationResolution, RiskMonitorMixin

REPO = pathlib.Path(__file__).resolve().parents[2]

BALANCE = 30.85
ETH_PRICE = 1449.52
SIGNAL = {
    "symbol": "ETH-USDT-SWAP",
    "strategy_name": "scalping",
    "price": ETH_PRICE,
    "direction": "long",
    "confidence": 0.6,
}


def _sizer_config() -> dict:
    """r160 生效口径的最小配置夹具（与 config.yaml 两键对齐）。"""
    return {
        "adaptive_position_sizing": {
            "force_order_chain": True,
            "default_risk_fraction": 0.15,
            "min_risk_fraction": 0.18,
            "max_risk_fraction": 0.3,
            "min_notional_usd": 5.0,
            "max_order_usdt": 6.0,
            "signal_strength_neutral": 0.5,
            "volatility_max": 0.05,
            "atr_sl_multiplier": 2.0,
            "use_equity_multiplier": True,
            "use_signal_factor": True,
            "use_volatility_factor": True,
        },
        "trading": {
            "total_capital": BALANCE,
            "risk_per_trade": 0.02,
            "max_position_ratio": 0.8,
            "default_leverage": 5,
            "max_leverage": 10,
            "scalping_allocation": 0.3,
            "grid_allocation": 0.2,
        },
        "currencies": {
            "tier1_symbols": ["BTC", "ETH"],
            "tier2_symbols": ["XRP", "ARB"],
            "tier3_symbols": ["SUI"],
            "tier1_settings": {"leverage_default": 5, "leverage_max": 5, "position_limit": 0.25},
            "tier2_settings": {"leverage_default": 5, "leverage_max": 5, "position_limit": 0.25},
            "tier3_settings": {"leverage_default": 5, "leverage_max": 5, "position_limit": 0.25},
        },
        "adaptive_kelly": {},
    }


class _SpySizer(AdaptivePositionSizer):
    """透传真实计算，仅记录 compute() 收到的 allocation 入参。"""

    def __init__(self, config):
        super().__init__(config)
        self.calls = []

    def compute(self, **kwargs):
        self.calls.append(kwargs.get("allocation"))
        return super().compute(**kwargs)


class _Host(RiskMonitorMixin):
    """最小宿主：仅装配 _compute_unified_position_size 所需的属性。"""


def _host(sizer: AdaptivePositionSizer, resolution: AllocationResolution) -> _Host:
    host = _Host.__new__(_Host)
    host.config = sizer.config
    host.account_manager = SimpleNamespace(get_total_equity=lambda: BALANCE)
    host.trade_journal = None
    host.profit_optimizer = None
    host.equity_monitor = None
    host.market_regime_engine = None
    host.adaptive_controller = None
    host.adaptive_position_sizer = sizer
    host.capital_adaptive_allocator = None
    host.resolve_dynamic_allocation = lambda strategy_name, symbol="": resolution
    return host


def _qty_and_notional(host: _Host):
    qty = host._compute_unified_position_size(dict(SIGNAL))
    assert qty is not None and qty > 0, "统一仓位器不应 fail-open（回 None）"
    return qty, qty * ETH_PRICE


def test_focused_zero_allocation_falls_back_to_config():
    """聚焦层对非聚焦策略给 0.0 → 回退 config 口径，名义落 5~6U。"""
    sizer = _SpySizer(_sizer_config())
    resolution = AllocationResolution(
        allocation=0.0, layer="focused_allocation", reason="focused_non_strategy"
    )
    host = _host(sizer, resolution)

    _qty, notional = _qty_and_notional(host)

    assert sizer.calls == [None], f"应回退 config 口径（None），实际传入 {sizer.calls}"
    # 地板 0.18 × 余额 30.85 = 5.553；上限 max_order_usdt 6.0
    assert notional == pytest.approx(BALANCE * 0.18, rel=1e-6)
    assert 5.0 <= notional <= 6.0


def test_focused_strategy_allocation_one_preserved():
    """聚焦策略（allocation=1.0）保持原值透传，不被回退改写。"""
    sizer = _SpySizer(_sizer_config())
    resolution = AllocationResolution(
        allocation=1.0, layer="focused_allocation", reason="focused_strategy"
    )
    host = _host(sizer, resolution)

    _qty, notional = _qty_and_notional(host)

    assert sizer.calls == [1.0]
    assert 5.0 <= notional <= 6.0


def test_portfolio_allocation_passed_through():
    """组合层（portfolio_allocator）动态占比原值透传不受影响。"""
    sizer = _SpySizer(_sizer_config())
    resolution = AllocationResolution(
        allocation=0.201, layer="portfolio_allocator", reason="portfolio_dynamic"
    )
    host = _host(sizer, resolution)

    _qty, notional = _qty_and_notional(host)

    assert sizer.calls == [0.201]
    assert 5.0 <= notional <= 6.0


def test_config_yaml_risk_bounds_pinned():
    """config.yaml 两键防漂移：min_risk_fraction=0.18、max_order_usdt=6.0。"""
    cfg = yaml.safe_load((REPO / "config.yaml").read_text(encoding="utf-8"))
    aps = cfg["adaptive_position_sizing"]
    assert aps["min_risk_fraction"] == pytest.approx(0.18)
    assert aps["max_order_usdt"] == pytest.approx(6.0)
    assert aps["min_notional_usd"] == pytest.approx(5.0)
    assert aps["default_risk_fraction"] == pytest.approx(0.15)
