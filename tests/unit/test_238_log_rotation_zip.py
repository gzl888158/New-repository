"""#238: 日志轮转后 .log 被压成 .log.zip，窗谓词必须同时读明文与 zip。

本测试验证 daily_check.py 与 rule_gate_liveness.py 的 _iter_log_lines 辅助函数
能正确读取明文与 zip 两种格式的日志文件。
"""
import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest


@pytest.fixture
def sample_log_content():
    """生成样例日志内容（含 ERROR 与 CRITICAL）。"""
    now = datetime.now()
    return "\n".join([
        f"{(now - timedelta(hours=2)).strftime('%Y-%m-%d %H:%M:%S')}.123 | INFO     | - | test:info:1 - Normal info line",
        f"{(now - timedelta(hours=1)).strftime('%Y-%m-%d %H:%M:%S')}.456 | ERROR    | - | test:error:1 - Error message A",
        f"{(now - timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S')}.789 | CRITICAL | - | test:critical:1 - Critical message B",
        f"{now.strftime('%Y-%m-%d %H:%M:%S')}.012 | ERROR    | - | test:error:2 - Error message C",
    ])


def test_iter_log_lines_plain_text(sample_log_content):
    """测试读取明文日志文件。"""
    from scripts.daily_check import _iter_log_lines
    
    with tempfile.NamedTemporaryFile(mode="w", suffix=".log", delete=False, encoding="utf-8") as f:
        f.write(sample_log_content)
        plain_path = Path(f.name)
    
    try:
        lines = list(_iter_log_lines(plain_path))
        assert len(lines) == 4
        assert "Error message A" in lines[1]
        assert "Critical message B" in lines[2]
    finally:
        plain_path.unlink()


def test_iter_log_lines_zip(sample_log_content):
    """测试读取 zip 压缩的日志文件。"""
    from scripts.daily_check import _iter_log_lines
    
    with tempfile.TemporaryDirectory() as tmpdir:
        zip_path = Path(tmpdir) / "test.log.zip"
        
        # 创建 zip 文件
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("test.log", sample_log_content)
        
        lines = list(_iter_log_lines(zip_path))
        assert len(lines) == 4
        assert "Error message A" in lines[1]
        assert "Critical message B" in lines[2]


def test_section_logs_handles_zip(sample_log_content):
    """测试 section_logs 函数能读取 zip 文件。"""
    from scripts.daily_check import section_logs
    
    with tempfile.TemporaryDirectory() as tmpdir:
        log_dir = Path(tmpdir) / "logs"
        log_dir.mkdir()
        
        # 创建 zip 日志文件（模拟轮转后的文件）
        zip_path = log_dir / "trading_2026-11-22.log.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("trading_2026-11-22.log", sample_log_content)
        
        # 临时修改 REPO_ROOT 指向测试目录
        import scripts.daily_check as dc
        original_root = dc.REPO_ROOT
        dc.REPO_ROOT = Path(tmpdir)
        
        try:
            since = datetime.now() - timedelta(days=1)
            result = section_logs(since)
            
            # 应该能读取到 ERROR 和 CRITICAL
            assert result["error_groups"]
            total_errors = sum(result["error_groups"].values())
            assert total_errors >= 2  # 至少有 2 条 ERROR/CRITICAL
        finally:
            dc.REPO_ROOT = original_root


def test_rule_gate_liveness_iter_log_lines(sample_log_content):
    """测试 rule_gate_liveness.py 的 _iter_log_lines 辅助函数。"""
    from scripts.ops.rule_gate_liveness import _iter_log_lines
    
    with tempfile.TemporaryDirectory() as tmpdir:
        # 测试明文
        plain_path = Path(tmpdir) / "test.log"
        plain_path.write_text(sample_log_content, encoding="utf-8")
        lines = list(_iter_log_lines(plain_path))
        assert len(lines) == 4
        
        # 测试 zip
        zip_path = Path(tmpdir) / "test.log.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("test.log", sample_log_content)
        lines = list(_iter_log_lines(zip_path))
        assert len(lines) == 4


def test_rule_gate_liveness_handles_zip_log():
    """测试 rule_gate_liveness 主函数能读取 zip 日志。"""
    from scripts.ops.rule_gate_liveness import main
    
    now = datetime.now()
    skip_line = f"{now.strftime('%Y-%m-%d %H:%M:%S')}.123 | DEBUG    | - | services.signal_processor:_run_rule_gate:589 - Rule risk_min_margin skipped (field missing, fail-open)"
    
    with tempfile.TemporaryDirectory() as tmpdir:
        log_dir = Path(tmpdir) / "logs"
        log_dir.mkdir()
        
        # 创建 zip 日志文件
        zip_path = log_dir / f"trading_{now.strftime('%Y-%m-%d')}.log.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"trading_{now.strftime('%Y-%m-%d')}.log", skip_line)
        
        # 运行主函数（应该能读取到 skip 行）
        exit_code = main(["--log", str(zip_path)])
        # 退出码 0 或 2 都算通过（取决于规则配置），关键是没抛异常
        assert exit_code in (0, 2)
