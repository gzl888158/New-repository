"""Qbot 纸面报告：读取 journal.jsonl，输出晋级判据与 markdown。

用法：
  .venv/Scripts/python.exe scripts/qbot_report.py --run <tag>
  .venv/Scripts/python.exe scripts/qbot_report.py --journal runtime/qbot/runs/<tag>/journal.jsonl
不加 --run/--journal 时取 runtime/qbot/runs 下最新一次。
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
from qbot.metrics import build_report, render_markdown  # noqa: E402
from qbot.state import atomic_write_json  # noqa: E402
from dataclasses import asdict  # noqa: E402


def _latest_journal(state_dir: Path) -> Path:
    runs = sorted((state_dir / "runs").glob("*/journal.jsonl"),
                  key=lambda p: p.stat().st_mtime)
    if not runs:
        raise SystemExit(f"未找到 journal: {state_dir / 'runs'}")
    return runs[-1]


def main() -> int:
    parser = argparse.ArgumentParser(description="Qbot paper report")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--run", default=None)
    parser.add_argument("--journal", default=None)
    parser.add_argument("--write", action="store_true", help="同时写 report.json/md")
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    cfg = load_config(args.config)
    state_dir = Path(cfg.paper.state_dir)
    if args.journal:
        journal = Path(args.journal)
    elif args.run:
        journal = state_dir / "runs" / args.run / "journal.jsonl"
    else:
        journal = _latest_journal(state_dir)
    if not journal.exists():
        raise SystemExit(f"journal 不存在: {journal}")

    report = build_report(journal)
    markdown = render_markdown(report, journal.parent.name)
    print(markdown)
    if args.write:
        atomic_write_json(journal.parent / "report.json", asdict(report))
        (journal.parent / "report.md").write_text(markdown, encoding="utf-8")
        print(f"written: {journal.parent / 'report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
