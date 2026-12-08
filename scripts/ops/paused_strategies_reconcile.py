"""r137（E2）#523 暂停策略集对账（只读、只告警、不自动动作）。

背景（#523，`docs/ops/_agi_capability_analysis_20261208.md`）：AGI 编排器
`data/agi_orchestrator_state.json::paused_strategies` 与引擎实际生命周期
`data/strategy_manager/state.json::lifecycle_states` 会漂移——12-08 实况 AGI 记
`['ema_trend']` 暂停而 manager 六策略全 running（pause 构造期 add 未绑定部署结果，
manager 生命周期 persist 只写不读）。恢复策略＝增加开仓，须签字（本脚本不碰）；
本脚本只交付告警面：两侧集合逐策略核对，输出 findings，退出码 1 表示存在 critical。

用途：
  .venv/Scripts/python.exe scripts/ops/paused_strategies_reconcile.py          # 文本
  .venv/Scripts/python.exe scripts/ops/paused_strategies_reconcile.py --json   # JSON
边界：只读两个 state 文件；未下单/撤单/划转；不调用引擎；不自动 resume/pause 任何策略。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
AGI_STATE = ROOT / "data" / "agi_orchestrator_state.json"
MANAGER_STATE = ROOT / "data" / "strategy_manager" / "state.json"

#: manager 生命周期里代表「已停」的终态（非 running 即视为业务上的暂停）。
TERMINAL_STOPPED = {"paused", "stopped", "halted", "failed"}


def reconcile(agi_paused: Optional[List[str]],
              lifecycle_states: Optional[Dict[str, str]]) -> List[Dict[str, Any]]:
    """纯函数：逐策略核对两侧暂停集合。返回 findings（code/severity/detail）。"""
    findings: List[Dict[str, Any]] = []
    paused = sorted({str(s).strip() for s in (agi_paused or []) if str(s).strip()})
    lifecycle = {str(k): str(v) for k, v in (lifecycle_states or {}).items()}

    for sym in paused:
        if sym not in lifecycle:
            findings.append({
                "code": "agi_paused_unknown_strategy", "severity": "warning",
                "detail": f"{sym!r}: AGI paused 集合含未知策略（manager 未登记）——集合可能陈旧",
            })
        elif lifecycle[sym] == "running":
            findings.append({
                "code": "agi_paused_but_running", "severity": "critical",
                "detail": f"{sym!r}: AGI 记为暂停、manager lifecycle=running——幽灵暂停集（#523）",
            })
        # 其它非 running 态（paused/stopped/...）视为一致，不告警。

    for sym, state in sorted(lifecycle.items()):
        if sym not in paused and state in TERMINAL_STOPPED:
            findings.append({
                "code": "manager_stopped_not_in_agi", "severity": "warning",
                "detail": f"{sym!r}: manager lifecycle={state}，AGI paused 集合未含——暂停漏记",
            })
    return findings


def _load(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="暂停策略集对账（只读，只告警）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    agi = _load(AGI_STATE)
    manager = _load(MANAGER_STATE)
    missing = [str(p) for p, d in ((AGI_STATE, agi), (MANAGER_STATE, manager)) if d is None]
    findings: List[Dict[str, Any]] = []
    if missing:
        findings.append({
            "code": "state_missing", "severity": "warning",
            "detail": f"状态文件缺失/不可读：{missing}——无法对账（不视为一致）",
        })
    else:
        findings = reconcile(agi.get("paused_strategies") or [],
                             manager.get("lifecycle_states") or {})

    critical = [f for f in findings if f["severity"] == "critical"]
    if args.json:
        print(json.dumps({"findings": findings,
                          "agi_paused": (agi or {}).get("paused_strategies") or [],
                          "lifecycle_states": (manager or {}).get("lifecycle_states") or {}},
                         ensure_ascii=False, indent=2))
    else:
        print(f"[paused_strategies_reconcile] findings n={len(findings)}")
        for f in findings:
            print(f"  [{f['severity']:>8}] {f['code']}: {f['detail']}")
        print("  （只告警，不自动动作；恢复策略=增加开仓，须签字）")
    return 1 if critical else 0


if __name__ == "__main__":
    raise SystemExit(main())
