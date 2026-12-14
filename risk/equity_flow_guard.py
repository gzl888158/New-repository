"""r175（T1.1/T1.2）: 回撤分母统一与外部流/停机窗峰值自动重锚。

背景（D6，2026-12-14 09:03 实盘）：`external_pnl_exclusion.enabled=true` 时
`_check_account_risk` 用 `engine_peak_equity` 当回撤分母，而该值可能残留上上
进程的旧规模（55.31）——账户已切子账户（30.66）后算出 44.65% 假回撤并自暂停，
同期 `effective_peak=30.62`。本模块把分母收口到 `effective_peak`（boot 已按
tier2 重置的引擎口径），并在两条通道上自动同步峰值族：

1. EquityMonitor 判定充值/提现/划转后回调 `reanchor_peaks_from_external_flow`；
   与 `PeriodBaselineReanchor` 用 `_note_peak_flow/_peak_flow_seen` 单次标记去重，
   同一笔划转不得下移两次。
2. 停机窗资金缺口：上一进程无引擎持仓、且当前引擎台账为空时，按权益差一次性
   重锚（下移 floor=当前权益；入金抬 effective/engine 到当前权益）。任一来源
   显示上进程有持仓、或当前台账不可读/非空 ⇒ 不重锚（真实亏损不得掩盖）。

口径边界：
- 真实亏损仍照常触发：effective 100 → engine 85 报 15%。
- engine_equity 瞬时缺失（<=0）不按 100% 处理（fail-safe，不误强平）。
- 入金只抬 `effective_peak/_engine_peak_equity` 到当前权益，不虚构高于权益的峰值；
  `_peak_equity` 保留历史审计值（与 PeriodBaselineReanchor 的入金语义一致）。
"""
import json
import math
import time
from typing import Any, Dict, Optional

from loguru import logger

# 双通道（EquityMonitor 回调 / PeriodBaselineReanchor）去重窗口与容差。
PEAK_FLOW_DEDUPE_WINDOW_SEC = 30.0
PEAK_FLOW_TOLERANCE_USDT = 0.05
# 下移时同步平移的峰值族（与 r122 的三峰口径一致）。
PEAK_ATTRS = ("_peak_equity", "_effective_peak", "_engine_peak_equity")


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def compute_drawdown_basis(risk, equity: float, engine_equity: float) -> float:
    """T1.1：隔离开启时回撤分母统一为 effective_peak（引擎口径）。

    旧实现用 `_engine_peak_equity` 当分母；该值只在“引擎权益创新高”时更新，
    账户规模因外部原因缩小（换账户/停机窗框架外成交）后会永久停在旧规模上，
    制造两位数假回撤。effective_peak 在 boot 已按 tier2 死亡螺旋保护重置为
    当前权益，且 r122 外部净流出会同步下移——用它才是同一把尺子。
    """
    equity = _finite(equity)
    engine_equity = _finite(engine_equity)
    effective = _finite(getattr(risk, "_effective_peak", 0.0))
    if not getattr(risk, "_external_pnl_exclusion_enabled", False):
        if effective <= 0 or equity <= 0:
            return 0.0
        return (effective - equity) / effective
    if engine_equity <= 0:
        # 读数为 0/缺失不是“亏光”：旧实现会报 100% 并触发全平，这里 fail-safe。
        return 0.0
    if engine_equity > effective:
        # 引擎权益创新高（含入金后首 tick）：effective 必须跟随，不能被旧值冻结。
        risk._effective_peak = engine_equity
        effective = engine_equity
    engine_peak = _finite(getattr(risk, "_engine_peak_equity", 0.0))
    if engine_peak <= 0 or engine_equity > engine_peak:
        risk._engine_peak_equity = max(engine_peak, engine_equity)
    if effective <= 0:
        return 0.0
    return (effective - engine_equity) / effective


def read_positions_empty(path: str) -> Optional[bool]:
    """读 `position_state.json` 判断上进程退出时是否有持仓（None=不可读）。"""
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except Exception:  # noqa: BLE001
        return None
    positions = state.get("positions")
    if isinstance(positions, dict):
        return len(positions) == 0
    if isinstance(positions, list):
        return len(positions) == 0
    return None


def prepare_boot_reanchor(risk, prev_status: Optional[Dict[str, Any]]) -> bool:
    """T1.2：boot 时登记“停机窗缺口待重锚”，先不做动作。

    资格（全部满足）：
    - external_pnl_exclusion 开启；
    - 上一进程 risk_status 有有效 engine_equity；
    - 上一进程无引擎持仓：position_state 为空 / risk_status.engine_book_symbols 为空，
      且没有任何来源显示有持仓（任一来源非空 ⇒ 真实持仓，禁止重锚）。
    实际位移在首个 `_check_position_risk` 之后、当前台账可读且为空时执行，
    因为“当前台账不可读/非空”必须放弃（可能是恢复的引擎仓，亏损不得掩盖）。
    """
    risk._boot_prior_engine_equity = 0.0
    risk._boot_gap_reanchor_pending = False
    if not getattr(risk, "_external_pnl_exclusion_enabled", False):
        return False
    prior = _finite((prev_status or {}).get("engine_equity"), 0.0)
    if prior <= 0:
        return False
    risk._boot_prior_engine_equity = prior
    # 上进程持仓凭据：两来源取“保守合并”——任一非空 ⇒ 有仓；全未知 ⇒ 不重锚。
    sources = []
    raw_symbols = (prev_status or {}).get("engine_book_symbols")
    if isinstance(raw_symbols, list):
        sources.append(len(raw_symbols) == 0)
    state_empty = getattr(risk, "_boot_prior_positions_empty", None)
    if isinstance(state_empty, bool):
        sources.append(state_empty)
    if not sources or not all(sources):
        return False
    risk._boot_gap_reanchor_pending = True
    logger.info(
        f"[r175] 停机窗重锚待执行：上进程引擎权益 {prior:.4f}，"
        f"退出时无引擎持仓（position_state/risk_status 均为空）")
    return True


def maybe_reanchor_boot_gap(risk, engine_equity: float) -> bool:
    """T1.2：首个 tick 校验当前台账为空后，把峰值族按停机窗权益差重锚。"""
    if not getattr(risk, "_boot_gap_reanchor_pending", False):
        return False
    if getattr(risk, "_boot_prior_positions_empty", None) is False:
        # 上进程退出时有持仓：权益变化可能是真实亏损，禁止重锚（保守失败）。
        risk._boot_gap_reanchor_pending = False
        return False
    reader = getattr(risk, "_engine_book", None)
    book = None
    if reader is not None:
        try:
            book = reader.symbols()
        except Exception:  # noqa: BLE001
            book = None
    if book is None:
        return False  # 台账不可读：保持 pending，下一 tick 再判（5s 环）
    risk._boot_gap_reanchor_pending = False
    if book:
        logger.info(
            f"[r175] 停机窗重锚放弃：当前引擎台账非空 {sorted(book)}，"
            f"权益变化按真实持仓风险处理")
        return False
    prior = _finite(getattr(risk, "_boot_prior_engine_equity", 0.0))
    current = _finite(engine_equity)
    threshold = _finite(getattr(risk, "_transfer_detect_threshold", 0.05), 0.05)
    if prior <= 0 or current <= 0:
        return False
    delta = current - prior
    if abs(delta) / prior < threshold:
        return False
    shifted = {}
    if delta < 0:
        for attr in PEAK_ATTRS:
            cur = _finite(getattr(risk, attr, 0.0))
            if cur > 0:
                new = max(cur + delta, current)
                if abs(new - cur) > 1e-9:
                    setattr(risk, attr, new)
                    shifted[attr] = (round(cur, 4), round(new, 4))
    else:
        for attr in ("_effective_peak", "_engine_peak_equity"):
            cur = _finite(getattr(risk, attr, 0.0))
            if current > cur:
                setattr(risk, attr, current)
                shifted[attr] = (round(cur, 4), round(current, 4))
    if not shifted:
        return False
    logger.critical(
        f"[r175] 停机窗资金缺口自动重锚：引擎权益 {prior:.4f} → {current:.4f} "
        f"(delta={delta:+.4f}, 上进程无引擎持仓)，峰值调整 {shifted}")
    return True


def note_peak_flow(risk, amount: float) -> None:
    risk._peak_flow_marker = (time.time(), _finite(amount))


def peak_flow_seen(risk, amount: float) -> bool:
    """单次消费标记：同一笔划转被第二个通道再次申报时返回 True（并清除标记）。"""
    marker = getattr(risk, "_peak_flow_marker", None)
    if not marker:
        return False
    try:
        ts, seen = float(marker[0]), _finite(marker[1])
    except (TypeError, ValueError, IndexError):
        risk._peak_flow_marker = None
        return False
    if time.time() - ts > PEAK_FLOW_DEDUPE_WINDOW_SEC:
        risk._peak_flow_marker = None
        return False
    reported = _finite(amount)
    tol = max(PEAK_FLOW_TOLERANCE_USDT, 0.005 * abs(seen))
    if abs(reported - seen) <= tol and (reported >= 0) == (seen >= 0):
        risk._peak_flow_marker = None
        return True
    return False


def reanchor_peaks_from_external_flow(risk, amount: float, equity: float,
                                      source: str = "equity_monitor") -> bool:
    """T1.2：EquityMonitor 判定充值/提现后同步 GlobalRisk 的峰值族。

    - 净流出：三峰按额下移，floor=当前权益（与 r122 一致，不制造负回撤）；
    - 净流入：effective/engine 抬到当前权益（raw `_peak_equity` 保留历史审计）；
    - 与 PeriodBaselineReanchor 单次标记去重，同一笔只生效一次。
    """
    amt = _finite(amount)
    if abs(amt) < 1e-9:
        return False
    if peak_flow_seen(risk, amt):
        logger.info(
            f"[r175] 外部流 {amt:+.4f} 已由 PeriodBaselineReanchor 处理，"
            f"跳过 {source} 峰值同步（防双计）")
        return False
    current = max(_finite(equity), _finite(getattr(risk, "_current_equity", 0.0)))
    if current <= 0:
        return False
    shifted = {}
    if amt < 0:
        for attr in PEAK_ATTRS:
            cur = _finite(getattr(risk, attr, 0.0))
            if cur > 0:
                new = max(cur + amt, current)
                if abs(new - cur) > 1e-9:
                    setattr(risk, attr, new)
                    shifted[attr] = (round(cur, 4), round(new, 4))
    else:
        for attr in ("_effective_peak", "_engine_peak_equity"):
            cur = _finite(getattr(risk, attr, 0.0))
            if current > cur:
                setattr(risk, attr, current)
                shifted[attr] = (round(cur, 4), round(current, 4))
    note_peak_flow(risk, amt)
    if shifted:
        logger.critical(
            f"[r175] 外部资金 {'流出' if amt < 0 else '流入'} {amt:+.4f} USDT "
            f"（{source}）：峰值自动重锚 {shifted}（floor=当前权益 {current:.4f}）")
    return bool(shifted)
