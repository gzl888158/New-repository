"""Qbot 纸面高频引擎入口。

示例：
  .venv/Scripts/python.exe scripts/qbot_run.py --duration 600 --tag smoke1
  .venv/Scripts/python.exe scripts/qbot_run.py --duration 0        # 一直跑到 Ctrl+C
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from qbot.config import DEFAULT_CONFIG, load_config  # noqa: E402
from qbot.runner import PaperRunner  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Qbot paper HFT runner")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--duration", type=float, default=0.0,
                        help="运行秒数；0=直到 Ctrl+C")
    parser.add_argument("--max-ticks", type=int, default=0)
    parser.add_argument("--tag", default=None, help="运行标签（默认 UTC 时间戳）")
    parser.add_argument("--state-dir", default=None, help="覆盖 runtime 根目录")
    args = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    cfg = load_config(args.config)
    runner = PaperRunner(cfg, tag=args.tag,
                         runtime_root=Path(args.state_dir) if args.state_dir else None)
    report = runner.run(duration_s=args.duration,
                        max_ticks=(args.max_ticks or None))
    summary = {
        "tag": report.get("tag"),
        "halted": report.get("halted"),
        "verdict": report.get("verdict"),
        "round_trips": report.get("round_trips"),
        "net_total": report.get("net_total"),
        "net_to_cost": report.get("net_to_cost"),
        "report": str(runner.run_dir / "report.md"),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
