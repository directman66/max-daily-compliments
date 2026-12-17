@echo off
cd /d "%~dp0"
rem Prefer the official Python launcher (py) over whatever "python" is on PATH
set "PY=python"
py -3 --version >nul 2>nul
if not errorlevel 1 set "PY=py -3"

echo Installing libraries (maxapi-python, croniter)...
rem --trusted-host flags are needed on corporate networks with SSL inspection
%PY% -m pip install -U maxapi-python croniter --disable-pip-version-check --trusted-host pypi.org --trusted-host files.pythonhosted.org --trusted-host pypi.python.org
if errorlevel 1 (
    echo.
    echo FAILED to install. Install Python 3.10+ from https://www.python.org/downloads/
    echo and check "Add python.exe to PATH" during setup.
)
pause
