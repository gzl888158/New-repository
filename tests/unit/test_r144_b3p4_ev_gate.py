"""r144（B3-P4）成本前置期望门槛 — 红证先行单元测试。

覆盖矩阵（r134 §4 P4）：
  A. config.yaml 参数锚定：anti_harvest.ev_gate（target_mult 1.5 / reject_mult 0.5 /
     degrade_factor 0.5 / 14d 期望窗 / 20 样本）与 strategies.trend.chase_attenuation
     （0.6×K线阈值 / 1.0×ATR / ×0.5 衰减）
  B. 成本模型 p90 口径：CostSample.cost_rate_p90 = 已实现成本率 0.90 分位
  C. ev_gate_verdict 判定梯：ratio = 期望 / cost_p90 ≥1.5 pass；[0.5,1.5) degrade；
     <0.5 reject；无数据/先验/样本不足一律 pass（fail-open，不因没数据锁死策略）
  D. RoundtripCostModel.ev_verdict：走 14d 期望窗口 + p90 成本口径
  E. 决策校验器闭包：reject → error（EV_COST_GATE）；平仓豁免；异常 fail-open
  F. validator_factory：ev_gate.enabled 才注册（缺省不注册，向后兼容既有装配测试）
  G. TrendStrategy 追价分级：hard 保留铁则硬拦截；mild（0.6×K线阈值或 1.0×ATR）
     返回衰减档（原实现直接放行全仓）
  H. 策略层 EV 接线助手：拒绝/降档/关闭三态（临时库构造真实样本）
  I. exit_arbiter_audit：成本/毛利占比与 SL 族「从未先盈利」占比（ev-baseline/ev-verify）
"""
import importlib
import importlib.util
import os
import sqlite3
import time
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]


def _cfg_yaml():
    return yaml.safe_load((_ROOT / "config.yaml").read_text(encoding="utf-8"))


def _need(owner, name, hint):
    assert hasattr(owner, name), f"{hint} 未实现（B3-P4 红证）"
    return getattr(owner, name)


def _ev_gate_mod():
    try:
        return importlib.import_module("decision.ev_gate")
    except ModuleNotFoundError as exc:  # HEAD 上模块不存在 → 红证失败而非收集错误
        pytest.fail(f"decision/ev_gate.py 未实现（B3-P4 红证）：{exc}")


def _audit_mod():
    path = _ROOT / "scripts" / "ops" / "exit_arbiter_audit.py"
    spec = importlib.util.spec_from_file_location("exit_arbiter_audit_r144", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DDL = """
CREATE TABLE trade_records (
    id TEXT PRIMARY KEY,
    symbol TEXT, strategy_name TEXT, side TEXT,
    quantity REAL, price REAL, leverage INTEGER,
    pnl REAL, fees REAL, slippage_cost REAL, spread_cost REAL, funding_cost REAL,
    status TEXT, create_time TEXT, close_time TEXT
)
"""


def _ts(days_ago: float = 1.0) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - days_ago * 86400))


def _make_db(path, rows, ddl=DDL):
    conn = sqlite3.connect(str(path))
    conn.execute(ddl)
    conn.executemany(
        "INSERT INTO trade_records (id, symbol, strategy_name, side, quantity, price, leverage,"
        " pnl, fees, slippage_cost, spread_cost, funding_cost, status, create_time, close_time)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [tuple([f"row{i}"] + list(r[1:])) for i, r in enumerate(rows)],
    )
    conn.commit()
    conn.close()


def _rows(symbol="ETH-USDT-SWAP", strategy="trend", n=25, notional=100.0,
          fee=0.05, slip=0.05, pnl=0.0, days_ago=1.0):
    """n 笔已平仓往返：名义 notional、成本 fee+slip、毛 pnl。"""
    out = []
    for i in range(n):
        out.append((f"id{i}", symbol, strategy, "long", notional / 2000, 2000.0, 5,
                    pnl, fee, slip, 0.0, 0.0, "closed", _ts(days_ago + 0.01), _ts(days_ago)))
    return out


def _model(tmp_path, ev_block=None):
    from core.roundtrip_cost import RoundtripCostModel
    cfg = {"sqlite": {"db_path": str(tmp_path / "t.db")},
           "trading": {"taker_fee_rate": 0.0005},
           "anti_harvest": {}}
    if ev_block is not None:
        cfg["anti_harvest"]["ev_gate"] = ev_block
    return RoundtripCostModel(config=cfg, db_path=str(tmp_path / "t.db"))


def _sample(**kw):
    from core.roundtrip_cost import CostSample
    base = dict(symbol="ETH-USDT-SWAP", samples=30, cost_rate=0.0016,
                cost_rate_p75=0.0019, expectancy_rate=0.0040,
                avg_hold_min=45.0, strategy="trend",
                detail={"source": "realized"})
    base.update(kw)
    return CostSample(**base)


# ═══════════════════════════════════════════════════════════════
# A. config.yaml 参数锚定
# ═══════════════════════════════════════════════════════════════

class TestConfigPins:
    def test_ev_gate_pins(self):
        block = _cfg_yaml()["anti_harvest"]["ev_gate"]
        assert block["enabled"] is True, "P4：成本前置期望门槛随本批次启用（装载需签字）"
        assert block["target_mult"] == 1.5, "P4：期望 <1.5×成本 才降档/拒绝"
        assert block["reject_mult"] == 0.5, "P4：缺口深（<0.5×成本）直接拒绝开仓"
        assert block["degrade_factor"] == 0.5, "P4：降档仓位 ×0.5"
        assert block["window_days"] == 14, "P4：期望是状态量，用 14d 短窗"
        assert block["min_samples"] == 20, "P4：样本不足 fail-open"

    def test_trend_chase_attenuation_pins(self):
        att = _cfg_yaml()["strategies"]["trend"]["chase_attenuation"]
        assert att["enabled"] is True
        assert att["candle_ratio"] == 0.6, "K 线追单阈值的 60% 起衰减"
        assert att["atr_ratio"] == 1.0, "1.0×ATR 偏离起衰减（1.5×ATR 仍硬拦截）"
        assert att["factor"] == 0.5, "衰减档仓位 ×0.5"

    def test_cost_sample_has_p90_field(self):
        s = _sample()
        assert hasattr(s, "cost_rate_p90"), "CostSample 缺 cost_rate_p90（P4 p90 滑点口径）"
        assert s.cost_rate_p90 == 0.0  # 默认向后兼容


# ═══════════════════════════════════════════════════════════════
# B. p90 口径
# ═══════════════════════════════════════════════════════════════

def test_query_computes_cost_rate_p90(tmp_path):
    # 10 笔等成本 0.001；单笔尘埃单成本率极高 → p90 必须体现尾部而不绑架中位数
    rows = _rows(n=10, fee=0.05, slip=0.05)
    _make_db(tmp_path / "t.db", rows)
    m = _model(tmp_path)
    s = m.estimate("ETH-USDT-SWAP", "trend")
    assert s.realized
    assert hasattr(s, "cost_rate_p90"), "估计样本缺 cost_rate_p90（红证）"
    assert s.cost_rate_p90 >= s.cost_rate
    assert abs(s.cost_rate_p90 - 0.001) < 1e-9  # 等值序列分位不偏离


# ═══════════════════════════════════════════════════════════════
# C. ev_gate_verdict 判定梯
# ═══════════════════════════════════════════════════════════════

def _verdict_fn():
    from core import roundtrip_cost as rc
    return _need(rc, "ev_gate_verdict", "core.roundtrip_cost.ev_gate_verdict")


class TestEvLadder:
    def test_pass_when_edge_covers_1_5x_cost(self):
        v = _verdict_fn()(_sample(cost_rate_p90=0.0020, expectancy_rate=0.0040))
        assert v.action == "pass" and v.reason == "ok"
        assert v.ratio == pytest.approx(2.0)
        assert v.degrade_factor == 1.0
        assert v.cost_bps == pytest.approx(20.0) and v.edge_bps == pytest.approx(40.0)

    def test_degrade_between_0_5_and_1_5(self):
        v = _verdict_fn()(_sample(cost_rate_p90=0.0025, expectancy_rate=0.0025))
        assert v.action == "degrade"
        assert v.ratio == pytest.approx(1.0)
        assert v.degrade_factor == 0.5

    def test_reject_when_edge_below_half_cost(self):
        v = _verdict_fn()(_sample(cost_rate_p90=0.0030, expectancy_rate=0.0005))
        assert v.action == "reject"
        assert v.degrade_factor == 0.0
        # 负期望同样落入拒绝档
        v2 = _verdict_fn()(_sample(cost_rate_p90=0.0030, expectancy_rate=-0.0001))
        assert v2.action == "reject"

    def test_fail_open_without_realized_samples(self):
        fn = _verdict_fn()
        assert fn(None).action == "pass" and fn(None).reason == "no_data"
        prior = _sample(samples=2, detail={"source": "prior"}, expectancy_rate=0.0)
        assert fn(prior).action == "pass" and fn(prior).reason == "prior_data"
        thin = _sample(samples=3, expectancy_rate=-0.005)
        assert fn(thin).action == "pass" and fn(thin).reason == "insufficient_samples"


# ═══════════════════════════════════════════════════════════════
# D. RoundtripCostModel.ev_verdict 口径
# ═══════════════════════════════════════════════════════════════

def test_model_ev_verdict_uses_14d_window_and_p90(tmp_path):
    m = _model(tmp_path, ev_block={"window_days": 14, "min_samples": 20})
    ev_verdict = _need(type(m), "ev_verdict", "RoundtripCostModel.ev_verdict")
    calls = []

    def fake_estimate(symbol, strategy_name="*", window_days=None):
        calls.append((symbol, strategy_name, window_days))
        return _sample(cost_rate_p90=0.0020, expectancy_rate=0.0040)

    m.estimate = fake_estimate
    v = ev_verdict(m, "ETH-USDT-SWAP", "trend")
    assert calls and calls[0][2] == 14, "期望窗口必须走 14d（状态量）"
    assert v.action == "pass" and v.cost_bps == pytest.approx(20.0)

    calls.clear()
    m.estimate = lambda symbol, strategy_name="*", window_days=None: _sample(
        cost_rate_p90=0.0030, expectancy_rate=0.0002)
    v2 = ev_verdict(m, "ETH-USDT-SWAP", "trend")
    assert v2.action == "reject"


# ═══════════════════════════════════════════════════════════════
# E. 决策校验器闭包
# ═══════════════════════════════════════════════════════════════

class _Decision:
    def __init__(self, data, source=""):
        self.data = data
        self.source = source


def _validator(model):
    mod = _ev_gate_mod()
    return mod.make_ev_gate_validator({}, model=model)


def _run(coro):
    # 必须用 asyncio.run（自建并关闭事件循环）：chunk 内先跑的用例可能已关闭默认循环，
    # get_event_loop() 会抛 RuntimeError 且留下"never awaited"协程（chunk15 红→连带
    # r38 泄漏断言失败）。asyncio.run 与外部循环状态无关，避免跨用例顺序耦合。
    import asyncio
    return asyncio.run(coro)


def _stub_model(action):
    from core.roundtrip_cost import EvVerdict

    class _M:
        calls = []

        def ev_verdict(self, symbol, strategy_name="*"):
            self.calls.append((symbol, strategy_name))
            return EvVerdict(action=action, reason="stub", ratio=0.2, edge_bps=5.0,
                             cost_bps=25.0, samples=30, source="realized",
                             degrade_factor=0.0 if action == "reject" else 0.5)
    return _M()


def test_validator_rejects_with_error():
    v = _validator(_stub_model("reject"))
    errs = _run(v(_Decision({"symbol": "ETH-USDT-SWAP", "strategy_name": "trend",
                             "signal_type": "trend_entry"})))
    assert len(errs) == 1
    assert errs[0].severity == "error" and errs[0].code == "EV_COST_GATE"


def test_validator_close_signals_exempt():
    v = _validator(_stub_model("reject"))
    assert _run(v(_Decision({"symbol": "ETH-USDT-SWAP", "signal_type": "close_long"}))) == []


def test_validator_passes_and_degrades_silently():
    v = _validator(_stub_model("pass"))
    assert _run(v(_Decision({"symbol": "ETH-USDT-SWAP", "strategy_name": "grid"}))) == []
    v2 = _validator(_stub_model("degrade"))
    assert _run(v2(_Decision({"symbol": "ETH-USDT-SWAP", "strategy_name": "grid"}))) == []


def test_validator_fails_open_on_exception():
    class _Boom:
        def ev_verdict(self, *a, **k):
            raise RuntimeError("db locked")
    v = _validator(_Boom())
    assert _run(v(_Decision({"symbol": "ETH-USDT-SWAP", "strategy_name": "trend"}))) == []


# ═══════════════════════════════════════════════════════════════
# F. 装配工厂
# ═══════════════════════════════════════════════════════════════

def test_factory_registers_ev_gate_when_enabled(tmp_path):
    from decision.validator_factory import build_decision_validator
    cfg = {"anti_harvest": {"churn_budget": {"enabled": False},
                            "ev_gate": {"enabled": True}},
           "sqlite": {"db_path": str(tmp_path / "t.db")}}
    validator = build_decision_validator(cfg, okx_client=None)
    names = [f.__name__ for f in validator._validators]
    assert "ev_gate_validator" in names


def test_factory_unchanged_without_ev_block():
    from decision.validator_factory import build_decision_validator
    cfg = {"anti_harvest": {"churn_budget": {"enabled": True}}}
    validator = build_decision_validator(cfg, okx_client=None)
    assert [f.__name__ for f in validator._validators] == ["churn_validator"], \
        "缺省不得注册 ev 门（装载前零行为变化）"


# ═══════════════════════════════════════════════════════════════
# G. TrendStrategy 追价分级
# ═══════════════════════════════════════════════════════════════

def _klines(last_open: float, closes=None):
    """构造升序 1H K 线；[-1] 为最新。closes 缺省为 last_open 附近平盘。"""
    closes = closes or [last_open] * 20
    out = []
    for i, c in enumerate(closes):
        o = last_open if i == len(closes) - 1 else c
        out.append((str(1700000000000 + i * 3600000), str(o), str(max(o, c) * 1.001),
                    str(min(o, c) * 0.999), str(c)))
    return out


class _TrendStub:
    def __init__(self, att_enabled=True):
        att = {"enabled": att_enabled, "candle_ratio": 0.6, "atr_ratio": 1.0, "factor": 0.5}
        self.config = {"strategies": {"trend": {"chase_attenuation": att}}}


def _chase_level():
    from strategies.trend._positions import TrendPositionMixin
    fn = _need(TrendPositionMixin, "_detect_chase_level",
               "TrendPositionMixin._detect_chase_level")
    stub = _TrendStub()
    return lambda *a: fn(stub, *a)


def test_chase_hard_still_blocked():
    level, _ = _chase_level()("ETH-USDT-SWAP", "long", 103.5, 0.4, "tier1",
                              _klines(100.0))
    assert level == "hard", "单根+3.5% 仍须铁则拦截（不得被衰减档稀释）"


def test_chase_mild_candle_band():
    # +2.0%：≥0.6×3% 且 <3% → 衰减档（ATR 取大值隔离 K 线单因素）
    level, reason = _chase_level()("ETH-USDT-SWAP", "long", 102.0, 10.0, "tier1",
                                   _klines(100.0))
    assert level == "mild" and reason


def test_chase_mild_atr_band():
    closes = [100.0] * 20
    # anchor≈100，atr=1 → dev 1.2×ATR → mild；0.8×ATR → 不衰减
    level, _ = _chase_level()("ETH-USDT-SWAP", "long", 101.2, 1.0, "tier1", _klines(100.0, closes))
    assert level == "mild"
    level2, _ = _chase_level()("ETH-USDT-SWAP", "long", 100.8, 1.0, "tier1", _klines(100.8, closes))
    assert level2 == ""
    # 1.6×ATR → 硬拦截
    level3, _ = _chase_level()("ETH-USDT-SWAP", "long", 101.6, 1.0, "tier1", _klines(101.6, closes))
    assert level3 == "hard"


def test_chase_attenuation_disabled_reports_plain():
    from strategies.trend._positions import TrendPositionMixin
    fn = _need(TrendPositionMixin, "_detect_chase_level",
               "TrendPositionMixin._detect_chase_level")
    stub = _TrendStub(att_enabled=False)
    level, _ = fn(stub, "ETH-USDT-SWAP", "long", 102.0, 10.0, "tier1", _klines(100.0))
    assert level == "", "关闭衰减档时 mild 带还原为不拦截（hard 不受开关影响）"


# ═══════════════════════════════════════════════════════════════
# H. 策略层 EV 接线助手（真实临时库）
# ═══════════════════════════════════════════════════════════════

def _trend_gate_helper():
    from strategies.trend._entry import TrendEntryMixin
    fn = _need(TrendEntryMixin, "_entry_ev_gate", "TrendEntryMixin._entry_ev_gate")
    return fn


def test_trend_ev_gate_rejects_losing_bucket(tmp_path):
    _make_db(tmp_path / "t.db", _rows(n=25, fee=0.05, slip=0.05, pnl=0.02))
    stub = type("S", (), {})()
    stub.config = {"anti_harvest": {"ev_gate": {"enabled": True}},
                   "sqlite": {"db_path": str(tmp_path / "t.db")}}
    v = _trend_gate_helper()(stub, "ETH-USDT-SWAP", "trend")
    assert v is not None and v.action == "reject"


def test_trend_ev_gate_degrades_thin_margin(tmp_path):
    # 成本率 0.0007，净期望 0.0010 → ratio≈1.43 → 降档
    _make_db(tmp_path / "t.db", _rows(n=25, fee=0.05, slip=0.02, pnl=0.17))
    stub = type("S", (), {})()
    stub.config = {"anti_harvest": {"ev_gate": {"enabled": True}},
                   "sqlite": {"db_path": str(tmp_path / "t.db")}}
    v = _trend_gate_helper()(stub, "ETH-USDT-SWAP", "trend")
    assert v is not None and v.action == "degrade" and v.degrade_factor == 0.5


def test_trend_ev_gate_disabled_returns_none(tmp_path):
    stub = type("S", (), {})()
    stub.config = {"anti_harvest": {"ev_gate": {"enabled": False}}}
    assert _trend_gate_helper()(stub, "ETH-USDT-SWAP", "trend") is None


# ═══════════════════════════════════════════════════════════════
# I. 审计脚本：成本/毛利占比 + SL 从未先盈利占比
# ═══════════════════════════════════════════════════════════════

_EV_DDL = """
CREATE TABLE trades (
    id INTEGER PRIMARY KEY,
    symbol TEXT, exit_time TEXT, exit_reason TEXT,
    pnl_usdt REAL, mfe_usdt REAL,
    fees REAL, slippage_cost REAL, spread_cost REAL, funding_cost REAL
)
"""


def _ev_db(path):
    conn = sqlite3.connect(str(path))
    conn.execute(_EV_DDL)
    now = _ts(1.0)
    rows = [
        # (symbol, exit_time, reason, pnl, mfe, fees, slip, spread, funding)
        ("ETH-USDT-SWAP", now, "take_profit", 2.0, 3.0, 0.1, 0.1, 0.0, 0.0),
        ("ETH-USDT-SWAP", now, "stop_loss", -1.0, 0.0, 0.1, 0.1, 0.0, 0.0),
        ("SOL-USDT-SWAP", now, "stop_loss", -0.5, 0.2, 0.1, 0.0, 0.0, 0.0),
        ("SOL-USDT-SWAP", now, "profit_lock_trailing", 0.3, 0.9, 0.05, 0.05, 0.0, 0.0),
    ]
    conn.executemany(
        "INSERT INTO trades (symbol, exit_time, exit_reason, pnl_usdt, mfe_usdt,"
        " fees, slippage_cost, spread_cost, funding_cost) VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def test_ev_summary_counts_cost_share_and_never_profit(tmp_path):
    _ev_db(tmp_path / "t.db")
    mod = _audit_mod()
    ev_summary = _need(mod, "ev_summary", "exit_arbiter_audit.ev_summary")
    rows = mod.load_ev_rows(str(tmp_path / "t.db"), 30)
    assert rows is not None and len(rows) == 4
    s = ev_summary(rows)
    cost = 0.1 + 0.1 + 0.1 + 0.1 + 0.1 + 0.0 + 0.05 + 0.05  # = 0.6
    gross = (2.0 + 0.2) + (-1.0 + 0.2) + (-0.5 + 0.1) + (0.3 + 0.1)  # = 1.4
    assert s["cost_sum"] == pytest.approx(cost)
    assert s["gross_sum"] == pytest.approx(gross)
    assert s["cost_share"] == pytest.approx(cost / gross, abs=1e-4)
    assert s["sl_family"] == 2
    assert s["sl_never_profit"] == 1, "mfe=0 的 SL 记「从未先盈利」；mfe=0.2 不算"
    assert s["sl_never_profit_share"] == pytest.approx(0.5)


def test_ev_verify_rc_semantics():
    mod = _audit_mod()
    ev_verify_rc = _need(mod, "ev_verify_rc", "exit_arbiter_audit.ev_verify_rc")
    ok = {"cost_share": 0.25, "sl_never_profit_share": 0.3, "sl_family": 10}
    assert ev_verify_rc(ok, baseline=None) == 2, "基线缺失 fail-honest"
    assert ev_verify_rc(ok, baseline={"schema": "x"}) == 0
    assert ev_verify_rc(dict(ok, cost_share=0.31), baseline={"schema": "x"}) == 1
    assert ev_verify_rc(dict(ok, sl_never_profit_share=0.41), baseline={"schema": "x"}) == 1
    assert ev_verify_rc(dict(ok, cost_share=0.30), baseline={"schema": "x"}) == 0, "恰等达标通过"


def test_ev_cli_roundtrip(tmp_path):
    mod = _audit_mod()
    _need(mod, "EV_BASELINE_SCHEMA", "exit_arbiter_audit.EV_BASELINE_SCHEMA")
    _ev_db(tmp_path / "t.db")
    out = tmp_path / "ev_base.json"
    assert mod.main(["ev-baseline", "--db", str(tmp_path / "t.db"), "--out", str(out)]) == 0
    assert out.exists()
    import json
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["schema"] == "ev_gate_baseline.v1"
    assert payload["cost_share"] == pytest.approx(0.4286, abs=1e-3)
    # 合成库成本占比 0.43 > 目标 0.30 → 验收 rc=1（口径正确报坏）
    assert mod.main(["ev-verify", "--db", str(tmp_path / "t.db"),
                     "--baseline", str(out)]) == 1
    assert mod.main(["ev-verify", "--db", str(tmp_path / "t.db"),
                     "--baseline", str(tmp_path / "missing.json")]) == 2


# 注：30d live 账本口径（成本/毛利≈0.883、SL 从未先盈利≈0.80）由批验收通过
# `python scripts/ops/exit_arbiter_audit.py ev-baseline --days 30` CLI 复算——
# conftest state-guard 禁止测试会话直读 data/*.db（#211）。
