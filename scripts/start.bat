@echo off
chcp 65001 >nul
:: Switch to project root (this script lives in scripts\)
cd /d "%~dp0.."

echo ============================================================
echo   OKX Quant Trading System - Unified Launcher
echo ============================================================
echo.

:: Check Python environment
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Virtual env not found. Run first: python -m venv .venv
    pause
    exit /b 1
)

:: Kill only this project's Python processes (watchdog.py / main.py / dashboard_api.py)
echo [1/3] Cleaning up existing processes...
for /f "tokens=2" %%p in ('tasklist /FI "IMAGENAME eq python.exe" /FO CSV ^| findstr /C:"watchdog.py" /C:"main.py" /C:"dashboard_api.py" 2^>nul') do (
    set "pid=%%~p"
    if defined pid taskkill /F /PID %%~p /T 2>nul
)
echo       Cleanup done

:: Create log/data directories
if not exist "logs" mkdir logs
if not exist "data" mkdir data

:: Start watchdog (monitors and restarts main.py)
echo [2/3] Starting Watchdog + trading engine...
start "OKX-Watchdog" .venv\Scripts\python.exe watchdog.py
:: Get the just-started process PID
timeout /t 1 /nobreak >nul
for /f "tokens=2" %%p in ('tasklist /FI "WINDOWTITLE eq OKX-Watchdog*" /FO CSV 2^>nul') do set "WPID=%%~p"
if defined WPID (echo       Watchdog PID: %WPID%) else (echo       Watchdog: started - PID not resolvable via window title)

:: Wait for main.py initialization
timeout /t 3 /nobreak >nul

:: Start Dashboard API server
echo [3/3] Starting Dashboard server...
start "OKX-Dashboard" .venv\Scripts\python.exe dashboard_api.py
timeout /t 1 /nobreak >nul
for /f "tokens=2" %%p in ('tasklist /FI "WINDOWTITLE eq OKX-Dashboard*" /FO CSV 2^>nul') do set "DPID=%%~p"
if defined DPID (echo       Dashboard PID: %DPID%) else (echo       Dashboard PID: started)

echo.
echo ============================================================
echo   Startup complete!
echo.
echo   Dashboard:      http://localhost:8080
echo   Trading engine: managed by Watchdog (auto-restart on crash)
echo   DASHBOARD_TOKEN: configured (see .env)
echo ============================================================
echo.
echo   To stop: double-click stop.bat or close this window
echo.

timeout /t 5 /nobreak >nul
exit /b 0
