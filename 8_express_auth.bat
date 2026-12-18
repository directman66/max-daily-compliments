@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

echo === eXpress account setup (express-cli) ===
echo.

set "CFG=%USERPROFILE%\.config\express-cli\config.json"

rem -- 1. Check Node.js --
node --version >nul 2>nul
if errorlevel 1 (
    echo [X] Node.js not found. Install Node.js 24+ from https://nodejs.org/
    pause
    exit /b 1
)
for /f "delims=" %%v in ('node --version') do set "NODEV=%%v"
echo [OK] Node.js !NODEV! found.
echo !NODEV! | findstr /i "alpha beta rc" >nul
if not errorlevel 1 (
    echo [!] WARNING: unstable Node build ^(alpha/beta^). express-cli can hang
    echo     or fail on such builds - the version check below may freeze.
    echo     Recommended: LTS 24.x -  winget install OpenJS.NodeJS.LTS
    echo     Then close this window, reopen the console and run this file again.
)

rem -- 2. Check express-cli --
echo Checking express-cli (a few seconds)...
express-cli --version 2>nul
if errorlevel 1 (
    echo [X] express-cli not found in PATH. Install it once:
    echo.
    echo     git clone https://github.com/winultra/express-cli.git
    echo     cd express-cli
    echo     npm ci --ignore-scripts
    echo     npm link
    echo.
    echo     Then re-run this file. Alternative: set "express_cli" in config.json,
    echo     e.g. "express_cli": ["node", "C:/tools/express-cli/cli.mjs"]
    pause
    exit /b 1
)
echo [OK] express-cli found.

rem -- 2b. Patch express-cli for Windows privacy checks (idempotent) --
py -3 patch_express_cli.py

rem -- 3. Server addresses config --
if exist "%CFG%" (
    echo [OK] Config already exists, keeping it: %CFG%
    type "%CFG%"
) else (
    echo.
    echo Create server config. Ask your eXpress administrator for the
    echo addresses - the same hosts your web client uses.
    echo.
    set /p RTS=RTS URL   (e.g. https://rts.example.com): 
    set /p CTS=CTS URL   (e.g. https://cts.example.com): 
    set /p WEB=Web origin (e.g. https://express.example.com): 
    if "!RTS!"=="" (echo [X] RTS URL is required. & pause & exit /b 1)
    if "!CTS!"=="" (echo [X] CTS URL is required. & pause & exit /b 1)
    if not exist "%USERPROFILE%\.config\express-cli" mkdir "%USERPROFILE%\.config\express-cli"
    if "!WEB!"=="" (
        > "%CFG%" (
            echo {
            echo   "rts": "!RTS!",
            echo   "cts": "!CTS!"
            echo }
        )
    ) else (
        > "%CFG%" (
            echo {
            echo   "rts": "!RTS!",
            echo   "cts": "!CTS!",
            echo   "webOrigin": "!WEB!"
            echo }
        )
    )
    echo [OK] Written: %CFG%
    echo     If your company uses its own CA certificate, add manually:
    echo       "caFile": "C:/path/to/ca.pem"
    echo     If the server rejects the CLI before login, add "userAgent"
    echo     and "appVersion" - ask your administrator what it accepts.
)
echo.

rem -- 4. Login: create a NEW session by QR (shared sender.py engine).
rem        If QR fails, try importing an ONYX desktop session (Windows only).
echo Creating a new eXpress session by QR through sender.py
echo (shared engine with the web UI). A QR code will open automatically;
echo confirm the login in the eXpress MOBILE app.
echo.
py -3 sender.py express_login
if not errorlevel 1 goto :logged_in
echo.
echo QR login did not complete. Trying to import a session from ONYX desktop...
py -3 sender.py express_import
if not errorlevel 1 goto :logged_in
echo.
echo [X] Login failed. See messages above, fix and run this file again.
pause
exit /b 1
:logged_in

rem -- 5. Verify and show chats --
echo.
echo === Auth status ===
py -3 sender.py express_status
echo.
echo === Your chats (take CHAT_ID from here) ===
py -3 sender.py express_chats
echo.
echo Session is stored in:
echo   express-session\session.json  (inside the project folder)
echo The app keeps this folder private automatically. Never share it.
echo.
echo Next: add a recipient with channel "express" and its CHAT_ID:
echo   - web UI:  7_webui.bat  (Channel: eXpress)
echo   - console: 6_configure.bat
pause
