"""P0 企业级升级：持久化全局 Kill Switch（软暂停开关）

对标 DE Shaw / Jump 的独立 Kill Switch 范式：
- 一键禁止所有「开仓」，平仓/减仓/止损/止盈等降风险信号照常放行（永不阻断降风险路径）
- fail-closed：状态持久化到磁盘，进程崩溃/重启后仍保持「关闭」，不自动恢复开仓
- 独立于 EmergencyCircuitBreaker 的「冷却自动恢复」，本开关不自动解除，需显式 disable

与 EmergencyCircuitBreaker 的区别（互补而非重复）：
- EmergencyCircuitBreaker：触发即全平 + 冷却期结束后自动恢复（应对瞬间极端行情）
- KillSwitch：软暂停（只禁开仓、允许平仓），手动解除才恢复 + 重启保持（应对需要人工介入的持续风险）

设计约束：本模块的业务侧依赖只有一条——`utils.operator_authorization` 的授权回执词表
（#367：磁盘状态必须带凭证，凭证的判据不能在本地另写一份）。其余仅依赖 utils.atomic_writer。
"""

import os
import json
import threading
import uuid
from datetime import datetime
from typing import Optional

from loguru import logger

from utils.atomic_writer import atomic_write_json

from utils.operator_authorization import (
    RECEIPT_APPLIED, RECEIPT_APPLIED_PROOF, RECEIPT_ENABLE_NOT_REQUIRED, ENV_TOKEN_KEY,
    AUTHORIZED_DISABLE_RECEIPTS as _AUTHORIZED_RECEIPTS, sign_disable, verify_disable_block,
)

# 触发历史最大保留条数（FIFO，防状态文件无限膨胀）
_MAX_HISTORY = 50

#: #367：磁盘上「已解除」只认这两条授权回执（与 `utils.operator_authorization` 同一词表，
#: 不在本文件另立一套字符串，否则又多一把可绕的尺）。#375 起词表本体搬到授权模块，这里只留别名。
AUTHORIZED_DISABLE_RECEIPTS = _AUTHORIZED_RECEIPTS

#: #388：武装**类别**的封闭词表。L0 的 `by` 是自由文本，而授权窗口必须区分
#: 「人为了交易按下的暂停键」与「刚刚爆掉的风险闸门」——后者任何窗口都不得压过。
ARM_CLASSES: tuple = ("risk_auto", "operator", "boot_fail_closed", "policy_expiry", "unknown")


def derive_arm_class(by: str) -> str:
    """从武装来源推出类别；认不出的来源一律 `unknown`（窗口侧按保守方向处理）。

    `policy_expiry` 是台账#388 的第 5 类：授权窗口到期后由链路自己重新按下的暂停键
    （`by=authorization_window*`）。它**不是**风险事件，所以新窗口可以覆盖它；
    而 `risk_auto` / `boot_fail_closed` 任何窗口都压不过（见
    `core/authorization_window.py:BLOCKING_ARM_CLASSES`）。
    """
    b = str(by or "").strip().lower()
    if b == "auto" or b.startswith("auto:"):
        return "risk_auto"
    if b.startswith("boot:"):
        return "boot_fail_closed"
    if b.startswith("authorization_window") or b in ("window_expiry", "policy_expiry"):
        return "policy_expiry"
    if b.startswith("operator") or b in ("dashboard", "cli", "manual", "agi", "web"):
        return "operator"
    return "unknown"


class KillSwitch:
    """持久化全局开仓暂停开关（fail-closed / 重启保持 / 平仓穿透 / 触发历史审计）。"""

    def __init__(self, state_file: Optional[str] = None, env_getter=None):
        # #375：读令牌的路子必须可注入（测试不许碰真实 .env／os.environ），且只按键名取值、
        # 永不打印值。判据本体在 utils/operator_authorization.verify_disable_block。
        self._env_getter = env_getter if callable(env_getter) else os.environ.get
        if state_file is None:
            state_file = os.path.join(
                os.path.dirname(os.path.dirname(__file__)),
                "data", "kill_switch_state.json",
            )
        self._state_file = state_file
        self._lock = threading.RLock()

        self._enabled = False
        self._reason = ""
        self._enabled_by = ""
        self._triggered_at: Optional[datetime] = None
        self._history: list = []
        self._authorization: dict = {}
        # #388：武装类别——授权窗口只能覆盖「人按下的暂停键」，不能覆盖风险自动武装或
        # 启动时的凭证失效（后者是篡改信号）。
        self._arm_class = "unknown"

        # P0: 状态变更通知回调（可选注入，不破坏零依赖设计）
        # 由 scheduler 注入 alert_manager 发送告警，运营者能感知 KillSwitch 被开启/关闭
        self._on_change_callbacks: list = []

        # 启动时从磁盘恢复（fail-closed：磁盘上若为 enabled，则保持 enabled）
        self._load()

    # ── 持久化 ─────────────────────────────────────────────
    def _arm_fail_closed(self, reason: str, by: str) -> None:
        """#367/#370 共用出口：磁盘状态不可信时回武装，并把这次判定本身留进历史。"""
        self._enabled = True
        self._reason = reason
        self._enabled_by = by
        self._arm_class = derive_arm_class(by)
        self._triggered_at = datetime.now()
        self._authorization = {}
        self._append_history("enable", reason, by)
        logger.critical(f"⛔ KillSwitch 回武装（fail-closed）: {reason}")
        self._save()

    def _load(self) -> None:
        try:
            if not os.path.exists(self._state_file):
                # #370：删除状态文件过去等于「默认解除」，是第四条无身份、无审计、
                # 连键集合指纹都不留的 L0 解除通道 ⇒ 缺失一律按武装处理。
                self._arm_fail_closed(
                    "状态文件缺失，保守禁开仓（#370）", "boot:file_missing")
                return
            with open(self._state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._enabled = bool(data.get("enabled", False))
            self._reason = data.get("reason", "") or ""
            self._enabled_by = data.get("enabled_by", "") or ""
            cls = str(data.get("arm_class") or "").strip().lower()
            self._arm_class = cls if cls in ARM_CLASSES else derive_arm_class(self._enabled_by)
            self._history = data.get("history", []) or []
            if not isinstance(self._history, list):
                self._history = []
            auth = data.get("authorization")
            self._authorization = auth if isinstance(auth, dict) else {}
            ts = data.get("triggered_at")
            if ts:
                try:
                    self._triggered_at = datetime.fromisoformat(ts)
                except (ValueError, TypeError):
                    self._triggered_at = None
            # #367：r81 手写的 `{"enabled": false, "enabled_by": "operator"}` 与代码写出的
            # 文件在旧版判据里同形。现在「已解除」必须带授权路径留下的回执。
            if not self._enabled:
                # #367 只查了词表；#375 要求「只有持有令牌者算得出」的 proof ＋ 封闭键集
                # ＋ 可归因 pid。11-26 00:05:06 那次手写的解除就是靠词表字符串混过关的。
                verdict = verify_disable_block(self._authorization, self._env_getter)
                if verdict:
                    keys = (sorted(self._authorization)
                            if isinstance(self._authorization, dict)
                            else type(self._authorization).__name__)
                    self._arm_fail_closed(
                        f"磁盘状态声明已解除但凭证不可验证（#367/#375 verdict={verdict}）："
                        f"reason={self._reason or '(空)'} "
                        f"receipt={self._authorization.get('receipt') if isinstance(self._authorization, dict) else '(非字典)'} "
                        f"keys={keys}",
                        "boot:unverifiable_disable")
                    return
            if self._enabled:
                logger.warning(
                    f"KillSwitch restored as ENABLED from disk (fail-closed): {self._reason}"
                )
        except Exception as e:
            # 读取失败时保守兜底（fail-closed）：宁可禁开仓，也不因状态未知而误放行
            logger.error(f"Failed to load KillSwitch state, defaulting to ENABLED (fail-closed): {e}")
            self._enabled = True
            self._reason = f"状态加载失败，保守禁开仓: {e}"

    def register_change_callback(self, callback) -> None:
        """注册状态变更回调：KillSwitch enable/disable 时通知（用于发送告警）。
        回调签名：callback(action: str, reason: str, by: str)
        """
        with self._lock:
            self._on_change_callbacks.append(callback)

    def _notify_change(self, action: str, reason: str, by: str) -> None:
        """触发所有注册的状态变更回调（异常不影响主流程）。"""
        for cb in self._on_change_callbacks:
            try:
                cb(action, reason, by)
            except Exception as e:
                logger.error(f"KillSwitch change callback error: {e}")

    def _append_history(self, action: str, reason: str, by: str) -> None:
        """追加一次触发/解除历史（FIFO 截断，防无限膨胀）。"""
        self._history.append({
            "action": action,
            "reason": reason,
            "by": by,
            "at": datetime.now().isoformat(),
        })
        if len(self._history) > _MAX_HISTORY:
            self._history = self._history[-_MAX_HISTORY:]

    def _save(self) -> None:
        data = {
            "enabled": self._enabled,
            "reason": self._reason,
            "enabled_by": self._enabled_by,
            # #388：类别随状态落盘，否则重启后窗口无从知道「这颗键是谁按下的」
            "arm_class": self._arm_class,
            "triggered_at": self._triggered_at.isoformat() if self._triggered_at else None,
            "history": self._history,
            # #367：解除必须随状态带凭证落盘（回执 + 归因 + pid），否则 `_load` 不认这个 `false`。
            "authorization": self._authorization,
            "saved_at": datetime.now().isoformat(),
        }
        if not atomic_write_json(self._state_file, data):
            logger.error(f"Failed to persist KillSwitch state to {self._state_file}")

    # ── 操作 ─────────────────────────────────────────────
    def enable(self, reason: str = "", by: str = "") -> None:
        """启用全局开关：禁止新开仓（平仓放行），并持久化。"""
        with self._lock:
            self._enabled = True
            self._reason = reason
            self._enabled_by = by
            self._arm_class = derive_arm_class(by)
            self._triggered_at = datetime.now()
            # 武装之后，上一次的解除凭证不再有意义（否则删文件/改 enabled 仍能蒙混过关）。
            self._authorization = {"receipt": RECEIPT_ENABLE_NOT_REQUIRED,
                                   "pid": os.getpid(), "at": datetime.now().isoformat()}
            self._append_history("enable", reason, by)
            self._save()
            callbacks = list(self._on_change_callbacks)
        logger.critical(
            f"⛔ Global KillSwitch ENABLED (新开仓已禁止，平仓照常): {reason or '(no reason)'}"
        )
        self._notify_change_with(callbacks, "enable", reason, by)

    def disable(self, reason: str = "", by: str = "", receipt: str = "",
                actor: Optional[dict] = None, request_id: str = "") -> bool:
        """解除全局开关：恢复新开仓，并持久化。

        #367：`receipt` 必须是 `AUTHORIZED_DISABLE_RECEIPTS` 之一，即调用方**已经**走过
        `utils.operator_authorization` 的运营者授权门。词表外一律拒绝并留 CRITICAL——
        这样「谁能解除 L0」的判据收在状态层，磁盘手写与代码漏调用都过不去。

        #375：写侧先自检——生成不出「读侧认得」的凭证（缺令牌、actor 不是授权记录）就当场拒绝，
        而不是落一个下次启动会被回武装的**假解除**：静默延迟失败比立即失败更坏。
        """
        if receipt not in AUTHORIZED_DISABLE_RECEIPTS:
            logger.critical(
                f"⛔ Global KillSwitch DISABLE 被拒（#367）: receipt={receipt or '(未提供)'} "
                f"by={by or '未声明'} —— 解除须走运营者授权门并带其回执")
            return False
        block = sign_disable(receipt, actor or {},
                             # #386：给了 rid 就原样落盘（与 control_audit 同源）；没给才自造，
                             # 且加 `self:` 前缀，让事后能看出这条链缺了哪一段。
                             request_id or f"self:{uuid.uuid4().hex}",
                             self._env_getter(ENV_TOKEN_KEY), os.getpid())
        verdict = verify_disable_block(block, self._env_getter)
        if verdict:
            logger.critical(
                f"⛔ Global KillSwitch DISABLE 被拒（#375 verdict={verdict}）: "
                f"by={by or '未声明'} receipt={receipt} —— 凭证不可验证"
                f"（KILLSWITCH_DISABLE_TOKEN 未配置，或 actor 不是授权门写出的记录）")
            return False
        with self._lock:
            self._enabled = False
            self._reason = reason or "手动解除"
            self._enabled_by = by
            self._arm_class = "unknown"   # #388：未武装时类别无意义，清空免得被窗口侧误用
            self._triggered_at = None
            self._authorization = block
            self._append_history("disable", self._reason, by)
            self._save()
            callbacks = list(self._on_change_callbacks)
        logger.warning(f"⚠️ Global KillSwitch DISABLED (开仓恢复，须运营者授权): {self._reason}"
                       f" by={by or '未声明'} receipt={receipt}")
        self._notify_change_with(callbacks, "disable", self._reason, by)
        return True

    @staticmethod
    def _notify_change_with(callbacks, action, reason, by):
        """在锁外触发回调，避免回调内部再调用 KillSwitch 方法导致死锁。"""
        for cb in callbacks:
            try:
                cb(action, reason, by)
            except Exception as e:
                logger.error(f"KillSwitch change callback error: {e}")

    def get_history(self) -> list:
        """返回触发/解除历史（最近 _MAX_HISTORY 条，供 Dashboard 复盘）。"""
        with self._lock:
            return list(self._history)

    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def get_arm_class(self) -> str:
        """#388：当前武装类别（risk_auto / operator / boot_fail_closed / unknown）。"""
        with self._lock:
            return self._arm_class if self._enabled else "unknown"

    def get_reason(self) -> str:
        with self._lock:
            return self._reason

    def get_triggered_at(self) -> Optional[datetime]:
        with self._lock:
            return self._triggered_at

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "enabled": self._enabled,
                "reason": self._reason,
                "enabled_by": self._enabled_by,
                "triggered_at": self._triggered_at.isoformat() if self._triggered_at else None,
                "history": list(self._history),
                "authorization": dict(self._authorization),
            }