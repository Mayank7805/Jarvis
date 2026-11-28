@echo off
REM ─────────────────────────────────────────────
REM  Jarvis — one-click launcher
REM  Starts the backend (under the auto-restart supervisor) and the HUD.
REM ─────────────────────────────────────────────
setlocal
cd /d "%~dp0"
title Jarvis Launcher

if not exist "venv\Scripts\python.exe" (
    echo [ERROR] venv not found. Run:  py -3.13 -m venv venv ^&^& venv\Scripts\pip install -r requirements.txt
    pause & exit /b 1
)
if not exist ".env" (
    echo [WARN] .env not found - copy .env.example to .env and add your keys. Continuing in offline mode.
)

REM Stand-in prediction service for market signals (port 8800), unless one is already running.
powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:8800/health | Out-Null; exit 0 } catch { exit 1 }"
if %errorlevel%==0 goto :predictor_ok
echo  [0/3] Starting the prediction service (market signals)...
start "Jarvis Predictor" /min "venv\Scripts\python.exe" -m predictor_stub.server
:predictor_ok

REM Already running? Just open the HUD.
powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:8765/health | Out-Null; exit 0 } catch { exit 1 }"
if %errorlevel%==0 (
    echo  Backend already running.
    goto :ui
)

echo  [1/3] Starting Jarvis core (supervised, auto-restart)...
start "Jarvis Core" /min "venv\Scripts\python.exe" supervisor.py

echo  [2/3] Waiting for the core to come online (first start can take ~40 s)...
powershell -NoProfile -Command "$ok=$false; for($i=0;$i -lt 90;$i++){ try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:8765/health | Out-Null; $ok=$true; break } catch { Start-Sleep 1 } }; if(-not $ok){ exit 1 }"
if not %errorlevel%==0 echo  [WARN] Core not answering yet - the HUD will keep retrying. See data\logs\jarvis.log

:ui
echo  [3/3] Launching HUD...
if not exist "ui\node_modules" (
    echo  Installing UI dependencies, first run only...
    pushd ui & call npm install & popd
)
pushd ui
call npm run build >nul 2>&1 || echo  [WARN] UI build failed - using last bundle.
REM VS Code terminals set this, which makes Electron run as plain Node.
set ELECTRON_RUN_AS_NODE=
start "" "node_modules\electron\dist\electron.exe" .
popd

echo.
echo  Jarvis is up. Say "Hey Jarvis", double-clap, or press Ctrl+Shift+J for the HUD.
echo  Logs: data\logs\   Health: http://127.0.0.1:8765/health
ping -n 6 127.0.0.1 >nul
endlocal
