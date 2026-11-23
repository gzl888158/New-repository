"""
#210 测试：日志行进程身份标识

验证多写入者（engine/dashboard/watchdog/test）共文件时，
日志行可通过 proc_role 和 pid 字段归属到具体进程。
"""
import os
import re
import tempfile
from pathlib import Path

import pytest
from loguru import logger


def test_log_format_includes_process_identity():
    """验证日志格式包含 proc_role 和 pid 字段"""
    # 配置进程身份
    logger.configure(extra={"proc_role": "test", "pid": 12345})
    
    # 创建临时日志文件
    with tempfile.TemporaryDirectory() as tmpdir:
        log_file = Path(tmpdir) / "test.log"
        
        # 添加处理器
        handler_id = logger.add(
            str(log_file),
            format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {extra[proc_role]:<9} | pid={extra[pid]:<5} | {message}",
            level="DEBUG",
            encoding="utf-8",
            enqueue=False  # 同步写入以便立即读取
        )
        
        try:
            # 写入测试日志
            logger.info("Test message")
            
            # 刷新并读取日志
            logger.remove(handler_id)
            
            content = log_file.read_text(encoding="utf-8")
            
            # 验证格式包含进程身份
            assert "test" in content, "日志应包含 proc_role 字段"
            assert "12345" in content, "日志应包含 pid 字段"
            assert "Test message" in content, "日志应包含原始消息"
            
            # 验证格式结构：role | pid=xxx | message
            pattern = r"\|\s*test\s*\|\s*pid=12345\s*\|"
            assert re.search(pattern, content), f"日志格式不符合预期：{content}"
            
        finally:
            # 清理
            try:
                logger.remove(handler_id)
            except ValueError:
                pass


def test_default_process_identity():
    """验证未配置时使用默认值"""
    # 重置为默认值
    logger.configure(extra={"proc_role": "unknown", "pid": 0})
    
    with tempfile.TemporaryDirectory() as tmpdir:
        log_file = Path(tmpdir) / "test.log"
        
        handler_id = logger.add(
            str(log_file),
            format="{extra[proc_role]:<9} | pid={extra[pid]:<5} | {message}",
            level="DEBUG",
            encoding="utf-8",
            enqueue=False
        )
        
        try:
            logger.info("Default identity test")
            logger.remove(handler_id)
            
            content = log_file.read_text(encoding="utf-8")
            
            # 验证默认值
            assert "unknown" in content, "未配置时应使用默认 proc_role='unknown'"
            assert "0" in content, "未配置时应使用默认 pid=0"
            
        finally:
            try:
                logger.remove(handler_id)
            except ValueError:
                pass


def test_process_identity_configuration():
    """验证 configure_process_identity 类方法（kernel/unified_layer.py）"""
    from kernel.unified_layer import StructuredLogger
    
    # 测试配置方法
    StructuredLogger.configure_process_identity("test_role", 99999)
    
    with tempfile.TemporaryDirectory() as tmpdir:
        log_file = Path(tmpdir) / "test.log"
        
        handler_id = logger.add(
            str(log_file),
            format="{extra[proc_role]:<9} | pid={extra[pid]:<5} | {message}",
            level="DEBUG",
            encoding="utf-8",
            enqueue=False
        )
        
        try:
            logger.info("Configuration test")
            logger.remove(handler_id)
            
            content = log_file.read_text(encoding="utf-8")
            
            # 验证配置生效
            assert "test_role" in content, "配置的角色应出现在日志中"
            assert "99999" in content, "配置的 PID 应出现在日志中"
            
        finally:
            try:
                logger.remove(handler_id)
            except ValueError:
                pass


def test_main_py_engine_identity():
    """验证 main.py 配置 engine 身份"""
    # 读取 main.py 源码验证配置
    main_py = Path(__file__).parent.parent.parent / "main.py"
    content = main_py.read_text(encoding="utf-8")
    
    # 验证 setup_logging 函数配置了 engine 身份
    assert 'logger.configure(extra={"proc_role": "engine"' in content, \
        "main.py 应配置 proc_role='engine'"
    assert "pid=os.getpid()" in content or "pid = os.getpid()" in content, \
        "main.py 应使用 os.getpid() 获取进程 ID"


def test_dashboard_api_identity():
    """验证 dashboard_api.py 配置 dashboard 身份

    #256: 本条原判据（模块级 `logger.configure(extra={"proc_role": "dashboard"})`）已被推翻——
    引擎经 `_config_builder` 惰性导入 dashboard_api 时，这行会在引擎进程里执行，
    把整窗引擎日志改标成 dashboard（实盘 pid=64316：2933 行 dashboard / 0 行 engine）。
    身份现在必须由入口脚本判据担保：只有 dashboard_api.py 自己是入口时才认领。
    """
    dashboard_py = Path(__file__).parent.parent.parent / "dashboard_api.py"
    content = dashboard_py.read_text(encoding="utf-8")

    # 验证配置了 dashboard 身份
    assert '"dashboard"' in content, "dashboard_api.py 应声明 dashboard 身份"
    assert "claim_process_identity" in content, \
        "dashboard_api.py 应走带入口判据的身份认领（#256）"


def test_watchdog_identity():
    """验证 watchdog.py 配置 watchdog 身份"""
    watchdog_py = Path(__file__).parent.parent.parent / "watchdog.py"
    content = watchdog_py.read_text(encoding="utf-8")
    
    # 验证配置了 watchdog 身份
    assert 'logger.configure(extra={"proc_role": "watchdog"' in content, \
        "watchdog.py 应配置 proc_role='watchdog'"


def test_log_format_consistency():
    """验证所有入口点的日志格式一致性"""
    # 读取三个入口点的日志格式
    main_py = Path(__file__).parent.parent.parent / "main.py"
    watchdog_py = Path(__file__).parent.parent.parent / "watchdog.py"
    unified_layer_py = Path(__file__).parent.parent.parent / "kernel" / "unified_layer.py"
    
    main_content = main_py.read_text(encoding="utf-8")
    watchdog_content = watchdog_py.read_text(encoding="utf-8")
    unified_content = unified_layer_py.read_text(encoding="utf-8")
    
    # 验证都包含 proc_role 和 pid 字段
    for name, content in [("main.py", main_content), 
                          ("watchdog.py", watchdog_content),
                          ("unified_layer.py", unified_content)]:
        assert "{extra[proc_role]" in content or "proc_role" in content, \
            f"{name} 的日志格式应包含 proc_role 字段"
        assert "{extra[pid]" in content or "pid=" in content, \
            f"{name} 的日志格式应包含 pid 字段"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
