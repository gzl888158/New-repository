# -*- coding: utf-8 -*-
"""#354 暂停所有权：一份暂停「是谁按的、谁能解除」只允许一把尺子回答。

= 为什么单独成模块 =
第 79 轮实盘读数（11-25 13:2x）确认了这条机制：引擎在权益基准读不到时按下暂停，并写死
理由串 `Equity baseline unavailable; trading remains paused`（落点 `risk/global_risk.py::start`
与 `::_check_account_risk`）。r79 时同一条串还是**自动解除的钥匙**（`start()` 与
`_monitor_loop()` 的基准重试分支各解一次），于是运营者的「保持暂停」会在账户鉴权恢复的
那一刻静默失效；而且更糟的是：boot 先自锁之后，`global_pause` 干预信号因为 `_is_paused`
已经为 True 而被 `_check_manual_controls` 忽略，**操作者连接管自己命令的机会都没有**。

第 80 轮按运营者下令把它改成「须显式 resume」。所有权与解除资格一旦成为行为契约，就不能
再由三处各自拼字符串：r79 的判据就是从磁盘快照的理由串反推所有权的，字符串一漂移，判据
就从「缺陷」读成「结论」。故把谓词收在这里，`risk/global_risk.py`（引擎写侧）、
`utils/account_alignment.py`（对齐判据）、看板读侧共用。

= 边界 =
纯谓词：不读文件、不写文件、不碰事件循环（#338 族：只读工具接线时必须按写主审计它）。
词表封闭：所有权五值、解除/接管回执各一集，词表外即缺陷（与 #148/#230 同一纪律）。
r137（E2）：风险类处置（回撤/日/时/周亏/连亏/紧急回撤）从 `engine:other_reason` 里
拆出专属 owner `engine:risk_drawdown`，子码表封闭登记；本轮只拆所有权词表，
**不开新解除通道**——风险类 resume/claim 仍是硬暂停回执（fail-closed 方向不变）。
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

__all__ = [
    "EQUITY_SELF_PAUSE_REASON", "EQUITY_SELF_PAUSE_PREFIX", "OPERATOR_CLAIM_PREFIX",
    "OWNER_ENGINE_EQUITY", "OWNER_ENGINE_RISK", "OWNER_OPERATOR", "OWNER_ENGINE_OTHER",
    "OWNER_UNKNOWN", "PAUSE_OWNERS", "RISK_PAUSE_SUBCODES",
    "RESUME_RECEIPTS", "CLAIM_RECEIPTS",
    "pause_owner", "is_equity_self_lock", "operator_claim", "risk_pause_subcode",
    "classify_resume", "classify_pause_claim",
]

#: 引擎自锁时写入的完整理由串（引擎写侧必须用这个常量，不得再手抄）。
EQUITY_SELF_PAUSE_REASON = "Equity baseline unavailable; trading remains paused"
#: 匹配前缀： bankruptcy 之类的其它保护性暂停（`Account equity ... <= 0`）不能被误判成自锁，
#: 但同族文案（截断/追加后缀的历史行）仍应归给引擎。
EQUITY_SELF_PAUSE_PREFIX = "Equity baseline unavailable"
#: 运营者经 `global_pause` 干预信号接管后的理由前缀（r79 前 `_check_alert_intervention` 的原形状）。
OPERATOR_CLAIM_PREFIX = "[干预·"

OWNER_ENGINE_EQUITY = "engine:equity_baseline"
OWNER_ENGINE_RISK = "engine:risk_drawdown"
OWNER_OPERATOR = "operator:intervention"
OWNER_ENGINE_OTHER = "engine:other_reason"
OWNER_UNKNOWN = "unknown:no_reason"
PAUSE_OWNERS: Tuple[str, ...] = (
    OWNER_ENGINE_EQUITY, OWNER_ENGINE_RISK, OWNER_OPERATOR, OWNER_ENGINE_OTHER, OWNER_UNKNOWN,
)

#: r137（E2）：风险类暂停的子码表（前缀匹配；引擎写侧的理由串是唯一写点，
#: 这里只做只读分类——词表外的风险理由一律落回 other/unknown，不许临时发明子码）。
RISK_PAUSE_SUBCODES: Dict[str, str] = {
    "Max drawdown exceeded": "max_drawdown",
    "Daily max loss exceeded": "daily_loss",
    "Hourly max loss exceeded": "hourly_loss",
    "Weekly max loss exceeded": "weekly_loss",
    "Consecutive losses": "consecutive_losses",
    "Emergency drawdown protection": "emergency_drawdown",
}

#: `global_resume` 的封闭回执集：`applied:` 之后才允许真的解除。
RESUME_APPLIED_INTERVENTION = "applied:intervention_claim"
RESUME_APPLIED_EQUITY_LOCK = "applied:equity_self_lock"
RESUME_REJECTED_NOT_PAUSED = "rejected:not_paused"
RESUME_REJECTED_BASELINE = "rejected:baseline_unavailable"
RESUME_REJECTED_HARD_PAUSE = "rejected:pause_not_operator_resumable"
RESUME_RECEIPTS: Tuple[str, ...] = (
    RESUME_APPLIED_INTERVENTION, RESUME_APPLIED_EQUITY_LOCK,
    RESUME_REJECTED_NOT_PAUSED, RESUME_REJECTED_BASELINE, RESUME_REJECTED_HARD_PAUSE,
)

#: `global_pause` 的封闭回执集。
CLAIM_APPLIED_FRESH = "applied:not_paused"
CLAIM_APPLIED_TAKEOVER = "applied:took_ownership_from_engine"
CLAIM_SKIPPED_ALREADY_OPERATOR = "skipped:already_operator_owned"
CLAIM_SKIPPED_HARD_PAUSE = "skipped:protected_by_hard_pause"
CLAIM_RECEIPTS: Tuple[str, ...] = (
    CLAIM_APPLIED_FRESH, CLAIM_APPLIED_TAKEOVER,
    CLAIM_SKIPPED_ALREADY_OPERATOR, CLAIM_SKIPPED_HARD_PAUSE,
)


def is_equity_self_lock(pause_reason) -> bool:
    """这份暂停是不是「引擎因为读不到权益基准自己按下的」。"""
    return str(pause_reason or "").startswith(EQUITY_SELF_PAUSE_PREFIX)


def is_operator_claim(pause_reason) -> bool:
    """这份暂停是不是运营者经干预信号按下的（或接管过的）。"""
    return str(pause_reason or "").startswith(OPERATOR_CLAIM_PREFIX)


def risk_pause_subcode(pause_reason) -> Optional[str]:
    """风险类暂停的子码（RISK_PAUSE_SUBCODES 封闭集）；非风险类返回 None，绝不吞并。"""
    text = str(pause_reason or "")
    if not text:
        return None
    for prefix, subcode in RISK_PAUSE_SUBCODES.items():
        if text.startswith(prefix):
            return subcode
    return None


def pause_owner(pause_reason, is_paused: bool = True) -> str:
    """返回 PAUSE_OWNERS 之一。未暂停时所有权无意义，也照样给封闭值。"""
    if not is_paused:
        return OWNER_UNKNOWN
    if is_operator_claim(pause_reason):
        return OWNER_OPERATOR
    if is_equity_self_lock(pause_reason):
        return OWNER_ENGINE_EQUITY
    if risk_pause_subcode(pause_reason):
        return OWNER_ENGINE_RISK
    return OWNER_ENGINE_OTHER if str(pause_reason or "") else OWNER_UNKNOWN


def operator_claim(source: str, reason: str) -> str:
    """接管后的理由串（保持 r79 前 `_check_alert_intervention` 的历史形状，看板与 #322 措辞按它渲染）。"""
    return f"{OPERATOR_CLAIM_PREFIX}{source or 'unknown'}] {reason or '运营者下令暂停'}"


def classify_resume(pause_reason, is_paused: bool, baseline_available: bool) -> str:
    """解除暂停的资格判定（#354 的正面）：只有运营者按下的、或引擎自锁且基准已真实的，
    才允许解除；其它保护性暂停（破产、回撤）一律拒绝，且拒绝也要有封闭回执。

    `baseline_available` 是「权益基准现在读得到吗」——自锁暂停只有在基准可用时解除才有意义，
    基准仍不可读就解除等于把风控算术交给空气（#352 的同一条教训）。
    """
    if not is_paused:
        return RESUME_REJECTED_NOT_PAUSED
    if is_operator_claim(pause_reason):
        return RESUME_APPLIED_INTERVENTION
    if is_equity_self_lock(pause_reason):
        return (RESUME_APPLIED_EQUITY_LOCK if baseline_available
                else RESUME_REJECTED_BASELINE)
    return RESUME_REJECTED_HARD_PAUSE


def classify_pause_claim(pause_reason, is_paused: bool) -> str:
    """按下暂停的资格判定（#354 的反面）：运营者必须能从引擎手里接管所有权。"""
    if not is_paused:
        return CLAIM_APPLIED_FRESH
    if is_operator_claim(pause_reason):
        return CLAIM_SKIPPED_ALREADY_OPERATOR
    if is_equity_self_lock(pause_reason):
        return CLAIM_APPLIED_TAKEOVER
    return CLAIM_SKIPPED_HARD_PAUSE
