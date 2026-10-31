@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   OKX Quant Trading System - Stop
echo ============================================================
echo.

echo Stopping all Python processes...
taskkill /F /IM python.exe /T 2>nul

timeout /t 2 /nobreak >nul

:: Verify no Python process remains
tasklist /FI "IMAGENAME eq python.exe" 2>nul | find /I "python.exe" >nul
if %errorlevel%==0 (
    echo [WARN] Python processes still remain
) else (
    echo [ OK ] All processes stopped
)

echo.
echo System stopped safely.
pause
exit /b 0
