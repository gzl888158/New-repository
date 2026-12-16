#!/usr/bin/env python
"""allocation_decision 逐笔互证审计（只读）——r140（E3）。

用途（验收 ②）：capital_focus_* 类拒绝可由 allocation_decision JSONL 与
funnel 计数（data/signal_flow_stats.json 的 rejections.by_layer/by_reason）逐笔互证。

口径：
  · JSONL（data/allocation_decisions.jsonl）由 CapitalAdaptiveAllocator.evaluate_open
    在对局内逐笔追加，首条出现于引擎装载后——本文件即「装载窗口」证据。
  · funnel 统计跨重启累积（replayed）。因此互证 = stats 现值 − 装载前基线
    （基线由 snapshot 子命令在装载前抓取）。
  · JSONL reason（如 strategy_not_focused）↔ funnel by_reason 键
    （capital_focus_strategy_not_focused，死信原词），映射加前缀。

子命令：
  snapshot --stats data/signal_flow_stats.json --out data/_alloc_baseline.json
  verify   --jsonl data/allocation_decisions.jsonl --stats data/signal_flow_stats.json
           --baseline data/_alloc_baseline.json [--tolerance 0]

退出码：0 一致；1 不一致；2 文件/解析错误。本脚本纯只读，不写任何生产文件。
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, Optional, Tuple

BASELINE_SCHEMA = "allocation_audit_baseline.v1"
FOCUS_PREFIX = "capital_focus_"

# 拒绝理由码 → 预算层（③ 高价 BTC 门独立登记：不与 nano/capital 层混用口径）
REASON_LAYER_HINT = {
    "strategy_not_focused": "capital_allocation",
    "symbol_not_focused": "capital_allocation",
    "single_position_limit": "capital_allocation",
    "focus_position_limit": "capital_allocation",
    "no_eligible_strategy": "capital_allocation",
    "no_eligible_symbol": "capital_allocation",
    "high_value_symbol_low_equity": "high_value_gate",
}


def _load_json(path: str) -> Optional[Dict[str, Any]]:
    """读取 JSON 对象；缺失/损坏返回 None（绝不把「没读到盘」伪造成空基线）。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def _rejections_of(payload: Dict[str, Any]) -> Dict[str, Dict[str, int]]:
    rej = payload.get("rejections")
    if not isinstance(rej, dict):
        # baseline 文件：snapshot 直接把 by_layer/by_reason 存顶层
        rej = payload if isinstance(payload.get("by_layer"), dict) else {}
    by_layer = rej.get("by_layer") or {}
    by_reason = rej.get("by_reason") or {}
    return {
        "by_layer": {str(k): int(v) for k, v in by_layer.items()},
        "by_reason": {str(k): int(v) for k, v in by_reason.items()},
    }


def read_jsonl_counts(path: str) -> Tuple[int, int, Dict[str, int]]:
    """返回 (总行数, allowed 数, 拒绝理由码计数)。坏行容忍跳过。"""
    total = allowed = 0
    rejects: Dict[str, int] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if not isinstance(row, dict):
                    continue
                total += 1
                if row.get("allowed") is True:
                    allowed += 1
                else:
                    reason = str(row.get("reason") or "unknown")
                    rejects[reason] = rejects.get(reason, 0) + 1
    except FileNotFoundError:
        pass
    return total, allowed, rejects


def snapshot(stats_path: str, out_path: str) -> int:
    payload = _load_json(stats_path)
    if payload is None:
        print(f"[allocation-audit] stats 不可读: {stats_path}", file=sys.stderr)
        return 2
    rej = _rejections_of(payload)
    out = {"schema": BASELINE_SCHEMA, **rej}
    try:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
    except Exception as e:
        print(f"[allocation-audit] 基线写入失败: {e}", file=sys.stderr)
        return 2
    print(f"[allocation-audit] baseline -> {out_path} "
          f"(layer total={sum(rej['by_layer'].values())})")
    return 0


def verify(jsonl_path: str, stats_path: str, baseline_path: str,
           tolerance: int = 0) -> int:
    total, allowed, jsonl_rejects = read_jsonl_counts(jsonl_path)
    if total == 0:
        print(f"[allocation-audit] JSONL 无记录（{jsonl_path}）——若无装载窗口请先检查", file=sys.stderr)
    now_payload = _load_json(stats_path)
    if now_payload is None:
        print(f"[allocation-audit] stats 不可读: {stats_path}", file=sys.stderr)
        return 2
    base_payload = _load_json(baseline_path)
    if base_payload is None:
        print(f"[allocation-audit] baseline 不可读（先跑 snapshot）: {baseline_path}",
              file=sys.stderr)
        return 2
    now = _rejections_of(now_payload)
    base = _rejections_of(base_payload)

    delta_layer = (now["by_layer"].get("capital_allocation", 0)
                   - base["by_layer"].get("capital_allocation", 0))
    jsonl_reject_total = sum(jsonl_rejects.values())
    failures = []

    if abs(delta_layer - jsonl_reject_total) > tolerance:
        failures.append(f"layer capital_allocation: stats_delta={delta_layer} "
                        f"jsonl_rejects={jsonl_reject_total}")

    delta_reason = {k: now["by_reason"].get(k, 0) - base["by_reason"].get(k, 0)
                    for k in set(now["by_reason"]) | set(base["by_reason"])
                    if k.startswith(FOCUS_PREFIX)}
    for reason, count in sorted(jsonl_rejects.items()):
        if REASON_LAYER_HINT.get(reason, "capital_allocation") != "capital_allocation":
            continue  # 非本层理由码（如 future high_value_gate 行）不参与本映射
        stat_count = delta_reason.get(FOCUS_PREFIX + reason, 0)
        if abs(stat_count - count) > tolerance:
            failures.append(f"reason {reason}: stats_delta={stat_count} jsonl={count}")
    # 反向：funnel 有增量但 JSONL 缺席
    for funnel_key, count in sorted(delta_reason.items()):
        reason = funnel_key[len(FOCUS_PREFIX):]
        if reason in jsonl_rejects:
            continue
        if abs(count) > tolerance:
            failures.append(f"reason {reason} (funnel-only): stats_delta={count} jsonl=0")

    print(f"[allocation-audit] jsonl_total={total} allowed={allowed} "
          f"rejects={jsonl_reject_total} by_reason={jsonl_rejects}")
    print(f"[allocation-audit] stats_delta(capital_allocation)={delta_layer} "
          f"stats_delta_by_reason={delta_reason}")
    if failures:
        for f_ in failures:
            print(f"[allocation-audit] MISMATCH {f_}", file=sys.stderr)
        return 1
    print("[allocation-audit] OK 逐笔互证一致")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="allocation_decision 逐笔互证审计（只读）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("snapshot", help="装载前抓 stats 基线")
    p_snap.add_argument("--stats", default="data/signal_flow_stats.json")
    p_snap.add_argument("--out", default="data/_alloc_baseline.json")

    p_ver = sub.add_parser("verify", help="JSONL vs stats 增量互证")
    p_ver.add_argument("--jsonl", default="data/allocation_decisions.jsonl")
    p_ver.add_argument("--stats", default="data/signal_flow_stats.json")
    p_ver.add_argument("--baseline", default="data/_alloc_baseline.json")
    p_ver.add_argument("--tolerance", type=int, default=0,
                       help="允许的 flush 滞后笔数（默认 0；stats 每 N 笔才落盘）")

    args = parser.parse_args(argv)
    if args.cmd == "snapshot":
        return snapshot(args.stats, args.out)
    return verify(args.jsonl, args.stats, args.baseline, args.tolerance)


if __name__ == "__main__":
    sys.exit(main())
