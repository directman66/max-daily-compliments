@echo off
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "uninstall_task.ps1"
pause
