@echo off
cd /d "%~dp0"
rem Prefer the official Python launcher (py) over whatever "python" is on PATH
set "PY=python"
py -3 --version >nul 2>nul
if not errorlevel 1 set "PY=py -3"

echo Opening web interface at http://127.0.0.1:8765 ...
%PY% webui.py
pause
