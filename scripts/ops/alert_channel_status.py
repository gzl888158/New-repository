#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""#340 只读出口：告警通道「配了没有 / 采纳了没有 / 窗内真投出去没有」。

用法：
    ./.venv/Scripts/python.exe scripts/ops/alert_channel_status.py [--window-h 24]

退出码（与 `exchange_drift_check.py` 同一谓词习惯：0/1 是结论，2 是问不到）：
    0 = 至少一条外部通道被 AlertManager 采纳，回执账本读得到，且窗内 CRITICAL 至少投出过一条
    1 = 零通道被采纳（= 实盘 11-25 的形状：279 条 CRITICAL 全走 no_channel_configured），
        或有 CRITICAL 而窗内送达 0
    2 = 配置读不到，或**通道已就绪但回执账本读不到**（有通道却无账可查＝无法证明投出过，
        绝不降级成 0；本批实测初版正是把这条报成 0，由 `test_r80_alert_channel_340` 撞出）

纯读：不投递、不写任何文件、不改任何配置。
"""
from __future__ import annotations

import argparse
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from utils.alert_channel_readiness import (  # noqa: E402
    CHANNEL_NAMES, VERDICT_ADOPTED, channel_readiness, delivery_tally, readiness_gaps, redact_url,
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="告警通道就绪性只读检查（#340）")
    parser.add_argument("--window-h", type=float, default=24.0,
                        help="投递回执统计窗口（小时），默认 24")
    parser.add_argument("--data-dir", default=None,
                        help="回执账本所在目录，默认 <repo>/data")
    args = parser.parse_args(argv)

    config = None
    load_error = ""
    try:
        from configs.settings import load_config
        config = load_config()
    except Exception as exc:  # 读不到就是 2，不降级成「没事」
        load_error = f"{type(exc).__name__}: {exc}"

    report = channel_readiness(config, os.environ)
    receipt_path = os.path.join(args.data_dir or os.path.join(REPO, "data"),
                                "alert_delivery.jsonl")
    tally = delivery_tally(receipt_path, window_h=args.window_h)

    print(f"#340 告警通道就绪性  窗口={args.window_h:g}h")
    print(f"  notifications_enabled={report['notifications_enabled']} "
          f"providers={report['providers_listed']}")
    for name in CHANNEL_NAMES:
        # 配置读不到时 channels 是空表：这里必须容忍缺项，否则「问不到」会先崩成 traceback，
        # 连 rc=2 都报不出来（本批实测由 test_unreadable_config_is_not_a_conclusion 撞出）。
        c = report["channels"].get(name) or {}
        host = ""
        if name == "webhook" and config:
            host = redact_url((config.get("monitoring") or {}).get("alert_webhook")
                              or os.environ.get("ALERT_WEBHOOK"))
        print(f"  {name:<9} listed={c.get('listed_in_providers')} cred={c.get('credential_present')} "
              f"enabled={c.get('enabled_flag')} adopted={c.get('adopted')}"
              + (f" host={host}" if host else ""))
    print(f"  verdict={report['verdict']} adopted={report['adopted']}")
    if tally.get("gaps") or not tally["exists"]:
        print(f"  回执账本: exists={tally['exists']} gaps={tally.get('gaps') or 'file_absent'}"
              f"（{receipt_path}）")
    else:
        print(f"  回执账本: 窗内 {tally['rows']} 行 by_verdict={tally['by_verdict']}")
        print(f"            CRITICAL/EMERGENCY {tally['critical_rows']} 条，"
              f"其中外部送达 {tally['critical_delivered']} 条；last_ts={tally['last_ts']}")
    for gap in (list(report["gaps"]) + list(tally.get("gaps") or [])
                + readiness_gaps(report) + ([f"config_load_failed:{load_error}"] if load_error else [])):
        print(f"  - {gap}")

    if load_error or not report["config_available"]:
        return 2
    if report["verdict"] != VERDICT_ADOPTED:
        return 1
    if not tally["exists"]:
        # 有可用通道却拿不到回执账本：投递能力无法证明，不能报成 0（#327 族假干净）
        return 2
    if tally["critical_rows"] and not tally["critical_delivered"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
