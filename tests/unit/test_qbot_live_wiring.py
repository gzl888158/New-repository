"""Qbot 实盘执行接线：签字门、硬上限、排他预检、订单归属与降险路径。

全部用假 OKX 客户端（无网络、无密钥）；只验证接线语义与 fail-closed：
- 签字件：缺失/未启用/过期/超 7 天/令牌不符/限额越界 → 一律拒绝；
- 预检：L0 启用、风控暂停、目标标的已有外仓/外挂单/条件单、权益不足 → 拒绝跑；
- 下单：clOrdId 必须 qbot 前缀；单笔名义/频率/日单量受硬上限约束；
- 撤单：只撤 qbot 前缀单，外部单一律不碰；
- 对账：外仓漂移可检出；全平只按自记仓位 reduceOnly；
- 试运行（dry-run）：绝不调用下单接口。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from qbot.feed import Instrument
from qbot.live_arm import ArmError, HARD_CAPS, load_arm, token_sha256
from qbot.live_exec import (LiveExecError, LiveExecutor, build_clordid,
                            is_qbot_order)
from qbot.live_runner import LiveRunner
from qbot.config import (FeedCfg, LatencyCfg, LivePolicy, PaperCfg, PaperPolicy,
                         QbotConfig, StrategyCfg, SupervisorCfg)

NOW = 1_800_000_000.0  # 2027-01-15 前后（相对签名窗口可调）
TOKEN = "qb-live-arm-token-0123456789abcdef"


def _iso(ts: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _arm_payload(**over) -> dict:
    base = {
        "enabled": True,
        "actor": "operator-test",
        "request_id": "live-exec-20270115-01",
        "at": _iso(NOW - 3600),
        "armed_until": _iso(NOW + 86400),
        "token_sha256": token_sha256(TOKEN),
        "limits": {
            "max_order_usdt": 25.0,
            "max_orders_per_min": 30,
            "max_orders_per_day": 2000,
            "max_daily_loss_pct": 0.015,
            "symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
            "td_mode": "cross",
            "lever": 3.0,
            "min_equity_usdt": 50.0,
        },
    }
    base.update(over)
    return base


def _write_arm(tmp_path: Path, payload: dict) -> Path:
    path = tmp_path / "live_arm.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _load(tmp_path: Path, payload: dict, env_token: str = TOKEN, now: float = NOW):
    return load_arm(_write_arm(tmp_path, payload),
                    env={"QBOT_LIVE_ARM_TOKEN": env_token}, now=now)


def _instrument(symbol: str = "BTC-USDT-SWAP") -> Instrument:
    return Instrument(symbol=symbol, ct_val=0.01, lot_sz=0.01, min_sz=0.01,
                      tick_sz=0.1, lever=100.0)


class FakeClient:
    def __init__(self, pos_mode: str = "net_mode"):
        self.pos_mode = pos_mode
        self.positions_list: list[dict] = []
        self.positions_seq: list[list[dict]] = []
        self.pending_list: list[dict] = []
        self.algo_list: list[dict] = []
        self.eq = 1000.0
        self.avail = 1000.0
        self.placed: list[dict] = []
        self.cancelled: list[dict] = []
        self.orders: dict[str, dict] = {}
        self.get_seq: list[dict] = []
        self.calls = 0

    def account_config(self):
        self.calls += 1
        return {"posMode": self.pos_mode, "acctLv": "2"}

    def positions(self):
        self.calls += 1
        if self.positions_seq:
            return self.positions_seq.pop(0)
        return self.positions_list

    def pending_orders(self):
        self.calls += 1
        return self.pending_list

    def algo_pending_orders(self):
        self.calls += 1
        return self.algo_list

    def usdt_balance(self):
        self.calls += 1
        return {"eq": self.eq, "avail": self.avail}

    def place_order(self, payload: dict):
        self.calls += 1
        self.placed.append(dict(payload))
        detail = {"clOrdId": payload["clOrdId"], "instId": payload["instId"],
                  "side": payload["side"], "ordType": payload["ordType"],
                  "state": "live", "accFillSz": "0", "avgPx": "",
                  "fee": "0", "feeCcy": "USDT"}
        self.orders[payload["clOrdId"]] = detail
        return {"ordId": f"OID{len(self.placed)}"}

    def cancel_order(self, inst_id: str, cl_ord_id: str | None = None,
                     ord_id: str | None = None):
        self.calls += 1
        self.cancelled.append({"instId": inst_id, "clOrdId": cl_ord_id})
        return {}

    def get_order(self, inst_id: str, cl_ord_id: str | None = None,
                  ord_id: str | None = None):
        self.calls += 1
        if self.get_seq:
            return self.get_seq.pop(0)
        return dict(self.orders.get(cl_ord_id or "", {}))


def _executor(tmp_path: Path, client: FakeClient, *, dry_run=False,
              payload=None, now: float = NOW) -> LiveExecutor:
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    (data_dir / "kill_switch_state.json").write_text(
        json.dumps({"enabled": False}), encoding="utf-8")
    (data_dir / "risk_status.json").write_text(
        json.dumps({"is_paused": False, "current_equity": 1000.0}),
        encoding="utf-8")
    arm = _load(tmp_path, payload or _arm_payload(), now=now)
    return LiveExecutor(client=client,
                        instruments={"BTC-USDT-SWAP": _instrument("BTC-USDT-SWAP"),
                                     "ETH-USDT-SWAP": _instrument("ETH-USDT-SWAP")},
                        caps=arm, data_dir=data_dir, dry_run=dry_run,
                        now_fn=lambda: now)


# ---- 签字件 ---------------------------------------------------------

def test_arm_valid_loads_limits(tmp_path):
    arm = _load(tmp_path, _arm_payload())
    assert arm.actor == "operator-test"
    assert arm.max_order_usdt == 25.0
    assert arm.td_mode == "cross"


@pytest.mark.parametrize("mutate,reason", [
    (lambda p: p.update(enabled=False), "not_enabled"),
    (lambda p: p.update(armed_until=_iso(NOW - 1)), "expired"),
    (lambda p: p.update(at=_iso(NOW - 20 * 86400),
                        armed_until=_iso(NOW + 86400)), "window_too_long"),
    (lambda p: p.update(token_sha256="0" * 64), "token_mismatch"),
    (lambda p: p.update(actor=""), "actor_missing"),
    (lambda p: p.update(request_id="x"), "request_id_invalid"),
    (lambda p: p["limits"].update(max_order_usdt=1000.0), "limit_exceeds_hard_cap"),
    (lambda p: p["limits"].update(symbols=["SOL-USDT-SWAP"]), "limit_exceeds_hard_cap"),
    (lambda p: p["limits"].update(max_orders_per_min=500), "limit_exceeds_hard_cap"),
    (lambda p: p["limits"].update(max_daily_loss_pct=0.5), "limit_exceeds_hard_cap"),
])
def test_arm_rejections(tmp_path, mutate, reason):
    payload = _arm_payload()
    mutate(payload)
    with pytest.raises(ArmError) as exc:
        _load(tmp_path, payload)
    assert reason in str(exc.value)


def test_arm_missing_file_and_env(tmp_path):
    with pytest.raises(ArmError):
        load_arm(tmp_path / "nope.json", env={"QBOT_LIVE_ARM_TOKEN": TOKEN}, now=NOW)
    with pytest.raises(ArmError) as exc:
        _load(tmp_path, _arm_payload(), env_token="")
    assert "token" in str(exc.value)


def test_hard_caps_values():
    assert HARD_CAPS.max_order_usdt <= 30.0
    assert HARD_CAPS.max_orders_per_min <= 30
    assert HARD_CAPS.max_daily_loss_pct <= 0.015
    assert HARD_CAPS.lever <= 3.0


# ---- clOrdId 归属 ---------------------------------------------------

def test_clordid_prefix_and_length():
    cid = build_clordid("20270115", 7)
    assert is_qbot_order(cid)
    assert len(cid) <= 32
    assert cid != build_clordid("20270115", 8)
    assert not is_qbot_order("okxqt-whatever")
    assert not is_qbot_order("")


# ---- 预检（排他与磁盘门禁） -----------------------------------------

def test_preflight_ok_on_flat_account(tmp_path):
    client = FakeClient()
    ex = _executor(tmp_path, client)
    observed = ex.preflight()
    assert observed["pos_mode"] == "net_mode"
    assert observed["foreign_positions"] == []


def test_preflight_refusals(tmp_path):
    # L0 启用
    client = FakeClient()
    ex = _executor(tmp_path, client)
    (tmp_path / "data" / "kill_switch_state.json").write_text(
        json.dumps({"enabled": True, "reason": "test"}), encoding="utf-8")
    with pytest.raises(LiveExecError) as exc:
        ex.preflight()
    assert "kill_switch_enabled" in str(exc.value)
    (tmp_path / "data" / "kill_switch_state.json").write_text(
        json.dumps({"enabled": False}), encoding="utf-8")

    # 风控暂停
    (tmp_path / "data" / "risk_status.json").write_text(
        json.dumps({"is_paused": True}), encoding="utf-8")
    with pytest.raises(LiveExecError) as exc:
        ex.preflight()
    assert "risk_paused" in str(exc.value)
    (tmp_path / "data" / "risk_status.json").write_text(
        json.dumps({"is_paused": False}), encoding="utf-8")

    # 目标标的有外仓
    client.positions_list = [{"instId": "BTC-USDT-SWAP", "pos": "0.5",
                              "mgnMode": "isolated"}]
    with pytest.raises(LiveExecError) as exc:
        ex.preflight()
    assert "foreign_position:BTC-USDT-SWAP" in str(exc.value)
    client.positions_list = []

    # 目标标的有外挂单（含外部 clOrdId）
    client.pending_list = [{"instId": "ETH-USDT-SWAP", "clOrdId": "okxqt123",
                            "ordId": "1"}]
    with pytest.raises(LiveExecError) as exc:
        ex.preflight()
    assert "foreign_pending:ETH-USDT-SWAP" in str(exc.value)
    client.pending_list = []

    # 目标标的有条件单（算法单）
    client.algo_list = [{"instId": "BTC-USDT-SWAP", "algoId": "99"}]
    with pytest.raises(LiveExecError) as exc:
        ex.preflight()
    assert "foreign_algo_pending:BTC-USDT-SWAP" in str(exc.value)
    client.algo_list = []

    # 权益不足
    client.eq = 10.0
    with pytest.raises(LiveExecError) as exc:
        ex.preflight()
    assert "insufficient_equity" in str(exc.value)


def test_preflight_foreign_orders_on_other_symbols_ok(tmp_path):
    client = FakeClient()
    client.pending_list = [{"instId": "SOL-USDT-SWAP", "clOrdId": "okxqt9",
                            "ordId": "2"}]
    ex = _executor(tmp_path, client)
    observed = ex.preflight()
    assert observed["account_pending_orders"] == 1


# ---- 下单与硬上限 ---------------------------------------------------

def test_place_market_payload_and_rate(tmp_path):
    client = FakeClient()
    ex = _executor(tmp_path, client)
    order = ex.place("BTC-USDT-SWAP", "buy", "market", qty_base=0.0005,
                     ref_px=50000.0, strategy="momentum", tag="entry")
    assert len(client.placed) == 1
    body = client.placed[0]
    assert body["instId"] == "BTC-USDT-SWAP"
    assert body["tdMode"] == "cross"
    assert body["ordType"] == "market"
    assert body["sz"] == "0.05"  # 0.0005 / ct_val 0.01 → 0.05 张（lot 0.01）
    assert is_qbot_order(body["clOrdId"])
    assert "reduceOnly" not in body
    assert order["cl_ord_id"] == body["clOrdId"]


def test_place_reduce_only_uses_posside_in_net_mode_never(tmp_path):
    client = FakeClient()
    ex = _executor(tmp_path, client)
    ex.place("BTC-USDT-SWAP", "sell", "market", qty_base=0.0005,
             ref_px=50000.0, strategy="qbot_exit", tag="exit", reduce_only=True)
    body = client.placed[0]
    assert body.get("reduceOnly") == "true"
    assert "posSide" not in body  # net_mode 禁传 posSide


def test_place_caps_enforced(tmp_path):
    client = FakeClient()
    ex = _executor(tmp_path, client)
    # 单笔名义超签字上限（25U）
    with pytest.raises(LiveExecError) as exc:
        ex.place("BTC-USDT-SWAP", "buy", "market", qty_base=0.001,
                 ref_px=50000.0, strategy="momentum", tag="entry")
    assert "order_notional_cap" in str(exc.value)
    # 非签字标的
    with pytest.raises(LiveExecError) as exc:
        ex.place("SOL-USDT-SWAP", "buy", "market", qty_base=0.01,
                 ref_px=100.0, strategy="momentum", tag="entry")
    assert "symbol_not_armed" in str(exc.value)


def test_place_rate_minute_cap(tmp_path):
    client = FakeClient()
    payload = _arm_payload()
    payload["limits"]["max_orders_per_min"] = 2
    ex = _executor(tmp_path, client, payload=payload)
    ex.place("BTC-USDT-SWAP", "buy", "limit", qty_base=0.0004, px=49900.0,
             ref_px=50000.0, strategy="maker", tag="quote", ttl_ticks=3)
    ex.place("BTC-USDT-SWAP", "buy", "limit", qty_base=0.0004, px=49800.0,
             ref_px=50000.0, strategy="maker", tag="quote", ttl_ticks=3)
    with pytest.raises(LiveExecError) as exc:
        ex.place("BTC-USDT-SWAP", "buy", "limit", qty_base=0.0004,
                 px=49700.0, ref_px=50000.0, strategy="maker", tag="quote",
                 ttl_ticks=3)
    assert "order_rate_min" in str(exc.value)


def test_place_limit_requires_px_and_lot(tmp_path):
    client = FakeClient()
    ex = _executor(tmp_path, client)
    with pytest.raises(LiveExecError):
        ex.place("BTC-USDT-SWAP", "buy", "limit", qty_base=0.0004, px=None,
                 ref_px=50000.0, strategy="maker", tag="quote", ttl_ticks=3)
    with pytest.raises(LiveExecError) as exc:
        ex.place("BTC-USDT-SWAP", "buy", "market", qty_base=0.000001,
                 ref_px=50000.0, strategy="m", tag="entry")
    assert "below_min" in str(exc.value)


def test_dry_run_never_calls_place(tmp_path):
    client = FakeClient()
    ex = _executor(tmp_path, client, dry_run=True)
    order = ex.place("BTC-USDT-SWAP", "buy", "market", qty_base=0.0005,
                     ref_px=50000.0, strategy="momentum", tag="entry")
    assert client.placed == []
    assert order["dry_run"] is True


# ---- 撤单归属与全平 -------------------------------------------------

def test_cancel_requires_qbot_prefix(tmp_path):
    client = FakeClient()
    ex = _executor(tmp_path, client)
    with pytest.raises(LiveExecError) as exc:
        ex.cancel("BTC-USDT-SWAP", "okxqt123")
    assert "not_qbot_order" in str(exc.value)
    assert client.cancelled == []


def test_cancel_all_only_qbot_orders(tmp_path):
    client = FakeClient()
    client.pending_list = [
        {"instId": "BTC-USDT-SWAP", "clOrdId": "qbotx1", "ordId": "1"},
        {"instId": "BTC-USDT-SWAP", "clOrdId": "okxqt9", "ordId": "2"},
        {"instId": "SOL-USDT-SWAP", "clOrdId": "", "ordId": "3"},
    ]
    ex = _executor(tmp_path, client)
    cancelled = ex.cancel_all_qbot()
    assert cancelled == ["qbotx1"]
    assert [c["clOrdId"] for c in client.cancelled] == ["qbotx1"]


def test_flatten_uses_tracked_qty_reduce_only(tmp_path):
    client = FakeClient()
    ex = _executor(tmp_path, client)
    orders = ex.flatten_tracked({"BTC-USDT-SWAP": 0.0005}, touch={})
    assert len(orders) == 1
    body = client.placed[0]
    assert body["side"] == "sell"
    assert body["reduceOnly"] == "true"
    assert body["ordType"] == "market"
    assert body["sz"] == "0.05"


def test_reconcile_detects_drift(tmp_path):
    client = FakeClient()
    ex = _executor(tmp_path, client)
    client.positions_list = [{"instId": "BTC-USDT-SWAP", "pos": "0.5"}]
    report = ex.reconcile({"BTC-USDT-SWAP": 0.0005})  # 0.5 张 = 0.005 base
    assert report["drift"] and report["drift"][0][0] == "BTC-USDT-SWAP"
    client.positions_list = [{"instId": "BTC-USDT-SWAP", "pos": "0.05"}]
    report = ex.reconcile({"BTC-USDT-SWAP": 0.0005})
    assert report["drift"] == []


# ---- 运行器：签字/漂移/停机路径 -------------------------------------

class StubFeed:
    def __init__(self):
        self.n = 0

    def load_instruments(self, symbols):
        return {s: _instrument(s) for s in symbols}

    def recent_rtts(self):
        return []

    def poll(self, symbols):
        from qbot.feed import Snapshot, Ticker
        self.n += 1
        snap = Snapshot(local_ts=NOW)
        for s in symbols:
            mid = 50000.0 + self.n
            snap.tickers[s] = Ticker(s, bid=mid - 0.5, ask=mid + 0.5, last=mid,
                                     bid_sz=10.0, ask_sz=10.0,
                                     ts_ms=int(NOW * 1000))
        return snap


def _runner_cfg(tmp_path: Path) -> QbotConfig:
    return QbotConfig(
        feed=FeedCfg(base_url="https://example.invalid", proxy=None,
                     timeout_s=5.0, symbols=("BTC-USDT-SWAP",)),
        paper=PaperCfg(poll_interval_s=1.0, initial_equity_usdt=1000.0,
                       taker_fee=0.0005, maker_fee=0.0002, min_notional_usdt=5.0,
                       maintenance_margin_rate=0.005,
                       state_dir=str(tmp_path / "runtime")),
        latency=LatencyCfg(mode="static", scale=1.0, fixed_overhead_ms=0.0,
                           floor_ms=0.0, max_ms=1000.0, fallback_ms=(1.0,)),
        strategies={"momentum": StrategyCfg("momentum", {"enabled": False}),
                    "meanrev": StrategyCfg("meanrev", {"enabled": False}),
                    "maker": StrategyCfg("maker", {"enabled": False})},
        supervisor=SupervisorCfg(
            check_interval_s=5.0, fail_closed=True,
            paper=PaperPolicy(daily_loss_pct=0.015, leverage_cap=3.0,
                              symbol_notional_cap_pct=0.35, max_orders_per_min=30,
                              max_orders_per_day=2000, min_free_margin_pct=0.20,
                              data_stale_after_s=15.0, max_future_s=5.0),
            live=LivePolicy(enabled=False, data_dir=str(tmp_path / "data"),
                            heartbeat_stale_after_s=90.0,
                            risk_status_stale_after_s=120.0, daily_loss_pct=0.015,
                            max_orders_per_min=30, max_orders_per_day=2000,
                            tz_offset_hours=8)),
        source=tmp_path / "cfg.yaml")


def test_runner_refuses_without_arm(tmp_path):
    client = FakeClient()
    cfg = _runner_cfg(tmp_path)
    with pytest.raises(ArmError):
        LiveRunner(cfg, client=client, arm_path=tmp_path / "live_arm.json",
                   feed=StubFeed(), dry_run=False, env={}, tag="t",
                   now_fn=lambda: NOW, sleep_fn=lambda s: None).prepare()


def test_runner_dry_run_reaches_heartbeat(tmp_path):
    client = FakeClient()
    cfg = _runner_cfg(tmp_path)
    arm = _write_arm(tmp_path, _arm_payload())
    runner = LiveRunner(cfg, client=client, arm_path=arm, feed=StubFeed(),
                        dry_run=True, env={"QBOT_LIVE_ARM_TOKEN": TOKEN},
                        tag="dry", now_fn=_Clock(), sleep_fn=lambda s: None)
    report = runner.run(max_ticks=3)
    assert report["halted"] is False
    assert report["dry_run"] is True
    assert client.placed == []


class _Clock:
    t = NOW

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += max(0.0, dt)


def test_runner_halts_when_kill_switch_fires(tmp_path):
    client = FakeClient()
    cfg = _runner_cfg(tmp_path)
    arm = _write_arm(tmp_path, _arm_payload())
    clock = _Clock()

    runner = LiveRunner(cfg, client=client, arm_path=arm, feed=StubFeed(),
                        dry_run=True, env={"QBOT_LIVE_ARM_TOKEN": TOKEN},
                        tag="ks", now_fn=clock, sleep_fn=clock.sleep)
    runner.prepare()
    # 第一 tick 后 L0 被外部置位
    (tmp_path / "data" / "kill_switch_state.json").write_text(
        json.dumps({"enabled": True, "reason": "test"}), encoding="utf-8")
    report = runner.run(max_ticks=5)
    assert report["halted"] is True
    assert any("kill_switch" in str(b) for b in report["breaches"])


# ---- armed 模式对账：成交入账先于对账，漂移需连续 2 tick ----

def _armed_ready(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "kill_switch_state.json").write_text(
        json.dumps({"enabled": False}), encoding="utf-8")
    (data / "risk_status.json").write_text(
        json.dumps({"is_paused": False, "current_equity": 1000.0}),
        encoding="utf-8")


def test_runner_drift_one_tick_lag_tolerated(tmp_path):
    """交易所刚成交而回报尚未入账时（单 tick 漂移）不得停机。"""
    client = FakeClient()
    cfg = _runner_cfg(tmp_path)
    _armed_ready(tmp_path)
    arm = _write_arm(tmp_path, _arm_payload())
    clock = _Clock()
    held = {"instId": "BTC-USDT-SWAP", "pos": "0.05"}
    client.positions_seq = [[], [held], []]  # preflight 平 → tick1 漂移 → tick2 平
    runner = LiveRunner(cfg, client=client, arm_path=arm, feed=StubFeed(),
                        dry_run=False, env={"QBOT_LIVE_ARM_TOKEN": TOKEN},
                        tag="driftok", now_fn=clock, sleep_fn=clock.sleep)
    report = runner.run(max_ticks=3)
    assert report["halted"] is False
    journal = (runner.run_dir / "journal.jsonl").read_text(encoding="utf-8")
    assert "drift_pending" in journal


def test_runner_fill_reporting_lag_one_tick_no_halt(tmp_path):
    """成交回报比仓位端点慢一个 tick：必须先轮询入账再对账，否则误判漂移停机。

    剧本：tick1 下市价买单；tick2 交易所仓位端点已显示持仓、get_order 仍报
    live/0；tick3 get_order 报告 filled/0.04 —— 旧顺序（先对账后轮询）会在
    tick3 把"交易所已成交、自记未入账"误判为连续 2 tick 漂移而停机。
    """
    from qbot.strategies import Intent

    class OneShotEntry:
        name = "oneshot"

        def __init__(self):
            self.done = False

        def on_tick(self, ctx):
            if self.done:
                return []
            self.done = True
            return [Intent(ctx.symbol, "buy", "market", 0.0004, None,
                           "oneshot", "entry")]

    client = FakeClient()
    cfg = _runner_cfg(tmp_path)
    _armed_ready(tmp_path)
    arm = _write_arm(tmp_path, _arm_payload())
    clock = _Clock()
    held = {"instId": "BTC-USDT-SWAP", "pos": "0.04"}
    client.positions_seq = [[], [], [held], [held]]   # preflight→tick1→tick2→tick3
    client.get_seq = [
        {"state": "live", "accFillSz": "0", "avgPx": "", "fee": "0"},
        {"state": "filled", "accFillSz": "0.04", "avgPx": "50001.0",
         "fee": "-0.01"},
    ]
    runner = LiveRunner(cfg, client=client, arm_path=arm, feed=StubFeed(),
                        dry_run=False, env={"QBOT_LIVE_ARM_TOKEN": TOKEN},
                        tag="filllag", now_fn=clock, sleep_fn=clock.sleep)
    runner.prepare()
    runner.strategies = [OneShotEntry()]
    report = runner.run(max_ticks=3)
    assert report["halted"] is False, report["breaches"]
    journal = (runner.run_dir / "journal.jsonl").read_text(encoding="utf-8")
    assert '"type": "fill"' in journal


def test_runner_drift_persistent_halts(tmp_path):
    """持续漂移（非回报延迟）在第 2 个 tick 停机并记录 position_drift。"""
    client = FakeClient()
    cfg = _runner_cfg(tmp_path)
    _armed_ready(tmp_path)
    arm = _write_arm(tmp_path, _arm_payload())
    clock = _Clock()
    held = {"instId": "BTC-USDT-SWAP", "pos": "0.05"}
    client.positions_seq = [[], [held], [held], [held], [held]]
    runner = LiveRunner(cfg, client=client, arm_path=arm, feed=StubFeed(),
                        dry_run=False, env={"QBOT_LIVE_ARM_TOKEN": TOKEN},
                        tag="driftbad", now_fn=clock, sleep_fn=clock.sleep)
    report = runner.run(max_ticks=5)
    assert report["halted"] is True
    assert any("position_drift" in str(b) for b in report["breaches"])
    assert runner.tick_index == 2
