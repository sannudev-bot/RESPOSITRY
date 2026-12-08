@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" send_test_signal.py SELL
pause
