"""生成 P2-1 / M3 一致性报告（只读行情、不连网、不下单）。

运行：
    .venv\\Scripts\\python.exe tests\\parity\\run_parity_report_m3.py
输出：
    docs/research/P2-1_M3_parity_report.md
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.parity.parity_harness_m3 import (  # noqa: E402
    generate_bars,
    render_markdown,
    run_parity,
)

REPORT_PATH = ROOT / "docs" / "research" / "P2-1_M3_parity_report.md"


def main() -> int:
    bars = generate_bars(count=1500, seed=20261112)
    result = run_parity(bars)

    markdown = render_markdown(result, generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(markdown, encoding="utf-8")

    summary = {
        "bars": result.primary.bars,
        "scenarios": [
            {
                "name": scenario.name,
                "grid_step_pct": scenario.grid_step_pct,
                "legacy_signals": scenario.legacy_signals,
                "core_signals": scenario.core_signals,
                "l1": [scenario.matched, scenario.union, round(scenario.l1_rate, 4)],
                "l2": [scenario.qty_matched, scenario.qty_compared, round(scenario.l2_rate, 4)],
                "l3": [scenario.sltp_matched, scenario.sltp_compared, round(scenario.l3_rate, 4)],
                "max_qty_rel_err": scenario.max_qty_rel_err,
                "max_sltp_abs_err": scenario.max_sltp_abs_err,
                "price_mismatch": scenario.price_mismatch,
                "confidence_mismatch": scenario.confidence_mismatch,
                "broker_fills": scenario.broker_fills,
                "broker_cancels": scenario.broker_cancels,
                "ghost_pending": scenario.ghost_pending,
                "reason_distribution": scenario.reason_distribution,
            }
            for scenario in result.scenarios
        ],
        "baseline_samples": list(result.baseline_samples),
        "report": str(REPORT_PATH),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
