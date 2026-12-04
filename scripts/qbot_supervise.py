"""Qbot 监督器入口：实盘只读观察（不写实盘、不撤单、不触发/解除 L0）。

用法：
  .venv/Scripts/python.exe scripts/qbot_supervise.py --once
  .venv/Scripts/python.exe scripts/qbot_supervise.py            # 常驻，5s 一轮
退出码：GREEN/YELLOW=0，RED=1（便于计划任务/巡检）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from qbot.config import DEFAULT_CONFIG, load_config  # noqa: E402
from qbot.supervisor import QbotSupervisor  # noqa: E402


def _print_report(report) -> None:
    payload = {
        "status": report.status,
        "checked_at": report.checked_at,
        "breaches": [b.__dict__ for b in report.breaches],
        "observed": report.observed,
    }
    print(json.dumps(payload, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description="Qbot live supervisor (read-only)")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=float, default=0.0,
                        help="覆盖 supervisor.check_interval_s")
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    cfg = load_config(args.config)
    supervisor = QbotSupervisor(cfg.supervisor,
                                runtime_dir=Path(cfg.paper.state_dir),
                                live_data_dir=Path(cfg.supervisor.live.data_dir))
    interval = args.interval or cfg.supervisor.check_interval_s
    last_code = 0
    while True:
        report = supervisor.check_live()
        supervisor.record_live_status(report)
        _print_report(report)
        last_code = 0 if report.status != "RED" else 1
        if args.once:
            return last_code
        time.sleep(max(1.0, interval))


if __name__ == "__main__":
    raise SystemExit(main())
