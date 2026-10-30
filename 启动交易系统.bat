@echo off
chcp 65001 >nul
setlocal
title OKX Quant Trading System - Start
cd /d "%~dp0"

rem Use UTF-8 for Python console output (Chinese UI is printed by start.py)
set "PYTHONIOENCODING=utf-8"

echo ============================================================
echo   OKX Quant Trading System - Start
echo ============================================================
echo.

rem Prefer local .venv; fall back to shared .venv in the parent directory
set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo   [INFO] Local .venv missing, fallback to ..\.venv
    set "PY=..\.venv\Scripts\python.exe"
)
if not exist "%PY%" (
    echo [ERROR] Virtual env not found: checked .venv and ..\.venv
    echo         Create it: python -m venv .venv
    echo         Install:   .venv\Scripts\python.exe -m pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

if not exist "start.py" (
    echo [ERROR] start.py not found in %~dp0
    echo         Keep this script in the project root and run it there.
    echo.
    pause
    exit /b 1
)

echo   Python: %PY%
echo.

"%PY%" start.py
set "RC=%errorlevel%"

if not "%RC%"=="0" (
    echo.
    echo [ERROR] Launch failed, exit code: %RC%
    echo         Check data\startup_status.json and logs\watchdog_*.log
    echo.
    pause
)

exit /b %RC%
