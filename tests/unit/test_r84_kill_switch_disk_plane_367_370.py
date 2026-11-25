# -*- coding: utf-8 -*-
"""第 84 轮（运营者「顺序授权，签字，执行」）：磁盘面解除 L0 的封闭集。

= 为什么存在 =
r81 在 15:30:32 **手写** `data/kill_switch_state.json` 解除 L0（#367），键集合
`action/enabled_by/reason/timestamp` 与 `KillSwitch._append_history` 写的
`action/reason/by/at` 当场可辨；本轮又实测出更省事的一条：**把文件删掉**即可解除
（#370，`core/kill_switch.py::_load` 走 "state file not found, default disabled"）。
两条通道共同的事实是：`enabled=false` 这个磁盘状态**不需要任何凭证**就能成立。

本文件把「磁盘上的已解除」变成需要凭证的状态：`_save()` 随状态落一份
`authorization`（回执 + 归因 + pid），`_load()` 只认
`utils.operator_authorization` 封闭集里的两条授权回执，其余一律回武装并留 CRITICAL。

= 判据方向 =
全部往 fail-closed 走：缺文件=武装、无凭证=武装、词表外回执=武装。
enable（武装）永不设门槛，所以本文件不新增任何「拦人」以外的风险。
"""

import json

import pytest

from core.kill_switch import KillSwitch
from utils.operator_authorization import (
    RECEIPT_APPLIED, RECEIPT_APPLIED_PROOF, TOGGLE_RECEIPTS,
)


def _state(path):
    return json.loads(open(str(path), encoding="utf-8").read())


class TestMissingFileArmsL0_370:
    def test_absent_file_is_armed_not_disabled(self, tmp_path):
        ks = KillSwitch(state_file=str(tmp_path / "gone.json"))
        assert ks.is_enabled() is True
        assert "#370" in ks.get_reason()

    def test_absent_file_self_heals_with_audit_row(self, tmp_path):
        path = tmp_path / "gone.json"
        KillSwitch(state_file=str(path))
        data = _state(path)
        assert data["enabled"] is True
        assert data["history"][-1]["by"] == "boot:file_missing"

    def test_absent_file_history_uses_code_key_set(self, tmp_path):
        path = tmp_path / "gone.json"
        ks = KillSwitch(state_file=str(path))
        row = ks.get_history()[-1]
        assert sorted(row) == ["action", "at", "by", "reason"]


class TestUnauthorizedDisableRejected_367:
    def test_hand_written_disabled_without_authorization_rearms(self, tmp_path):
        path = tmp_path / "ks.json"
        path.write_text(json.dumps({"enabled": False, "reason": "operator says so",
                                    "enabled_by": "operator"}), encoding="utf-8")
        ks = KillSwitch(state_file=str(path))
        assert ks.is_enabled() is True
        assert "#367" in ks.get_reason()

    def test_forged_receipt_outside_closed_set_still_rearms(self, tmp_path):
        path = tmp_path / "ks.json"
        path.write_text(json.dumps({
            "enabled": False, "reason": "r",
            "authorization": {"receipt": "applied:whatever", "pid": 1}}), encoding="utf-8")
        assert KillSwitch(state_file=str(path)).is_enabled() is True

    def test_disable_without_receipt_is_refused(self, tmp_path):
        ks = KillSwitch(state_file=str(tmp_path / "ks.json"))
        ks.enable(reason="值守武装", by="ops")
        assert ks.disable(reason="想解除") is False
        assert ks.is_enabled() is True

    @pytest.mark.parametrize("receipt", [
        RECEIPT_APPLIED, RECEIPT_APPLIED_PROOF,
        "denied:env_token_unset", "denied:token_mismatch", "", None,
    ])
    def test_only_two_receipts_release_and_closed_set_is_the_ruler(self, tmp_path, receipt):
        authorized = receipt in (RECEIPT_APPLIED, RECEIPT_APPLIED_PROOF)
        ks = KillSwitch(state_file=str(tmp_path / "ks.json"))
        ks.enable(reason="武装", by="auto")
        applied = ks.disable(reason="恢复", by="ops", receipt=receipt)
        assert applied is authorized
        assert ks.is_enabled() is (not authorized)

    def test_receipt_vocabulary_reuses_the_single_ruler(self):
        from core.kill_switch import AUTHORIZED_DISABLE_RECEIPTS
        assert set(AUTHORIZED_DISABLE_RECEIPTS) <= set(TOGGLE_RECEIPTS)
        assert all(r.startswith("applied:") for r in AUTHORIZED_DISABLE_RECEIPTS)


class TestAuthorizedDisableRoundTrip:
    def test_authorized_disable_persists_provenance_and_restores(self, tmp_path):
        path = tmp_path / "ks.json"
        ks1 = KillSwitch(state_file=str(path))
        ks1.enable(reason="武装", by="auto")
        assert ks1.disable(reason="运营者下令", by="ops",
                           receipt=RECEIPT_APPLIED_PROOF,
                           # #375 起 actor 必须带授权门的结论，否则归因面不可信
                           actor={"actor_ip": "127.0.0.1", "actor_ua": "pytest",
                                  "actor_token_fp": "sha256:deadbeef",
                                  "actor_receipt": RECEIPT_APPLIED_PROOF}) is True
        data = _state(path)
        auth = data["authorization"]
        assert auth["receipt"] == RECEIPT_APPLIED_PROOF
        assert auth["pid"] > 0
        assert auth["actor"]["actor_token_fp"] == "sha256:deadbeef"
        assert KillSwitch(state_file=str(path)).is_enabled() is False

    def test_enable_clears_stale_authorization_block(self, tmp_path):
        path = tmp_path / "ks.json"
        ks = KillSwitch(state_file=str(path))
        ks.enable(reason="先武装", by="auto")
        ks.disable(reason="合法解除", by="ops", receipt=RECEIPT_APPLIED_PROOF)
        ks.enable(reason="再次武装", by="auto")
        assert _state(path).get("authorization", {}).get("receipt") != RECEIPT_APPLIED_PROOF

    def test_to_dict_exposes_receipt_for_the_visible_surface(self, tmp_path):
        ks = KillSwitch(state_file=str(tmp_path / "ks.json"))
        ks.enable(reason="武装", by="auto")
        ks.disable(reason="解除", by="ops", receipt=RECEIPT_APPLIED)
        assert ks.to_dict()["authorization"]["receipt"] == RECEIPT_APPLIED
