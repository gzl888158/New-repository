"""AGI 行情判断记分板（#131 第一交付物，只读）：把「判断 vs 事后真实走势」变成可证伪的分数。

为什么需要它（2026-11-17 实盘取证，第十六轮证伪后更正归因）：
- `data/agi_decision_lineage.json` 与引擎 `[REGIME]` 帧流都是几乎单一标签（引擎侧今天
  637/668 帧是 `trend_bearish`，全天只有 1 次切换）——**零方差**；
- 引擎自报 `[REGIME_ACCURACY] accuracy=100.00% (43/43)`。这个 100% **不是**和判据对不上：
  `_validate_regime_predictions` 的分支全是「标签 且 走势」的合取，合取不成立时并不判错，
  而是一路落到无条件兜底 `else: abs(Δ)<10%` ⇒ 在 20–73 分钟窗口里恒为真。当日 BTC-USDT-SWAP
  1H 最大跌幅只有 −0.687%，逐条还原 518 条候选，走 `trend_bearish` 自己分支的是 **0 条**，
  全部落到兜底 ⇒ 那句 100% 是这段代码的正常输出，与判断质量无关；
- 同一窗口里「一律回答区间(±0.8%)」的命中率是 89.2% ⇒ 常数预测器就能压过它。

所以本记分板的口径与引擎自报数字**刻意不同**，三条原则：
1. **判据随窗口缩放**：阈值 θ(h)=θ_1h·√h（默认 θ_1h=0.8%）。固定阈值配短窗口，再加一条
   无条件兜底，就是上面那条缺陷的形态＝空指标；
2. **无方向含义的标签不计分**：`reversal / extreme_volatility / funding_crush /
   liquidity_crisis / high_volatility / unknown` 一律进 `unscored` 并写明原因——
   「任何判据都是空转」，绝不进兜底分支把命中率刷成 100%；
3. **必带常数预测器基线**：每档窗口同时算「一律看涨/一律看跌/一律区间」的命中率，
   判断命中率不优于最好的基线 ⇒ 判 `no_skill_over_baseline`（这就是证伪线）。

只读边界：只用 OKX **公共**行情接口（`/market/history-candles`，`auth=False`，不签名），
不下单、不撤单、不改配置、不读交易路径、不写引擎状态文件。产物只落 `data/reports/`
（与 `daily_check` 同一目录惯例），绝不写 `data/*.json`——实盘在跑时那批文件由引擎独占
（#61/#99 的教训）。

用法：
    python scripts/ops/agi_judgment_scoreboard.py                 # 人类可读 + 写当日工件
    python scripts/ops/agi_judgment_scoreboard.py --json
    python scripts/ops/agi_judgment_scoreboard.py --no-write      # 只看，不落盘
    python scripts/ops/agi_judgment_scoreboard.py --days 3 --horizons 1 6 --theta 0.008
    python scripts/ops/agi_judgment_scoreboard.py --symbols BTC-USDT-SWAP ETH-USDT-SWAP

退出码：0 有样本且未触警 / 1 出现「零方差判断」或「不优于常数基线」（该报您）/
2 问不到（lineage 缺失或行情不可达＝**绝不当成「一切正常」**，见 #129/#75 的 fail-closed 口径）。
"""
import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except Exception:  # pragma: no cover - 无 .env 时走环境变量
    pass

# 复用已验证过的公共 REST 包装（与 scripts/ops/exchange_drift_check.py 同一实现），
# 避免再造一份签名/代理逻辑；它只被以 auth=False 调用，不构成动单出口。
_EDC_PATH = ROOT / "scripts" / "ops" / "exchange_drift_check.py"

LINEAGE_RELPATH = Path("data") / "agi_decision_lineage.json"
STATE_RELPATH = Path("data") / "agi_orchestrator_state.json"
DEFAULT_BASKET = ("BTC-USDT-SWAP", "ETH-USDT-SWAP")
DEFAULT_HORIZONS_H = (1, 6, 24)
DEFAULT_THETA_1H = 0.008
MIN_SCORED_SAMPLES = 20
MODAL_SHARE_ZERO_VAR = 0.95

# 引擎枚举 → 方向桶。None＝该标签没有方向含义，不参与命中统计（见模块 docstring 原则 2）。
DIRECTION_BUCKETS: Dict[str, Optional[str]] = {
    "trend_bullish": "up",
    "breakout": "up",
    "trend_bearish": "down",
    "breakdown": "down",
    "range_bound": "range",
    "sideways": "range",
    "low_volatility": "range",
    "reversal": None,
    "extreme_volatility": None,
    "high_volatility": None,
    "funding_crush": None,
    "liquidity_crisis": None,
    "unknown": None,
}
INDETERMINATE_LABELS = tuple(k for k, v in DIRECTION_BUCKETS.items() if v is None)
UNMAPPED_LABEL_RE = re.compile(r"^[a-z_]{3,40}$")


class DataUnavailable(RuntimeError):
    """问不到＝不能装作有结论（fail-closed）。"""


# ── 判断序列（输入）─────────────────────────────────────────────────────────
def load_lineage(path: Path) -> List[Dict[str, Any]]:
    """读 `agi_decision_lineage.json`：真实结构是 **list[dict]**，不是 dict。

    结构不认识就抛 `DataUnavailable`——把「解析不出」说成「没有判断」是假绿。
    """
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise DataUnavailable(f"lineage 文件不存在: {path}") from exc
    except Exception as exc:
        raise DataUnavailable(f"lineage 不可解析: {type(exc).__name__}: {exc}") from exc
    if isinstance(raw, dict):
        raw = raw.get("records") or raw.get("lineage")
    if not isinstance(raw, list):
        raise DataUnavailable(f"lineage 顶层结构未知: {type(raw).__name__}")
    out: List[Dict[str, Any]] = []
    for rec in raw:
        if not isinstance(rec, dict):
            continue
        ts = _parse_iso_ms(rec.get("timestamp"))
        if ts is None:
            continue
        inputs = rec.get("inputs") if isinstance(rec.get("inputs"), dict) else {}
        summary = rec.get("summary") if isinstance(rec.get("summary"), dict) else {}
        out.append({
            "decision_id": str(rec.get("decision_id") or ""),
            "cycle": rec.get("cycle"),
            "ts_ms": ts,
            "timestamp": str(rec.get("timestamp") or ""),
            "regime": str(inputs.get("regime") or "unknown").strip().lower(),
            "health_grade": str(inputs.get("health_grade") or ""),
            "equity": _safe_float(inputs.get("equity")),
            "decision_quality": _safe_float(summary.get("decision_quality")),
            "alerts": _safe_int(summary.get("alerts")),
            "actions": _safe_int(summary.get("actions")),
            # lineage 不存置信度/强度：如实标 None，而不是补一个看起来合理的数
            "confidence": None,
            "strength": None,
        })
    if not out:
        raise DataUnavailable(f"lineage 里一条可用判断都没有（{len(raw)} 条记录全部无法取到 timestamp）")
    out.sort(key=lambda r: r["ts_ms"])
    return out


def latest_snapshot(path: Path) -> Optional[Dict[str, Any]]:
    """当前周期（`agi_orchestrator_state.json`）的完整判断：带 strength/confidence/subtype。

    只有「最新一帧」有这些字段，历史帧没有——这就是「判断可打分」缺口本身，如实暴露出来。
    """
    try:
        st = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(st, dict):
        return None
    per = st.get("perception") if isinstance(st.get("perception"), dict) else {}
    reg = per.get("market_regime") if isinstance(per.get("market_regime"), dict) else {}
    if not reg:
        dec = st.get("decision") if isinstance(st.get("decision"), dict) else {}
        reg = {"regime": dec.get("market_regime"), "strength": dec.get("market_regime_strength"),
               "confidence": dec.get("market_regime_confidence"), "subtype": dec.get("market_regime_subtype")}
    proj = st.get("projection") if isinstance(st.get("projection"), dict) else {}
    return {
        "cycle": st.get("cycle"),
        "timestamp": st.get("timestamp"),
        "regime": str(reg.get("regime") or "unknown").strip().lower(),
        "subtype": reg.get("subtype"),
        "strength": _safe_float(reg.get("strength")),
        "confidence": _safe_float(reg.get("confidence")),
        "data_stale": reg.get("data_stale"),
        "projection_regime": str((proj or {}).get("regime") or "").strip().lower() or None,
        "projection_correction_factor": _safe_float((proj or {}).get("correction_factor")),
        "confidence_persisted_in_lineage": False,
    }


# ── 事后真实走势（答案）────────────────────────────────────────────────────
def fetch_candles(okx, symbol: str, bars_hours: int = 1, pages: int = 12) -> List[Tuple[int, float]]:
    """公共 K 线 → [(开盘时间 ms, close)]，升序。`auth=False`：不签名、不进交易路径。"""
    bar = "1H" if bars_hours == 1 else f"{bars_hours * 60}H".replace("60H", "1H")
    rows: Dict[int, float] = {}
    after: Optional[int] = None
    for _ in range(max(1, pages)):
        q = f"/api/v5/market/history-candles?instId={symbol}&bar={bar}&limit=100"
        if after:
            q += f"&after={after}"
        data = okx.get(q, auth=False)
        if not isinstance(data, dict) or data.get("code") not in ("0", 0, None):
            raise DataUnavailable(f"{symbol} K线返回异常: code={data.get('code') if isinstance(data, dict) else '?'}")
        batch = data.get("data") or []
        if not batch:
            break
        for r in batch:
            try:
                rows[int(r[0])] = float(r[4])
            except (TypeError, ValueError, IndexError):
                continue
        oldest = min(int(r[0]) for r in batch if r and r[0])
        if after is not None and oldest >= after:
            break
        after = oldest
    if not rows:
        raise DataUnavailable(f"{symbol} 一根 K 线都没取到")
    return sorted(rows.items())


def forward_return(candles: List[Tuple[int, float]], ts_ms: int, horizon_h: int) -> Optional[float]:
    """ts 之后第一根 K 线的 close → ts+horizon 之后第一根 K 线的 close 的收益。

    返回 None＝**尚未成熟**（前向窗口还没走完）或价格缺失，调用方计入 pending，不得丢弃。
    """
    if not candles:
        return None
    end_ms = ts_ms + horizon_h * 3_600_000
    base = next(((t, c) for t, c in candles if t >= ts_ms), None)
    after = [(t, c) for t, c in candles if t >= end_ms]
    if base is None or not after:
        return None
    t0, p0 = base
    t1, p1 = after[0]
    if p0 <= 0:
        return None
    # 允许 ±1 根的对齐误差；超过就说明该时段数据有洞
    if abs(t1 - end_ms) > horizon_h * 3_600_000 * 0.5 + 3_600_000:
        return None
    return (p1 - p0) / p0


def theta_for(horizon_h: int, theta_1h: float = DEFAULT_THETA_1H) -> float:
    """阈值随窗口按 √h 缩放：固定阈值配短窗口就是空指标（模块 docstring 原则 1）。"""
    return theta_1h * math.sqrt(max(1, horizon_h))


def strict_verdict(direction: Optional[str], delta: Optional[float], threshold: float) -> Optional[bool]:
    """严格判据：方向对了才算对；无方向含义的标签永不判对（也不判错，直接不计）。"""
    if direction is None or delta is None:
        return None
    if direction == "up":
        return delta > threshold
    if direction == "down":
        return delta < -threshold
    return abs(delta) <= threshold


def engine_rule_replay(regime: str, delta: Optional[float]) -> Optional[bool]:
    """**收紧对照版**判据：把「标签说了方向但走势没兑现」计为错。

    注意：它**不是**引擎的原样复刻——引擎的 elif 链在合取不成立时会落到兜底
    `abs(Δ)<10%` 而算对，本函数在同一个输入上算错。引擎真实口径见
    `engine_live_replay`，两者并列输出才是完整的证据（第十六轮证伪更正）。
    """
    if delta is None:
        return None
    if regime == "trend_bullish":
        return delta > 0.02
    if regime == "trend_bearish":
        return delta < -0.02
    if regime == "range_bound":
        return abs(delta) < 0.03
    if regime == "breakout":
        return delta > 0.05
    if regime == "breakdown":
        return delta < -0.05
    if regime == "extreme_volatility":
        return abs(delta) > 0.05
    return abs(delta) < 0.10


def engine_live_replay(regime: str, delta: Optional[float]) -> Optional[bool]:
    """逐行复刻 `market_regime_engine._validate_regime_predictions` 的 elif 链（含兜底）。

    差别全在合取不成立的时候：引擎不判错，继续往下落，最后落到无条件的
    `else: correct = abs(Δ) < 0.10` ⇒ 平静行情恒为真。所以本函数的命中率就是引擎日志里
    那句 `accuracy=`，包括 `100.00%`。它存在的全部意义是让「自报指标恒真」在同一张表里
    肉眼可见，不代表任何判断质量。
    """
    if delta is None:
        return None
    if regime == "trend_bullish" and delta > 0.02:
        return True
    if regime == "trend_bearish" and delta < -0.02:
        return True
    if regime == "range_bound" and abs(delta) < 0.03:
        return True
    if regime == "breakout" and delta > 0.05:
        return True
    if regime == "breakdown" and delta < -0.05:
        return True
    if regime == "extreme_volatility":          # 唯一不落兜底的标签分支
        return abs(delta) > 0.05
    return abs(delta) < 0.10


# ── 记分 ────────────────────────────────────────────────────────────────────
def score(judgments: List[Dict[str, Any]],
          candles: Dict[str, List[Tuple[int, float]]],
          horizons: Tuple[int, ...] = DEFAULT_HORIZONS_H,
          theta_1h: float = DEFAULT_THETA_1H) -> Dict[str, Any]:
    if not candles:
        raise DataUnavailable("没有任何参考行情，记分无从谈起")
    basket = list(candles)
    per_horizon: Dict[str, Any] = {}
    by_label: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"n": 0, "correct": 0, "deltas": [], "engine_correct": 0,
                "engine_live_n": 0, "engine_live_correct": 0})
    unscored: Counter = Counter()
    unknown_labels: Counter = Counter()

    for j in judgments:
        label = j["regime"]
        direction = DIRECTION_BUCKETS.get(label, "MISSING")
        if direction == "MISSING":
            if not UNMAPPED_LABEL_RE.match(label):
                unknown_labels[f"malformed:{label[:24]}"] += 1
            else:
                unknown_labels[label] += 1
            direction = None
        if label in DIRECTION_BUCKETS and DIRECTION_BUCKETS[label] is None:
            unscored[label] += 1
        for h in horizons:
            key = f"{h}h"
            slot = per_horizon.setdefault(key, {
                "horizon_h": h, "threshold": round(theta_for(h, theta_1h), 6),
                "n": 0, "correct": 0, "pending": 0, "deltas": [],
                "engine_replay_n": 0, "engine_replay_correct": 0,
                "engine_live_n": 0, "engine_live_correct": 0,
                "up_n": 0, "down_n": 0, "range_n": 0,
                "_per_symbol": defaultdict(lambda: {"n": 0, "sum": 0.0}),
            })
            deltas: List[float] = []
            for sym in basket:
                d = forward_return(candles[sym], j["ts_ms"], h)
                if d is None:
                    continue
                deltas.append(d)
                slot["_per_symbol"][sym]["n"] += 1
                slot["_per_symbol"][sym]["sum"] += d
            if not deltas:
                slot["pending"] += 1
                continue
            avg = sum(deltas) / len(deltas)
            slot["n"] += 1
            slot["deltas"].append(avg)
            thr = theta_for(h, theta_1h)
            # 常数预测器基线＝行情结果统计，与标签无关，所以对**每条已成熟判断**都算，
            # 包括无方向含义/未知标签：否则基线分母与判断分母不同，比较就没有意义。
            slot["up_n"] += 1 if avg > thr else 0
            slot["down_n"] += 1 if avg < -thr else 0
            slot["range_n"] += 1 if abs(avg) <= thr else 0
            if direction is not None:
                ok = strict_verdict(direction, avg, thr)
                slot["correct"] += 1 if ok else 0
            er = engine_rule_replay(label, avg)
            if er is not None and label not in INDETERMINATE_LABELS:
                slot["engine_replay_n"] += 1
                slot["engine_replay_correct"] += 1 if er else 0
            # 引擎真实口径：兜底不看标签，所以**每条已成熟判断都进分母**，
            # 与引擎日志的 accuracy 同分母，才能直接对照那句 100.00%。
            el = engine_live_replay(label, avg)
            if el is not None:
                slot["engine_live_n"] += 1
                slot["engine_live_correct"] += 1 if el else 0
            rec = by_label[label]
            if el is not None:
                rec["engine_live_n"] += 1
                rec["engine_live_correct"] += 1 if el else 0
            if direction is not None:
                rec["n"] += 1
                rec["deltas"].append(avg)
                ok = strict_verdict(direction, avg, thr)
                rec["correct"] += 1 if ok else 0
                er2 = engine_rule_replay(label, avg)
                rec["engine_correct"] += 1 if er2 else 0

    labels = Counter(j["regime"] for j in judgments)
    total = sum(labels.values())
    modal_label, modal_n = labels.most_common(1)[0]
    out_h: Dict[str, Any] = {}
    worst_gap = None
    for key, slot in per_horizon.items():
        n = slot["n"]
        hit = slot["correct"] / n if n else None
        base = {k: (slot[k] / n if n else None) for k in ("up_n", "down_n", "range_n")}
        base_best = max([v for v in base.values() if v is not None], default=None)
        if n:
            ds = sorted(slot["deltas"])
            move_abs = sorted(abs(x) for x in slot["deltas"])
            slot["median_abs_move"] = round(median(move_abs), 6)
            slot["p90_abs_move"] = round(move_abs[min(len(move_abs) - 1, int(len(move_abs) * 0.9))], 6)
        scored_n = sum(rec["n"] for rec in by_label.values())
        out_h[key] = {
            "horizon_h": slot["horizon_h"],
            "threshold": slot["threshold"],
            "scored": n,
            "pending_unmatured": slot["pending"],
            "judgment_hit_rate": round(hit, 4) if hit is not None else None,
            "baseline_hit_rates": {"always_up": round(base["up_n"], 4) if base["up_n"] is not None else None,
                                   "always_down": round(base["down_n"], 4) if base["down_n"] is not None else None,
                                   "always_range": round(base["range_n"], 4) if base["range_n"] is not None else None},
            "best_baseline": round(base_best, 4) if base_best is not None else None,
            "margin_vs_best_baseline": (round(hit - base_best, 4) if (hit is not None and base_best is not None) else None),
            "engine_rule_replay": {
                "n": slot["engine_replay_n"],
                "hit_rate": (round(slot["engine_replay_correct"] / slot["engine_replay_n"], 4)
                             if slot["engine_replay_n"] else None),
            },
            "engine_live_replay": {
                "n": slot["engine_live_n"],
                "hit_rate": (round(slot["engine_live_correct"] / slot["engine_live_n"], 4)
                             if slot["engine_live_n"] else None),
            },
            "median_abs_move": slot.get("median_abs_move"),
            "p90_abs_move": slot.get("p90_abs_move"),
            "per_symbol_mean": {s: round(v["sum"] / v["n"], 6) for s, v in slot["_per_symbol"].items() if v["n"]},
            "n_per_symbol": {s: v["n"] for s, v in slot["_per_symbol"].items()},
        }
        if out_h[key]["margin_vs_best_baseline"] is not None:
            worst_gap = min(worst_gap if worst_gap is not None else 9e9,
                            out_h[key]["margin_vs_best_baseline"])

    per_label = {}
    for label, rec in by_label.items():
        per_label[label] = {
            "direction": DIRECTION_BUCKETS.get(label),
            "scored": rec["n"],
            "correct": rec["correct"],
            "hit_rate": round(rec["correct"] / rec["n"], 4) if rec["n"] else None,
            "engine_rule_hit_rate": round(rec["engine_correct"] / rec["n"], 4) if rec["n"] else None,
            "engine_live_hit_rate": (round(rec["engine_live_correct"] / rec["engine_live_n"], 4)
                                     if rec["engine_live_n"] else None),
            "median_abs_move": round(median([abs(x) for x in rec["deltas"]]), 6) if rec["deltas"] else None,
        }

    verdict, why = _verdict(labels, total, scored_by_label=sum(r["n"] for r in by_label.values()),
                            per_horizon=out_h, worst_gap=worst_gap, unscored=dict(unscored))
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "window": {"first_judgment": judgments[0]["timestamp"], "last_judgment": judgments[-1]["timestamp"],
                   "judgments": len(judgments)},
        "basket": basket,
        "horizons_h": list(horizons),
        "theta_1h": theta_1h,
        "judgment_variance": {
            "distinct_labels": len(labels),
            "labels": dict(labels.most_common()),
            "modal_label": modal_label,
            "modal_share": round(modal_n / total, 4) if total else None,
        },
        "unscored_indeterminate": dict(unscored),
        "unknown_labels": dict(unknown_labels),
        "by_horizon": out_h,
        "by_label": per_label,
        "verdict": verdict,
        "verdict_reason": why,
        "confidence_note": "lineage 未持久化 strength/confidence，历史帧的置信度只能从最新快照取（见 latest_snapshot）",
        "latest_snapshot": None,
    }


def _verdict(labels: Counter, total: int, scored_by_label: int, per_horizon: Dict[str, Any],
             worst_gap: Optional[float], unscored: Dict[str, int]) -> Tuple[str, str]:
    # 样本不足先看：否则 1 条判断也会因「众数占比 100%」被判成零方差（假警报，#123 同族形态）
    if scored_by_label < MIN_SCORED_SAMPLES:
        return ("insufficient_samples",
                f"可打分样本 {scored_by_label} < {MIN_SCORED_SAMPLES}，先攒样本再下结论")
    modal_label, modal_n = labels.most_common(1)[0]
    if total and modal_n / total >= MODAL_SHARE_ZERO_VAR:
        return ("zero_variance",
                f"{modal_n}/{total} 条判断都是 {modal_label}（占比 {modal_n/total:.0%}）："
                f"这条序列里不存在会变化的判断，任何命中率都只是行情的形状")
    if worst_gap is not None and worst_gap <= 0:
        return ("no_skill_over_baseline",
                f"判断命中率未优于最好的常数预测器（最小差距 {worst_gap:+.1%}）："
                f"记分板无法证明「智能行情判断」带来了任何超出无脑回答的信息")
    if unscored:
        return ("thin_coverage_with_indeterminate",
                f"另有 {sum(unscored.values())} 条无方向含义标签不计分（{list(unscored)}）")
    return ("beats_baseline", f"在 {len(per_horizon)} 档窗口上判断命中率均优于最好基线")


# ── 工件与渲染 ──────────────────────────────────────────────────────────────
def artifact_paths(out_dir: Path, day: str) -> Dict[str, Path]:
    return {"json": out_dir / f"agi_judgment_scoreboard_{day}.json",
            "md": out_dir / f"agi_judgment_scoreboard_{day}.md",
            "history": out_dir / "agi_judgment_scoreboard_history.jsonl"}


def write_artifacts(sb: Dict[str, Any], out_dir: Path) -> Dict[str, str]:
    day = str(sb["generated_at"])[:10]
    p = artifact_paths(out_dir, day)
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(sb, ensure_ascii=False, indent=1)
    p["json"].write_text(payload, encoding="utf-8")
    p["md"].write_text(render(sb), encoding="utf-8")
    roll = {k: sb[k] for k in ("generated_at", "verdict", "verdict_reason")}
    roll["window"] = sb["window"]
    roll["judgment_variance"] = {kk: sb["judgment_variance"][kk]
                                 for kk in ("distinct_labels", "modal_label", "modal_share")}
    roll["by_horizon"] = {k: {"scored": v["scored"], "judgment_hit_rate": v["judgment_hit_rate"],
                              "best_baseline": v["best_baseline"],
                              "margin_vs_best_baseline": v["margin_vs_best_baseline"],
                              "engine_rule_replay": v["engine_rule_replay"],
                              "engine_live_replay": v["engine_live_replay"]}
                          for k, v in sb["by_horizon"].items()}
    # 同日重跑覆盖同一行，不追加成两条（历史序列必须一天一条才可比）
    lines: List[str] = []
    if p["history"].exists():
        lines = [l for l in p["history"].read_text(encoding="utf-8").splitlines()
                 if l.strip() and not l.startswith(f'{{"generated_at": "{sb["generated_at"][:10]}T"')
                 and _roll_day(l) != day]
    lines.append(json.dumps(roll, ensure_ascii=False))
    p["history"].write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {k: str(v) for k, v in p.items()}


def _roll_day(line: str) -> str:
    try:
        return str(json.loads(line).get("generated_at", ""))[:10]
    except Exception:
        return ""


def _pct(v: Optional[float]) -> str:
    return "—" if v is None else f"{v:.1%}"


def render(sb: Dict[str, Any]) -> str:
    v = sb["judgment_variance"]
    ln = [
        f"AGI 行情判断记分板 生成于 {sb['generated_at']}",
        f"  判断序列 {sb['window']['judgments']} 条（{sb['window']['first_judgment']} → {sb['window']['last_judgment']}）"
        f" | 参考行情 {', '.join(sb['basket'])} | θ(1h)={sb['theta_1h']:.3%} 随窗口按 √h 缩放",
        f"  判断方差：{v['distinct_labels']} 种标签，众数 {v['modal_label']} 占 {_pct(v['modal_share'])}",
    ]
    if sb.get("unscored_indeterminate"):
        ln.append(f"  不计分的无方向标签：{sb['unscored_indeterminate']}（任何判据都是空转，见模块 docstring 原则 2）")
    if sb.get("unknown_labels"):
        ln.append(f"  ⚠ 认识不了的标签：{sb['unknown_labels']}（新增枚举值必须进 DIRECTION_BUCKETS，不许默认兜底）")
    ln.append(f"  判定：**{sb['verdict']}** — {sb['verdict_reason']}")
    ln.append("  各窗口（判断命中率 vs 最好的常数预测器）：")
    for key in sorted(sb["by_horizon"], key=lambda k: sb["by_horizon"][k]["horizon_h"]):
        h = sb["by_horizon"][key]
        ln.append(
            f"    {key:>4} 阈值±{h['threshold']:.2%} 可评 {h['scored']:3d} 未成熟 {h['pending_unmatured']:3d} | "
            f"判断 {_pct(h['judgment_hit_rate'])} | 最好基线 {_pct(h['best_baseline'])} "
            f"(涨{_pct(h['baseline_hit_rates']['always_up'])} 跌{_pct(h['baseline_hit_rates']['always_down'])} "
            f"区间{_pct(h['baseline_hit_rates']['always_range'])}) | 差距 {h['margin_vs_best_baseline'] if h['margin_vs_best_baseline'] is None else format(h['margin_vs_best_baseline']*100,'+.1f')+'pp'} | "
            f"判据回放(严格) {_pct(h['engine_rule_replay']['hit_rate'])}/{h['engine_rule_replay']['n']} | "
            f"引擎口径(含兜底) {_pct(h['engine_live_replay']['hit_rate'])}/{h['engine_live_replay']['n']}"
        )
    ln.append("  分标签：")
    for label, rec in sorted(sb["by_label"].items(), key=lambda kv: -kv[1]["scored"]):
        ln.append(f"    {label:20} 方向 {str(rec['direction'] or '—'):6} 可评 {rec['scored']:3d} "
                  f"命中 {_pct(rec['hit_rate'])} | 判据(严格) {_pct(rec['engine_rule_hit_rate'])} "
                  f"| 引擎实际口径 {_pct(rec['engine_live_hit_rate'])} "
                  f"| 中位|Δ| {rec['median_abs_move'] if rec['median_abs_move'] is None else format(rec['median_abs_move']*100,'.2f')+'%'}")
    snap = sb.get("latest_snapshot")
    if snap:
        ln.append(f"  最新一帧判断（{snap['timestamp']}）：{snap['regime']} | {snap['subtype']} "
                  f"strength={snap['strength']} confidence={snap['confidence']} data_stale={snap['data_stale']}"
                  f" | projection.regime={snap['projection_regime']} 校正系数={snap['projection_correction_factor']}")
        ln.append("  " + sb["confidence_note"])
    ln.append("  [口径声明] 「引擎口径(含兜底)」列复刻 `_validate_regime_predictions` 的 elif 链，"
              "与引擎日志 `[REGIME_ACCURACY] accuracy=…` 同源：六个分支全是「标签 且 走势」的合取，"
              "合取不成立时不判错而落到无条件兜底 `abs(Δ)<10%` ⇒ 短窗口恒为真，"
              "那句 accuracy **不可作为判断质量证据**（它打出 100.00% 恰恰是缺陷的症状）。"
              "「判据回放(严格)」列刻意收紧（说了方向没兑现＝算错），只作对照；"
              "本表结论只认「严格判据 + 常数基线对照」。")
    return "\n".join(ln)


# ── REST ────────────────────────────────────────────────────────────────────
def _load_edc():
    import importlib.util

    if not _EDC_PATH.exists():
        raise DataUnavailable(f"缺少 REST 包装: {_EDC_PATH}")
    spec = importlib.util.spec_from_file_location("exchange_drift_check", _EDC_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _safe_float(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _safe_int(v: Any) -> Optional[int]:
    f = _safe_float(v)
    return int(f) if f is not None else None


def _parse_iso_ms(v: Any) -> Optional[int]:
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        pass
    try:
        f = float(s)
        return int(f * 1000) if f < 1e11 else int(f)
    except (TypeError, ValueError):
        return None


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="AGI 行情判断记分板（只读）")
    ap.add_argument("--days", type=int, default=7, help="只看最近 N 天的判断（默认 7）")
    ap.add_argument("--horizons", nargs="*", type=int, default=list(DEFAULT_HORIZONS_H),
                    help="前向窗口（小时），默认 1 6 24")
    ap.add_argument("--symbols", nargs="*", default=list(DEFAULT_BASKET), help="参考行情篮子")
    ap.add_argument("--theta", type=float, default=DEFAULT_THETA_1H, help="1 小时阈值，默认 0.008")
    ap.add_argument("--lineage", default=str(ROOT / LINEAGE_RELPATH))
    ap.add_argument("--state", default=str(ROOT / STATE_RELPATH))
    ap.add_argument("--out-dir", default=str(ROOT / "data" / "reports"))
    ap.add_argument("--no-write", action="store_true", help="只打印，不落任何文件")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    try:
        judgments = load_lineage(Path(args.lineage))
    except DataUnavailable as exc:
        print(f"[问不到] 判断序列取不到：{exc}", file=sys.stderr)
        return 2

    cutoff = (datetime.now() - timedelta(days=max(1, args.days))).timestamp() * 1000
    judgments = [j for j in judgments if j["ts_ms"] >= cutoff]
    if not judgments:
        print(f"[问不到] 最近 {args.days} 天没有任何判断记录（lineage 里最新一条早于窗口）", file=sys.stderr)
        return 2

    horizons = tuple(sorted({max(1, int(h)) for h in (args.horizons or list(DEFAULT_HORIZONS_H))}))
    try:
        edc = _load_edc()
        okx = edc.Okx(edc._load_settings())
        candles = {sym: fetch_candles(okx, sym) for sym in args.symbols}
    except DataUnavailable as exc:
        print(f"[问不到] 行情取不到：{exc}（**不得**当成「判断没问题」）", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"[问不到] 行情/代理不可达：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    sb = score(judgments, candles, horizons=horizons, theta_1h=args.theta)
    try:
        sb["latest_snapshot"] = latest_snapshot(Path(args.state))
    except Exception:
        sb["latest_snapshot"] = None

    if args.json:
        print(json.dumps(sb, ensure_ascii=False))
    else:
        print(render(sb))
    if not args.no_write:
        try:
            paths = write_artifacts(sb, Path(args.out_dir))
            print(f"  工件：{paths['json']} | {paths['md']} | {paths['history']}")
        except Exception as exc:
            print(f"[warn] 工件写入失败（不影响读出的分数）：{type(exc).__name__}: {exc}", file=sys.stderr)
    return 1 if sb["verdict"] in ("zero_variance", "no_skill_over_baseline") else 0


if __name__ == "__main__":
    sys.exit(main())
