"""生成 P2-1 / M2 一致性报告（只读行情、不连网、不下单）。

运行：
    .venv\\Scripts\\python.exe tests\\parity\\run_parity_report.py
输出：
    docs/research/P2-1_M2_parity_report.md
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.parity.parity_harness import (  # noqa: E402
    generate_bars,
    render_markdown,
    run_parity,
)

REPORT_PATH = ROOT / "docs" / "research" / "P2-1_M2_parity_report.md"


def main() -> int:
    bars = generate_bars(count=1500, seed=20261112)
    result = run_parity(bars)

    markdown = render_markdown(result, generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(markdown, encoding="utf-8")

    summary = {
        "bars": result.bars,
        "legacy_intents": result.legacy_intents,
        "core_intents": result.core_intents,
        "matched": result.matched,
        "union": result.union,
        "l1_rate": round(result.l1_rate, 4),
        "price_mismatch": result.price_mismatch,
        "confidence_mismatch": result.confidence_mismatch,
        "max_confidence_delta": round(result.max_confidence_delta, 6),
        "reason_distribution": result.reason_distribution,
        "report": str(REPORT_PATH),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
