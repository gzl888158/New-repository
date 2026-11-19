# -*- coding: utf-8 -*-
"""Rotate ledgers whose historical rows mix test-fabricated and real records (#147/#148).

Run PRE-BOOT only (live process must be stopped): both consumers open their
append-only JSONL in __init__, so rotating under a running process loses writes.

Why rotation instead of row-level purge: production RiskMonitor writes the same
round fixture-looking values (100%/50% concentration) every 300s cadence, so no
predicate can separate fabricated rows from real ones without risking deletion
of genuine risk history. Rotation keeps 100% of history (moved, never deleted)
and guarantees provenance purity from the new file onward — test-side sandboxing
(b558983) plus production resolve_data_dir fail-loud (round 30) close both write
paths.

SUMMARY: <ok|fail> rotated=<n> skipped=<n> archived_to=<dir>
Exit codes: 0 ok, 1 refused (live running / file busy), 2 error.
"""
from __future__ import annotations

import datetime as _dt
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LEDGERS = ["risk_events.jsonl", "notification_log.jsonl"]


def _live_process_running() -> bool:
    """True if any stack entry process (main/watchdog/dashboard) is alive."""
    from kernel.process_scope import stack_pids_to_kill  # strict #100/#102 predicate
    pids = [p for p in stack_pids_to_kill(os.getpid(), REPO) if p != os.getpid()]
    if pids:
        print(f"live stack pids still up: {pids}")
    return bool(pids)


def main() -> int:
    if _live_process_running():
        print("SUMMARY: fail refused (live process appears to be running; stop stack first)")
        return 1
    stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_dir = os.path.join(REPO, "data", "archive", f"ledger_pre_rotate_{stamp}")
    moved, skipped = 0, 0
    try:
        for name in LEDGERS:
            src = os.path.join(REPO, "data", name)
            if not os.path.exists(src):
                skipped += 1
                continue
            os.makedirs(archive_dir, exist_ok=True)
            shutil.copy2(src, os.path.join(archive_dir, name))  # backup FIRST
            os.replace(src, os.path.join(archive_dir, name + ".orig"))
            open(src, "a", encoding="utf-8").close()  # fresh empty ledger
            moved += 1
            print(f"rotated {name} -> {archive_dir}")
    except Exception as exc:  # noqa: BLE001 - ops script must report, not crash silently
        print(f"SUMMARY: fail error={exc!r} moved={moved} skipped={skipped}")
        return 2
    print(f"SUMMARY: ok rotated={moved} skipped={skipped} archived_to={archive_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
