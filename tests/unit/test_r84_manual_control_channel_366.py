# -*- coding: utf-8 -*-
"""r84（台账#366）：磁盘面的手动控制通道必须有身份、有留痕、且不再顺手解除暂停。

= 实盘成因（11-25，取证不是推测）=
14:57:01.757 引擎自按暂停（`rapid_drawdown (extreme)`）→ 14:58:06.204 人从网页解除 L0
→ **15:05:37.999 有人写 `data/risk_control.json`（`{"action":"reset_pause"}`）把暂停整条清除**。
消费点在 `risk/global_risk.py::_check_manual_controls`：
* 不问「谁」——`action` 之外一个键都不要求；
* 不留痕——只打一行 `logger.info("Manual reset: pause cleared via risk_control.json")`；
* 吃完就 `os.remove`——原始指令事后不可复原；
* 走的是**磁盘面**，r80 的 `authorize_toggle` 只挡 HTTP 面 ⇒ 那把门今天两次都没挡住。
另外 `reset_peak` 分支在改回撤基准的同时**顺手 `_is_paused = False`**（旧 `:397-398`），
等于用一个键顺带解除交易限制。写侧还有 `scripts/handle_alerts.py`（改前 `:202-215`）——一个**自动**修复
分支会替运营者写这条文件，机器发的解除比人发的更没有身份；本轮连同该分支一起删（判据见
`test_alert_autofix_no_longer_writes_a_pause_release`），`scripts/reset_trading.py` 改成无令牌即拒写。

= 本文件的判据 =
* 指令必须是完整键集合 `{action, reason, by, request_id, disable_proof}`（`reset_peak` 允许多一个
  `new_peak`）；缺键/多键/未知 action ⇒ 拒绝，回执走封闭词表。
* 解除暂停与 KillSwitch 用**同一把 HMAC 尺**（`disable_proof`/`verify_disable_proof`，
  令牌 = `.env KILLSWITCH_DISABLE_TOKEN`）；令牌未设置一律拒绝（默认态就是不许）。
* 令牌明文永不落盘；`disable_proof` 绑定 `request_id` ⇒ 换个请求重放不动。
* 无论应用还是拒绝，pending 文件都不许凭空消失：处置结论进 journal，原文进 consumed/rejected 归档。
* `reset_peak` 只改基准，**不再**解除暂停。
* journal 记录 shape 与 HTTP 面的 `control_audit.jsonl` 逐键相同（两把尺不许长出来）。
"""
import glob
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from core.control_audit import append_control_audit  # noqa: E402
from utils.manual_control_gate import (  # noqa: E402
    JOURNAL_KEYS,
    MANUAL_RECEIPTS,
    REQUIRED_KEYS,
    classify_instruction,
    journal_record,
)
from utils.operator_authorization import ENV_TOKEN_KEY, disable_proof  # noqa: E402
from risk.global_risk import GlobalRiskControl  # noqa: E402

TOKEN = "r84-测试令牌-永不落盘"
PENDING = os.path.join("data", "risk_control.json")


@pytest.fixture(autouse=True)
def _sandbox_cwd(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _operator_token(_sandbox_cwd, monkeypatch):
    """本模块默认「运营者已放令牌」，未放令牌的拒绝面由 `test_unset_token_denies_everything` 单独证。

    monkeypatch 在 teardown 还原 ⇒ 令牌不外泄给同 session 的其它用例（#338 族：判据读环境态
    就必须自己拥有该环境态）。
    """
    monkeypatch.setenv(ENV_TOKEN_KEY, TOKEN)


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


def _risk(paused=True, reason="rapid_drawdown (extreme)"):
    r = GlobalRiskControl(_cfg(), None, None)
    r._is_paused = paused
    r._pause_reason = reason
    r._pause_time = None
    r._current_equity = 40.0
    r._peak_equity = 50.0
    r._effective_peak = 50.0
    return r


def _write(mapping):
    os.makedirs("data", exist_ok=True)
    with open(PENDING, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False)


def _instruction(action="reset_pause", token=TOKEN, rid="req-1", **extra):
    body = {"action": action, "reason": "运营者下令恢复", "by": "cli:reset_trading.py",
            "request_id": rid, "disable_proof": disable_proof(token, rid)}
    body.update(extra)
    return body


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _journal():
    path = os.path.join("data", "risk_control_journal.jsonl")
    if not os.path.exists(path):
        return []
    return [json.loads(l) for l in _read(path).splitlines() if l.strip()]


def _archives():
    return sorted(glob.glob(os.path.join("data", "risk_control_*.json")))


# ---------------------------------------------------------------------------
# 谓词层：键集合与封闭回执
# ---------------------------------------------------------------------------
def test_receipt_vocabulary_is_closed():
    assert len(set(MANUAL_RECEIPTS)) == 9, MANUAL_RECEIPTS
    assert all(r.startswith(("applied:", "denied:", "skipped:")) for r in MANUAL_RECEIPTS)
    assert REQUIRED_KEYS == frozenset({"action", "reason", "by", "request_id", "disable_proof"})


@pytest.mark.parametrize("body,receipt", [
    ({"action": "reset_pause"}, "denied:key_set"),                      # r81/handle_alerts 的形状
    ({"action": "reset_pause", "reason": "x", "by": "y", "request_id": "r",
      "disable_proof": "p", "hand_written_extra": 1}, "denied:key_set"),   # 多键也是异己
    # 形状判据先看「是不是认识的动作」再看键集合：`{}` 连 action 都没有，归 unknown_action。
    ({}, "denied:unknown_action"),
    ("字符串", "denied:not_dict"),
    (None, "denied:not_dict"),
    ({"action": "reset_everything", "reason": "x", "by": "y", "request_id": "r",
      "disable_proof": "p"}, "denied:unknown_action"),
])
def test_only_the_authorized_key_set_is_well_formed(body, receipt):
    assert classify_instruction(body) == receipt, body


def test_valid_instruction_is_classified_well_formed():
    assert classify_instruction(_instruction()) == "applied:well_formed"
    assert classify_instruction(_instruction("reset_peak", new_peak=44.2)) == "applied:well_formed"


# ---------------------------------------------------------------------------
# 消费面
# ---------------------------------------------------------------------------
def test_bare_reset_pause_file_no_longer_clears_the_pause():
    r = _risk()
    _write({"action": "reset_pause", "timestamp": "2026-11-25T15:05:37.999000"})
    r._check_manual_controls()
    assert r._is_paused is True, "#366 未修：一个 action 键就解除了暂停"
    assert not os.path.exists(PENDING), "拒绝后 pending 必须被取走，否则 5 s 循环重复刷"
    assert [d["result"] for d in _journal()] == ["denied:key_set"]
    assert "2026-11-25T15:05:37.999000" in _read(_archives()[0]), "原始指令不可复原＝又是毁证"


def test_authorized_instruction_clears_the_pause_and_is_archived():
    r = _risk()
    _write(_instruction())
    r._check_manual_controls()
    assert r._is_paused is False and r._pause_reason is None
    assert _journal()[0]["result"] == "applied:proof_verified"
    assert _journal()[0]["payload"]["by"] == "cli:reset_trading.py"
    assert _journal()[0]["source"] == "risk_control_file"
    assert os.path.exists(_archives()[0]), "应用也要留原文，不许只留结论"


def test_replay_of_the_same_request_id_is_skipped():
    r = _risk()
    _write(_instruction(rid="req-dup"))
    r._check_manual_controls()
    r._is_paused = True
    _write(_instruction(rid="req-dup"))
    r._check_manual_controls()
    assert r._is_paused is True, "同一 request_id 二次生效＝重放"
    assert _journal()[-1]["result"] == "skipped:replay"


def test_wrong_proof_is_denied_and_the_pause_survives():
    r = _risk()
    bad = _instruction(token="猜的令牌")
    _write(bad)
    r._check_manual_controls()
    assert r._is_paused is True
    assert _journal()[0]["result"] == "denied:proof_mismatch"
    assert json.loads(_read(_archives()[0]))["request_id"] == "req-1"


def test_unset_token_denies_everything(monkeypatch):
    r = _risk()
    monkeypatch.delenv(ENV_TOKEN_KEY, raising=False)
    _write(_instruction())
    r._check_manual_controls()          # env 里没有令牌
    assert r._is_paused is True, "令牌未配置时磁盘通道必须默认拒绝"
    assert _journal()[0]["result"] == "denied:proof_env_unset"


def test_reset_peak_reanchors_baseline_but_never_releases_the_pause():
    r = _risk()
    _write(_instruction("reset_peak", new_peak=44.2))
    r._check_manual_controls()
    assert r._peak_equity == 44.2 and r._effective_peak == 44.2
    assert r._is_paused is True, "#366：改基准不该顺手解除交易限制"
    assert _journal()[0]["result"] == "applied:proof_verified"


def test_the_token_never_touches_the_disk():
    r = _risk()
    _write(_instruction())
    r._check_manual_controls()
    written = glob.glob(os.path.join("data", "*"))
    assert written, "本用例的判据没有落任何东西＝假绿"
    for path in written:
        if os.path.isdir(path):
            continue
        assert TOKEN not in _read(path), f"令牌明文出现在 {path}"
    proof = _journal()[0]["payload"]["disable_proof"]
    assert proof.startswith("sha256:") and proof != TOKEN


def test_journal_shape_matches_the_http_channel_ruler(tmp_path, monkeypatch):
    """两条通道两套记录形状＝事后又要靠口头约定对齐（#288/#298 同课）。"""
    audit = append_control_audit("kill_switch_toggle", {"enable": False}, "denied:x",
                                 request_id="r-1",
                                 audit_path=str(tmp_path / "audit.jsonl"))
    mine = journal_record("risk_control", {"action": "reset_pause"}, "denied:key_set", request_id="r-1")
    assert set(audit) == set(mine) == JOURNAL_KEYS, (sorted(audit), sorted(mine))


def test_manual_control_path_has_one_owner_in_the_module():
    with open(os.path.join(ROOT, "risk", "global_risk.py"), encoding="utf-8") as f:
        src = f.read()
    assert src.count('"./data/risk_control.json"') <= 1
    assert "RISK_CONTROL_PATH = " in src


# ---------------------------------------------------------------------------
# 写侧封闭集：机器不许再替运营者发这条指令
# ---------------------------------------------------------------------------
def _src(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_alert_autofix_no_longer_writes_a_pause_release():
    """`handle_alerts.py` 的 TRADING_PAUSED 自动修复分支本轮删掉（机器发的解除最没身份）。"""
    src = _src("scripts/handle_alerts.py")
    assert "risk_control.json" not in src, "告警脚本又能自己写解除暂停指令了"
    assert '"TRADING_PAUSED"' in src, "该告警若被整条删掉，本判据就成了假绿"
    block = src[src.index('elif alert_id == "TRADING_PAUSED"'):src.index("return solutions")]
    assert '"auto_fix": False' in block, block


def test_cli_pause_release_requires_the_operator_token(monkeypatch, tmp_path):
    """无令牌 ⇒ CLI 不落指令；有令牌 ⇒ 落的是完整键集合，且不含明文。"""
    import importlib

    for mod in ("reset_trading",):
        sys.modules.pop(mod, None)
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    rt = importlib.import_module("reset_trading")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ENV_TOKEN_KEY, raising=False)
    assert rt.create_risk_control_reset() is False
    assert not os.path.exists(os.path.join(str(tmp_path), "data", "risk_control.json"))

    monkeypatch.setenv(ENV_TOKEN_KEY, TOKEN)
    assert rt.create_risk_control_reset() is True
    written = json.loads(_read(os.path.join("data", "risk_control.json")))
    assert frozenset(written) == REQUIRED_KEYS
    assert TOKEN not in json.dumps(written, ensure_ascii=False)
    assert written["by"].startswith("cli:reset_trading.py:pid")


def test_only_the_cli_and_the_consumers_reference_the_channel():
    """引用面是封闭集：多一个写点＝多一条无身份通道（#366/#367 同一纪律）。

    分母按**生产树**算（`tests/` 排除）：本文件自己是这条通道的判据，把它算进闭集会让
    「新加一个测试」变成门禁漂移，而 trackedness 本身是事后属性。
    `utils/manual_control_gate.py` 是键集合/回执词表的**定义处**（只在文档串里提到文件名，
    本身不读写磁盘），它是这条闭集的第三条腿；缺了它，闭集就退化成「只有调用方、没有尺」。
    """
    out = subprocess.run(["git", "-C", ROOT, "grep", "-l", "risk_control.json", "--", "*.py"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    files = sorted(f for f in out.split() if not f.startswith("tests/"))
    assert files == ["risk/global_risk.py",                  # 唯一消费点
                     "scripts/ops/_r83_livestate_probe.py",  # 只读枚举，不写
                     "scripts/reset_trading.py",             # 唯一带令牌的写侧
                     "utils/manual_control_gate.py"], files   # 判据定义处（无磁盘读写）
    with open(os.path.join(ROOT, "utils", "manual_control_gate.py"), encoding="utf-8") as f:
        gate_src = f.read()
    assert "open(" not in gate_src and "makedirs" not in gate_src, "尺子自己会写盘＝第二个写点"
