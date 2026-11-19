"""#167：看板风险面的波动率/VaR 对 130 USDT 账户不可能成立（不可证伪指标）。

实盘证据（当日面板 `get_risk_dashboard`）：
- `volatility_annual = 3086.07`（即年化波动率 308607%）
- `cvar_95_daily = 48310`——账户总权益约 130 USDT，即"95% 置信度下一天亏掉 372 倍本金"

根因（三条，都在 `dashboard/engine.py`）：
1. **口径错配**：风险面从 `get_equity_curve()` 的**下采样分钟级曲线**取相邻收益，
   却按日年化（`× √365`）；同文件的 `get_historical_performance()` 用"按日聚合＋剔除出入金"
   的正确序列 ⇒ 同一账户在同一看板上出现两个互相矛盾的波动率。
2. **只防 `prev > 0`，不防量级**：一条 stale/接近 0 的权益快照就能把相邻收益推到 1e6 量级，
   旧代码毫无阻拦地把它当"日收益"喂给 `stdev`。
3. **无上限的参数法 VaR/CVaR** + 无出处常数 `CVaR = 1.4 × VaR`。

三条判据：
1. 全看板只剩一条波动率口径：风险面与历史表现的 `volatility_annual` 必须逐位相等。
2. 物理上限：日 VaR/CVaR 不可能超过总权益（全平后权益为 0），触顶时 `var_capped` 明示。
3. 可证伪化：`volatility_basis` + `volatility_samples` 随指标一起送达；日线样本不足时
   波动率为 0，**不得**回落到分钟曲线去凑一个数字。

控制组（改前改后都绿）：`total_risk_score` 不消费波动率/VaR——本项是展示面缺陷（P2），
不在资金路径上；这条断言保证"修的是口径"而不是"顺手改了风险动作的触发条件"。
"""
import math
import statistics

import pytest

from core.dashboard_engine import AccountSnapshot, DashboardEngine

# 交易性日收益（干净序列）：出入金不含在内，日频量级——真实账户就是这个形状
R_IDEAL = [0.01, -0.02, 0.03, -0.01, 0.02, -0.03, 0.01, 0.005]

# 旧代码的数据源：下采样的分钟级曲线，夹着两条 stale 近零快照（实盘 308607% 的形状）
GARBAGE_POINTS = [{"e": 130.0}, {"e": 0.0001}, {"e": 129.9}, {"e": 0.0002},
                  {"e": 129.7}, {"e": 130.1}, {"e": 0.0001}]


def _daily_series(returns, start=100.0):
    """由收益率序列构造 (day, equity) 日线；返回的相邻收益即 returns。"""
    eq = start
    series = [("2026-11-01", eq)]
    for i, r in enumerate(returns):
        eq = eq * (1.0 + r)
        series.append((f"2026-11-{i + 2:02d}", eq))
    return series


def _legacy_minute_vol(points):
    """#167 旧实现的等价复刻（改动前 `get_risk_dashboard` 第 6 节），用于反证。"""
    if len(points) < 5:
        return 0.0
    rets = [(points[i]["e"] - points[i - 1]["e"]) / points[i - 1]["e"]
            for i in range(1, len(points)) if points[i - 1]["e"] > 0]
    if not rets:
        return 0.0
    return statistics.stdev(rets) * math.sqrt(365)


def _engine(tmp_path, monkeypatch, *, series, flow_days=frozenset(),
            equity=10000.0, points=GARBAGE_POINTS):
    eng = DashboardEngine({"dashboard": {"db_path": str(tmp_path / "dash_167.db")}})
    monkeypatch.setattr(eng, "_fetch_daily_series",
                        lambda days: {"equities": series, "flow_days": set(flow_days)})
    monkeypatch.setattr(eng, "get_account_snapshot",
                        lambda: AccountSnapshot(total_equity=equity, available_balance=equity,
                                                margin_utilization=0.1))
    monkeypatch.setattr(eng, "get_position_distribution",
                        lambda: {"summary": {"concentration_ratio": 0.3}})
    monkeypatch.setattr(eng, "_calc_liquidation_risk", lambda pos_dist: 0.0)
    monkeypatch.setattr(eng, "get_equity_curve", lambda days=30: {"points": list(points)})
    monkeypatch.setattr(eng, "_read_risk_baseline", lambda max_age_seconds=60.0: (0.0, 0.0))
    monkeypatch.setattr(eng, "_get_db", lambda: None)
    return eng


def _risk(eng):
    return eng.get_risk_dashboard(force_refresh=True)["risk_metrics"]


# ---------------------------------------------------------------- 口径唯一性

def test_risk_volatility_derives_from_daily_series_not_minute_curve(tmp_path, monkeypatch):
    """风险面波动率＝日线 stdev×√365；分钟曲线的荒谬值不得进入。"""
    eng = _engine(tmp_path, monkeypatch, series=_daily_series(R_IDEAL))
    got = _risk(eng)
    expected = statistics.stdev(R_IDEAL) * math.sqrt(365)

    # 面板侧数值按 4 位小数送达，容差取舍入误差上界
    assert abs(got["volatility_annual"] - expected) < 1e-4, (got["volatility_annual"], expected)
    # 反证：同一份输入下，旧口径算出来的是什么量级
    legacy = _legacy_minute_vol(GARBAGE_POINTS)
    assert legacy > 1e4, f"旧口径本应荒谬到 1e4 以上，实际 {legacy}"
    assert got["volatility_annual"] < 5.0, f"新值仍在荒谬量级: {got['volatility_annual']}"


def test_risk_and_historical_performance_agree_on_one_volatility(tmp_path, monkeypatch):
    """同一账户在同一看板上不得出现两个波动率（#167 的原始症状）。"""
    eng = _engine(tmp_path, monkeypatch, series=_daily_series(R_IDEAL))
    risk_vol = _risk(eng)["volatility_annual"]
    hist_vol = eng.get_historical_performance(days=30, force_refresh=True)["volatility_annual"]
    assert risk_vol == pytest.approx(hist_vol, abs=1e-6), (risk_vol, hist_vol)


# ---------------------------------------------------------------- 物理上限

def test_var_cvar_capped_at_total_equity(tmp_path, monkeypatch):
    """日线本身剧烈到 VaR 超本金时，必须截断在权益并明示 var_capped。"""
    equity = 10000.0
    eng = _engine(tmp_path, monkeypatch, series=_daily_series([1.0, -0.5] * 3), equity=equity)
    got = _risk(eng)
    uncapped = equity * got["volatility_annual"] * 1.645 / math.sqrt(365)

    assert uncapped > equity, f"该夹具本应让 VaR 越过本金，实际 {uncapped}"
    assert got["var_95_daily"] <= equity
    assert got["var_99_daily"] <= equity
    assert got["cvar_95_daily"] <= equity
    assert got["var_capped"] is True


def test_cvar_uses_normal_tail_constant_not_magic_14(tmp_path, monkeypatch):
    """未触顶时 CVaR/VaR 应等于正态尾部落差 1.254，而不是无出处的 1.4。"""
    eng = _engine(tmp_path, monkeypatch, series=_daily_series(R_IDEAL))
    got = _risk(eng)
    assert got["var_capped"] is False
    ratio = got["cvar_95_daily"] / got["var_95_daily"]
    assert ratio == pytest.approx(1.254, abs=1e-3), ratio


# ---------------------------------------------------------------- 可证伪化

def test_basis_and_samples_ship_with_the_metric(tmp_path, monkeypatch):
    """数字必须自带口径与样本数，否则面板再次不可反驳。"""
    eng = _engine(tmp_path, monkeypatch, series=_daily_series(R_IDEAL))
    got = _risk(eng)
    assert got["volatility_basis"] == "flow_adjusted_daily_close"
    assert got["volatility_samples"] == len(R_IDEAL)
    assert got["volatility_daily"] == pytest.approx(statistics.stdev(R_IDEAL), abs=1e-6)


def test_insufficient_daily_samples_yield_zero_not_garbage(tmp_path, monkeypatch):
    """日线只有 4 个样本时波动率必须为 0，不得回落到分钟曲线凑数。"""
    eng = _engine(tmp_path, monkeypatch, series=_daily_series([0.01, -0.02, 0.03, -0.01]))
    got = _risk(eng)
    assert got["volatility_samples"] == 4
    assert got["volatility_annual"] == 0.0
    assert got["var_95_daily"] == 0.0
    assert got["cvar_95_daily"] == 0.0


# ---------------------------------------------------------------- 序列构造

@pytest.mark.parametrize("flow_days,expect_len", [
    (frozenset(), 5),
    (frozenset({"2026-11-05"}), 4),
    (frozenset({"2026-11-02", "2026-11-05"}), 3),
])
def test_helper_drops_whole_flow_day_return(flow_days, expect_len):
    """出入金日整条收益丢弃（入金不是交易收益），与最大回撤同口径。"""
    series = _daily_series([0.02, -0.01, 0.03, 5.0, -0.2])
    got = DashboardEngine._flow_adjusted_daily_returns(series, flow_days)
    assert len(got) == expect_len
    if not flow_days:
        assert got == pytest.approx([0.02, -0.01, 0.03, 5.0, -0.2], abs=1e-12)
    else:
        assert 5.0 not in got, "出入金日的跳变被当成交易收益"


def test_helper_ignores_return_measured_off_nonpositive_prev():
    """prev<=0 的相邻对整条丢弃（旧实现只在这一步漏防量级）。"""
    series = [("2026-11-01", 100.0), ("2026-11-02", 0.0), ("2026-11-03", 130.0)]
    # 11-02 的收益 -1.0 合法（亏光本金是物理边界）；11-03 相对 0 权益的 +13000% 必须丢弃
    assert DashboardEngine._flow_adjusted_daily_returns(series, set()) == [-1.0]


# ---------------------------------------------------------------- 控制组

def test_risk_score_does_not_consume_volatility(tmp_path, monkeypatch):
    """控制（改前改后皆绿）：波动率只进展示面，不参与综合风险评分⇒本项不在资金路径。

    两条夹具的 `volatility_annual` 差异极大（改后），但 `total_risk_score` / `risk_level`
    必须逐位相同——这条断言在旧代码上同样成立，它的作用是把"我只是修了口径、没有顺手
    改动风险动作的触发条件"钉死，防止后续把波动率重新接进 `_calc_total_risk_score` 时
    无人察觉 #167 会从 P2 展示缺陷升级为资金路径变更。
    """
    calm = _risk(_engine(tmp_path, monkeypatch, series=_daily_series(R_IDEAL)))
    wild = _risk(_engine(tmp_path, monkeypatch, series=_daily_series([1.0, -0.5] * 3)))
    assert calm["total_risk_score"] == wild["total_risk_score"]
    assert calm["risk_level"] == wild["risk_level"]
