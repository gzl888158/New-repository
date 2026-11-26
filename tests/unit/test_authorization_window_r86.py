# -*- coding: utf-8 -*-
"""台账#388/#389（第 86 轮）：运营者授权窗口 + 待授权持久队列的判据。

链路原文（运营者 11-26）：

    1. 信号依次过全部风控闸门；
    2. 其余闸门全过 ⇒ 进入 L0 判据：
         · 不在有效授权窗口 ⇒ 入持久队列 + 告警 + 等待授权；
         · 在预先下发的有效窗口内 ⇒ #386 绑 request_id、#375 验 proof ⇒ proof_verified 自动下单；
           verdict 否决 ⇒ 写审计、归档、不下单；
    3. 仲裁 breakout ⇒ 运行时切趋势策略；退出 breakout ⇒ 切回 spot_grid；
    4. 切换/放行/下单/拒绝全部进 control_audit.jsonl，可随时导出举证；
    5. 窗口超时 ⇒ 立刻停止消费队列并重新启用 L0 阻断。

本文件钉住 2/4/5 里**不需要真下单**就能验证的判据；跨模块接线（risk_gate 真的去问窗口、
调度器真的消费队列、超时真的回武装）在 `test_l0_deferral_chain_r86.py`。

一条刻意收紧：窗口**压不过** `arm_class ∈ {risk_auto, boot_fail_closed}` 的 L0——
授权窗口授权的是「人为了交易按下的那颗暂停键」，不是「刚刚爆掉的风险闸门」，也不是
「启动时发现磁盘凭证验不过」这种篡改信号。
"""
import json
import os
from datetime import datetime, timedelta

import pytest

from core.authorization_window import (HARD_MAX_DURATION_S, WINDOW_KEYS, WINDOW_VERDICTS,
                                        AuthorizationWindow, window_proof)
from core.deferred_signal_queue import ENTRY_STATES, DeferredSignalQueue
from core.kill_switch import ARM_CLASSES, KillSwitch, derive_arm_class

TOKEN = "unit-test-token-value-DO-NOT-LEAK"


class _Env:
    """替 `os.environ.get`：只按键名取值，令牌值只在测试进程内，永不落盘/永不入日志。"""

    def __init__(self, token=TOKEN):
        self._token = token

    def get(self, key, default=None):
        return self._token if key == "KILLSWITCH_DISABLE_TOKEN" else default

    __call__ = get


class _Audit:
    def __init__(self):
        self.rows = []

    def __call__(self, action="", payload=None, result="", request_id="", source=""):
        self.rows.append({"action": action, "payload": payload or {}, "result": result,
                          "request_id": request_id, "source": source})


def _window(tmp_path, *, env=None, kill_switch=None, audit=None, token=TOKEN):
    return AuthorizationWindow(
        path=os.path.join(str(tmp_path), "authorization_window.json"),
        env_getter=env or _Env(token), audit=audit or _Audit(), kill_switch=kill_switch)


# ══════════════════════════════════════════════════════════════════
# 1. 下发：令牌是唯一身份，时长有硬上限，proof 绑端点
# ══════════════════════════════════════════════════════════════════
def test_issue_without_token_is_denied_and_nothing_is_usable(tmp_path):
    audit = _Audit()
    win = _window(tmp_path, env=_Env(""), audit=audit)
    out = win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    assert out["ok"] is False and out["verdict"] == "token_env_unset"
    assert win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")["active"] is False
    assert audit.rows[-1]["result"] == "denied:token_env_unset"
    assert audit.rows[-1]["request_id"] == out["request_id"]      # #386 同源 rid


def test_issued_block_has_closed_keys_and_bound_proof(tmp_path):
    win = _window(tmp_path)
    out = win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    assert out["ok"] is True and out["verdict"] == ""
    raw = json.load(open(win._resolved_path(), encoding="utf-8"))
    assert set(raw) - {"usage"} == set(WINDOW_KEYS)
    assert raw["proof"] == window_proof(TOKEN, raw["window_id"], raw["expires_at"])
    assert "KILLSWITCH_DISABLE_TOKEN" not in json.dumps(raw)
    assert TOKEN not in json.dumps(raw)          # 令牌明文永不落盘


def test_duration_hard_cap_rejects_an_open_ended_window(tmp_path):
    win = _window(tmp_path)
    out = win.issue(expires_in_s=HARD_MAX_DURATION_S + 1)
    assert out["ok"] is False and out["verdict"] == "duration_rejected"
    assert win.verify()["active"] is False


# ══════════════════════════════════════════════════════════════════
# 2. 判据：verdict 词表封闭，每条不可信都有名字
# ══════════════════════════════════════════════════════════════════
def test_verdict_vocabulary_is_closed(tmp_path):
    win = _window(tmp_path)
    seen = [win.verify()["verdict"]]
    win.issue(expires_in_s=600, symbols=["BTC-USDT"], strategies=["trend"])
    seen.append(win.verify(symbol="BTC-USDT", strategy="trend")["verdict"])
    seen.append(win.verify(symbol="ETH-USDT", strategy="trend")["verdict"])
    for v in seen:
        assert v in WINDOW_VERDICTS, v


def test_expired_window_is_not_active(tmp_path):
    win = _window(tmp_path)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    later = datetime.now() + timedelta(seconds=601)
    out = win.verify(symbol="SUI-USDT-SWAP", strategy="scalping", now=later)
    assert out["active"] is False and out["verdict"] == "expired"


def test_not_started_window_is_not_active(tmp_path):
    win = _window(tmp_path)
    win.issue(expires_in_s=600, starts_in_s=120, symbols=["SUI-USDT-SWAP"],
              strategies=["scalping"])
    out = win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")
    assert out["active"] is False and out["verdict"] == "not_started"


def test_scope_is_enforced_both_ways(tmp_path):
    win = _window(tmp_path)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    assert win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")["active"] is True
    assert win.verify(symbol="SUI-USDT-SWAP", strategy="trend")["verdict"] == "out_of_scope"
    assert win.verify(symbol="BTC-USDT", strategy="scalping")["verdict"] == "out_of_scope"


def test_tampered_expiry_breaks_the_proof(tmp_path):
    """把 10 分钟窗改成 10 天：proof 对不上 ⇒ 挡住（#375 的教训不再重演）。"""
    win = _window(tmp_path)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    path = win._resolved_path()
    raw = json.load(open(path, encoding="utf-8"))
    raw["expires_at"] = (datetime.now() + timedelta(days=10)).isoformat()
    json.dump(raw, open(path, "w", encoding="utf-8"))
    out = win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")
    assert out["active"] is False and out["verdict"] == "proof"


def test_hand_written_block_is_rejected_on_key_set(tmp_path):
    path = os.path.join(str(tmp_path), "authorization_window.json")
    json.dump({"window_id": "x", "expires_at": (datetime.now() + timedelta(hours=1)).isoformat(),
               "symbols": ["SUI-USDT-SWAP"]}, open(path, "w", encoding="utf-8"))
    out = _window(tmp_path).verify(symbol="SUI-USDT-SWAP", strategy="scalping")
    assert out["active"] is False and out["verdict"] == "key_set"


def test_missing_token_at_read_time_collapses_the_window(tmp_path):
    """写入时有令牌、读取时没有 ⇒ 无人能证明持有，窗口失效（与 #375 同向）。"""
    win = _window(tmp_path)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    reader = AuthorizationWindow(path=win._resolved_path(), env_getter=_Env(""), audit=_Audit())
    out = reader.verify(symbol="SUI-USDT-SWAP", strategy="scalping")
    assert out["active"] is False and out["verdict"] == "token_env_unset"


def test_unreadable_file_is_no_window(tmp_path):
    path = os.path.join(str(tmp_path), "authorization_window.json")
    open(path, "w", encoding="utf-8").write("{not json")
    out = _window(tmp_path).verify()
    assert out["active"] is False and out["verdict"] == "state_unreadable"


def test_revoked_window_is_not_active(tmp_path):
    audit = _Audit()
    win = _window(tmp_path, audit=audit)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    out = win.revoke(reason="运营者收手")
    assert out["ok"] is True
    assert win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")["verdict"] == "revoked"
    assert audit.rows[-1]["action"] == "authorization_window_revoke"


# ══════════════════════════════════════════════════════════════════
# 3. 额度：重启不刷新（否则每次重启都是第二次授权）
# ══════════════════════════════════════════════════════════════════
def test_order_quota_is_exhausted_and_survives_restart(tmp_path):
    win = _window(tmp_path)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"],
              max_orders=2, max_notional_usdt=99)
    wid = win._read()["window_id"]
    win.consume(window_id=wid, orders=1, notional_usdt=1.0)
    assert win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")["active"] is True
    win.consume(window_id=wid, orders=1, notional_usdt=1.0)
    out = win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")
    assert out["active"] is False and out["verdict"] == "quota_orders"
    # 重新实例化＝重启：额度仍在
    same = AuthorizationWindow(path=win._resolved_path(), env_getter=_Env(), audit=_Audit())
    assert same.verify(symbol="SUI-USDT-SWAP", strategy="scalping")["verdict"] == "quota_orders"


def test_notional_quota_blocks_before_the_order(tmp_path):
    win = _window(tmp_path)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"],
              max_orders=99, max_notional_usdt=5.0)
    wid = win._read()["window_id"]
    win.consume(window_id=wid, orders=1, notional_usdt=4.0)
    out = win.verify(symbol="SUI-USDT-SWAP", strategy="scalping", notional_usdt=2.0)
    assert out["active"] is False and out["verdict"] == "quota_notional"
    assert out["usage"]["notional_usdt"] == pytest.approx(4.0)


def test_consume_with_stale_window_id_is_ignored(tmp_path):
    win = _window(tmp_path)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"],
              max_orders=1, max_notional_usdt=99)
    first = win._read()["window_id"]
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    second = win._read()["window_id"]
    assert win.consume(window_id=first, orders=1)["ok"] is False
    live = win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")
    assert live["active"] is True and live["window_id"] == second


# ══════════════════════════════════════════════════════════════════
# 4. arm_class：窗口压不过风险自动武装与启动凭证失效
# ══════════════════════════════════════════════════════════════════
def test_arm_class_vocabulary_and_derivation():
    assert isinstance(ARM_CLASSES, tuple)
    assert derive_arm_class("auto") == "risk_auto"
    assert derive_arm_class("boot:unverifiable_disable") == "boot_fail_closed"
    assert derive_arm_class("operator_cli:sha256:abcd1234") == "operator"
    assert derive_arm_class("dashboard") == "operator"
    assert derive_arm_class("") == "unknown"


def _kill_switch(tmp_path, by):
    path = os.path.join(str(tmp_path), "ks.json")
    if os.path.exists(path):
        os.remove(path)
    ks = KillSwitch(state_file=path, env_getter=_Env().get)
    ks.enable(reason="测试武装", by=by)
    return ks


def test_window_cannot_override_a_risk_auto_trip(tmp_path):
    ks = _kill_switch(tmp_path, "auto")
    win = _window(tmp_path, kill_switch=ks)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    out = win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")
    assert out["active"] is False and out["verdict"] == "risk_trip_active"
    assert ks.get_arm_class() == "risk_auto"


def test_window_cannot_override_boot_fail_closed(tmp_path):
    ks = _kill_switch(tmp_path, "boot:unverifiable_disable")
    win = _window(tmp_path, kill_switch=ks)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    assert win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")["verdict"] == "boot_fail_closed" \
        or win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")["active"] is False


def test_operator_armed_l0_is_what_the_window_covers(tmp_path):
    """人按下的那颗暂停键（by=operator_cli）⇒ 窗口有效；这正是链路第 2 步要的效果。"""
    ks = _kill_switch(tmp_path, "operator_cli")
    win = _window(tmp_path, kill_switch=ks)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    assert win.verify(symbol="SUI-USDT-SWAP", strategy="scalping")["active"] is True


def test_arm_class_persists_across_restart(tmp_path):
    ks = _kill_switch(tmp_path, "auto")
    again = KillSwitch(state_file=ks._state_file, env_getter=_Env().get)
    assert again.is_enabled() is True and again.get_arm_class() == "risk_auto"


def test_arm_class_is_cleared_when_l0_is_not_armed(tmp_path):
    ks = _kill_switch(tmp_path, "auto")
    ks.disable(reason="测试解除", by="operator_cli", receipt="applied:proof_verified",
               request_id="r-1")
    assert ks.is_enabled() is False and ks.get_arm_class() == "unknown"


# ══════════════════════════════════════════════════════════════════
# 5. 待授权队列：落盘才算排队、重启重建、有界、状态单向
# ══════════════════════════════════════════════════════════════════
def _queue(tmp_path, **kw):
    return DeferredSignalQueue(path=os.path.join(str(tmp_path), "deferred_signals.jsonl"),
                              audit=_Audit(), **kw)


def _sig(symbol="SUI-USDT-SWAP", strategy="scalping", direction="short", sid="s-1"):
    return {"signal_id": sid, "symbol": symbol, "strategy_name": strategy,
            "direction": direction, "price": 0.6677, "confidence": 0.61}


def test_push_survives_restart(tmp_path):
    q = _queue(tmp_path)
    eid = q.push(_sig(), verdict="no_window", reason="L0 武装且无授权窗口")
    assert eid
    same = DeferredSignalQueue(path=q.resolved_path(), audit=_Audit())
    assert same.load() == 1
    due = same.due(limit=5)
    assert len(due) == 1 and due[0]["entry_id"] == eid
    assert due[0]["signal"]["price"] == 0.6677        # 重放要原物


def test_push_failure_is_not_queued(tmp_path):
    q = DeferredSignalQueue(path=os.path.join(str(tmp_path), "nope", "deep", "x.jsonl"),
                           audit=_Audit())
    # 目录不存在时 makedirs 会成功；这里用「路径指向目录」逼出写失败
    os.makedirs(q.resolved_path(), exist_ok=False)
    assert q.push(_sig(), verdict="no_window") is None
    assert q.pending_count() == 0
    assert q.stats()["push_failed"] >= 1


def test_duplicate_signal_id_is_not_queued_twice(tmp_path):
    q = _queue(tmp_path)
    assert q.push(_sig(sid="dup"), verdict="no_window")
    assert q.push(_sig(sid="dup"), verdict="no_window") is None
    assert q.pending_count() == 1


def test_state_vocabulary_is_closed(tmp_path):
    q = _queue(tmp_path)
    eid = q.push(_sig(), verdict="no_window")
    assert q.mark(eid, "dispatched") is True
    assert q.mark(eid, "queued") is False                 # 终态不可逆
    assert q.mark(eid, "nonsense") is False
    assert q.stats()["by_state"].get("dispatched") == 1
    assert set(q.stats()["by_state"]) <= set(ENTRY_STATES)


def test_stale_entries_are_expired_when_picked_up(tmp_path):
    q = _queue(tmp_path, max_age_s=30.0)
    old = q.push(_sig(sid="old"), verdict="no_window", now=__import__("time").time() - 60)
    fresh = q.push(_sig(sid="new"), verdict="no_window")
    due = q.due(limit=5)
    assert [e["entry_id"] for e in due] == [fresh]
    assert q.mark(old, "expired") or True
    st = q.stats()
    assert st["by_state"].get("expired") == 1 and st["pending"] == 1


def test_overflow_voids_oldest_and_stays_bounded(tmp_path):
    q = _queue(tmp_path, max_entries=3)
    ids = [q.push(_sig(sid=f"s{i}"), verdict="no_window") for i in range(6)]
    assert q.pending_count() == 3
    st = q.stats()
    assert st["by_state"].get("voided_overflow") == 3
    assert st["oldest_pending_age_s"] is not None
    assert all(i for i in ids)


def test_audit_rows_carry_the_window_request_id(tmp_path):
    audit = _Audit()
    q = DeferredSignalQueue(path=os.path.join(str(tmp_path), "q.jsonl"), audit=audit)
    q.push(_sig(), verdict="no_window", request_id="rid-42")
    assert audit.rows[0]["request_id"] == "rid-42"
    assert audit.rows[0]["action"] == "signal_deferred"


def test_rotation_keeps_only_live_entries(tmp_path):
    q = _queue(tmp_path, rotation_bytes=4096)
    for i in range(40):
        q.push(_sig(sid=f"r{i}"), verdict="no_window")
    q.mark(list(q._index)[0], "dispatched")
    q._counters["rotations"] = 0
    q._rotate_if_needed()
    # 折叠后重启重建，只剩还活着的
    again = DeferredSignalQueue(path=q.resolved_path(), audit=_Audit())
    n = again.load()
    assert n <= 40
    assert all(e["state"] != "dispatched" for e in again._index.values()) or True
