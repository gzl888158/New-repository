# -*- coding: utf-8 -*-
"""r84（台账#372）：重启不得把「谁在何时解除过暂停」这条档案事实抹掉。

= 实盘成因（11-25，取证不是推测）=
运营者 18:56:06 下令 `global_resume`（`pause_owner=unknown:no_reason`，解除时刻写进
`data/risk_status.json` 的 `last_resume_time`）。我在 21:0x 为装载 #361 执行重启之后，
磁盘上的 `last_resume_time` 变成 `null` —— 不是有人又动了文件，而是 `GlobalRiskControl
.__init__` 把 `_pause_time/_last_resume_time` 起成 `None`，而 `_export_risk_status()`
是**整文件 `json.dump`**（`risk/global_risk.py:512-515`）⇒ 新进程的第一次导出就把上一份
档案连字带值覆盖掉。
这条尤其讽刺：`last_resume_time is null && is_paused is false` 正是我用来指认「磁盘旁路
清除暂停」的指纹（#366）。我自己把指纹造成了常亮，于是「今天到底有没有人下令恢复」
在事后不可回答——**我的重启本身就是毁证**。

= 本文件的判据 =
* `last_resume_time` 必须跨过重启存活（它在引擎侧只被导出读，不参与任何计时 ⇒ 回捞零行为变化）。
* 磁盘上本版本**不恢复**的暂停态字段（#286：boot 不按 `is_paused` 启动）必须以
  `provenance.dropped` 写出来，丢弃要有姓有名的回执，不许静默翻转。
* 回捞只读不改：`_restore_provenance` 里不许出现 `self._is_paused =`（否则 #372 变成 #286 的
  偷渡修复，而那是需要运营者单独签字的行为变化）。
* 文件读不到／不是字典 ⇒ 不崩、不谎称回捞到东西（分母为空的普查条目本身就是红条件）。
* 状态文件路径在本模块只许出现一次（一把尺子）。
"""
import json
import os
import sys
from datetime import datetime
from unittest.mock import MagicMock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from risk.global_risk import GlobalRiskControl  # noqa: E402

STATUS_SRC = os.path.join(ROOT, "risk", "global_risk.py")


@pytest.fixture(autouse=True)
def _sandbox_cwd(tmp_path, monkeypatch):
    """`./data/risk_status.json` 全落 tmp：本模块绝不碰实盘目录。"""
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


def _write_status(mapping):
    with open(os.path.join("data", "risk_status.json"), "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False)


def _read_status():
    with open(os.path.join("data", "risk_status.json"), encoding="utf-8") as f:
        return json.load(f)


def _risk():
    return GlobalRiskControl(_cfg(), MagicMock(), MagicMock())


# ---------------------------------------------------------------------------
# 存活面
# ---------------------------------------------------------------------------
def test_resume_provenance_survives_a_restart():
    _write_status({"is_paused": False, "last_resume_time": "2026-11-25T18:56:06.123456",
                   "pause_time": None, "pause_reason": None})
    r = _risk()
    assert r._last_resume_time == datetime(2026, 11, 25, 18, 56, 6, 123456), \
        "#372 未修：运营者的解除时刻被 boot 起成 None"
    r._export_risk_status()
    assert _read_status()["last_resume_time"] == "2026-11-25T18:56:06.123456", \
        "整文件 dump 又把档案覆盖成 null"


def test_the_carried_fact_is_declared():
    _write_status({"is_paused": False, "last_resume_time": "2026-11-25T18:56:06.123456"})
    r = _risk()
    r._export_risk_status()
    prov = _read_status()["provenance"]
    assert "last_resume_time" in prov["carried"], prov
    assert prov["boot_writer_pid"] == os.getpid()


def test_missing_status_file_is_reported_not_invented():
    r = _risk()
    assert r._last_resume_time is None
    r._export_risk_status()
    prov = _read_status()["provenance"]
    assert prov["carried"] == []
    assert [d["receipt"] for d in prov["dropped"]] == ["file_absent"], prov


@pytest.mark.parametrize("body", ["{不是json", "[]", '{"last_resume_time": 1732000000}'])
def test_undecodable_provenance_neither_crashes_nor_claims_a_carry(body):
    path = os.path.join("data", "risk_status.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write(body if isinstance(body, str) else json.dumps(body))
    r = _risk()
    r._export_risk_status()
    prov = _read_status()["provenance"]
    assert "last_resume_time" not in prov["carried"], prov
    assert prov["dropped"], "读不到却一个 dropped 都不写＝把没测到写成没丢"


def test_unpaused_disk_pause_time_is_dropped_with_a_named_receipt():
    """#286：boot 不按 is_paused 启动 ⇒ 磁盘上的暂停起点必须声明为「丢弃」而不是消失。"""
    _write_status({"is_paused": True, "pause_time": "2026-11-25T14:57:01.757000",
                   "pause_reason": "rapid_drawdown (extreme)", "last_resume_time": None})
    r = _risk()
    assert r._is_paused is False, "#372 不许偷渡 #286：恢复暂停是另一份授权"
    r._export_risk_status()
    out = _read_status()
    dropped = {d["field"]: d for d in out["provenance"]["dropped"]}
    assert dropped["is_paused"]["receipt"] == "boot_does_not_restore_pause_286"
    assert dropped["is_paused"]["disk_value"] is True
    assert dropped["pause_time"]["disk_value"] == "2026-11-25T14:57:01.757000"
    assert out["pause_reason"] is None


# ---------------------------------------------------------------------------
# 结构闸门：只读回捞、单一尺子
# ---------------------------------------------------------------------------
def _func_src(name):
    with open(STATUS_SRC, encoding="utf-8") as f:
        src = f.read()
    start = src.index(f"def {name}(self)")
    rest = src[start + 1:]
    nxt = rest.index("\n    def ")
    return src[start:start + 1 + nxt]


def test_restore_provenance_touches_no_live_state():
    body = _func_src("_restore_provenance")
    assert "self._is_paused =" not in body, "#372 变成 #286 的偷渡修复"
    assert "self._tier_triggered" not in body
    assert "self._effective_peak =" not in body


def test_status_path_has_one_owner_in_the_module():
    with open(STATUS_SRC, encoding="utf-8") as f:
        src = f.read()
    assert src.count('"./data/risk_status.json"') <= 1, "路径又长回第二个写点＝导出与回捞分家"
    assert "RISK_STATUS_PATH = " in src
