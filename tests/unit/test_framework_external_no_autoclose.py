"""#71：框架外持仓「一律不自动平，只告警」——钉住配置契约。

历史（11-15 14:26）：`orphan_position_auto_close=true` 把用户手动 PIEVERSE 多单市价平掉（−0.2957）。
其后 orphan_position_auto_close 已置 false，但 `orphan_stop_loss_failure_auto_close` 仍为 true——
孤儿止损触发后系统仍会自动市价平掉剩余仓位，正是「吞手动交易」的活路径。

改前必红：本测试钉住「这两个自动平开关都必须为 false」的契约；当前 config.yaml 里
orphan_stop_loss_failure_auto_close=true ⇒ 红；翻成 false 后绿。
"""
from pathlib import Path

import yaml

_REPO = Path(__file__).resolve().parents[2]


def _exec_cfg():
    cfg = yaml.safe_load((_REPO / "config.yaml").read_text(encoding="utf-8"))
    return cfg["execution"]


def test_framework_external_auto_close_flags_are_false():
    exe = _exec_cfg()
    assert exe.get("orphan_position_auto_close") is False
    assert exe.get("orphan_stop_loss_failure_auto_close") is False


def test_orphan_stop_still_places_protective_stop():
    # 「不自动平」≠「不保护」：孤儿仍挂保护性止损（stop 是风控、不是平仓），只是触发后不再自动市价平。
    exe = _exec_cfg()
    assert exe.get("orphan_stop_loss_enabled") is True
