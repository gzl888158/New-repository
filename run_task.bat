@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" start.py <nul >> logs\start_task.out 2>&1
