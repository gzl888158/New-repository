@echo off
rem Switch to project root (this script lives in scripts\)
cd /d "%~dp0.."

echo ============================================================
echo   OKX Quant Trading System - Desktop Client
echo ============================================================
echo.

if not exist ".venv\Scripts\pythonw.exe" (
    echo [ERROR] Virtual env not found: .venv\Scripts\pythonw.exe
    pause
    exit /b 1
)

echo Starting, please wait...
:: Launch without console window via pythonw.exe
start "" ".venv\Scripts\pythonw.exe" scripts\desktop_app.py
echo Desktop window started!
echo.
pause
