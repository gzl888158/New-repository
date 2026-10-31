@echo off
rem Switch to project root (this script lives in scripts\)
cd /d "%~dp0.."
python scripts\client.py
