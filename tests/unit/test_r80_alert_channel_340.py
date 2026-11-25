# -*- coding: utf-8 -*-
"""r80 ⑤（台账#340）：告警通道「配了没有 / 采纳了没有 / 窗内真投出去没有」必须一眼可读。

= 实盘成因 =
第 78/79 轮两次实测：窗内 463→498 行投递回执里 **112 条 CRITICAL 外部送达 0**，因为
`.env` 的 `ALERT_WEBHOOK`/`TELEGRAM_*` 全部 present-but-empty、`config.yaml`
`notification.channels.*.enabled` 全 false ⇒ `AlertManager._collect_dispatch_targets()`
一条通道都不采纳 ⇒ 全部走 `no_channel_configured`。这条形状与「系统没事」在账面上同形。

= 本文件的判据 =
* 就绪性谓词与投递侧**同一把尺**：`channel_readiness()["adopted"]` 必须逐字等于
  `AlertManager._collect_dispatch_targets()` 实际采纳的通道名——不是抄注释，是拿真对象比。
* 只读工具的写面审计（#338 同族）：`utils/alert_channel_readiness.py` 与
  `scripts/ops/alert_channel_status.py` 里不允许出现任何 open(w)/makedirs。
* 端到端投递真跑一次（本地 127.0.0.1 收流器），证明「填上 `ALERT_WEBHOOK` 就真能投出去」
  不是推测；回执落沙箱目录，实盘 `data/` 一个字节不动。
* 退出码 0/1/2 的语义不许互相冒充：**账本读不到 ≠ 没事**（这条是本批自己撞出来的红，见
  `test_unreadable_ledger_is_never_reported_as_clean`）。
"""
import asyncio
import importlib.util
import json
import os
import re
import sys
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from monitoring.alert_manager import AlertManager  # noqa: E402
from utils.alert_channel_readiness import (  # noqa: E402
    CHANNEL_NAMES,
    VERDICT_ADOPTED,
    VERDICT_NONE,
    channel_readiness,
    delivery_tally,
    readiness_gaps,
    redact_url,
)


def _cfg(tmp_path, webhook_url="", providers=("webhook",), telegram=None, notification=None):
    """构造一份能直接喂给 AlertManager 的最小配置；data_dir 一律指沙箱。"""
    return {
        "system": {"data_dir": str(tmp_path)},
        "monitoring": {"alert_webhook": webhook_url},
        "notifications": {"enabled": True, "level": "INFO", "providers": list(providers)},
        "telegram": telegram or {},
        "notification": notification or {},
    }


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------
def test_redact_url_keeps_only_scheme_and_host():
    secret = "https://hooks.slack.com/services/T0001/B0002/xYzSeCrEtKeY12345"
    out = redact_url(secret)
    assert out == "https://hooks.slack.com", out
    assert "xYzSeCrEtKeY12345" not in out and "services" not in out
    assert redact_url("http://127.0.0.1:8099/p?k=abc") == "http://127.0.0.1:8099"
    assert redact_url("") == "" and redact_url(None) == ""
    assert "abc" not in redact_url("not-a-url-abc")


# ---------------------------------------------------------------------------
# 就绪性判定
# ---------------------------------------------------------------------------
def test_live_shape_reports_no_channel_and_names_the_key_to_fill(tmp_path):
    """实盘 11-25 的形状：providers 列了 webhook，但凭证空 ⇒ 零采纳。"""
    rep = channel_readiness(_cfg(tmp_path), environ={})
    assert rep["verdict"] == VERDICT_NONE and rep["adopted"] == []
    gaps = " | ".join(readiness_gaps(rep))
    assert "ALERT_WEBHOOK" in gaps, gaps
    assert rep["channels"]["webhook"]["listed_in_providers"] is True
    assert rep["channels"]["webhook"]["credential_present"] is False


def test_credentials_flip_the_verdict_without_touching_the_ruler(tmp_path):
    rep = channel_readiness(_cfg(tmp_path, webhook_url="https://ops.example.com/hook/secret"),
                            environ={})
    assert rep["verdict"] == VERDICT_ADOPTED and rep["adopted"] == ["webhook"]
    # env 也能供给凭证（`core/api_key_manager.py:368` 的注入路径就是这个方向）
    rep2 = channel_readiness(_cfg(tmp_path), environ={"ALERT_WEBHOOK": "https://ops.example.com/x"})
    assert rep2["adopted"] == ["webhook"], rep2["channels"]["webhook"]
    for blob in (json.dumps(rep, ensure_ascii=False), json.dumps(rep2, ensure_ascii=False)):
        assert "secret" not in blob and "/x" not in blob, "就绪性报告里带出了 URL 路径"


def test_telegram_needs_both_halves(tmp_path):
    only_token = channel_readiness(_cfg(tmp_path, providers=["telegram"],
                                        telegram={"bot_token": "T"}), environ={})
    assert only_token["channels"]["telegram"]["adopted"] is False
    both = channel_readiness(_cfg(tmp_path, providers=["telegram"],
                                 telegram={"bot_token": "T", "chat_id": "C"}), environ={})
    assert both["channels"]["telegram"]["adopted"] is True


def test_unlisted_provider_flag_defaults_to_open_but_false_wins(tmp_path):
    default = channel_readiness(_cfg(tmp_path, providers=["email"]), environ={})
    assert default["channels"]["email"]["adopted"] is True, "未列出通道默认开（镜像 _unlisted_provider_enabled）"
    disabled = channel_readiness(_cfg(tmp_path, providers=["email"],
                                      notification={"channels": {"email": {"enabled": False}}}),
                                 environ={})
    assert disabled["channels"]["email"]["adopted"] is False


def test_gap_lines_never_double_print_and_the_flag_trap_is_named(tmp_path):
    """实盘 14:06 读数里 `providers_out_of_closed_set` 被印了两遍——一条缺口冒充两条缺陷。"""
    cfg = _cfg(tmp_path, notification={"channels": {"webhook": {"enabled": False}}})
    rep = channel_readiness(cfg, environ={})
    gaps = readiness_gaps(rep)
    assert all(g not in rep["gaps"] for g in gaps), (gaps, rep["gaps"])
    assert any("无效" in g for g in gaps), gaps  # channels.webhook.enabled 不是开关（引擎只看凭证）


def test_unknown_provider_name_is_a_gap_not_a_silent_drop(tmp_path):
    rep = channel_readiness(_cfg(tmp_path, providers=["webhook", "carrier_pigeon"]), environ={})
    assert any("carrier_pigeon" in g for g in rep["gaps"]), rep["gaps"]


def test_unreadable_config_returns_a_gap_not_a_guess(tmp_path):
    rep = channel_readiness(None, environ={})
    assert rep["config_available"] is False and rep["gaps"] == ["config_unreadable"]
    assert rep["verdict"] == VERDICT_NONE


def test_channel_names_are_the_closed_set():
    assert CHANNEL_NAMES == ("webhook", "telegram", "email", "dingtalk", "feishu")


# ---------------------------------------------------------------------------
# 同一把尺：就绪性判定必须逐字等于投递侧真采纳的通道
# ---------------------------------------------------------------------------
def _manager_adopted(cfg):
    am = AlertManager(cfg)
    targets = am._collect_dispatch_targets({"alert_type": "probe", "severity": "CRITICAL"})
    for _name, coro in targets:
        coro.close()  # 只是取通道名，不许真投递
    return [name for name, _ in targets]


def test_readiness_adopted_equals_the_real_dispatch_targets(tmp_path):
    cases = [
        _cfg(tmp_path),
        _cfg(tmp_path, webhook_url="https://ops.example.com/hook"),
        _cfg(tmp_path, providers=["webhook", "telegram"]),
        _cfg(tmp_path, providers=["webhook", "telegram"], telegram={"bot_token": "T", "chat_id": "C"}),
        _cfg(tmp_path, providers=["webhook", "email", "feishu"]),
        _cfg(tmp_path, providers=["telegram", "dingtalk"],
             notification={"channels": {"dingtalk": {"enabled": False}}}),
    ]
    for cfg in cases:
        providers = cfg["notifications"]["providers"]
        assert channel_readiness(cfg, environ={})["adopted"] == sorted(_manager_adopted(cfg)), providers


# ---------------------------------------------------------------------------
# 投递回执账本
# ---------------------------------------------------------------------------
def _ledger(tmp_path, rows):
    p = tmp_path / "alert_delivery.jsonl"
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return str(p)


def test_tally_counts_the_window_not_the_stock(tmp_path):
    now = datetime.now()
    rows = [
        {"ts": now.isoformat(), "delivery": "delivered:webhook", "severity": "CRITICAL"},
        {"ts": now.isoformat(), "delivery": "no_channel_configured", "severity": "CRITICAL"},
        {"ts": (now - timedelta(hours=30)).isoformat(), "delivery": "delivered:webhook", "severity": "CRITICAL"},
        {"ts": now.isoformat(), "delivery": "logged_only", "severity": "WARNING"},
    ]
    t = delivery_tally(_ledger(tmp_path, rows), window_h=24)
    assert t["rows"] == 3, "全表存量冒充窗口读数（#323/#337 同族）"
    assert t["critical_rows"] == 2 and t["critical_delivered"] == 1
    assert t["by_verdict"]["no_channel_configured"] == 1 and t["by_severity"]["WARNING"] == 1
    assert t["last_ts"] > (now - timedelta(minutes=5)).isoformat()


def test_tally_never_invents_a_verdict(tmp_path):
    t = delivery_tally(_ledger(tmp_path, [
        {"ts": datetime.now().isoformat(), "severity": "CRITICAL"},      # 缺 delivery 字段
        {"ts": "不是时间", "delivery": "delivered:webhook"},               # 时间不可解析
        "坏行",
    ]), window_h=24)
    assert t["by_verdict"].get("parse_error") == 2, t          # 时间坏 + 整行不是 dict
    assert t["by_verdict"].get("missing_field") == 1, t        # 字段缺失自报，不静默算成送达
    assert t["critical_delivered"] == 0, "把读不懂的行算成已送达＝假干净"


def test_tally_reports_absent_ledger_as_a_gap(tmp_path):
    t = delivery_tally(str(tmp_path / "nope.jsonl"))
    assert t["exists"] is False and t["gaps"] == ["receipt_ledger_absent"] and t["rows"] == 0


# ---------------------------------------------------------------------------
# 端到端：填上 ALERT_WEBHOOK 之后，CRITICAL 真能投出去
# ---------------------------------------------------------------------------
class _Sink(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        _Sink.received.append(json.loads(self.rfile.read(n).decode("utf-8")))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


def _serve_webhook():
    _Sink.received = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Sink)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/services/T/B/SECRET"


def test_critical_alert_reaches_a_webhook_and_is_tallied(tmp_path, monkeypatch):
    """真投递一次：`delivered:webhook` 必须同时出现在收流器、回执账本和 tally 里。"""
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")  # 别让系统代理把本地收流器拐走

    srv, url = _serve_webhook()
    try:
        cfg = _cfg(tmp_path, webhook_url=url)
        am = AlertManager(cfg)
        assert am._data_dir == str(tmp_path), "#241 沙箱未生效：回执会写进实盘 data/"
        asyncio.run(am.send_alert("R80_SINK_TEST", "r80 端到端投递验证", severity="CRITICAL"))
        assert len(_Sink.received) == 1, _Sink.received
        assert _Sink.received[0]["alert_type"] == "R80_SINK_TEST"
        rows = [json.loads(x) for x in
                open(am._receipt.path, encoding="utf-8").read().splitlines() if x.strip()]
        assert rows[-1]["delivery"] == "delivered:webhook", rows[-1]
        assert rows[-1]["channels"] == ["webhook"] and rows[-1]["pid"] == os.getpid()
        tally = delivery_tally(am._receipt.path, window_h=1)
        assert tally["critical_rows"] == 1 and tally["critical_delivered"] == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_no_channel_configured_still_leaves_a_receipt(tmp_path):
    """零通道不是「没发生」：#148 之后仍要落一行 no_channel_configured。"""
    am = AlertManager(_cfg(tmp_path))
    asyncio.run(am.send_alert("R80_NO_CHANNEL", "r80 无通道形状", severity="CRITICAL"))
    rows = [json.loads(x) for x in
            open(am._receipt.path, encoding="utf-8").read().splitlines() if x.strip()]
    assert rows[-1]["delivery"] == "no_channel_configured", rows[-1]
    assert rows[-1]["channels"] == []


# ---------------------------------------------------------------------------
# 只读工具的写面自审（#338）
# ---------------------------------------------------------------------------
def test_readiness_ruler_and_cli_write_nothing():
    """#338 同族自审：判据要按「写」的语义找，不是按 `open(` 字样——读账本本身也要 open()。"""
    write_open = re.compile(r"""open\([^)]*,\s*['"][wax]""")
    for rel in ("utils/alert_channel_readiness.py", "scripts/ops/alert_channel_status.py"):
        src = open(os.path.join(ROOT, rel), encoding="utf-8").read()
        for marker in ("makedirs", "mkdir", "json.dump(", ".write(", "unlink", "os.replace"):
            assert marker not in src, f"{rel}: 声明只读却出现 {marker!r}"
        assert not write_open.search(src), f"{rel}: 出现写模式 open()"


def test_fallback_dir_still_goes_through_the_single_data_dir_entry():
    """#241 的锚：缺省回退目录必须来自 resolve_data_dir，不能退回裸相对量。"""
    src = open(os.path.join(ROOT, "monitoring", "alert_manager.py"), encoding="utf-8").read()
    assert 'self._fallback_dir = os.path.join(self._data_dir, "alerts_failed")' in src
    assert 'self._fallback_dir = "data' not in src


# ---------------------------------------------------------------------------
# CLI 退出码
# ---------------------------------------------------------------------------
def _load_cli():
    spec = importlib.util.spec_from_file_location(
        "_r80_alert_cli", os.path.join(ROOT, "scripts", "ops", "alert_channel_status.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_cli(tmp_path, cfg, ledger_rows=None, window_h=24, monkeypatch=None):
    cli = _load_cli()
    import configs.settings as settings
    if monkeypatch is not None:
        # 判定必须只由「本用例给的配置」决定：ambient env 里有 ALERT_WEBHOOK 就会串味
        for key in ("ALERT_WEBHOOK", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
            monkeypatch.delenv(key, raising=False)
    original = settings.load_config
    settings.load_config = lambda *a, **k: cfg
    try:
        if ledger_rows is not None:
            path = tmp_path / "alert_delivery.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in ledger_rows), encoding="utf-8")
        return cli.main(["--window-h", str(window_h), "--data-dir", str(tmp_path)])
    finally:
        settings.load_config = original


def _now_row(delivery, severity="CRITICAL"):
    return {"ts": datetime.now().isoformat(), "delivery": delivery, "severity": severity}


def test_cli_exit_codes_are_conclusions_not_echo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    adopted = _cfg(tmp_path, webhook_url="https://ops.example.com/hook")
    assert _run_cli(tmp_path, adopted, [_now_row("delivered:webhook")], monkeypatch=monkeypatch) == 0
    assert _run_cli(tmp_path, _cfg(tmp_path), [_now_row("no_channel_configured")],
                    monkeypatch=monkeypatch) == 1
    assert _run_cli(tmp_path, adopted, [_now_row("failed_all_channels")], monkeypatch=monkeypatch) == 1


def test_unreadable_ledger_is_never_reported_as_clean(tmp_path, monkeypatch):
    """本批自己撞出来的红：账本缺失曾被算成 rc=0——「问不到」冒充「没事」（#327 族）。"""
    monkeypatch.chdir(tmp_path)
    adopted = _cfg(tmp_path, webhook_url="https://ops.example.com/hook")
    assert _run_cli(tmp_path, adopted, ledger_rows=None, monkeypatch=monkeypatch) == 2, (
        "回执账本读不到却报 0＝把「无法证明投出过」说成「投出过了」")


def test_unreadable_config_is_not_a_conclusion(tmp_path, monkeypatch):
    cli = _load_cli()
    import configs.settings as settings
    original = settings.load_config

    def _boom(*a, **k):
        raise RuntimeError("config.yaml 读不到")

    settings.load_config = _boom
    try:
        assert cli.main(["--data-dir", str(tmp_path)]) == 2
    finally:
        settings.load_config = original
