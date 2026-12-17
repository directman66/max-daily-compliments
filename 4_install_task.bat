@echo off
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "install_task.ps1"
pause
