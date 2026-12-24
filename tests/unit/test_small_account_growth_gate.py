"""21U 小账户增长门禁：config 必须落在可生存的杠杆/风险/成本边界内。

依据（30 天只读账本，2026-12-11）：
  grid XRP +0.1253（13 笔，胜率 84.6%）／grid SUI +0.0679（7/7）／ema_trend ETH +0.0992；
  spot_grid SUI −0.0437、spot_grid ETH −0.0105、grid ARB −0.0165、scalping 费用主导。
成本：往返约 0.165%（taker 0.10% + 滑点/价差/资金费），故网格间距 <0.5% 不可行。

本门禁防的是"配置漂移"：任何把杠杆、单笔名义、日亏上限或负期望策略重新放开的改动，
都会在这里变红。
"""
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
EQUITY_USDT = 21.0

# 21U 阶段硬边界（与 docs/ops/_growth_plan_21u.md 预注册一致）
MAX_LEVERAGE = 2
# r186：用户授权新增「独立高杠杆短线通道」（strategies.<name>.independent_lane: true，
# 首版 mode: shadow）；仅该显式声明的通道允许越过 21U 阶段 2x 硬边界，且单列 20x 封顶、
# 通道并发 ≤1、保证金帽×杠杆 ≤ 单笔帽 0.40×权益 三重钉子。其余启用策略仍 2x。
INDEPENDENT_LANE_MAX_LEVERAGE = 20
INDEPENDENT_LANE_MAX_CONCURRENCY = 1
INDEPENDENT_LANE_MAX_ORDER_EQUITY_RATIO = 0.40
MAX_RISK_PER_TRADE = 0.01
MAX_DAILY_LOSS = 0.02
MAX_HOURLY_LOSS = 0.007
MAX_WEEKLY_LOSS = 0.05
MAX_DRAWDOWN = 0.10
MAX_CONCURRENT_POSITIONS = 2
MAX_ORDER_NOTIONAL = 6.0
# 下限沿用 r160 签字钉住的 5.0（与 6U 上限构成 5–6U 有效名义带，见
# tests/unit/test_r160_unified_allocation_fallback.py::test_config_yaml_risk_bounds_pinned）
MIN_ORDER_NOTIONAL = 5.0
MAX_ORDER_EQUITY_RATIO = 0.35
MIN_GRID_SPACING = 0.005
# 往返综合成本：SWAP taker 0.05%/边 + 价差/滑点/资金费 ≈ 0.165%
ROUND_TRIP_COST = 0.00165


def _cfg():
    with open(REPO / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _enabled(name, strat):
    enabled = strat.get("enabled")
    return name != "spot_martingale" and (enabled is True or enabled == "auto")


def test_trading_risk_bounds_fit_21u():
    tr = _cfg()["trading"]
    assert tr["total_capital"] <= 50, "种子本金必须对齐小账户，避免按旧本金放大仓位"
    assert tr["max_total_leverage"] <= MAX_LEVERAGE
    assert tr["risk_per_trade"] <= MAX_RISK_PER_TRADE
    assert tr["daily_max_loss"] <= MAX_DAILY_LOSS
    assert tr["hourly_max_loss"] <= MAX_HOURLY_LOSS
    assert tr["weekly_max_loss"] <= MAX_WEEKLY_LOSS
    assert tr["max_drawdown"] <= MAX_DRAWDOWN
    assert tr["max_concurrent_positions"] <= MAX_CONCURRENT_POSITIONS
    assert tr["min_notional_usd"] <= MIN_ORDER_NOTIONAL
    assert tr["trading_capital_ratio"] <= 0.85, "至少留 15% 现金，不把全部权益压进保证金"


def test_order_notional_is_micro_capped():
    aps = _cfg()["adaptive_position_sizing"]
    assert aps["max_order_usdt"] <= MAX_ORDER_NOTIONAL
    assert aps["max_order_usdt"] <= EQUITY_USDT * MAX_ORDER_EQUITY_RATIO
    assert aps["min_notional_usd"] <= MIN_ORDER_NOTIONAL


def test_enabled_strategies_respect_micro_size():
    for name, strat in (_cfg().get("strategies") or {}).items():
        if not isinstance(strat, dict) or not _enabled(name, strat):
            continue
        leverage = strat.get("leverage")
        if strat.get("independent_lane") is True:
            # r186 独立高杠杆短线通道：显式授权例外＋三重钉子（不改其它策略 2x 边界）
            assert leverage is None or leverage <= INDEPENDENT_LANE_MAX_LEVERAGE, f"{name} 通道杠杆超限"
            assert isinstance(strat.get("leverage"), int) and strat["leverage"] > MAX_LEVERAGE, \
                f"{name} 通道杠杆须明确声明（不得借道绕过 2x 边界）"
            max_conc = strat.get("max_concurrent_positions")
            assert max_conc is None or max_conc <= INDEPENDENT_LANE_MAX_CONCURRENCY, f"{name} 通道并发超限"
            margin_pct = float(strat.get("margin_pct") or 0.0)
            assert 0.0 < margin_pct * strat["leverage"] <= INDEPENDENT_LANE_MAX_ORDER_EQUITY_RATIO, \
                f"{name} 通道单笔名义（margin_pct×leverage）须 ≤ {INDEPENDENT_LANE_MAX_ORDER_EQUITY_RATIO}×权益"
        else:
            assert leverage is None or leverage <= MAX_LEVERAGE, f"{name} 杠杆超限"
        max_pos = strat.get("max_position_usdt")
        assert max_pos is None or max_pos <= MAX_ORDER_NOTIONAL, f"{name} 单仓名义超限"
        max_conc = strat.get("max_concurrent_positions")
        assert max_conc is None or max_conc <= MAX_CONCURRENT_POSITIONS, f"{name} 并发超限"


def test_negative_ev_strategies_stay_off():
    strategies = _cfg()["strategies"]
    assert not _enabled("spot_grid", strategies["spot_grid"]), "现货网格 30d 为负且费率最高"
    assert not _enabled("scalping", strategies["scalping"]), "剥头皮 0.2% 止损被 0.165% 成本吃光"


def test_grid_params_cover_cost():
    grid = _cfg()["strategies"]["grid"]
    assert grid["min_grid_spacing"] >= MIN_GRID_SPACING, "间距必须覆盖往返成本"
    assert grid["min_grid_spacing"] >= 3 * ROUND_TRIP_COST, "间距至少 3× 往返成本，否则单格净利被费用吃光"
    assert grid["max_daily_loss_usdt"] <= EQUITY_USDT * MAX_DAILY_LOSS
    # entry_post_only 保持 false：r142 起因强制 post_only 在行情穿越时被 OKX 拒单(51279)，
    # 产生 ghost_close 账本漂移（历史累计 40U），固定用 3× 成本间距覆盖费率差更安全。


def test_effective_leverage_from_tier_settings_capped():
    """策略层 leverage 只是声明值：_trend_base/_grid_order 实际取 tier leverage_max/default。"""
    currencies = _cfg()["currencies"]
    for tier in ("tier1_settings", "tier2_settings", "tier3_settings"):
        s = currencies[tier]
        assert s["leverage_max"] <= MAX_LEVERAGE, f"{tier} 有效杠杆上限超限"
        assert s["leverage_default"] <= MAX_LEVERAGE, f"{tier} 默认杠杆超限"
        assert 1 <= s["leverage_min"] <= s["leverage_default"] <= s["leverage_max"]


def test_focus_points_at_positive_ev_family():
    focus = _cfg()["focused_allocation"]
    # focus_strategy 许可集被 r84 闭环白名单 {auto, trend, spot_grid} 钉死，
    # 用 auto + priority 首位表达当前首选，而不是硬锁策略。
    # r242（2026-12-24）：实时 EV 门对 grid XRP/SUI/ARB 均 reject（14d 净期望为负），
    # 而 ema_trend BTC/ETH 7d/14d/30d 均正且 EV 门 pass；r241 已补 BTC/ETH 入候选池。
    # 旧顺序 grid 优先导致网格在只产信号、无成交时持续占据 auto 焦点，ema 信号被
    # strategy_not_focused 拦截（r241 启动后 16:43–16:53 共十余对）。故把当前正期望的
    # ema_trend 置首；grid 仍保留 enabled=auto/第二顺位，ema 无信号超窗后可自动轮换。
    assert focus["focus_strategy"] in ("auto", "grid")
    assert focus["strategy_priority"][:2] == ["ema_trend", "grid"], \
        "ema_trend 必须优先于当前 EV 门拒绝的 grid，且 grid 保留第二顺位"
    assert focus["focus_symbol"] in ("XRP", "SUI")
    assert focus.get("single_position") is True
