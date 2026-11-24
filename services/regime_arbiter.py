"""
RegimeArbiter — 两套 regime 引擎输出融合-统一仲裁器
================================================================

背景：
- 主引擎 MarketRegimeEngine（services/market_regime_engine.py）服务于开仓/分配链路
- 细粒度检测器 MarketRegimeDetector（app/services/adaptive_learning/market_regime_detector.py）
  仅服务于止损管理器
- 两者输出未交叉融合，同一时刻可能矛盾

仲裁策略：
1. 一致 → 共识加分（confidence+0.1, cap 1.0）
2. 冲突 + 检测器 REVERSAL 概率超阈值 → 检测器 reversal 强制接管（止损 fail-closed）
3. 冲突 + 其他 → 按置信度加权仲裁
4. 检测器异常/UNKNOWN → fail-closed 回退主引擎
"""
import json
import os
import time
from collections import deque
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from services.market_regime_engine import MarketRegime


# 检测器 regime 字符串 → 主引擎 MarketRegime 枚举值
# 主引擎 L34-38 已声明 TRENDING_UP/TRENDING_DOWN/RANGING/HIGH_VOL/LOW_VOL 为别名，
# 可直接用 MarketRegime(det_str).value 归一；这里显式列出便于审查与兜底。
_DETECTOR_TO_MAIN = {
    "trending_up": MarketRegime.TREND_BULLISH.value,
    "trending_down": MarketRegime.TREND_BEARISH.value,
    "ranging": MarketRegime.RANGE_BOUND.value,
    "high_volatility": MarketRegime.EXTREME_VOLATILITY.value,
    "low_volatility": MarketRegime.RANGE_BOUND.value,
    "breakout": MarketRegime.BREAKOUT.value,
    "reversal": MarketRegime.REVERSAL.value,
    # 主引擎别名（检测器可能直接传主引擎口径）
    "trend_bullish": MarketRegime.TREND_BULLISH.value,
    "trend_bearish": MarketRegime.TREND_BEARISH.value,
    "range_bound": MarketRegime.RANGE_BOUND.value,
    "extreme_volatility": MarketRegime.EXTREME_VOLATILITY.value,
    "funding_crush": MarketRegime.FUNDING_CRUSH.value,
    "liquidity_crisis": MarketRegime.LIQUIDITY_CRISIS.value,
}

# #285（第71轮）：测试会话的冲突账本隔离目录。必须与 `OKQUANT_TEST_SESSION` 同时出现才生效
# ——#208 的教训：光认环境变量，运营者 shell 里残留的一行就能把实盘证据面搬出仓库。
_CONFLICT_DIR_ENV = "OKQUANT_REGIME_CONFLICT_DIR"
_TEST_SESSION_ENV = "OKQUANT_TEST_SESSION"
# #287：折叠表按 (symbol, main, det, strategy, resolved) 组合增长，给硬上限封顶，
# 绝不让折叠表自己变成第二个无界账本（#269 是同一课）。
_FOLD_KEYS_MAX = 256


def _resolves_into(path: str, directory: str) -> bool:
    """`path` 归一后是否落在 `directory` 内（Windows 大小写不敏感，故统一 lower）。"""
    norm = os.path.normpath(os.path.abspath(str(path))).lower()
    parent = os.path.normpath(os.path.abspath(str(directory))).lower()
    return norm == parent or norm.startswith(parent + os.sep)


class RegimeArbiter:
    """两套 regime 引擎输出融合-统一仲裁器。

    仅消费两引擎的 get_regime() 输出，不改其内部实现。
    arbiter=None 时所有下游透明回退旧路径。
    """

    def __init__(self, main_engine, detector, config: Dict = None):
        self._main = main_engine
        self._detector = detector
        cfg = config or {}
        self._reversal_threshold = float(cfg.get("reversal_threshold", 0.45))
        raw_w_main = max(0.0, _safe_float(cfg.get("w_main", 0.6), 0.6))
        raw_w_detector = max(0.0, _safe_float(cfg.get("w_detector", 0.4), 0.4))
        weight_total = raw_w_main + raw_w_detector
        if weight_total <= 0.0:
            raw_w_main, raw_w_detector, weight_total = 0.6, 0.4, 1.0
        self._w_main = raw_w_main / weight_total
        self._w_detector = raw_w_detector / weight_total
        self._conflict_log = self._resolve_conflict_log(cfg)
        self._history_len = int(cfg.get("history_len", 200))
        self._history: deque = deque(maxlen=self._history_len)

        # ── #269/#270/#271（第70轮）冲突证据面卫生 ──────────────────────────
        # 实测：2026-09-30 起累计 1,292,396 行 / 334.2 MB，11-23 单日 65,526 行，
        # 窗内同一秒最多 17 次同步 append；而窗内 resolved≠main 仅 23/11151＝0.2%。
        # 即绝大多数写入既不影响决策、也无法算出冲突率（磁盘上只有分子）。
        # 下列旋钮只改「证据怎么写」，不改任何仲裁分支与仲裁结果。
        self._conflict_log_max_bytes = max(0, _safe_int(cfg.get("conflict_log_max_bytes"), 20 * 1024 * 1024))
        self._conflict_log_keep = max(0, _safe_int(cfg.get("conflict_log_keep"), 3))
        # 同一 (symbol, main, detector, strategy, resolved) 状态在窗口内只落一行＋一条日志，
        # 其余折叠进 suppressed_repeats（不静默丢弃）。
        self._repeat_suppress_seconds = max(0.0, _safe_float(cfg.get("repeat_suppress_seconds"), 60.0))
        self._arbitrations_total = 0      # 分母：含 consensus / main_fallback（#270）
        self._conflicts_total = 0         # 分子：真实冲突次数（折叠前）
        self._conflicts_logged = 0        # 实际落盘行数
        self._suppressed_repeats = 0      # 已折叠的同状态重复次数
        # #287（第71轮）：原先是单槽 `_last_conflict_key`，而 11-24 重启实测一个仲裁轮
        # (~10.5 s) 同时有 ~4 个键在冲突 ⇒ 槽位被互相顶掉，每个键每轮都重发，60 s 窗几乎
        # 不命中（33,937 行/日，只比改前降 44%）。改成按键记窗口到期时间，键空间封顶。
        self._fold_window: Dict[Tuple, float] = {}

    # ── 对外主接口 ───────────────────────────────────────

    @staticmethod
    def _resolve_conflict_log(cfg: Dict[str, Any]) -> str:
        """冲突证据面路径解析（#269/#264：证据路径必须是绝对量，不得依赖进程 CWD）。

        优先级：
          1) cfg["conflict_log"] 绝对量 → 原样采用（运营者显式指定不外覆）；
          2) cfg["conflict_log"] 相对量 → 挂到 cfg["data_dir"]（相对 data_dir 再挂包根）；
          3) 未配置 → <data_dir|测试隔离目录|包根>/regime_arbiter/conflicts.jsonl。
        旧默认 "data/regime_arbiter/conflicts.jsonl" 是 CWD 相对量（#242 同族），
        本函数把任何一种输入都归一为绝对路径，落盘行同时记录该绝对路径。

        #285（第71轮）：测试会话（`OKQUANT_TEST_SESSION=1`）一律不得落进仓库 `data/`——
        第70轮回归里测试进程真的把实盘 334 MB 冲突史轮转成了 `.1` 并追加了伪造行，
        取证面当场失真（11-24 08:07:42 的 mtime 就是它留下的）。默认目录改指
        `OKQUANT_REGIME_CONFLICT_DIR`；显式指回仓库 data/ 则 fail-loud 抛错，让肇事用例
        自己变红、自己署名（#209 同一课：静默搬走＝这个机制永远隐形）。
        两个变量必须成对出现——#208 的教训是运营者 shell 里残留一个目录变量，
        就能把实盘证据面搬出仓库。
        """
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        live_data_dir = os.path.normpath(os.path.join(root, "data"))
        test_session = os.environ.get(_TEST_SESSION_ENV) == "1"
        env_dir = str(os.environ.get(_CONFLICT_DIR_ENV) or "").strip()
        default_base = env_dir if (test_session and env_dir) else live_data_dir
        base = str(cfg.get("data_dir") or "").strip() or default_base
        if not os.path.isabs(base):
            base = os.path.join(root, base)
        raw = str(cfg.get("conflict_log") or "").strip()
        if raw:
            path = raw if os.path.isabs(raw) else os.path.normpath(os.path.join(base, raw))
        else:
            path = os.path.normpath(os.path.join(base, "regime_arbiter", "conflicts.jsonl"))
        if test_session and _resolves_into(path, live_data_dir):
            raise RuntimeError(
                f"#285 测试会话不得把冲突证据写进仓库 data/：{path}。该账本只有实盘进程"
                f"可写，测试行混入后无法与引擎行区分（#210），且首行即触发有界轮转、"
                f"把真实历史搬成 .1。请把 cfg['data_dir'] 或 cfg['conflict_log'] 指到 tmp_path。"
            )
        return path

    def _coerce_detector_result(self, det_out: Dict[str, Any]) -> Dict[str, Any]:
        """将全局 detector 快照归一为主引擎基准币状态；不借用其他币种冒充全局态。"""
        if not isinstance(det_out, dict) or not det_out:
            return det_out or {}

        if det_out.get("regime"):
            return det_out

        symbols = det_out.get("symbols")
        if not isinstance(symbols, dict):
            return det_out

        base_symbol = getattr(self._main, "_base_symbol", None)
        if not isinstance(base_symbol, str) or not base_symbol:
            base_symbol = "BTC-USDT-SWAP"
        chosen = symbols.get(base_symbol)
        if not isinstance(chosen, dict) or not chosen.get("regime"):
            return det_out

        chosen = dict(chosen)
        chosen.setdefault("symbol", base_symbol)
        return chosen

    def arbitrate(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        """融合两引擎输出，返回统一 regime dict（主引擎 schema + 扩展字段）。

        Args:
            symbol: 交易对符号；None 时取整体市场 regime

        Returns:
            dict: 兼容主引擎 get_regime() 输出，附加 detector_regime/
                  detector_reversal_prob/early_warnings/arbiter_conflict/
                  arbiter_strategy/source_weights/detector_raw
        """
        # 1. 优先获取同一币种的主引擎状态，避免和检测器的 symbol 级输出错位仲裁。
        symbol_scope_error = None
        try:
            main_out = None
            if self._main and symbol:
                get_symbol_regime = getattr(self._main, "get_symbol_regime", None)
                symbol_out = self._call_main_regime(get_symbol_regime, symbol) if callable(get_symbol_regime) else None
                if isinstance(symbol_out, dict) and symbol_out and symbol_out.get("symbol_specific", True) is not False:
                    main_out = symbol_out
                else:
                    symbol_scope_error = f"symbol-level main regime unavailable for '{symbol}'"
                    main_out = self._call_main_regime(getattr(self._main, "get_regime", None))
            else:
                main_out = self._call_main_regime(getattr(self._main, "get_regime", None)) if self._main else None
        except Exception as exc:
            main_out = None
            _log_safe(f"[RegimeArbiter] main_engine.get_regime failed: {exc}")

        # 主引擎也失败 → 返回最小兜底
        if not isinstance(main_out, dict) or not main_out:
            return self._fallback_minimal(symbol)

        if symbol_scope_error:
            return self._assemble_main_fallback(main_out, symbol, symbol_scope_error)

        # 2. 取检测器输出（逐币种 / 全量市场快照）
        det_out = None
        det_err = None
        if self._detector is not None:
            try:
                raw_det_out = self._detector.get_regime(symbol) if symbol else self._detector.get_regime()
                det_out = self._coerce_detector_result(raw_det_out)
            except Exception as exc:
                det_err = str(exc)
                det_out = None

        # 检测器缺失/异常 → fail-closed 回退主引擎
        if not isinstance(det_out, dict) or not det_out:
            return self._assemble_main_fallback(main_out, symbol, det_err)

        # 3. 状态枚举映射
        det_regime_raw = str(det_out.get("regime", "unknown")).lower()
        mapped = _DETECTOR_TO_MAIN.get(det_regime_raw)
        if mapped is None:
            # UNKNOWN 或未识别 → fail-closed 回退主引擎
            return self._assemble_main_fallback(
                main_out, symbol, f"detector regime '{det_regime_raw}' unmapped"
            )

        main_regime = str(main_out.get("regime", "unknown"))

        # 4. 一致 → 共识加分
        if mapped == main_regime:
            return self._assemble_consensus(main_out, det_out, det_regime_raw, mapped, symbol)

        # 5. 冲突 → 仲裁
        return self._resolve_conflict(main_out, det_out, det_regime_raw, mapped, symbol)

    def get_regime(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        """兼容主引擎接口：允许外部直接通过 arbiter 获取统一 regime。"""
        return self.arbitrate(symbol)

    def get_symbol_regime(self, symbol: str) -> Dict[str, Any]:
        """兼容主引擎方法：逐币种获取统一 regime。"""
        return self.arbitrate(symbol)

    def get_position_adjustment(self) -> Dict[str, float]:
        """兼容主引擎方法：回退为主引擎的仓位调节策略。"""
        if self._main is not None and hasattr(self._main, "get_position_adjustment"):
            try:
                return self._main.get_position_adjustment()
            except Exception:
                pass
        return {"overall": 1.0, "trend": 1.0, "scalping": 1.0, "grid": 1.0, "arbitrage": 1.0}

    # ── 仲裁分支 ─────────────────────────────────────────

    def _resolve_conflict(
        self,
        main_out: Dict,
        det_out: Dict,
        det_regime_raw: str,
        mapped: str,
        symbol: Optional[str],
    ) -> Dict:
        """冲突消解：reversal 强制接管 / 加权仲裁。"""
        main_conf = _clip(_safe_float(main_out.get("confidence"), 0.5), 0.0, 1.0)
        main_strength = _safe_float(main_out.get("strength"), 0.5)
        det_probs = det_out.get("probabilities", {}) or {}
        det_reversal_prob = _safe_float(det_probs.get("reversal"), 0.0)
        det_conf = _clip(
            _safe_float(
                det_out.get("confidence"),
                _safe_float(det_probs.get(det_regime_raw), max([_safe_float(v) for v in det_probs.values()] + [0.0])),
            ),
            0.0,
            1.0,
        )

        resolved = dict(main_out)  # 复制主引擎输出保持兼容
        strategy = "weighted"
        conflict = True

        # 分支 A：检测器 REVERSAL 概率超阈值 → 强制接管（止损 fail-closed）
        if mapped == MarketRegime.REVERSAL.value and det_reversal_prob >= self._reversal_threshold:
            resolved["regime"] = MarketRegime.REVERSAL.value
            resolved["normalized_regime"] = MarketRegime.REVERSAL.value
            resolved["state"] = MarketRegime.REVERSAL.value
            resolved["subtype"] = "reversal"
            strategy = "detector_reversal_override"

        # 分支 B：加权仲裁
        else:
            s_main = main_conf * self._w_main
            s_det = det_conf * self._w_detector
            if s_det > s_main:
                resolved["regime"] = mapped
                resolved["normalized_regime"] = mapped
                resolved["state"] = mapped
            # s_main >= s_det 时保持主引擎 regime 不变

        # 两路置信度均按归一化来源权重融合，避免固定共识加分。
        blended_conf = self._blend_confidence(main_conf, det_conf)
        if strategy == "detector_reversal_override":
            blended_conf = self._blend_confidence(main_conf, det_reversal_prob)
        resolved["confidence"] = blended_conf
        resolved["strength"] = _clip(
            main_strength * self._w_main + det_conf * self._w_detector, 0.0, 1.0
        )

        # 扩展字段
        resolved.update(self._build_extension(
            det_out, det_regime_raw, det_reversal_prob, conflict, strategy,
            main_conf, det_conf, blended_conf, symbol
        ))

        # 记录历史 + 冲突日志
        self._record(resolved, symbol, main_out.get("regime"), det_regime_raw,
                     strategy, main_conf, det_conf, blended_conf, conflict=True)
        return resolved

    def _assemble_consensus(
        self, main_out: Dict, det_out: Dict,
        det_regime_raw: str, mapped: str, symbol: Optional[str],
    ) -> Dict:
        """一致时按两路状态置信度及归一化来源权重融合。"""
        resolved = dict(main_out)
        main_conf = _clip(_safe_float(main_out.get("confidence"), 0.5), 0.0, 1.0)
        det_probs = det_out.get("probabilities", {}) or {}
        det_reversal_prob = _safe_float(det_probs.get("reversal"), 0.0)
        det_conf = _clip(
            _safe_float(
                det_out.get("confidence"),
                _safe_float(det_probs.get(det_regime_raw), max([_safe_float(v) for v in det_probs.values()] + [0.0])),
            ),
            0.0,
            1.0,
        )
        blended_conf = self._blend_confidence(main_conf, det_conf)
        resolved["confidence"] = blended_conf

        resolved.update(self._build_extension(
            det_out, det_regime_raw, det_reversal_prob, False, "consensus",
            main_conf, det_conf, blended_conf, symbol
        ))
        self._record(resolved, symbol, main_out.get("regime"), det_regime_raw,
                     "consensus", main_conf, det_conf, blended_conf, conflict=False)
        return resolved

    def _assemble_main_fallback(
        self, main_out: Dict, symbol: Optional[str], det_err: Optional[str],
    ) -> Dict:
        """fail-closed 回退主引擎。"""
        resolved = dict(main_out)
        resolved.update({
            "detector_regime": None,
            "detector_reversal_prob": 0.0,
            "early_warnings": [],
            "arbiter_conflict": False,
            "arbiter_strategy": "main_fallback",
            "source_weights": {"main": 1.0, "detector": 0.0},
            "detector_raw": None,
            "arbiter_error": det_err,
        })
        self._record(resolved, symbol, main_out.get("regime"), None,
                     "main_fallback", _safe_float(main_out.get("confidence"), 0.5),
                     0.0, _safe_float(main_out.get("confidence"), 0.5), conflict=False)
        return resolved

    def _fallback_minimal(self, symbol: Optional[str]) -> Dict:
        """主引擎也失败时的最小兜底。"""
        return {
            "regime": "unknown",
            "normalized_regime": "unknown",
            "state": "unknown",
            "subtype": "unknown",
            "strength": 0.0,
            "confidence": 0.0,
            "factor_scores": {},
            "factor_weights": {},
            "last_update": datetime.now().isoformat(),
            "detector_regime": None,
            "detector_reversal_prob": 0.0,
            "early_warnings": [],
            "arbiter_conflict": False,
            "arbiter_strategy": "main_fallback",
            "source_weights": {"main": 0.0, "detector": 0.0},
            "detector_raw": None,
            "arbiter_error": "main_engine unavailable",
        }

    # ── 辅助 ─────────────────────────────────────────────

    @staticmethod
    def _call_main_regime(getter, symbol: Optional[str] = None):
        if not callable(getter):
            return None
        try:
            if symbol is not None:
                return getter(symbol, include_fusion=False)
            return getter(include_fusion=False)
        except TypeError:
            return getter(symbol) if symbol is not None else getter()

    def _blend_confidence(self, main_conf: float, detector_conf: float) -> float:
        return _clip(main_conf * self._w_main + detector_conf * self._w_detector, 0.0, 1.0)

    def _build_extension(
        self, det_out: Dict, det_regime_raw: str, det_reversal_prob: float,
        conflict: bool, strategy: str, main_conf: float, det_conf: float,
        blended_conf: float, symbol: Optional[str],
    ) -> Dict:
        return {
            "detector_regime": det_regime_raw,
            "detector_reversal_prob": det_reversal_prob,
            "early_warnings": det_out.get("early_warnings", []) or [],
            "arbiter_conflict": conflict,
            "arbiter_strategy": strategy,
            "source_weights": {"main": self._w_main, "detector": self._w_detector},
            "detector_raw": det_out,
        }

    def _record(
        self, resolved: Dict, symbol: Optional[str], main_regime: Optional[str],
        det_regime: Optional[str], strategy: str, main_conf: float,
        det_conf: float, blended_conf: float, conflict: bool,
    ) -> None:
        self._arbitrations_total += 1          # #270: 分母含 consensus / main_fallback
        entry = {
            "ts": datetime.now().isoformat(),
            "symbol": symbol,
            "main_regime": main_regime,
            "detector_regime": det_regime,
            "resolved": resolved.get("regime"),
            "strategy": strategy,
            "main_conf": round(main_conf, 4),
            "det_conf": round(det_conf, 4),
            "blended_conf": round(blended_conf, 4),
            "conflict": conflict,
        }
        self._history.append(entry)
        if not conflict:
            return

        self._conflicts_total += 1
        key = (symbol, main_regime, det_regime, strategy, entry["resolved"])
        now = time.monotonic()
        last_at = self._fold_window.get(key)
        if (last_at is not None
                and self._repeat_suppress_seconds > 0.0
                and (now - last_at) < self._repeat_suppress_seconds):
            # 同状态重复（实测占绝大多数）：只累计，不落盘、不打日志（#269/#271）
            self._suppressed_repeats += 1
            return

        # 状态跃迁/窗口到期 ⇒ 必报，并把折叠计数随行上报（不静默丢弃）
        entry["arbitrations_total"] = self._arbitrations_total
        entry["conflicts_total"] = self._conflicts_total
        entry["suppressed_repeats"] = self._suppressed_repeats
        self._suppressed_repeats = 0
        self._remember_fold(key, now)
        self._conflicts_logged += 1
        entry["conflicts_logged"] = self._conflicts_logged
        # #287：折叠表规模随行落盘，「每键每窗一条」就能从磁盘证伪（单槽时代恒 ≤1，
        # 按键折叠后应等于并发冲突键数）——没有这个字段，重启后只能靠行数反推。
        entry["fold_keys"] = len(self._fold_window)
        entry["conflict_log"] = self._conflict_log          # #264: 绝对证据路径随行自证
        _log_safe(
            f"[RegimeArbiter] conflict symbol={symbol} main={main_regime} "
            f"detector={det_regime} strategy={strategy} resolved={entry['resolved']} "
            f"suppressed_repeats={entry['suppressed_repeats']} "
            f"arbitrations_total={self._arbitrations_total}"
        )
        self._write_conflict_log(entry)

    def _remember_fold(self, key: Tuple, now: float) -> None:
        """记下该键本次上报时刻（#287），并给折叠表本身封顶——它不得成为第二个无界账本。

        键空间 = symbol × main × detector × strategy × resolved，实盘 ~30 个 symbol 在管，
        仍可能超过上限；溢出时先淘汰最旧的半数，保留的多半是仍在轮询的活跃键。
        """
        self._fold_window[key] = now
        if len(self._fold_window) <= _FOLD_KEYS_MAX:
            return
        evict = sorted(self._fold_window, key=self._fold_window.get)
        for stale in evict[:len(evict) - _FOLD_KEYS_MAX // 2]:
            self._fold_window.pop(stale, None)

    def _rotate_conflict_log(self) -> None:
        """有界轮转（#269）：超上限则 .1..N 后移，失败只报告不影响仲裁。"""
        if self._conflict_log_keep <= 0 or self._conflict_log_max_bytes <= 0:
            return
        try:
            size = os.path.getsize(self._conflict_log)
        except OSError:
            return
        if size < self._conflict_log_max_bytes:
            return
        keep = self._conflict_log_keep
        try:
            oldest = f"{self._conflict_log}.{keep}"
            if os.path.exists(oldest):
                os.remove(oldest)
            for idx in range(keep - 1, 0, -1):
                src = f"{self._conflict_log}.{idx}"
                if os.path.exists(src):
                    os.replace(src, f"{self._conflict_log}.{idx + 1}")
            os.replace(self._conflict_log, f"{self._conflict_log}.1")
            _log_safe(
                f"[RegimeArbiter] conflict log rotated at {size / 1e6:.1f}MB → .1 "
                f"(keep={keep}, path={self._conflict_log})"
            )
        except Exception as exc:
            _log_safe(f"[RegimeArbiter] conflict log rotate failed: {exc}")

    def _write_conflict_log(self, entry: Dict) -> None:
        """追加写冲突日志 JSONL（绝对路径 + 有界轮转，#269）。"""
        try:
            self._rotate_conflict_log()
            os.makedirs(os.path.dirname(self._conflict_log), exist_ok=True)
            with open(self._conflict_log, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as exc:
            _log_safe(f"[RegimeArbiter] conflict log write failed: {exc}")

    def get_arbiter_history(self, limit: int = 200) -> list:
        """返回最近 N 条仲裁记录。"""
        return list(self._history)[-limit:]

    def get_conflict_stats(self) -> Dict[str, Any]:
        """返回冲突统计（供 dashboard 调用）。

        #270：原先只有进程内 deque(≤200) 这一个分母，重启即清零；现在同时给出
        自启动累计口径（arbitrations_total / conflicts_total）与落盘口径
        （conflicts_logged / suppressed_repeats），三者可互相核对。

        核对式（#297 的单测把它钉住了）：
        `conflicts_logged + Σ(行内 suppressed_repeats) + suppressed_repeats == conflicts_total`。
        `suppressed_repeats` 不是累计值——`_record` 每次发射后清零（`regime_arbiter.py:460`），
        所以它只表示「上次落盘以来折叠掉的重复数」，内存里读出来的是**尚未结转的待落盘部分**。
        把它当累计值去加会凭空造出一条不存在的丢数结论。
        """
        total = len(self._history)
        conflicts = sum(1 for e in self._history if e.get("conflict"))
        return {
            "total_arbitrations": total,
            "conflicts": conflicts,
            "conflict_rate": (conflicts / total) if total > 0 else 0.0,
            "strategy_distribution": _count_strategies(self._history),
            "arbitrations_total": self._arbitrations_total,
            "conflicts_total": self._conflicts_total,
            "conflict_rate_since_boot": (
                self._conflicts_total / self._arbitrations_total
                if self._arbitrations_total > 0 else 0.0
            ),
            "conflicts_logged": self._conflicts_logged,
            "suppressed_repeats": self._suppressed_repeats,
            # #287：并发冲突键数——单槽时代这个值恒 ≤1，按键折叠后应≈一轮内实际冲突的键数
            "fold_keys": len(self._fold_window),
            "repeat_suppress_seconds": self._repeat_suppress_seconds,
            "conflict_log": self._conflict_log,
        }


# ── 模块级工具函数 ────────────────────────────────────────

def _safe_float(v, default: float = 0.0) -> float:
    try:
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):  # NaN/Inf
            return default
        return f
    except (TypeError, ValueError):
        return default


def _safe_int(v, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _clip(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _count_strategies(history) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for e in history:
        s = str(e.get("strategy", "unknown"))
        counts[s] = counts.get(s, 0) + 1
    return counts


def _log_safe(msg: str) -> None:
    """安全日志：优先项目 logger（loguru），退回 stdlib，再退回静默。

    #271（第70轮）：原先只用 stdlib `logging.getLogger("regime_arbiter").warning`，
    该 logger 无 handler ⇒ 记录只能靠 root 的 stderr 落进 main_stderr_*.log /
    watchdog_*.log（实测 11-23 占该文件 36848/108624 行＝34%），既无时间戳/级别，
    也不在权威 trading_*.log 里，取证不可归属（#210/#211 家族）。
    现改为运行时惰性取 loguru（避免 import 期循环依赖），失败才退回 stdlib。
    """
    try:
        from loguru import logger
        logger.warning(msg)
        return
    except Exception:
        pass
    try:
        import logging
        logging.getLogger("regime_arbiter").warning(msg)
    except Exception:
        pass
