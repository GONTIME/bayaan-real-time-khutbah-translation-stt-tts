@echo off
rem ===========================================================================
rem  BAYAAN — One-Click Mosque Operations Launcher
rem  Double-click to start Bayaan (Backend + Web Cockpit) and open in browser.
rem  Settings & logs remain available anytime at http://localhost:8765/
rem ===========================================================================
setlocal
title BAYAAN Live Operations
cd /d "%~dp0"

echo.
echo   ============================================================
echo    BAYAAN — Mosque Sermon Translation ^& Subtitle Platform
echo   ============================================================
echo.

rem 1. Locate backend virtual environment Python (fallback to system Python)
set "PYEXE=%~dp0backend\.venv\Scripts\python.exe"
if not exist "%PYEXE%" (
    for /f "delims=" %%i in ('where python 2^>nul') do (
        if not exist "%PYEXE%" set "PYEXE=%%i"
    )
)
if not exist "%PYEXE%" (
    echo   [X] Python 3.11+ was not found.
    echo       Run first-time setup in backend\:  python -m venv .venv
    echo       and install dependencies:          .venv\Scripts\pip install -e ".[dev]"
    echo.
    pause
    exit /b 1
)

rem 2. Ensure Windows Firewall allows LAN phones if running as Administrator
netsh advfirewall firewall show rule name="BAYAAN Mosque LAN" >nul 2>&1
if not "%ERRORLEVEL%"=="0" (
    netsh advfirewall firewall add rule name="BAYAAN Mosque LAN" dir=in action=allow protocol=TCP localport=8000,8443,5173 >nul 2>&1
)

rem 3. One-step launch: free stale Bayaan ports, backup DB, start servers & open Cockpit
rem    (Pass --panel-only to open only the settings panel without starting servers.)
"%PYEXE%" "%~dp0backend\tools\control_panel.py" --auto-start --open-app %*
set "EXITCODE=%ERRORLEVEL%"

if not "%EXITCODE%"=="0" (
    echo.
    echo   [!] Bayaan exited with status %EXITCODE%. Review the message above.
    pause
)
endlocal
exit /b %EXITCODE%
