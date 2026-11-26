"""运营者授权窗口 AuthorizationWindow（台账#388，第 86 轮）
=========================================================

= 为什么存在 =
现行令是「KillSwitch 不得由人解除」，其代价在第 85 轮暴露得最清楚：L0 一旦武装，
**任何**开仓都要运营者亲手推一次解除，而解除是永久的——解除之后系统就一直开着，
直到某个风险事件再次自动武装它。第 85 轮 07:50 那次解除就是这条死路的实证：
L0 状态文件（`data/` 下那份，写侧只有 `core/kill_switch.py` 一处）至今 `enabled=false`，
之后出不出单完全取决于「有没有人记得再武装」。

运营者 11-26 给出的链路把这件事换成了**有边界的时间窗**：

    L0 保持武装 ⇒ 其余闸门全过的信号进入 L0 判据 ⇒
      · 不在有效窗口：入持久队列 + 告警 + 等待授权；
      · 在预先下发的有效窗口内：#386 绑 rid → #375 验 proof → proof_verified 才自动下单；
        verdict 否决：写审计、归档、不下单；
      · 窗口超时：立刻停止消费队列并重新启用 L0 阻断。

于是「人」不再需要解除熔断，只需要**限时、限范围、限量**地授权一次。

= 三条判据（每条都对应一次实盘事故或一次可预见的绕过） =
1. **凭证必须只有持令牌者能造**：proof = `disable_proof(token, f"{window_id}|{expires_at}")`，
   即把端点一起绑进证明。只绑 window_id 的话，改一下 `expires_at` 就能把 10 分钟窗
   变成 10 天——#375 的教训正是「抄得到的字符串被当成凭证」。
2. **一切不可信皆 fail-closed**：没有窗口文件 / 键集合不对 / 令牌不在环境 / proof 不符 /
   还没到 starts_at / 已过 expires_at / 超出 scope / 用完额度 ⇒ verdict 非空，
   执行侧一律按「不在窗口」处理，绝不因判据失败而放行开仓。
3. **窗口不能压过真实风险**：L0 若是被风险事件自动武装（`arm_class=risk_auto`，见
   `core/kill_switch.py`），窗口**无效**。授权窗口授权的是「人为了交易而按下的那颗暂停键」，
   不是「刚刚爆掉的风险闸门」。这条是对运营者原文的一处收紧，写在 verdict 词表里可复盘。

= 边界 =
- 本模块只依赖 `utils.operator_authorization`（授权本体）、`utils.atomic_writer`（落盘）、
  `core.control_audit`（举证）与 `utils.status_file`（四态读数），不 import 行情/交易对象。
- 令牌值永不落盘、永不入日志，只留 `disable_proof` 的单向摘要与 `actor_token_fp`。
- 额度用量与窗口同文件落盘：重启**不刷新**额度（否则重启就是第二次授权）。
"""
from __future__ import annotations

import os
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from loguru import logger

from utils.operator_authorization import (
    ENV_TOKEN_KEY, RECEIPT_APPLIED_PROOF, actor_fingerprint, constant_time_equals,
    disable_proof,
)

NAME = "authorization_window.json"

#: 磁盘窗口块的封闭键集：缺键＝不是代码写的，多键＝同样（#375 同一纪律）。
WINDOW_KEYS: tuple = (
    "window_id", "request_id", "issued_at", "starts_at", "expires_at",
    "scope", "limits", "reason", "actor", "pid", "proof",
)

#: `verify()` 的结论词表。""＝窗口有效；其余每一条都必须能落进审计行。
WINDOW_VERDICTS: tuple = (
    "",                      # 有效
    "no_window",             # 从没下发过（文件缺失/空）
    "key_set",               # 磁盘键集合不是代码写出的那份
    "not_started",           # 还没到 starts_at
    "expired",               # 已过 expires_at
    "proof",                 # proof 与 (window_id, expires_at) 重算不符＝被改动
    "token_env_unset",       # 环境里没有令牌 ⇒ 无人能证明持有
    "pid",                   # pid 不可信（非正整数）＝手写件
    "actor",                 # 归因记录不是授权门写出的形状
    "risk_trip_active",      # L0 是风险事件自动武装的，窗口不压过真实风险（判据 3）
    "out_of_scope",          # symbol/strategy 不在本次授权范围内
    "quota_orders",          # 订单额度用完
    "quota_notional",        # 名义金额度用完
    "state_unreadable",      # 文件读不出来/JSON 坏了（fail-closed）
    "revoked",               # 已被撤销
    "audit_unavailable",     # 闸门侧：放行举证写不上 ⇒ 宁可不放行（#388 判据 2）
)

#: 台账#388：「等待类」verdict——不是这笔不行，而是还没授权，所以值得排队等窗口。
#: 词表外的 verdict 都是「这次授权不覆盖你」（额度/范围/凭证/风险在位），排队也不会轮到，
#: 因此闸门侧对它们做**归档**（`signal_archived`）而不是入队，避免队列里堆满注定不执行的信号。
DEFERRABLE_VERDICTS: tuple = ("no_window", "expired", "not_started")

#: 落盘方式：默认最长窗口与默认额度（保守值，放宽必须显式传参）
DEFAULT_MAX_DURATION_S = 3600.0
HARD_MAX_DURATION_S = 4 * 3600.0
DEFAULT_MAX_ORDERS = 10
DEFAULT_MAX_NOTIONAL_USDT = 10.0

__all__ = ["NAME", "WINDOW_KEYS", "WINDOW_VERDICTS", "DEFERRABLE_VERDICTS", "AuthorizationWindow",
           "window_proof", "default_window_path"]


def default_window_path(path: Optional[str] = None) -> Optional[str]:
    """默认落盘 = 仓库 `data/authorization_window.json`；pytest 会话里是 None（#338 同族）。"""
    from utils.status_file import default_data_path

    if path:
        return os.path.abspath(path)
    return default_data_path(NAME)


def window_proof(token: Optional[str], window_id: str, expires_at: str) -> str:
    """证明＝`disable_proof(token, "<window_id>|<expires_at>")`：把端点一起绑进去。

    复用授权模块那一把尺（`disable_proof`），不另写哈希；换 window_id 或改 expires_at
    都会让证明对不上，所以「把 10 分钟窗改成 10 天」在验签这一步就死。
    """
    if not token:
        return ""
    return disable_proof(token, f"{window_id or ''}|{expires_at or ''}")


class AuthorizationWindow:
    """限时/限范围/限量的开仓授权窗口（磁盘持久、令牌可验、判据可枚举）。"""

    def __init__(self, path: Optional[str] = None, env_getter=None, audit=None,
                 kill_switch=None):
        self._path = path
        self._env_getter = env_getter if callable(env_getter) else os.environ.get
        self._audit = audit                      # 可注入的 append_control_audit
        self._kill_switch = kill_switch          # 读 arm_class 用（判据 3）
        self._lock = threading.RLock()

    # ── 磁盘 ──────────────────────────────────────────────
    def _resolved_path(self) -> Optional[str]:
        return default_window_path(self._path)

    def _read(self) -> Dict[str, Any]:
        target = self._resolved_path()
        if not target or not os.path.exists(target):
            return {}
        try:
            import json
            with open(target, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as e:
            logger.warning(f"[AUTHZ-WINDOW] 状态文件不可读（fail-closed 视为无窗口）: {e}")
            return {"_unreadable": True}
        return data if isinstance(data, dict) else {"_unreadable": True}

    def _write(self, block: Dict[str, Any]) -> bool:
        from utils.atomic_writer import atomic_write_json

        target = self._resolved_path()
        if target is None:
            logger.warning("[AUTHZ-WINDOW] 测试会话禁写默认路径，本次窗口未落盘（#338）")
            return False
        ok = atomic_write_json(target, block)
        if not ok:
            logger.error(f"[AUTHZ-WINDOW] 窗口落盘失败: {target}")
        return ok

    def _audit_row(self, action: str, payload: Dict[str, Any], result: str,
                   request_id: str = "", source: str = "core.authorization_window") -> None:
        """举证走唯一出口 `control_audit.jsonl`，rid 与窗口同源（#386 同一纪律）。"""
        try:
            if self._audit is not None:
                self._audit(action=action, payload=payload, result=result,
                            request_id=request_id, source=source)
                return
            from core.control_audit import append_control_audit
            append_control_audit(action, payload, result, request_id=request_id, source=source)
        except Exception as e:
            # 审计写不上＝这条链无法举证 ⇒ 判据一律失败（fail-closed），并留 CRITICAL
            logger.critical(f"[AUTHZ-WINDOW] 审计落盘失败，按不可信处理: {e}")
            raise

    # ── 下发 / 撤销 ───────────────────────────────────────
    def issue(self, *, expires_in_s: float = 600.0, starts_in_s: float = 0.0,
              symbols: Optional[List[str]] = None, strategies: Optional[List[str]] = None,
              allow_all_symbols: bool = False, allow_all_strategies: bool = False,
              max_orders: int = DEFAULT_MAX_ORDERS,
              max_notional_usdt: float = DEFAULT_MAX_NOTIONAL_USDT,
              reason: str = "", actor: Optional[Dict[str, Any]] = None,
              request_id: str = "", window_id: str = "") -> Dict[str, Any]:
        """运营者预先下发一次窗口；返回 `{ok, verdict, window_id, request_id, expires_at}`。

        令牌不在环境里时**拒绝下发**（无令牌就无人能验证持有，发出去也是不可用件）。
        时长上限 `HARD_MAX_DURATION_S`：想要更长得再下发一次，而不是一劳永逸地打开。
        """
        token = self._env_getter(ENV_TOKEN_KEY) or ""
        rid = request_id or uuid.uuid4().hex
        wid = window_id or uuid.uuid4().hex
        dur = float(expires_in_s or 0)
        if not token:
            out = {"ok": False, "verdict": "token_env_unset", "window_id": wid, "request_id": rid}
            self._safe_audit("authorization_window_issue", {"window_id": wid, "reason": reason},
                             "denied:token_env_unset", rid)
            return out
        if dur <= 0 or dur > HARD_MAX_DURATION_S:
            out = {"ok": False, "verdict": "duration_rejected", "window_id": wid, "request_id": rid,
                   "detail": f"expires_in_s={dur} 不在 (0, {HARD_MAX_DURATION_S}] 内"}
            self._safe_audit("authorization_window_issue", {"window_id": wid, "dur_s": dur},
                             "denied:duration_rejected", rid)
            return out
        now = datetime.now()
        starts_at = (now + timedelta(seconds=max(0.0, float(starts_in_s or 0)))).isoformat()
        expires_at = (now + timedelta(seconds=dur)).isoformat()
        block = {
            "window_id": wid,
            "request_id": rid,
            "issued_at": now.isoformat(),
            "starts_at": starts_at,
            "expires_at": expires_at,
            "scope": {
                "symbols": [str(s) for s in (symbols or [])],
                "strategies": [str(s) for s in (strategies or [])],
                "allow_all_symbols": bool(allow_all_symbols),
                "allow_all_strategies": bool(allow_all_strategies),
            },
            "limits": {"max_orders": int(max_orders),
                       "max_notional_usdt": float(max_notional_usdt)},
            "reason": str(reason or "")[:300],
            "actor": dict(actor or {}) or self._synthetic_actor(token),
            "pid": int(os.getpid()),
            "proof": window_proof(token, wid, expires_at),
            # 用量与窗口同文件：重启不刷新额度（否则每次重启都是第二次授权）
            "usage": {"window_id": wid, "orders": 0, "notional_usdt": 0.0,
                      "dispatched_signals": 0, "expired_signals": 0},
        }
        with self._lock:
            if not self._write(block):
                self._safe_audit("authorization_window_issue", {"window_id": wid},
                                 "failed:disk_write", rid)
                return {"ok": False, "verdict": "state_unreadable", "window_id": wid,
                        "request_id": rid}
        self._safe_audit("authorization_window_issue",
                         {"window_id": wid, "starts_at": starts_at, "expires_at": expires_at,
                          "scope": block["scope"], "limits": block["limits"],
                          "actor_token_fp": block["actor"].get("actor_token_fp"),
                          "reason": block["reason"]},
                         RECEIPT_APPLIED_PROOF, rid)
        logger.warning(
            f"🔓 [AUTHZ-WINDOW] 运营者下发开仓授权窗口 wid={wid} "
            f"起={starts_at} 止={expires_at} scope={block['scope']} limits={block['limits']} "
            f"actor={block['actor'].get('actor_token_fp')} rid={rid}")
        return {"ok": True, "verdict": "", "window_id": wid, "request_id": rid,
                "starts_at": starts_at, "expires_at": expires_at}

    def _synthetic_actor(self, token: Optional[str]) -> Dict[str, Any]:
        """CLI 等没有 HTTP 归因记录的入口：合成一条最小可归因记录（不含令牌明文）。"""
        return {"actor_ip": "local", "actor_ua": "cli",
                "actor_token_fp": actor_fingerprint(token),
                "actor_receipt": RECEIPT_APPLIED_PROOF}

    def revoke(self, *, reason: str = "", request_id: str = "") -> Dict[str, Any]:
        """撤销当前窗口（往安全方向走，但仍要令牌，且必须留下rid可复盘）。"""
        token = self._env_getter(ENV_TOKEN_KEY) or ""
        rid = request_id or uuid.uuid4().hex
        with self._lock:
            block = self._read()
            wid = str(block.get("window_id") or "")
            if not token:
                self._safe_audit("authorization_window_revoke", {"window_id": wid},
                                 "denied:token_env_unset", rid)
                return {"ok": False, "verdict": "token_env_unset", "window_id": wid}
            if not block or block.get("_unreadable"):
                return {"ok": True, "verdict": "", "window_id": wid, "detail": "no_window"}
            block["revoked_at"] = datetime.now().isoformat()
            block["revoked_reason"] = str(reason or "")[:300]
            ok = self._write(block)
        self._safe_audit("authorization_window_revoke",
                         {"window_id": wid, "reason": str(reason or "")[:300]},
                         "applied" if ok else "failed:disk_write", rid)
        logger.warning(f"🔒 [AUTHZ-WINDOW] 授权窗口撤销 wid={wid} ok={ok} rid={rid}")
        return {"ok": bool(ok), "verdict": "" if ok else "state_unreadable", "window_id": wid}

    def _safe_audit(self, action: str, payload: Dict[str, Any], result: str,
                    request_id: str = "") -> None:
        try:
            self._audit_row(action, payload, result, request_id)
        except Exception as e:
            logger.critical(f"[AUTHZ-WINDOW] 审计行丢失（{action}→{result}）: {e}")

    # ── 判据 ──────────────────────────────────────────────
    def verify(self, symbol: str = "", strategy: str = "",
               notional_usdt: float = 0.0, now: Optional[datetime] = None) -> Dict[str, Any]:
        """窗口能否为这笔开仓放行：返回 `{active, verdict, window_id, request_id, ...}`。

        任何一条判据不过 ⇒ active=False + verdict 说明是哪一条；执行侧只看 active。
        """
        block = self._read()
        now = now or datetime.now()
        base = {"active": False, "verdict": "no_window", "window_id": "", "request_id": "",
                "expires_at": "", "remaining_s": 0.0}
        if block.get("_unreadable"):
            base["verdict"] = "state_unreadable"
            return base
        if not block:
            return base
        wid = str(block.get("window_id") or "")
        rid = str(block.get("request_id") or "")
        expires_at = str(block.get("expires_at") or "")
        base.update(window_id=wid, request_id=rid, expires_at=expires_at)
        if block.get("revoked_at"):
            base["verdict"] = "revoked"
            return base
        if set(block.keys()) - {"usage"} != set(WINDOW_KEYS):
            base["verdict"] = "key_set"
            return base
        pid = block.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            base["verdict"] = "pid"
            return base
        actor = block.get("actor")
        if not isinstance(actor, dict) or not actor.get("actor_token_fp") \
                or actor.get("actor_receipt") not in (RECEIPT_APPLIED_PROOF,):
            base["verdict"] = "actor"
            return base
        token = self._env_getter(ENV_TOKEN_KEY) or ""
        if not token:
            base["verdict"] = "token_env_unset"
            return base
        if not constant_time_equals(str(block.get("proof") or ""), window_proof(token, wid, expires_at)):
            base["verdict"] = "proof"
            return base
        try:
            starts_at = datetime.fromisoformat(str(block.get("starts_at")))
            exp_at = datetime.fromisoformat(expires_at)
        except (TypeError, ValueError):
            base["verdict"] = "expired" if not expires_at else "proof"
            return base
        if now < starts_at:
            base["verdict"] = "not_started"
            return base
        if now >= exp_at:
            base["verdict"] = "expired"
            return base
        if self._risk_trip_active():
            base["verdict"] = "risk_trip_active"
            return base
        scope = block.get("scope") or {}
        if not scope.get("allow_all_symbols") and symbol:
            wanted = {s.upper() for s in (scope.get("symbols") or [])}
            if wanted and symbol.upper() not in wanted:
                base["verdict"] = "out_of_scope"
                return base
            if not wanted:
                base["verdict"] = "out_of_scope"
                return base
        if not scope.get("allow_all_strategies") and strategy:
            wanted = {str(s).lower() for s in (scope.get("strategies") or [])}
            if wanted and str(strategy).lower() not in wanted:
                base["verdict"] = "out_of_scope"
                return base
            if not wanted:
                base["verdict"] = "out_of_scope"
                return base
        usage = self._usage(block, wid)
        limits = block.get("limits") or {}
        max_orders = int(limits.get("max_orders", DEFAULT_MAX_ORDERS) or 0)
        max_notional = float(limits.get("max_notional_usdt", DEFAULT_MAX_NOTIONAL_USDT) or 0.0)
        if usage["orders"] >= max_orders:
            base["verdict"] = "quota_orders"
            base.update(usage=usage, limits=limits)
            return base
        if max_notional > 0 and usage["notional_usdt"] + max(0.0, float(notional_usdt or 0)) > max_notional:
            base["verdict"] = "quota_notional"
            base.update(usage=usage, limits=limits)
            return base
        base.update(active=True, verdict="", remaining_s=(exp_at - now).total_seconds(),
                    usage=usage, limits=limits, starts_at=starts_at.isoformat())
        return base

    #: #388 判据 3：这两类武装**任何窗口都压不过**——risk_auto 是刚爆掉的风险闸门，
    #: boot_fail_closed 是「磁盘凭证验不过、启动时保守回武装」的篡改信号。
    BLOCKING_ARM_CLASSES = ("risk_auto", "boot_fail_closed")

    def _risk_trip_active(self) -> bool:
        """判据 3：L0 由风险事件自动武装、或启动时凭证失效回武装时，窗口一律无效。

        `kill_switch=None` 只代表「调用方没接这根线」（测试/离线工具），不代表风险在位；
        接了线却读不到 `arm_class`（老件、异常）一律按风险在位处理——宁可挡住。
        """
        ks = self._kill_switch
        if ks is None:
            return False
        getter = getattr(ks, "get_arm_class", None)
        if not callable(getter):
            return True
        try:
            return str(getter()) in self.BLOCKING_ARM_CLASSES
        except Exception as e:
            logger.warning(f"[AUTHZ-WINDOW] arm_class 读取失败，按风险在位处理: {e}")
            return True

    @staticmethod
    def _usage(block: Dict[str, Any], window_id: str) -> Dict[str, Any]:
        usage = block.get("usage")
        if not isinstance(usage, dict) or str(usage.get("window_id") or "") != window_id:
            return {"window_id": window_id, "orders": 0, "notional_usdt": 0.0,
                    "dispatched_signals": 0, "expired_signals": 0}
        return {"window_id": window_id,
                "orders": int(usage.get("orders") or 0),
                "notional_usdt": float(usage.get("notional_usdt") or 0.0),
                "dispatched_signals": int(usage.get("dispatched_signals") or 0),
                "expired_signals": int(usage.get("expired_signals") or 0)}

    # ── 记账 ──────────────────────────────────────────────
    def consume(self, *, window_id: str, orders: int = 0, notional_usdt: float = 0.0,
                dispatched: int = 0, expired: int = 0, detail: str = "",
                request_id: str = "") -> Dict[str, Any]:
        """把一次放行/下单/过期记进用量（与窗口同文件，重启不刷新）。"""
        with self._lock:
            block = self._read()
            if block.get("_unreadable") or not block:
                return {"ok": False, "verdict": "no_window"}
            wid = str(block.get("window_id") or "")
            if window_id and wid and window_id != wid:
                return {"ok": False, "verdict": "stale_window_id"}
            usage = self._usage(block, wid)
            usage["orders"] += max(0, int(orders or 0))
            usage["notional_usdt"] = round(usage["notional_usdt"] + max(0.0, float(notional_usdt or 0)), 8)
            usage["dispatched_signals"] += max(0, int(dispatched or 0))
            usage["expired_signals"] += max(0, int(expired or 0))
            block["usage"] = usage
            ok = self._write(block)
        if detail:
            self._safe_audit("authorization_window_usage",
                             {"window_id": wid, "usage": usage, "detail": str(detail)[:200]},
                             "applied" if ok else "failed:disk_write",
                             request_id or str(block.get("request_id") or ""))
        return {"ok": bool(ok), "verdict": "" if ok else "state_unreadable",
                "window_id": wid, "usage": usage}

    # ── 只读出口（看板/审计用，不写盘、不联网） ─────────────
    def status(self, symbol: str = "", strategy: str = "",
               now: Optional[datetime] = None) -> Dict[str, Any]:
        out = self.verify(symbol=symbol, strategy=strategy, notional_usdt=0.0, now=now)
        try:
            import json
            block = self._read()
            out["path"] = self._resolved_path()
            out["writable_evidence"] = "read-only: no open(w) on this path"
            out["revoked_at"] = block.get("revoked_at")
        except Exception as e:
            out["detail"] = f"status_read_error:{type(e).__name__}"
        return out
