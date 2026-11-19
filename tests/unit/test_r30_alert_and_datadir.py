"""第 30 轮改前必红（用户 15:1x 授权「全部须签字项，自主推进」）。

三件已授权口径落地的钉：

1. **#147 生产侧**：`config.get("system", {}).get("data_dir", "data")` 这行 CWD 相对回退
   在 5 个生产模块重复出现，而 `config.yaml` 根本没有 `system.data_dir`（正确值只在
   `risk_budget` 段）。修＝收口到 `utils.helpers.resolve_data_dir`：缺键仍回退 `"data"`
   （直接 raise 会炸掉所有传 `{}` 的单测与实盘启动，不是 fail-loud 的正解），但**当场打
   WARNING 并点名 #147**；同时 `config.yaml` 显式写 `system.data_dir`，实盘重启后走显式值。
2. **#149**：`send_system_alert` 硬编码 `severity="ERROR"` ⇒ 警告级条件淹没 ERROR 计数
   （今日 2412 条）。修＝默认 `WARNING`，真·高危由调用方显式传。且 `content_key` 含
   动态数值（`avg 3100ms`），300s 内容去重恒不命中——修＝数字归一后做 key。
3. **#148 选项 C**：`notifications_enabled: true` 是空头开关（dispatcher 实盘零构造零注入），
   引擎启动时打 WARNING 说破，不静默。
"""

import asyncio
import os

import loguru
import pytest
import yaml

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 生产侧必须消失的裸回退写法
_FALLBACK_LITERAL = 'get("system", {}).get("data_dir", "data")'
_FALLBACK_FILES = (
    "core/risk_monitor.py",
    "core/notification_dispatcher.py",
    "core/metrics_pipeline.py",
    "core/position_manager.py",
    "core/trading_session.py",
)


def _capture(level):
    captured = []
    sink = loguru.logger.add(
        lambda msg: captured.append((msg.record["level"].name, msg.record["message"])),
        level=level,
    )
    return captured, sink


def _alert_manager():
    import tempfile
    from monitoring.alert_manager import AlertManager
    # alert_fallback_dir 必须离开仓库 ./data（#148 教训：无通道高危告警会写 fallback 目录）
    root = tempfile.mkdtemp(prefix="okxqt_r30_alert_")
    return AlertManager({
        "monitoring": {"alert_webhook": ""},
        "notifications": {
            "enabled": True, "level": "INFO", "providers": [],
            "alert_retry_max": 0, "alert_retry_delay_seconds": 0.1,
            "alert_fallback_dir": os.path.join(root, "alerts_failed"),
        },
    })


# ───────────────────────── #147: resolve_data_dir ─────────────────────────

def test_resolve_data_dir_uses_explicit_key_quietly(tmp_path):
    """显式给了 system.data_dir ⇒ 原样返回且不打警告。"""
    from utils.helpers import resolve_data_dir
    captured, sink = _capture("WARNING")
    try:
        got = resolve_data_dir({"system": {"data_dir": str(tmp_path)}}, component="Test")
        assert got == str(tmp_path)
        assert captured == [], "显式配置不该打警告：%s" % captured
    finally:
        loguru.logger.remove(sink)


def test_resolve_data_dir_fallback_is_loud(tmp_path):
    """缺 system.data_dir ⇒ 仍回退 "data"（不能 raise 炸启动），但必须当场 WARNING 点名 #147。"""
    from utils.helpers import resolve_data_dir
    captured, sink = _capture("WARNING")
    try:
        got = resolve_data_dir({}, component="Test")
        assert got == "data"
        hits = [m for lvl, m in captured if lvl == "WARNING" and "#147" in m
                and "system.data_dir" in m]
        assert hits, "缺键回退没有 fail-loud：%s" % captured
        assert "Test" in hits[0], "警告必须带组件名定位调用方"
    finally:
        loguru.logger.remove(sink)


def test_production_modules_route_data_dir_through_helper():
    """5 个生产模块不得再保留裸回退字面量，且必须调用 resolve_data_dir。"""
    offenders = []
    for rel in _FALLBACK_FILES:
        src = open(os.path.join(REPO, rel), encoding="utf-8-sig").read()
        if _FALLBACK_LITERAL in src:
            offenders.append("%s: 仍有裸回退" % rel)
        if "resolve_data_dir(" not in src:
            offenders.append("%s: 未接入 resolve_data_dir" % rel)
    assert not offenders, offenders


def test_config_yaml_declares_system_data_dir():
    """config.yaml 必须显式 system.data_dir，值与 risk_budget.data_dir 同源，杜绝 CWD 相对漂移。"""
    cfg = yaml.safe_load(open(os.path.join(REPO, "config.yaml"), encoding="utf-8"))
    system = cfg.get("system") or {}
    assert "data_dir" in system, "config.yaml 缺 system.data_dir ⇒ 实盘重启后仍走回退"
    assert os.path.abspath(system["data_dir"]) == os.path.abspath(
        (cfg.get("risk_budget") or {}).get("data_dir", "data"))


# ───────────────────────── #149: 级别 + 去重 ─────────────────────────

def test_send_system_alert_defaults_to_warning():
    """系统告警默认落 WARNING，不再是 ERROR（ERROR 计数恢复严重度含义）。"""
    m = _alert_manager()
    captured, sink = _capture("DEBUG")
    try:
        async def run():
            await m.send_system_alert("R30_LEVEL", "默认级别钉")
        asyncio.run(run())
        lines = [(lvl, msg) for lvl, msg in captured if msg.startswith("Alert [SYSTEM_R30_LEVEL]")]
        assert lines and all(lvl == "WARNING" for lvl, _ in lines), lines
    finally:
        loguru.logger.remove(sink)


def test_send_system_alert_accepts_explicit_severity():
    """真·高危（延迟超 critical 线）由调用方显式传 ERROR 并原样落日志。"""
    m = _alert_manager()
    captured, sink = _capture("DEBUG")
    try:
        async def run():
            await m.send_system_alert("R30_ESCALATE", "显式升级钉", severity="ERROR")
        asyncio.run(run())
        lines = [(lvl, msg) for lvl, msg in captured if msg.startswith("Alert [SYSTEM_R30_ESCALATE]")]
        assert lines and all(lvl == "ERROR" for lvl, _ in lines), lines
    finally:
        loguru.logger.remove(sink)


def test_warning_passes_filter_at_info_level():
    """降级安全前提：notifications.level=INFO 时 WARNING 不被 _should_filter 吞掉。"""
    m = _alert_manager()
    assert m._should_filter("WARNING") is False


def test_content_dedup_catches_numeric_jitter():
    """#149(b)：latency 消息只差数字 ⇒ 归一后 300s 内容去重必须命中（旧实现恒不命中）。"""
    m = _alert_manager()
    captured, sink = _capture("DEBUG")
    try:
        async def run():
            for v in (3100, 3105, 3110):
                await m.send_system_alert(
                    "R30_DEDUP",
                    f"OKX API latency avg {v}ms exceeds warning threshold 3000ms")
        asyncio.run(run())
        logged = [msg for lvl, msg in captured if "Alert [SYSTEM_R30_DEDUP]" in msg]
        assert len(logged) == 1, "抖动数值未被去重，实落了 %d 条：%s" % (len(logged), logged)
    finally:
        loguru.logger.remove(sink)


def test_emergency_still_bypasses_every_limit():
    """去重修复不得波及 EMERGENCY：3 条不同文案必须条条落 CRITICAL。"""
    m = _alert_manager()
    captured, sink = _capture("DEBUG")
    try:
        async def run():
            for i in range(3):
                await m.send_alert("R30_EMG", "紧急 #%d 抖动%dms" % (i, 1000 + i),
                                   severity="EMERGENCY")
        asyncio.run(run())
        logged = [msg for lvl, msg in captured if msg.startswith("Alert [R30_EMG]")]
        assert len(logged) == 3, "EMERGENCY 被限流了：%s" % logged
        assert all(lvl == "CRITICAL"
                   for lvl, msg in captured if msg.startswith("Alert [R30_EMG]"))
    finally:
        loguru.logger.remove(sink)


def test_alert_manager_false_comment_removed():
    """「内容去重会自动处理动态数值」是被实测证伪的注释，必须改掉。"""
    src = open(os.path.join(REPO, "monitoring", "alert_manager.py"), encoding="utf-8-sig").read()
    assert "内容去重会自动处理动态数值" not in src


# ───────────────────────── #148 选项 C：开关说破 ─────────────────────────

def test_engine_warns_when_switch_is_hollow():
    """notifications_enabled=true 而 dispatcher 未注入 ⇒ 启动必须 WARNING 说破（#148）。"""
    from core.strategy_engine import StrategyEngine
    captured, sink = _capture("WARNING")
    try:
        StrategyEngine({"strategy_engine": {"notifications_enabled": True}})
        hits = [m for lvl, m in captured if lvl == "WARNING" and "#148" in m]
        assert hits, "空转开关没有警告：%s" % captured
        assert "NotificationDispatcher" in hits[0]
    finally:
        loguru.logger.remove(sink)


def test_engine_quiet_when_notifications_disabled():
    from core.strategy_engine import StrategyEngine
    captured, sink = _capture("WARNING")
    try:
        StrategyEngine({"strategy_engine": {"notifications_enabled": False}})
        assert not [m for lvl, m in captured if lvl == "WARNING" and "#148" in m], captured
    finally:
        loguru.logger.remove(sink)
