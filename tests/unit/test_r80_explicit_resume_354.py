# -*- coding: utf-8 -*-
"""r80 ②（台账#354 修复面）：暂停的**所有权**与**解除资格**必须是显式的。

= 实盘成因（11-25，取证不是推测）=
* boot 11:23:24.240 之后 `risk_status.json` 一直是 `is_paused=true`，理由串
  `Equity baseline unavailable; trading remains paused` —— 也就是 11-24 17:57:35 那次
  运营者下令的暂停**已不由任何运营者态承接**（#286：boot 不恢复 `is_paused`）。
* r79 的判据只说了前半段：这条串同时是自动解除的钥匙（`start()` 与监控循环重试分支），
  账户一读通就静默恢复开仓。
* r80 复核时发现**更硬的后半段**：`start()` 里 `_initialize_equity()` 在
  `_monitor_loop()` 之前跑完，所以 boot 后引擎已经处于暂停态；而 `global_pause` 干预信号
  的旧谓词是「未暂停才生效」⇒ **运营者连接管自己命令的机会都没有**。这条不改，
  「重启后立即重申暂停」就是一次假干净。

= 本文件的判据 =
* 所有权五值与解除/接管回执都是封闭集，词表外即缺陷（r137/E2 起 risk_drawdown 独立成 owner）。
* 运营者 `global_pause` 必须能从引擎手里接管所有权；但不得覆盖别的保护性暂停
  （破产/回撤类），fail-closed 的方向不能反。
* `global_resume` 只在两种情况下生效：运营者自己按的（`[干预·`），或引擎自锁**且**权益
  基准此刻真的可用。基准还读不通就解除＝把风控算术交给空气（#352 同课）。
* 结构闸门：`start()` 与 `_monitor_loop()` 里**不得再出现** `_is_paused = False`，
  全文件解除点必须是一张有名有姓的封闭清单。
* 一把尺：引擎写侧、对齐判据、`risk_status.json` 三处的所有权结论必须同源同值。
"""
import asyncio
import json
import os
import re
import sys
from unittest.mock import MagicMock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from risk.global_risk import GlobalRiskControl  # noqa: E402
from utils.pause_ownership import (  # noqa: E402
    CLAIM_RECEIPTS,
    EQUITY_SELF_PAUSE_REASON,
    OPERATOR_CLAIM_PREFIX,
    OWNER_ENGINE_EQUITY,
    OWNER_ENGINE_OTHER,
    OWNER_ENGINE_RISK,
    OWNER_OPERATOR,
    OWNER_UNKNOWN,
    PAUSE_OWNERS,
    RESUME_RECEIPTS,
    classify_pause_claim,
    classify_resume,
    is_equity_self_lock,
    operator_claim,
    pause_owner,
)

RISK_SRC = os.path.join(ROOT, "risk", "global_risk.py")


@pytest.fixture(autouse=True)
def _sandbox_cwd(tmp_path, monkeypatch):
    """`./data/*.json` 全落 tmp：本模块会写 risk_status / 读干预信号，绝不碰实盘目录。"""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


def _cfg():
    return {
        "trading": {"max_drawdown": 0.25, "daily_max_loss": 0.03, "hourly_max_loss": 0.025,
                    "weekly_max_loss": 0.06, "max_consecutive_losses": 5, "total_capital": 44},
        "risk": {"margin_call_threshold": 0.8, "margin_warning_threshold": 0.6,
                 "position_loss_threshold": 0.5, "full_close_threshold": 0.8,
                 "circuit_breakers": {"btc_movement_threshold": 0.08, "btc_movement_window": 300,
                                       "liquidation_volume_threshold": 100, "liquidation_window": 300,
                                       "api_timeout": 30, "network_timeout": 30}},
        "sqlite": {"db_path": ":memory:"},
    }


def _risk(paused=False, reason=None, baseline_ready=False):
    r = GlobalRiskControl(_cfg(), MagicMock(), MagicMock())
    r._is_paused = paused
    r._pause_reason = reason
    r._equity_initialized = baseline_ready
    return r


def _signal(tmp_path, action, source="dashboard_web", reason="运营者下令"):
    with open(os.path.join(str(tmp_path), "data", "intervention_signal.json"), "w",
              encoding="utf-8") as f:
        json.dump({"action": action, "source": source, "reason": reason}, f)


def _drain(r, tmp_path):
    """消费一条干预信号；信号文件必须被吃掉（否则 5 s 循环会重复处理）。"""
    r._check_alert_intervention()
    return not os.path.exists(os.path.join(str(tmp_path), "data", "intervention_signal.json"))


# ---------------------------------------------------------------------------
# 谓词层：封闭集
# ---------------------------------------------------------------------------
def test_owner_vocabulary_is_closed_and_distinct():
    assert len(set(PAUSE_OWNERS)) == 5, PAUSE_OWNERS
    assert pause_owner(EQUITY_SELF_PAUSE_REASON, True) == OWNER_ENGINE_EQUITY
    assert pause_owner(f"{OPERATOR_CLAIM_PREFIX}dashboard_web] x", True) == OWNER_OPERATOR
    assert pause_owner("Account equity 0.0 <= 0 (bankruptcy protection)", True) == OWNER_ENGINE_OTHER
    # r137（E2）：风险类处置必须有专属 owner，不许再混在 other_reason 里读成「未知类保护」
    assert pause_owner("Max drawdown exceeded", True) == OWNER_ENGINE_RISK
    assert pause_owner(None, True) == OWNER_UNKNOWN
    # 未暂停时不许残留所有权结论：那会把「没在守的东西」读成「有人在守」
    assert pause_owner(EQUITY_SELF_PAUSE_REASON, False) == OWNER_UNKNOWN


def test_resume_and_claim_receipts_are_closed_sets():
    assert len(set(RESUME_RECEIPTS)) == 5, RESUME_RECEIPTS
    assert len(set(CLAIM_RECEIPTS)) == 4, CLAIM_RECEIPTS
    for receipt in (classify_resume(EQUITY_SELF_PAUSE_REASON, True, True),
                    classify_resume(EQUITY_SELF_PAUSE_REASON, True, False),
                    classify_resume("[干预·a] b", True, False),
                    classify_resume("破产保护", True, True),
                    classify_resume(None, False, True)):
        assert receipt in RESUME_RECEIPTS, receipt
    for receipt in (classify_pause_claim(None, False),
                    classify_pause_claim(EQUITY_SELF_PAUSE_REASON, True),
                    classify_pause_claim("[干预·a] b", True),
                    classify_pause_claim("破产保护", True)):
        assert receipt in CLAIM_RECEIPTS, receipt


def test_self_lock_prefix_does_not_swallow_bankruptcy_pause():
    """前缀匹配必须挡住「破产保护也被当成自锁」——那是反向削弱安全。"""
    assert is_equity_self_lock(EQUITY_SELF_PAUSE_REASON) is True
    assert is_equity_self_lock("Account equity 0.0 <= 0 (bankruptcy protection)") is False
    assert operator_claim("dashboard_web", "保持暂停").startswith(OPERATOR_CLAIM_PREFIX)


# ---------------------------------------------------------------------------
# 行为层：接管与解除
# ---------------------------------------------------------------------------
def test_operator_can_take_ownership_from_engine_self_lock(tmp_path):
    """#354 的后半段：boot 先自锁 ⇒ 运营者的 global_pause 旧谓词直接失效。必须能接管。"""
    r = _risk(paused=True, reason=EQUITY_SELF_PAUSE_REASON)
    _signal(tmp_path, "global_pause", reason="保持暂停（运营者下令）")
    assert _drain(r, tmp_path) is True
    assert r._is_paused is True
    assert r._pause_reason.startswith(OPERATOR_CLAIM_PREFIX), r._pause_reason
    assert pause_owner(r._pause_reason, True) == OWNER_OPERATOR
    # 接管之后，基准恢复不再能动它
    assert classify_resume(r._pause_reason, True, True) in RESUME_RECEIPTS


def test_engine_self_lock_is_not_auto_cleared_when_baseline_recovers(tmp_path):
    """改前红证的主用例：账户一读通就静默恢复开仓——这条现在必须保持暂停。"""
    r = _risk(paused=True, reason=EQUITY_SELF_PAUSE_REASON)
    _signal(tmp_path, "global_resume", reason="基准好了就自动跑吧")
    _drain(r, tmp_path)
    assert r._is_paused is True, "#354 未修：基准不可读时 resume 却把暂停解掉了"
    assert r._pause_reason == EQUITY_SELF_PAUSE_REASON

    # 基准真的可用之后，同一道命令才允许生效（显式，不是自动）
    r._equity_initialized = True
    _signal(tmp_path, "global_resume", reason="运营者明确下令恢复")
    assert _drain(r, tmp_path) is True
    assert r._is_paused is False
    assert r._pause_reason is None


def test_hard_pause_is_never_released_by_intervention_resume(tmp_path):
    """破产/回撤类暂停是硬暂停：既不接管、也不解除（方向必须是 fail-closed）。"""
    r = _risk(paused=True, reason="Account equity 0.0 <= 0 (bankruptcy protection)",
              baseline_ready=True)
    _signal(tmp_path, "global_pause", reason="接管")
    _drain(r, tmp_path)
    assert r._pause_reason == "Account equity 0.0 <= 0 (bankruptcy protection)"
    _signal(tmp_path, "global_resume", reason="解除")
    _drain(r, tmp_path)
    assert r._is_paused is True, "硬暂停被干预信号解掉了＝削弱安全"


def test_operator_claim_resume_still_works_without_baseline(tmp_path):
    """运营者自己按的暂停，运营者自己解——这条语义 r80 之前就有，改坏即回归。"""
    r = _risk(paused=True, reason=f"{OPERATOR_CLAIM_PREFIX}dashboard_web] 保持暂停")
    _signal(tmp_path, "global_resume", reason="运营者下令恢复")
    assert _drain(r, tmp_path) is True
    assert r._is_paused is False


def test_intervention_signal_is_consumed_not_left_on_disk(tmp_path):
    """消费后必须删除信号文件，否则 5 s 循环会把同一条命令重复执行。"""
    r = _risk(paused=True, reason=EQUITY_SELF_PAUSE_REASON)
    _signal(tmp_path, "global_pause", reason="接管")
    assert _drain(r, tmp_path) is True
    assert not os.path.exists(os.path.join(str(tmp_path), "data", "intervention_signal.json"))


# ---------------------------------------------------------------------------
# 落盘面：所有权与解除资格必须读得出来，不能靠运营者反推字符串
# ---------------------------------------------------------------------------
def test_risk_status_snapshot_names_owner_and_resume_receipt(tmp_path):
    r = _risk(paused=True, reason=EQUITY_SELF_PAUSE_REASON, baseline_ready=False)
    r._export_risk_status()
    with open(os.path.join(str(tmp_path), "data", "risk_status.json"), encoding="utf-8") as f:
        snap = json.load(f)
    assert snap["pause_owner"] == OWNER_ENGINE_EQUITY, sorted(snap)
    assert snap["resume_receipt_if_requested"] == "rejected:baseline_unavailable", snap
    r._equity_initialized = True
    r._export_risk_status()
    with open(os.path.join(str(tmp_path), "data", "risk_status.json"), encoding="utf-8") as f:
        snap2 = json.load(f)
    assert snap2["resume_receipt_if_requested"] == "applied:equity_self_lock", snap2


# ---------------------------------------------------------------------------
# 结构闸门：自动解除的两处必须消失，解除点必须是一张有名有姓的封闭清单
# ---------------------------------------------------------------------------
def _method_of(lines, idx):
    for j in range(idx, -1, -1):
        m = re.match(r"\s*(?:async )?def (\w+)", lines[j])
        if m:
            return m.group(1)
    return "<module>"


def test_no_auto_clear_left_in_start_or_monitor_loop():
    src = open(RISK_SRC, encoding="utf-8").read().splitlines()
    clear_sites = {i for i, l in enumerate(src) if l.strip() == "self._is_paused = False"}
    owners = {_method_of(src, i) for i in clear_sites}
    assert "start" not in owners and "_monitor_loop" not in owners, (
        f"#354 回来了：权益基准恢复处又能清暂停（行号 {sorted(i + 1 for i in clear_sites)}）")
    assert owners == {"__init__", "_check_manual_controls", "_check_alert_intervention",
                      "_release_loss_pause", "_check_circuit_breakers", "reset"}, owners
    # r84/#366 之前是 7：`_check_manual_controls` 的 `reset_peak` 分支在改基准时顺手清暂停。
    # 该分支被删 ⇒ 站点**减少**是收紧，不是漂移；若哪天又回到 7，说明「改基准＝解除限制」回来了。
    assert len(clear_sites) == 6, (
        f"解除点清单从 6 变成了 {len(clear_sites)}：新增的每一处都要写进本文件的封闭集")


def test_self_lock_string_has_exactly_two_write_sites_and_no_copy():
    src = open(RISK_SRC, encoding="utf-8").read().splitlines()
    literal = [i + 1 for i, l in enumerate(src)
               if "Equity baseline unavailable; trading remains paused" in l
               and "EQUITY_SELF_PAUSE_REASON" not in l]
    assert literal == [], f"引擎里又出现手抄的自锁串（行号 {literal}）⇒ 一把尺分叉"
    write_sites = [i + 1 for i, l in enumerate(src)
                   if l.strip() == "self._pause_reason = EQUITY_SELF_PAUSE_REASON"]
    assert len(write_sites) == 2, write_sites
    assert "from utils.pause_ownership import" in "\n".join(src), "引擎没有复用共享谓词模块"


def test_alignment_ruler_and_engine_share_the_same_prefix():
    """判据与引擎共用同一把尺：前缀必须是完整串的前缀，且判据不再有第二份字符串。"""
    from utils import account_alignment as aa
    from utils.pause_ownership import EQUITY_SELF_PAUSE_PREFIX
    assert aa.EQUITY_SELF_PAUSE_REASON == EQUITY_SELF_PAUSE_PREFIX
    assert EQUITY_SELF_PAUSE_REASON.startswith(EQUITY_SELF_PAUSE_PREFIX)
    assert is_equity_self_lock(EQUITY_SELF_PAUSE_REASON)


@pytest.mark.parametrize("reason,expected", [
    (EQUITY_SELF_PAUSE_REASON, OWNER_ENGINE_EQUITY),
    ("[干预·dashboard_web] 保持暂停", OWNER_OPERATOR),
    ("破产", OWNER_ENGINE_OTHER),
])
def test_alignment_pause_owner_uses_shared_predicate(tmp_path, reason, expected):
    import time as _time

    from utils.account_alignment import equity_baseline_state

    path = os.path.join(str(tmp_path), "snap_risk_status.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"is_paused": True, "pause_reason": reason, "current_equity": 29.4,
                   "peak_equity": 0, "effective_peak": 0, "available_balance": None,
                   "resume_receipt_if_requested": "rejected:baseline_unavailable"}, f)
    out = equity_baseline_state(now=_time.time(), paths={"risk_status": path})
    assert out["pause_owner"] == expected, out
    assert out["resume_receipt_if_requested"] == "rejected:baseline_unavailable"
