@echo off
chcp 65001 >nul
setlocal
title OKX 量化交易系统 - 启动
cd /d "%~dp0.."

:: 统一 UTF-8 输出，避免中文/符号在 cmd 中乱码或编码异常
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

echo ============================================================
echo   OKX 量化交易系统 - 启动
echo ============================================================
echo.

:: 优先使用本项目虚拟环境；本地缺失时回退到上级目录的共享 .venv
set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo   [提示] 本地 .venv 缺失，回退使用上级目录 ..\.venv
    set "PY=..\.venv\Scripts\python.exe"
)
if not exist "%PY%" (
    echo [错误] 虚拟环境不存在: 已检查 .venv 与 ..\.venv
    echo        请先执行: python -m venv .venv
    echo        再安装依赖: .venv\Scripts\python.exe -m pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

if not exist "start.py" (
    echo [错误] 启动编排器不存在: start.py
    echo        当前目录: %~dp0..
    echo        请确认本脚本位于项目 scripts 目录下
    echo.
    pause
    exit /b 1
)

echo   Python: %PY%
echo.

:: start.py 内部已包含环境预检、旧进程清理、Watchdog/Dashboard 启动与状态写入
"%PY%" start.py
set "RC=%errorlevel%"

if not "%RC%"=="0" (
    echo.
    echo [错误] 启动失败，退出码: %RC%
    echo        排查文件: data\startup_status.json、logs\watchdog_*.log
    echo.
    pause
)

exit /b %RC%
