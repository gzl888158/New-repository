# -*- coding: utf-8 -*-
"""r85（台账#375）：磁盘上的「已解除」必须带**只有令牌持有者算得出**的东西。

= 实盘成因（原件 docs/ops/_r85_killswitch_state_1126.json，取证不是推测）=
#367 把判据从「声明没暂停就算没暂停」升到「`authorization.receipt` 必须在
`AUTHORIZED_DISABLE_RECEIPTS` 词表内」，但词表里的字符串是我自己写在源码注释里的公开文本。
11-26 00:05:06 那次 L0 解除留下的块是
`{"receipt": "applied:operator_token", "actor": "r83", "actor_token_fp": "306ca828",
  "request_id": "r83_user_authorized_disable_l0", "applied_at": ...}`，
而 `core/kill_switch.py:disable()` 写出的键集合是
`{"receipt", "actor"(dict), "pid", "at"}`——**键名不同、actor 类型不同、没有 pid**。
⇒ 该文件不是代码写的（#367 的键形状判据当场可判），而 #367 仍放行了它，因为它只查词表。
更要紧的是 `actor_token_fp` 取自令牌，而这个指纹**在 `data/control_audit.jsonl` 与告警里是明文**
（`dashboard/risk_routes.py:307`）⇒ 抄得到指纹 ≠ 持有令牌，#367 的「凭证」是一串可抄的字符。
后果：任何能写 `data/kill_switch_state.json` 的进程／人，都能在不接触令牌、不经过
`/api/kill_switch/toggle` 授权门、不留 pid 的情况下让引擎带着「已解除」启动＝第四条无身份通道，
而我方此前的表述是「解除 L0 需要运营者令牌」——这条令目前只是**约定**，不是**判据**。

= 本文件的判据 =
* 解除块的键集合是封闭集（缺键、多键都算伪造），且判据函数只在
  `utils/operator_authorization.py` 定义一处；`core/kill_switch.py` 不许再写一份尺子
  （不许出现 sha256/hmac 字样，必须 import 判据）。
* 「已解除」要成立，proof 必须能用 `.env` 里的 `KILLSWITCH_DISABLE_TOKEN` 现算现比——
  抄来的指纹过不去，令缺失时一律回武装（fail-closed）。
* `pid` 必须是正整数（可归因到进程）、`at` 必须可解析且不早于自身时间线、不来自未来。
* `actor_token_fp` 不得是 `none`（即当时确有令牌参与），且 `actor_receipt` 必须与
  `receipt` 一致（授权层与执行层各说各话＝不可归因）。
* 写侧自检：进程里没有令牌 ⇒ 算不出 proof ⇒ `disable()` 当场返回 False，
  不留一个「下次重启才被回武装」的假解除。调用方没带 HTTP 归因记录时，`sign_disable`
  合成最小 actor 记录（指纹取写侧自己的令牌）——可验证性靠 proof，不靠调用方记得传参。
* 配对判据（#369 纪律）：**武装（enable）永远不需要凭证**——收紧解除面不许把安全方向
  的动作也挡住。本文件 test_ 定义 13 个，全部走新分支（verify ×6、写侧自检 ×2、
  装载侧 ×2、import 面 ×1、词表 ×1、写站点封闭集 ×1）。
"""
import json
import os
import sys
import tempfile
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from core.kill_switch import KillSwitch  # noqa: E402
from utils.operator_authorization import (  # noqa: E402
    ENV_TOKEN_KEY, RECEIPT_APPLIED, RECEIPT_ENABLE_NOT_REQUIRED,
    actor_record, disable_proof, verify_disable_block,
    AUTHORIZATION_KEYS, DISABLE_VERDICTS,
)

TOKEN = "unit-test-token-not-a-real-secret-0000"


def _state(path, payload):
    """把一份状态写到指定文件（测试目录，绝不碰真实 data/）。"""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    return path


def _switch(path, token=TOKEN):
    return KillSwitch(state_file=path, env_getter=lambda k, t=token: t if k == ENV_TOKEN_KEY else None)


def _genuine_block(pid=4242, request_id="req-1", actor_name="operator"):
    actor = actor_record("127.0.0.1", "pytest", RECEIPT_APPLIED, TOKEN)
    return {
        "receipt": RECEIPT_APPLIED,
        "actor": actor,
        "pid": pid,
        "at": datetime.now().isoformat(),
        "request_id": request_id,
        "proof": disable_proof(TOKEN, request_id),
    }


# ---------------------------------------------------------------------------
# 1. 判据函数本身
# ---------------------------------------------------------------------------
def test_verifier_accepts_a_signed_block():
    assert verify_disable_block(_genuine_block(), lambda k: TOKEN) == "", "真凭证被拒＝把运营者关在门外"


def test_verifier_rejects_the_forged_shape_that_worked_on_11_26():
    """00:05:06 那个块逐字搬进来：#367 当时放行了它，本判据必须拒。"""
    forged = {"receipt": "applied:operator_token", "actor": "r83",
              "actor_token_fp": "306ca828", "request_id": "r83_user_authorized_disable_l0",
              "applied_at": "2026-11-26T00:05:06.812407"}
    verdict = verify_disable_block(forged, lambda k: TOKEN)
    assert verdict, f"抄来的指纹＋公开词表字符串又算凭证了：{verdict!r}"
    assert verdict in {"key_set", "receipt", "pid", "at", "actor", "proof"}, verdict


def test_verifier_rejects_extra_and_missing_keys():
    for name, block in (
        ("extra", {**_genuine_block(), "operator_note": "trust me"}),
        ("missing_pid", {k: v for k, v in _genuine_block().items() if k != "pid"}),
        ("no_proof", {k: v for k, v in _genuine_block().items() if k != "proof"}),
    ):
        assert verify_disable_block(block, lambda k: TOKEN), f"{name} 形状没被判掉"


def test_verifier_needs_the_token_at_read_time():
    """令牌不在进程环境里＝没人能证明持有它 ⇒ 磁盘声明的解除一律不成立。"""
    assert verify_disable_block(_genuine_block(), lambda k: None) == "token_env_unset"


def test_proof_is_bound_to_the_request_id():
    block = _genuine_block(request_id="req-1")
    block["request_id"] = "req-2"  # 换个 request_id 重放同一 proof
    assert verify_disable_block(block, lambda k: TOKEN) == "proof"


def test_actor_and_receipt_must_agree():
    block = _genuine_block()
    block["actor"] = {**block["actor"], "actor_receipt": "not_required:enable"}
    assert verify_disable_block(block, lambda k: TOKEN) == "actor"
    block2 = _genuine_block()
    block2["actor"] = {**block2["actor"], "actor_token_fp": "none"}
    assert verify_disable_block(block2, lambda k: TOKEN) == "actor"


# ---------------------------------------------------------------------------
# 2. 装载侧：写进去的必须验得回来
# ---------------------------------------------------------------------------
def test_signed_disable_survives_reload():
    with tempfile.TemporaryDirectory() as td:
        ks = _switch(os.path.join(td, "kill_switch_state.json"))
        ks.enable("test arm", "pytest")   # 武装不需要凭证（#375 的配对判据）
        assert ks.disable("test unarm", "operator", receipt=RECEIPT_APPLIED,
                         actor=actor_record("127.0.0.1", "pytest", RECEIPT_APPLIED, TOKEN),
                         request_id="req-reload") is True
        reloaded = _switch(os.path.join(td, "kill_switch_state.json"))
        assert not reloaded.is_enabled(), "代码路径写的解除被自己回武装＝运营者也开不了"


def test_disable_without_a_token_fails_at_write_time():
    """写侧自检（#375）：进程没令牌 ⇒ 算不出 proof ⇒ 解除当场失败，
    而不是落一个下次启动被回武装的假解除（静默延迟比立即拒绝更坏）。"""
    with tempfile.TemporaryDirectory() as td:
        ks = KillSwitch(state_file=os.path.join(td, "kill_switch_state.json"),
                        env_getter=lambda k: None)
        ks.enable("arm", "pytest")
        assert ks.disable("no token", "operator", receipt=RECEIPT_APPLIED,
                          actor=actor_record("1", "ua", RECEIPT_APPLIED, TOKEN),
                          request_id="req-notoken") is False
        assert ks.is_enabled(), "被拒的解除却把开关放下了＝拒绝只是装饰"


def test_forged_file_rearms_and_leaves_attributable_history():
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "kill_switch_state.json")
        forged = {"enabled": False, "reason": "r83: 用户授权",
                  "enabled_by": "r83",
                  "authorization": {"receipt": "applied:operator_token", "actor": "r83",
                                    "actor_token_fp": "306ca828",
                                    "request_id": "r83_user_authorized_disable_l0",
                                    "applied_at": datetime.now().isoformat()},
                  "history": []}
        ks = _switch(_state(path, forged))
        assert ks.is_enabled(), "手写文件又免检通过了（#375 复发）"
        last = ks.get_history()[-1]
        assert last["by"] == "boot:unverifiable_disable", last
        assert last["action"] == "enable", last
        assert "key_set" in last["reason"], f"回武装原因没带判据结论＝事后不可复盘：{last}"


def test_enable_never_needs_a_credential():
    """收紧解除面（#375）不许把安全方向的动作也挡住：enable 永远免检。"""
    with tempfile.TemporaryDirectory() as td:
        path = _state(os.path.join(td, "kill_switch_state.json"),
                      {"enabled": False, "authorization": _genuine_block(), "history": []})
        ks = KillSwitch(state_file=path, env_getter=lambda k: None)  # 无令牌：文件回武装也无妨
        ks.enable("risk", "operator")
        assert ks.is_enabled()
        reloaded = _switch(path)
        assert reloaded.is_enabled(), "武装状态没持久化＝重启即开仓"


# ---------------------------------------------------------------------------
# 3. 尺子只有一把
# ---------------------------------------------------------------------------
def test_kill_switch_does_not_own_a_second_ruler():
    src = os.path.join(ROOT, "core", "kill_switch.py")
    with open(src, encoding="utf-8") as f:
        text = f.read()
    assert "verify_disable_block" in text, "装载侧没 import 判据＝又写了一份本地尺"
    for banned in ("sha256", "hmac", "hashlib"):
        assert banned not in text, f"kill_switch.py 里出现了 {banned}＝凭证判据增殖"
    assert "os.environ.get(" not in text, "读令牌的路子必须收在授权模块（env_getter 注入）"


def test_authorization_key_set_is_declared_once():
    src = os.path.join(ROOT, "utils", "operator_authorization.py")
    with open(src, encoding="utf-8") as f:
        text = f.read()
    assert text.count("AUTHORIZATION_KEYS") >= 2, "声明了没被用＝词表形同虚设"
    assert text.count("AUTHORIZATION_KEYS") >= 2, "声明了没被用＝词表形同虚设"
    assert set(AUTHORIZATION_KEYS) == {"receipt", "actor", "pid", "at", "request_id", "proof"}
    assert set(DISABLE_VERDICTS) == {"", "key_set", "receipt", "pid", "at", "actor", "proof",
                                     "token_env_unset"}, "判据结论集增殖＝不可归因的第三种答案"
    assert "def verify_disable_block(" in text and text.count("def verify_disable_block(") == 1


_READONLY_STATE_READERS = {"_read_live_json", "read_json_opt"}


def _readonly_exemption_holds(rel: str) -> bool:
    """文件级谓词把「只读 L0 判据 ＋ 用 atomic_write_json 写自有产物」的文件误归入写侧。

    对登记豁免的文件，用 AST 证明 `kill_switch_state.json` 字面量只作为只读读取函数
    （`_read_live_json(...)` / `read_json_opt(...)`，含路径拼接参数）的参数出现，
    否则豁免不成立、门禁照红。
    """
    import ast as _ast
    path = os.path.join(ROOT, rel.replace("/", os.sep))
    with open(path, encoding="utf-8") as f:
        tree = _ast.parse(f.read())
    mentioned_in_read_call = False
    for node in _ast.walk(tree):
        if not isinstance(node, _ast.Call):
            continue
        args = list(node.args) + [kw.value for kw in node.keywords]
        has_literal = any(
            isinstance(sub, _ast.Constant) and sub.value == "kill_switch_state.json"
            for arg in args for sub in _ast.walk(arg)
        )
        if not has_literal:
            continue
        fn = node.func
        if isinstance(fn, _ast.Attribute):
            fname = fn.attr
        elif isinstance(fn, _ast.Name):
            fname = fn.id
        else:
            fname = None
        if fname not in _READONLY_STATE_READERS:
            return False
        mentioned_in_read_call = True
    return mentioned_in_read_call


def test_only_the_kill_switch_class_writes_the_state_file():
    """写 L0 状态文件的站点是封闭集（谓词＝同文件里同时出现状态文件名与 `atomic_write_json`）。

    披露：这是**文件级**谓词，不是调用点级——新增写侧必须在这里显式登记角色，
    否则 `writers` 这条断言就红。只读侧（看板状态读取、runner 镜像、对齐探针）另计，
    它们能把「已解除」读出来给人看，但改不了判据。
    """
    import subprocess
    out = subprocess.run(["git", "-C", ROOT, "grep", "-l", "kill_switch_state", "--", "*.py"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    writers, readers = [], []
    for rel in sorted(out.split()):
        if rel.startswith(("tests/", "scripts/")):
            continue
        with open(os.path.join(ROOT, rel.replace("/", os.sep)), encoding="utf-8") as f:
            src = f.read()
        (writers if "atomic_write_json" in src else readers).append(rel)
    # 第 115 轮登记（qbot 纸面引擎，commit 86cd3b2/24aaf5b）：`qbot/supervisor.py` 以
    # `_read_live_json("kill_switch_state.json")` 只读 L0 判据做护栏检查，同文件 import
    # `atomic_write_json` 仅用于写 qbot 自有巡检产物（supervisor.py:249/307 的
    # `_live_state_path`/`_live_status_path`）。文件级谓词将其误归写侧；豁免以 AST 谓词
    # 为条件（字面量必须只出现在 `_read_live_json` 调用参数中），不成立即红。
    registered_readonly = {
        "qbot/supervisor.py": "只读 L0 判据；atomic_write_json 仅写 qbot 自有产物（AST 为证）",
        # qbot 实盘运行器 `_disk_gate` 以 `read_json_opt(self.data_dir / "kill_switch_state.json")`
        # 只读 L0 判据；同文件 import atomic_write_json 仅写 qbot 自有 journal/heartbeat/halt 产物。
        "qbot/live_runner.py": "只读 L0 判据（read_json_opt）；atomic_write_json 仅写 qbot 自有产物（AST 为证）",
    }
    for rel in list(writers):
        if rel in registered_readonly:
            assert _readonly_exemption_holds(rel), (
                f"{rel} 登记为只读豁免，但 AST 谓词不成立（理由：{registered_readonly[rel]}）"
            )
            writers.remove(rel)
    assert writers == ["core/kill_switch.py"], f"多了一个写 L0 状态文件的站点：{writers}"
    # 第 86 轮登记：`dashboard/authorization_routes.py` 是**只读**新增站点（授权窗口的 GET 要
    # 读 arm_class 判「风险在位」），它 import `_read_kill_switch_state` 因而命中关键词。
    # 新增只读站点登记：`dashboard/trading_health_view.py` 读取 L0 状态生成交易健康视图；
    # `qbot/live_exec.py` preflight 以 `read_json_opt` 只读 L0 状态。两者均无写侧代码。
    # 写侧仍只有 `core/kill_switch.py` 一处——判据没被第二把尺复制。
    assert readers == ["dashboard/authorization_routes.py", "dashboard/risk_routes.py",
                       "dashboard/trading_health_view.py", "live/runner.py",
                       "qbot/live_exec.py", "utils/account_alignment.py"], (
        f"只读面集合变了：{readers}")
