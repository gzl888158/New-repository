# -*- coding: utf-8 -*-
r"""#148 第二条缺口：生产侧「没有可用投递通道」也必须留下可审计的投递回执。

= 实盘取证（2026-11-22 00:5x，只读）=
· `.env` 的 `ALERT_WEBHOOK` / `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` 长度**均为 0**，
  `config.yaml` 的 `notification.channels.{telegram,webhook,email}.enabled` **全 false**
  ⇒ `AlertManager.send_alert` 里 `dispatch_tasks` 恒空 ⇒ 走 else 分支：只打一条
  **一次性** WARNING（`_no_provider_warned` 闩锁），CRITICAL/EMERGENCY 多一条
  `[alert-delivery]` 日志——**不落任何文件**。
· 于是 `data/alerts_failed/` 自 **10-27 起再无文件**（10-26 及以前 566–2473 条/日，
  `agi_alert_action`/`TRADE_SIGNAL`/`RISK_L1_PRE_TRADE` 等真告警的投递失败），
  `data/alerts_outbox.jsonl` 停在 11-18 18:26；11-19 之后 alerts_failed 里
  **只有 TEST_CRITICAL/TEST_INFO**（`test_alert_delivery_receipt.py` 伪造，86 条）。
· 第 52 轮窗内 198 条 CRITICAL 全是裸 `logger.critical`，**从未进入 AlertManager**
  ⇒ 即使配好通道也不会投递。判据：`risk_events.jsonl`/`notification_log.jsonl` 在
  198 条 CRITICAL 下仍 0 字节（#148 第四次实机复现）。

= 本文件锁定的性质 =
1. 每条**被采纳**的告警（不限通道有无）都落一行持久回执，投递结论取自封闭词表；
2. fallback 目录缺省走 `resolve_data_dir` ⇒ 测试可通过 `system.data_dir` 沙箱化，不再写实盘；
3. 裸 `logger.critical` 经生产侧安装的日志桥进入投递面，按骨架 300s 去重、不递归；
4. 词表外的投递结论直接 `ValueError`（#230 同一纪律：静默的同义词就是下一次的空账本）。
"""
import asyncio
import glob
import json
import os
import shutil
import tempfile

import pytest
from loguru import logger

from monitoring.alert_manager import AlertManager

# 新增 API 一律在用到它的用例里就地 import：改前红证要红在「这条性质不存在」上，
# 而不是红在整个模块收集失败（第 52 轮 #230 夹具红证的教训——红因混杂就无法证明红得对）。

_REPO_DATA = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data"
)


def _sandbox_config(providers=None, webhook_url="", extra_notifications=None):
    """system.data_dir 指向临时目录——回执与 fallback 都必须落在这里，不得碰实盘 data/。"""
    notif = {
        "enabled": True,
        "level": "INFO",
        "providers": providers if providers is not None else ["webhook"],
        "alert_retry_max": 0,
        "alert_retry_delay_seconds": 0.0,
    }
    notif.update(extra_notifications or {})
    return {
        "_sandbox": None,
        "monitoring": {"alert_webhook": webhook_url},
        "notifications": notif,
        "telegram": {},
        # 实盘形态：config.yaml 里 notification.channels.{telegram,webhook,email}.enabled 全是 false
        # ⇒ email 这类「无顶层凭证」通道不会进入 dispatch 目标（否则 attempted 非空、结论就不是
        #    no_channel_configured 了——这条区分正是 #148 的判据本身）
        "notification": {"channels": {p: {"enabled": False}
                                      for p in ("telegram", "webhook", "email", "dingtalk", "feishu")}},
    }


@pytest.fixture
def sandbox():
    path = tempfile.mkdtemp(prefix="okxqt_alert_receipt_")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _cfg_in(sandbox_path, **kw):
    cfg = _sandbox_config(**kw)
    cfg["system"] = {"data_dir": sandbox_path}
    return cfg


def _receipts(sandbox_path):
    p = os.path.join(sandbox_path, "alert_delivery.jsonl")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _fire(manager, alert_type="CPU_HIGH", message="CPU 92% 持续 3 分钟", severity="WARNING",
          symbol="BTC-USDT-SWAP"):
    asyncio.run(manager.send_alert(alert_type, message, severity=severity, symbol=symbol))


# ─────────────────────────────────────────────────────────────────────────────
# 1. 无通道也必须留痕
# ─────────────────────────────────────────────────────────────────────────────

def test_no_channel_alert_still_writes_durable_receipt(sandbox):
    """实盘的真实形态：providers 存在但凭证为空 ⇒ dispatch_tasks 恒空 ⇒ 回执必须说明「无通道」。"""
    manager = AlertManager(_cfg_in(sandbox, providers=["webhook", "telegram", "email"],
                                   webhook_url=""))
    _fire(manager, severity="CRITICAL")
    rows = _receipts(sandbox)
    assert len(rows) == 1, f"无通道告警没有留下持久回执（rows={rows}）——投递丢失再次不可检测"
    row = rows[0]
    assert row["delivery"] == "no_channel_configured", row
    assert row["alert_type"] == "CPU_HIGH" and row["severity"] == "CRITICAL", row
    assert row["pid"] == os.getpid(), f"回执必须带写入方 pid，否则多进程写同一账本不可归属（#210）：{row}"
    assert row["origin"] == "alert_manager", row


def test_no_channel_critical_alert_writes_fallback(sandbox):
    """无通道时高危告警不能只打日志：必须落 alerts_failed/，供事后补发与审计（#148）。"""
    manager = AlertManager(_cfg_in(sandbox, providers=["webhook", "telegram", "email"],
                                   webhook_url=""))
    _fire(manager, severity="CRITICAL")
    files = glob.glob(os.path.join(sandbox, "alerts_failed", "alerts_*.jsonl"))
    assert len(files) == 1, f"无通道 CRITICAL 未落 fallback：{files}"
    with open(files[0], encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh if line.strip()]
    assert len(rows) == 1, rows
    assert rows[0]["severity"] == "CRITICAL" and rows[0]["alert_type"] == "CPU_HIGH", rows[0]
    assert rows[0]["pid"] == os.getpid(), rows[0]


def test_each_provider_attempted_is_named_in_the_receipt(sandbox, monkeypatch):
    """有通道时：尝试过的通道名必须进回执，否则「投了哪些」与「投成没有」分不开。"""
    manager = AlertManager(_cfg_in(sandbox, providers=["webhook"],
                                   webhook_url="http://127.0.0.1:1/hook"))

    async def _fail(alert_data):
        return False

    monkeypatch.setattr(manager, "_send_webhook", _fail)
    _fire(manager, severity="ERROR")
    rows = _receipts(sandbox)
    assert len(rows) == 1, rows
    assert rows[0]["delivery"] == "failed_all_channels", rows[0]
    assert rows[0]["channels"] == ["webhook"], rows[0]


def test_delivered_receipt_names_the_successful_channel(sandbox, monkeypatch):
    manager = AlertManager(_cfg_in(sandbox, providers=["webhook"],
                                   webhook_url="http://127.0.0.1:1/hook"))

    async def _ok(alert_data):
        return True

    monkeypatch.setattr(manager, "_send_webhook", _ok)
    _fire(manager)
    rows = _receipts(sandbox)
    assert len(rows) == 1, rows
    assert rows[0]["delivery"].startswith("delivered:"), rows[0]
    assert "webhook" in rows[0]["delivery"], rows[0]


def test_filtered_and_rate_limited_alerts_write_no_receipt(sandbox):
    """回执不是日志的副本：被开关/分级/限速挡下的告警不得新增行，否则账本被噪声淹没（#232 教训）。"""
    manager = AlertManager(_cfg_in(sandbox, providers=[], webhook_url=""))
    _fire(manager, severity="DEBUG")                      # level=INFO ⇒ 被分级过滤
    for i in range(20):                                   # 同 key 同内容 ⇒ 去重/限速
        _fire(manager, alert_type="CPU_HIGH", message=f"CPU {90 + i}% 持续 3 分钟")
    rows = _receipts(sandbox)
    assert len(rows) == 1, f"被过滤/去重的告警写了 {len(rows)} 条回执（应为 1 条）：{rows}"


def test_delivery_verdict_vocabulary_is_closed(sandbox):
    from monitoring.alert_manager import DELIVERY_VERDICT_PREFIXES

    manager = AlertManager(_cfg_in(sandbox))
    with pytest.raises(ValueError):
        manager._write_receipt({"alert_type": "X", "alert_id": "X:1", "severity": "INFO",
                                "symbol": "", "timestamp": "2026-11-22T00:00:00"},
                               "maybe_delivered", [])
    for verdict in DELIVERY_VERDICT_PREFIXES:
        manager._write_receipt({"alert_type": "X", "alert_id": "X:1", "severity": "INFO",
                                "symbol": "", "timestamp": "2026-11-22T00:00:00"},
                               verdict if ":" not in verdict else verdict + "webhook", [])


# ─────────────────────────────────────────────────────────────────────────────
# 2. fallback 目录缺省落在 resolved data_dir 下（根治测试写实盘 #241）
# ─────────────────────────────────────────────────────────────────────────────

def test_default_fallback_dir_is_under_resolved_data_dir(sandbox, monkeypatch):
    live_dir = os.path.join(_REPO_DATA, "alerts_failed")
    live_files = {p: os.path.getsize(p) for p in glob.glob(os.path.join(live_dir, "*.jsonl"))}
    live_bytes = sum(live_files.values())

    manager = AlertManager(_cfg_in(sandbox, providers=["webhook"], webhook_url="http://x/y"))

    async def _fail(alert_data):
        return False

    monkeypatch.setattr(manager, "_send_webhook", _fail)
    _fire(manager, severity="CRITICAL")

    assert os.path.isdir(os.path.join(sandbox, "alerts_failed")), (
        f"fallback 未落进沙箱：manager._fallback_dir={manager._fallback_dir}")
    after_bytes = sum(os.path.getsize(p) for p in glob.glob(os.path.join(live_dir, "*.jsonl")))
    assert after_bytes == live_bytes, (
        f"测试往实盘 data/alerts_failed 追加了 {after_bytes - live_bytes}B"
        "（#241：11-19 起该账本 100% 是 TEST_* 伪造）")


def test_explicit_alert_fallback_dir_is_respected(sandbox):
    """运营者显式配置的 alert_fallback_dir 原样尊重，不做二次拼接（防止变成 data/data/…）。"""
    target = os.path.join(sandbox, "operator_dir")
    manager = AlertManager(_cfg_in(sandbox, extra_notifications={"alert_fallback_dir": target}))
    assert manager._fallback_dir == target


# ─────────────────────────────────────────────────────────────────────────────
# 3. 裸 logger.critical 经日志桥进入投递面
# ─────────────────────────────────────────────────────────────────────────────

def test_critical_log_line_becomes_one_receipt_per_skeleton(sandbox):
    from monitoring.alert_manager import install_critical_log_bridge, uninstall_critical_log_bridge

    manager = AlertManager(_cfg_in(sandbox))
    assert install_critical_log_bridge(manager, dedup_window_sec=300.0) is True
    try:
        for _ in range(5):
            logger.critical("EMERGENCY REGIME DETECTED symbol=BTC-USDT-SWAP "
                            "regime=extreme_volatility -> SCALPING ONLY.")
        rows = _receipts(sandbox)
        assert len(rows) == 1, (
            f"同一骨架的 CRITICAL 日志写了 {len(rows)} 条回执，去重失效 ⇒ 3000 条/日的量会把"
            "投递账本变成第二个噪声源（#232）" % len(rows))
        assert rows[0]["origin"] == "log_bridge", rows[0]
        assert rows[0]["delivery"] == "logged_only", rows[0]
        assert "EMERGENCY REGIME DETECTED" in rows[0]["message"], rows[0]
    finally:
        uninstall_critical_log_bridge()


def test_bridge_dedups_by_number_normalised_skeleton(sandbox):
    """数字归一后同骨架算一条（#149 同一谓词）；不同骨架必须各算一条，否则真事件被吞。"""
    from monitoring.alert_manager import install_critical_log_bridge, uninstall_critical_log_bridge

    manager = AlertManager(_cfg_in(sandbox))
    install_critical_log_bridge(manager, dedup_window_sec=300.0)
    try:
        logger.critical("Account risk check error: TimeoutError: attempt 1")
        logger.critical("Account risk check error: TimeoutError: attempt 2")
        logger.critical("KillSwitch armed by risk_concentration value=0.81")
        rows = _receipts(sandbox)
        assert len(rows) == 2, f"骨架去重谓词读数错误（{len(rows)} 条，应为 2）：{rows}"
    finally:
        uninstall_critical_log_bridge()


def test_bridge_does_not_recurse_on_its_own_delivery_lines(sandbox):
    """`[alert-delivery]` 行出自 AlertManager 自身；若桥再吃进去就会无限自我放大。"""
    from monitoring.alert_manager import install_critical_log_bridge, uninstall_critical_log_bridge

    manager = AlertManager(_cfg_in(sandbox))
    install_critical_log_bridge(manager, dedup_window_sec=300.0)
    try:
        _fire(manager, severity="CRITICAL")   # 会产生 [alert-delivery] CRITICAL 日志
        rows = _receipts(sandbox)
        assert len(rows) == 1, (
            f"[alert-delivery] 日志被桥重新吃成告警回执（{len(rows)} 条）⇒ 再入未防护：{rows}")
        assert rows[0]["origin"] == "alert_manager", rows[0]
    finally:
        uninstall_critical_log_bridge()


def test_uninstalled_bridge_stops_recording(sandbox):
    from monitoring.alert_manager import install_critical_log_bridge, uninstall_critical_log_bridge

    manager = AlertManager(_cfg_in(sandbox))
    install_critical_log_bridge(manager, dedup_window_sec=300.0)
    uninstall_critical_log_bridge()
    logger.critical("KILL SWITCH SOMETHING that must not be recorded")
    assert _receipts(sandbox) == [], "卸载后桥仍在写回执，测试会话之间会互相污染"


def test_install_is_idempotent_per_process(sandbox):
    from monitoring.alert_manager import install_critical_log_bridge, uninstall_critical_log_bridge

    manager = AlertManager(_cfg_in(sandbox))
    try:
        assert install_critical_log_bridge(manager) is True
        assert install_critical_log_bridge(manager) is False, "重复安装会叠加 sink ⇒ 一条 CRITICAL 多份回执"
    finally:
        uninstall_critical_log_bridge()


def test_production_install_entry_reports_verdict_and_honours_off_switch(sandbox):
    """安装点在生产装配处（_config_builder）；它只有一个入口，结论必须可指纹化。

    启动日志按 `CRITICAL 日志桥安装: <结论>` 读出装了/没装/被关/出错，运营者不必读代码。
    """
    from monitoring.alert_delivery import (
        enable_critical_log_bridge_for, uninstall_critical_log_bridge)

    manager = AlertManager(_cfg_in(sandbox))
    try:
        assert enable_critical_log_bridge_for(manager, _cfg_in(sandbox)) == "installed"
        assert enable_critical_log_bridge_for(manager, _cfg_in(sandbox)) == "already_installed"
        off = _cfg_in(sandbox, extra_notifications={"critical_log_bridge": False})
        assert enable_critical_log_bridge_for(manager, off) == "disabled_by_config", (
            "critical_log_bridge: false 必须真的不装（运营者关观测面的唯一开关）")
        uninstall_critical_log_bridge()
        logger.critical("KILL SWITCH verdict probe")
        assert _receipts(sandbox) == [], f"关开关后仍被记录：{_receipts(sandbox)}"
    finally:
        uninstall_critical_log_bridge()
