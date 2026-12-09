"""r141（B3-P1）单一出场仲裁器：保护性出场按优先级仲裁 + (symbol:pos_side) 60s 冷却去重。

背景（r134 §4 P1）：staged TP（交易所条件单）＋profit_lock（保本/分批/移动）＋策略 TP
多层并行，同一笔仓被多套规则抢跑——30d 保护性提前退出占比 46.2%（保本 25.6%＋分批
11.1%＋移动 9.4%），是 TP 直接触发 20.5% 的 2.3 倍。

仲裁口径：交易所条件单 > 保本 > 分批 > 移动 > 策略 TP（数值越小优先级越高）。
- 安全出场（止损/紧急/风控减仓/黑名单/会话排空/动态止损等）**永久旁路**、永远放行，
  但会设置冷却锚——止损执行不允许被仲裁延迟（保命优先于去重）。
- 保护性出场距上一次任何减仓锚 < cooldown_seconds 即拒绝（首到先得；拒绝不移动锚）。
- 决策日志 exit_decision.v1 JSONL 全量留痕；日志 IO 失败与仲裁器内部异常一律 fail-open
  放行（宁可重复减仓，不可错锁出场）。
- 纯本地协调层：不改交易所条件单结构；`enabled:false` 时零行为变化（回滚杠杆）。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from loguru import logger

EXIT_DECISION_SCHEMA = "exit_decision.v1"
DEFAULT_DECISION_LOG = "data/exit_decisions.jsonl"

SOURCE_SAFETY = "safety"
SOURCE_EXCHANGE_CONDITIONAL = "exchange_conditional"
SOURCE_BREAKEVEN = "breakeven"
SOURCE_PARTIAL = "partial"
SOURCE_TRAILING = "trailing"
SOURCE_STRATEGY_TP = "strategy_tp"

# 决策数值越小优先级越高；safety=0 仅作旁路标记，不参与保护性仲裁
EXIT_SOURCE_PRIORITY: Dict[str, int] = {
    SOURCE_SAFETY: 0,
    SOURCE_EXCHANGE_CONDITIONAL: 1,
    SOURCE_BREAKEVEN: 2,
    SOURCE_PARTIAL: 3,
    SOURCE_TRAILING: 4,
    SOURCE_STRATEGY_TP: 5,
}

# strategy_name 级安全旁路（风控/紧急/黑名单/排空）
SAFETY_STRATEGY_NAMES = frozenset({
    "risk_l3", "risk_l5", "system", "blacklist", "session_drain",
})
# signal_type 级安全旁路：止损执行（含 dynamic_*_stop 动态止损）、紧急、对冲保护
SAFETY_SIGNAL_KEYWORDS = ("stop_loss", "stop", "emergency", "liquidation", "margin_call", "hedge")
# 保护性信号关键词（仅显式 TP 族进入仲裁；纯 close/exit/reduce 视为保损平仓放行）
PROFIT_SIGNAL_KEYWORDS = ("tp", "take_profit", "trailing")

_STATE_PRUNE_AFTER_SECONDS = 3600.0


def classify_exit_signal(signal_data: Dict[str, Any]) -> str:
    """把出场信号归入仲裁源。未知/无法判定的一律按安全旁路（保守：绝不错锁）。"""
    sn = str(signal_data.get("strategy_name") or "").strip().lower()
    st = str(signal_data.get("signal_type") or "").strip().lower()
    er = str(signal_data.get("exit_reason") or "").strip().lower()
    if sn in SAFETY_STRATEGY_NAMES:
        return SOURCE_SAFETY
    if any(k in st for k in SAFETY_SIGNAL_KEYWORDS):
        return SOURCE_SAFETY
    if sn == "profit_lock":
        if "breakeven" in er:
            return SOURCE_BREAKEVEN
        if "partial" in er:
            return SOURCE_PARTIAL
        if "trailing" in er:
            return SOURCE_TRAILING
        # profit_lock 理论上必有 ACTION_REASON 映射；未知回退中间优先级并留痕
        return SOURCE_PARTIAL
    if any(k in st for k in PROFIT_SIGNAL_KEYWORDS):
        return SOURCE_STRATEGY_TP
    return SOURCE_SAFETY


class ExitArbiter:
    """单一出场仲裁器（见模块 docstring 的口径与 fail-open 约定）。"""

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = (config or {}).get("exit_arbiter", {}) or {}
        # 缺省关闭：配置不显式启用时零行为变化（测试/旁路场景不产生日志与拦截）
        self.enabled = bool(cfg.get("enabled", False))
        try:
            cooldown = float(cfg.get("cooldown_seconds", 60.0))
        except (TypeError, ValueError):
            cooldown = 60.0
        self.cooldown_seconds = max(0.0, cooldown)
        self.decision_log_path = str(cfg.get("decision_log") or DEFAULT_DECISION_LOG)
        self._last_reduction: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------ 键与状态

    @staticmethod
    def position_key(symbol: str, pos_side: str) -> str:
        """(symbol:pos_side) 冷却键；pos_side 缺失时用通配键（两侧都受锚约束）。"""
        return f"{symbol}:*" if not pos_side else f"{symbol}:{pos_side}"

    def _anchor_for(self, symbol: str, pos_side: str) -> Optional[Dict[str, Any]]:
        exact = self._last_reduction.get(self.position_key(symbol, pos_side))
        if exact is not None:
            return exact
        if pos_side:
            return self._last_reduction.get(self.position_key(symbol, ""))
        return None

    def _set_anchor(self, symbol: str, pos_side: str, source: str, now: float) -> None:
        self._last_reduction[self.position_key(symbol, pos_side)] = {
            "source": source,
            "priority": EXIT_SOURCE_PRIORITY.get(source, 99),
            "ts": now,
        }
        if len(self._last_reduction) > 256:
            cutoff = now - _STATE_PRUNE_AFTER_SECONDS
            for k in [k for k, v in self._last_reduction.items() if float(v.get("ts", 0)) < cutoff]:
                self._last_reduction.pop(k, None)

    # ------------------------------------------------------------------ 仲裁入口

    def check_and_record(self, signal_data: Dict[str, Any],
                         now: Optional[float] = None) -> Tuple[bool, str]:
        """出场信号仲裁。返回 (是否放行, 原因)。任何内部异常 fail-open 放行。"""
        try:
            if not self.enabled:
                return True, "disabled"
            now = time.time() if now is None else float(now)
            symbol = str(signal_data.get("symbol") or "")
            pos_side = str(signal_data.get("pos_side") or "")
            source = classify_exit_signal(signal_data)
            anchor = self._anchor_for(symbol, pos_side)

            if source == SOURCE_SAFETY:
                self._set_anchor(symbol, pos_side, source, now)
                self._log_decision(signal_data, symbol, pos_side, source,
                                   verdict="allow", reason="safety_bypass",
                                   anchor=anchor, now=now)
                return True, "safety_bypass"

            if (anchor is not None and self.cooldown_seconds > 0
                    and (now - float(anchor.get("ts", 0))) < self.cooldown_seconds):
                self._log_decision(signal_data, symbol, pos_side, source,
                                   verdict="deny", reason="cooldown_active",
                                   anchor=anchor, now=now)
                return False, "cooldown_active"

            self._set_anchor(symbol, pos_side, source, now)
            self._log_decision(signal_data, symbol, pos_side, source,
                               verdict="allow", reason="allowed",
                               anchor=anchor, now=now)
            return True, "allowed"
        except Exception as exc:  # 仲裁器故障绝不错锁出场
            logger.debug(f"ExitArbiter check failed open: {exc}")
            return True, "fail_open"

    def note_exchange_fill(self, symbol: str, pos_side: str = "",
                           kind: str = "tp", now: Optional[float] = None) -> None:
        """交易所条件单触发成交 → 设最高优先冷却锚（交易所条件单 > 本地保护性出场）。"""
        try:
            if not self.enabled:
                return
            now = time.time() if now is None else float(now)
            self._set_anchor(symbol, pos_side, SOURCE_EXCHANGE_CONDITIONAL, now)
            self._log_decision(
                {"strategy_name": "", "signal_type": f"algo_fill_{kind}",
                 "exit_reason": "", "trace_id": ""},
                symbol, pos_side, SOURCE_EXCHANGE_CONDITIONAL,
                verdict="allow", reason="exchange_fill_anchor", anchor=None, now=now,
            )
        except Exception as exc:
            logger.debug(f"ExitArbiter fill anchor failed (ignored): {exc}")

    # ------------------------------------------------------------------ 决策日志

    def _log_decision(self, signal_data: Dict[str, Any], symbol: str, pos_side: str,
                      source: str, verdict: str, reason: str,
                      anchor: Optional[Dict[str, Any]], now: float) -> None:
        """exit_decision.v1 单行落盘；IO/序列化失败 fail-open（debug 级，不阻塞出场）。"""
        try:
            row = {
                "schema": EXIT_DECISION_SCHEMA,
                "ts": datetime.now().isoformat(),
                "key": self.position_key(symbol, pos_side),
                "symbol": symbol,
                "pos_side": pos_side,
                "source": source,
                "priority": EXIT_SOURCE_PRIORITY.get(source, 99),
                "verdict": verdict,
                "reason": reason,
                "strategy": str(signal_data.get("strategy_name") or ""),
                "signal_type": str(signal_data.get("signal_type") or ""),
                "exit_reason": str(signal_data.get("exit_reason") or ""),
                "anchor_source": str((anchor or {}).get("source") or ""),
                "anchor_age_s": (round(now - float(anchor.get("ts", now)), 3)
                                 if anchor else None),
                "cooldown_s": self.cooldown_seconds,
                "trace_id": str(signal_data.get("trace_id") or ""),
            }
            parent = os.path.dirname(self.decision_log_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.decision_log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.debug(f"ExitArbiter decision log failed open: {exc}")
