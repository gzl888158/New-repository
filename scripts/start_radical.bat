@echo off
chcp 65001 >nul
title OKX Radical Trading System

echo ========================================
echo  OKX Radical Quant Trading System - Start
echo ========================================
echo.

rem Switch to project root (this script lives in scripts\)
cd /d "%~dp0.."

echo [1/2] Starting main trading system...
start "OKX Trading System" cmd /k ".venv\Scripts\python.exe main.py"

timeout /t 5 /nobreak >nul

echo [2/2] Starting dashboard...
start "OKX Dashboard" cmd /k ".venv\Scripts\python.exe dashboard_api.py"

echo.
echo ========================================
echo  Startup complete!
echo  Dashboard: http://localhost:8080
echo ========================================
echo.
pause
