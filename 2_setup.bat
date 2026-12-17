@echo off
cd /d "%~dp0"
set "PY=python"
py -3 --version >nul 2>nul
if not errorlevel 1 set "PY=py -3"

%PY% -c "import pymax" 2>nul
if errorlevel 1 (
    echo Library pymax is missing - installing maxapi-python...
    %PY% -m pip install -U maxapi-python croniter
    if errorlevel 1 (
        echo.
        echo FAILED to install. Install Python 3.10+ from https://www.python.org/downloads/
        echo and check "Add python.exe to PATH" during setup.
        pause
        exit /b 1
    )
)
%PY% sender.py setup
pause
