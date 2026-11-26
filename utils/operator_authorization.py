# -*- coding: utf-8 -*-
"""#355/#356：解除 KillSwitch 需要运营者授权，且每一次尝试都要能归因到人。

= 为什么存在 =
第 79 轮 13:08:44→13:09:15，实盘 L0 KillSwitch 被**网页按钮**解除，引擎 13:14:25 才自行
回武装 ⇒ 310.2 s 的空窗。三件事同时不对：

1. **没有授权面**：`POST /api/kill_switch/toggle {enable:false}` 走 `core/control_channel.py`
   到 `_handle_kill_switch_toggle`，全程不问「谁允许你的」；唯一调用方
   `static/dashboard_v2.html:2674 toggleKillSwitch` 是 `onclick`+`confirm`，即人的两次点击。
2. **没有归因面**：`data/control_audit.jsonl` 只记 `by=dashboard`——两个进程都叫这个名字，
   事后无法回答「是谁」。
3. **没有可见面**：解除告警是 **INFO** 级（`orchestration/scheduler/_agi_orchestrator.py:235`），
   而当时外部投递通道 0 条配置 ⇒ 削弱安全的动作在告警面上等于没发生。

运营者现行令是「KillSwitch 不得由人解除」。本模块把这条令变成代码：解除必须带运营者令牌
（`.env` 的 `KILLSWITCH_DISABLE_TOKEN`），令牌缺失或不符一律拒绝；同时把归因材料（来源 IP、
User-Agent、令牌的单向指纹）交给两个执行点——看板 HTTP 出口和引擎消费出口——**同一把尺**。

= 边界 =
- 纯函数：不读 `.env`、不写文件、不发告警、不碰事件循环（#338 族）。
- 令牌值**永不落盘、永不入日志**，只留 `sha256:` 前 8 位指纹；`KILLSWITCH_DISABLE_TOKEN`
  未设置时 fail-closed＝拒绝（这条令的默认态就是「人不许解除」）。
- enable（武装）永远放行：武装是往安全方向走，不该被授权面挡住。
"""
from __future__ import annotations

import hashlib
import hmac
import os
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple

__all__ = ["ENV_TOKEN_KEY", "TOGGLE_RECEIPTS", "authorize_toggle",
           "disable_proof", "verify_disable_proof", "constant_time_equals",
           "actor_fingerprint", "actor_record",
           "AUTHORIZED_DISABLE_RECEIPTS", "AUTHORIZATION_KEYS", "DISABLE_VERDICTS",
           "sign_disable", "verify_disable_block"]

#: 运营者令牌的 `.env` 键名。本模块只按键名取值，绝不打印值。
ENV_TOKEN_KEY = "KILLSWITCH_DISABLE_TOKEN"

RECEIPT_ENABLE_NOT_REQUIRED = "not_required:enable"
RECEIPT_APPLIED = "applied:operator_token"
RECEIPT_DENIED_ENV_UNSET = "denied:env_token_unset"
RECEIPT_DENIED_NOT_SUPPLIED = "denied:token_not_supplied"
RECEIPT_DENIED_MISMATCH = "denied:token_mismatch"
#: 引擎执行点的同族回执：控制通道里**不带令牌明文**，只带绑定 request_id 的一次性证明。
RECEIPT_DENIED_PROOF_UNSET = "denied:proof_env_unset"
RECEIPT_DENIED_PROOF_MISSING = "denied:proof_not_supplied"
RECEIPT_DENIED_PROOF_MISMATCH = "denied:proof_mismatch"
RECEIPT_APPLIED_PROOF = "applied:proof_verified"

#: 封闭回执集：词表外的结论即缺陷（与 #148/#230/#354 同一纪律）。
TOGGLE_RECEIPTS: Tuple[str, ...] = (
    RECEIPT_ENABLE_NOT_REQUIRED, RECEIPT_APPLIED, RECEIPT_DENIED_ENV_UNSET,
    RECEIPT_DENIED_NOT_SUPPLIED, RECEIPT_DENIED_MISMATCH,
    RECEIPT_DENIED_PROOF_UNSET, RECEIPT_DENIED_PROOF_MISSING,
    RECEIPT_DENIED_PROOF_MISMATCH, RECEIPT_APPLIED_PROOF,
)


def disable_proof(token: Optional[str], request_id: Optional[str]) -> str:
    """把令牌压成**绑定本次请求**的一次性证明：令牌明文永远不进控制通道、不进磁盘。

    换 request_id 就换证明（幂等门已按 request_id 去重，所以重放同一 request_id 也不会二次执行）。
    """
    if not token:
        return ""
    return "sha256:" + hashlib.sha256(
        f"{token}|{request_id or ''}".encode("utf-8")).hexdigest()[:32]


def verify_disable_proof(supplied_proof: Optional[str], request_id: Optional[str],
                         env_getter=os.environ.get) -> str:
    """引擎执行点用同一个尺子复核：从 env 令牌重算证明，与通道里带来的比对。"""
    expected_token = env_getter(ENV_TOKEN_KEY) or ""
    if not expected_token:
        return RECEIPT_DENIED_PROOF_UNSET
    if not supplied_proof:
        return RECEIPT_DENIED_PROOF_MISSING
    if _const_eq(supplied_proof, disable_proof(expected_token, request_id)):
        return RECEIPT_APPLIED_PROOF
    return RECEIPT_DENIED_PROOF_MISMATCH


def _const_eq(left: Any, right: Any) -> bool:
    """定长时间比较，且**对非 ASCII 输入返回 False 而不是抛异常**。

    `hmac.compare_digest` 对 str 会拒绝非 ASCII（TypeError）。这里比较的是授权判定：
    一次抛异常 = 拒绝路径不落审计行 = 归因面丢失。所以按 UTF-8 字节比，让「乱填」得到
    `denied:*` 而不是 500。
    """
    return hmac.compare_digest(str(left).encode("utf-8"), str(right).encode("utf-8"))


def constant_time_equals(left: Any, right: Any) -> bool:
    """`_const_eq` 的公开别名：授权比较必须定长时间且对非 ASCII 返回 False 而非抛异常。

    #388 的窗口验签要与 #375 的解除验签用**同一把尺**，所以这里导出别名，
    而不是让新模块自己再写一次 `hmac.compare_digest`。
    """
    return _const_eq(left, right)


def actor_fingerprint(token: Optional[str]) -> str:
    """令牌的单向指纹（8 位），用于事后归因；None/空串归一成 `none`。"""
    if not token:
        return "none"
    return "sha256:" + hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:8]


def authorize_toggle(enable: bool, supplied_token: Optional[str],
                     env_getter=os.environ.get) -> str:
    """返回 TOGGLE_RECEIPTS 之一。`enable=True`（武装）永远 `not_required:enable`。"""
    if enable:
        return RECEIPT_ENABLE_NOT_REQUIRED
    expected = env_getter(ENV_TOKEN_KEY) or ""
    if not expected:
        return RECEIPT_DENIED_ENV_UNSET
    if not supplied_token:
        return RECEIPT_DENIED_NOT_SUPPLIED
    if _const_eq(supplied_token, expected):
        return RECEIPT_APPLIED
    return RECEIPT_DENIED_MISMATCH


def actor_record(ip: Optional[str], user_agent: Optional[str],
                 receipt: str, supplied_token: Optional[str]) -> Dict[str, Any]:
    """归因材料：谁、从哪、用什么身份、结果如何。**不含令牌明文**。"""
    return {
        "actor_ip": ip or "unknown",
        "actor_ua": (user_agent or "unknown")[:120],
        "actor_token_fp": actor_fingerprint(supplied_token),
        "actor_receipt": receipt,
    }


# ── #375：磁盘侧的解除凭证 ─────────────────────────────────────
#
# #367 只查 `authorization.receipt` 是否落在词表内，而词表字符串是写在源码注释里的公开文本；
# `actor_token_fp` 又会在 `data/control_audit.jsonl` 与告警里明文出现（dashboard/risk_routes.py:307），
# 于是「抄得到的字符串」被当成了「凭证」。11-26 00:05:06 的 L0 解除就是这么留下的：
# 键集合 `receipt/actor(str)/actor_token_fp/request_id/applied_at` 与代码写出的
# `receipt/actor(dict)/pid/at` 完全不同，却没有被判出来。
#
# 收紧成一条：**解除块里必须有一个只有持有令牌者算得出的 proof**。
# proof = `disable_proof(token, request_id)`＝换 request_id 就换 proof（防重放），
# 令牌明文永不落盘；读侧用同一个 `disable_proof` 现算现比。令牌不在环境里 ⇒ 无人能证明持有
# ⇒ 磁盘声明的解除一律不成立（fail-closed，与「KillSwitch 不得由人解除」同向）。

#: #367/#375：磁盘上「已解除」只认这两条授权回执。词表收在授权模块，执行侧 import，不再各写一份。
AUTHORIZED_DISABLE_RECEIPTS: Tuple[str, ...] = (RECEIPT_APPLIED, RECEIPT_APPLIED_PROOF)

#: 解除块的封闭键集：缺键＝不是代码写的，多键＝同样。
AUTHORIZATION_KEYS: Tuple[str, ...] = ("receipt", "actor", "pid", "at", "request_id", "proof")

#: `verify_disable_block` 的结论词表（""＝凭证成立）。判据必须可枚举，否则回武装原因不可复盘。
DISABLE_VERDICTS: Tuple[str, ...] = ("", "key_set", "receipt", "pid", "at", "actor",
                                     "proof", "token_env_unset")

#: `at` 允许的未来偏移：实测跨源时钟 skew 11.7 s（#362），取整到 130 s，超过即视为伪造时间。
_AT_FUTURE_TOLERANCE = timedelta(seconds=130)


def sign_disable(receipt: str, actor: Optional[Dict[str, Any]], request_id: str,
                 token: Optional[str], pid: Optional[int] = None,
                 at: Optional[str] = None) -> Dict[str, Any]:
    """写出可验证的解除凭证（键集合必须等于 `AUTHORIZATION_KEYS`）。

    调用方没带 HTTP 归因记录时（CLI、控制通道裸指令）**合成**一条最小 actor 记录：
    令牌指纹取写侧自己手里的令牌，`actor_receipt` 与执行回执一致——凭证的可验证性
    由 proof 保证，不由「调用方记得传 actor」保证。
    """
    if not isinstance(actor, dict) or not actor:
        actor = {
            "actor_ip": "local", "actor_ua": "in-process",
            "actor_token_fp": actor_fingerprint(token), "actor_receipt": receipt,
        }
    return {
        "receipt": receipt,
        "actor": actor,
        "pid": int(pid) if isinstance(pid, int) and pid > 0 else 0,
        "at": at or datetime.now().isoformat(),
        "request_id": request_id or "",
        "proof": disable_proof(token, request_id),
    }


def verify_disable_block(block: Optional[Dict[str, Any]],
                         env_getter=os.environ.get) -> str:
    """磁盘状态自称「已解除」时的唯一判据；返回 DISABLE_VERDICTS 之一，""＝成立。"""
    if not isinstance(block, dict) or set(block.keys()) != set(AUTHORIZATION_KEYS):
        return "key_set"
    if block.get("receipt") not in AUTHORIZED_DISABLE_RECEIPTS:
        return "receipt"
    pid = block.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return "pid"
    try:
        at = datetime.fromisoformat(str(block.get("at")))
    except (TypeError, ValueError):
        return "at"
    now = datetime.now().astimezone() if at.tzinfo else datetime.now()
    if at > now + _AT_FUTURE_TOLERANCE:
        return "at"
    actor = block.get("actor")
    if not isinstance(actor, dict) or actor.get("actor_receipt") not in AUTHORIZED_DISABLE_RECEIPTS:
        # 非授权记录形状的 actor（字符串、别的门的结论、没有）＝归因面不可信
        return "actor"
    if block["receipt"] == RECEIPT_APPLIED and str(actor.get("actor_token_fp", "none")) == "none":
        # applied:operator_token 是「直接带令牌」那条路，指纹为 none 说明当时并没有令牌参与
        return "actor"
    token = (env_getter(ENV_TOKEN_KEY) or "") if callable(env_getter) else ""
    if not token:
        return "token_env_unset"
    if not _const_eq(str(block.get("proof") or ""),
                     disable_proof(token, block.get("request_id"))):
        return "proof"
    return ""

