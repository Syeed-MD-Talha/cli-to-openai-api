@echo off
rem Starts the gateway and the mock API, then shows the base URL and API key.
rem Double-click this file, or run it from a terminal. Add --gateway-only to start just the gateway.
setlocal
set PYTHONDONTWRITEBYTECODE=1
cd /d "%~dp0"
title Agent test servers

if not exist ".venv\Scripts\python.exe" (
    echo First run: creating the Python environment and installing packages. This takes a minute...
    python -m venv .venv
    if errorlevel 1 goto :setup_failed
    ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt
    if errorlevel 1 goto :setup_failed
)

".venv\Scripts\python.exe" launcher.py %*
if errorlevel 1 (
    echo.
    echo The servers did not start or stopped with an error. Read the messages above.
    pause
)
endlocal
exit /b

:setup_failed
echo.
echo Setup failed. Make sure Python 3.10 or newer is installed and "python" works in a terminal.
pause
endlocal
exit /b 1
