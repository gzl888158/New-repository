# -*- coding: utf-8 -*-
r"""#245：ops 窗谓词自证门禁——扫描命中行数必须 > 0，否则探针退出码 = 3。

= 缺陷 =
窗谓词有两种「假干净」形态：
1. **不存在的文件名 glob**：glob 模式不匹配任何文件 ⇒ 扫描 0 行 ⇒ CRITICAL 恒 0
   （看起来干净，实际是没扫到）
2. **只认 ISO T**：时间戳解析器只认 ISO T 格式，但日志用空格分隔 ⇒ 所有时间戳解析为 None
   ⇒ 扫描 0 行 ⇒ CRITICAL 恒 0（同上）

= 门禁 =
`report_window()` 返回扫描命中行数，`main()` 在行数为 0 时退出码 = 3。

= 用法 =
    pytest tests/unit/test_245_window_scan_gate.py -v
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

# 确保可以导入项目模块
ROOT = Path(__file__).parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class TestWindowScanGate:
    """#245：扫描命中行数自证门禁。"""

    def test_report_window_returns_zero_when_no_files_match(self, tmp_path):
        """glob 不匹配任何文件 ⇒ 返回 0。"""
        from scripts.ops._r53_delivery_probe import report_window
        
        # 临时修改 LOGS 目录指向一个空目录
        with patch("scripts.ops._r53_delivery_probe.LOGS", str(tmp_path)):
            today = datetime.now().strftime("%Y-%m-%d")
            lo = f"{today}T00:00:00"
            hi = f"{today}T23:59:59"
            lines_scanned = report_window(lo, hi)
            assert lines_scanned == 0, "空目录应返回 0"

    def test_report_window_returns_nonzero_when_files_exist(self, tmp_path):
        """glob 匹配文件且时间戳解析成功 ⇒ 返回 > 0。"""
        from scripts.ops._r53_delivery_probe import report_window
        
        # 创建一个模拟日志文件
        today = datetime.now().strftime("%Y-%m-%d")
        log_file = tmp_path / f"trading_{today}.log"
        # 写入几行带时间戳的日志（loguru 格式：空格分隔）
        now = datetime.now()
        lines = [
            f"{now.strftime('%Y-%m-%d %H:%M:%S.000')} | INFO | test message 1\n",
            f"{now.strftime('%Y-%m-%d %H:%M:%S.001')} | WARNING | test message 2\n",
            f"{now.strftime('%Y-%m-%d %H:%M:%S.002')} | CRITICAL | test message 3\n",
        ]
        log_file.write_text("".join(lines), encoding="utf-8")
        
        with patch("scripts.ops._r53_delivery_probe.LOGS", str(tmp_path)):
            lo = f"{today}T00:00:00"
            hi = f"{today}T23:59:59"
            lines_scanned = report_window(lo, hi)
            assert lines_scanned > 0, f"有文件且时间戳可解析，应返回 > 0，实际返回 {lines_scanned}"

    def test_report_window_returns_zero_when_timestamp_parser_fails(self, tmp_path):
        """时间戳解析全失败 ⇒ 返回 0。"""
        from scripts.ops._r53_delivery_probe import report_window
        
        # 创建一个模拟日志文件，但时间戳格式无法解析
        today = datetime.now().strftime("%Y-%m-%d")
        log_file = tmp_path / f"trading_{today}.log"
        # 写入几行不带有效时间戳的日志
        lines = [
            "INVALID TIMESTAMP | INFO | test message 1\n",
            "NOT A TIMESTAMP | WARNING | test message 2\n",
            "ALSO INVALID | CRITICAL | test message 3\n",
        ]
        log_file.write_text("".join(lines), encoding="utf-8")
        
        with patch("scripts.ops._r53_delivery_probe.LOGS", str(tmp_path)):
            lo = f"{today}T00:00:00"
            hi = f"{today}T23:59:59"
            lines_scanned = report_window(lo, hi)
            assert lines_scanned == 0, "时间戳解析全失败应返回 0"

    def test_main_exits_with_code_3_when_scan_hits_zero(self, tmp_path):
        """扫描命中 0 行 ⇒ main() 退出码 = 3。"""
        from scripts.ops._r53_delivery_probe import main
        
        with patch("scripts.ops._r53_delivery_probe.LOGS", str(tmp_path)):
            today = datetime.now().strftime("%Y-%m-%d")
            argv = ["--lo", f"{today}T00:00:00", "--hi", f"{today}T23:59:59"]
            exit_code = main(argv)
            assert exit_code == 3, f"扫描命中 0 行时退出码应为 3，实际为 {exit_code}"

    def test_main_exits_with_code_0_when_scan_hits_nonzero(self, tmp_path):
        """扫描命中 > 0 行 ⇒ main() 退出码 = 0。"""
        from scripts.ops._r53_delivery_probe import main
        
        # 创建一个模拟日志文件
        today = datetime.now().strftime("%Y-%m-%d")
        log_file = tmp_path / f"trading_{today}.log"
        now = datetime.now()
        lines = [
            f"{now.strftime('%Y-%m-%d %H:%M:%S.000')} | INFO | test message 1\n",
        ]
        log_file.write_text("".join(lines), encoding="utf-8")
        
        with patch("scripts.ops._r53_delivery_probe.LOGS", str(tmp_path)):
            argv = ["--lo", f"{today}T00:00:00", "--hi", f"{today}T23:59:59"]
            exit_code = main(argv)
            assert exit_code == 0, f"扫描命中 > 0 行时退出码应为 0，实际为 {exit_code}"

    def test_main_skip_window_exits_with_code_0(self, tmp_path):
        """--skip-window ⇒ 不扫描日志，退出码 = 0。"""
        from scripts.ops._r53_delivery_probe import main
        
        with patch("scripts.ops._r53_delivery_probe.LOGS", str(tmp_path)):
            argv = ["--skip-window"]
            exit_code = main(argv)
            assert exit_code == 0, f"--skip-window 时退出码应为 0，实际为 {exit_code}"
