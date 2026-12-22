@echo off
rem Builds dist\AgentGateway.exe, the single file you give to users.
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    python -m venv .venv || goto :failed
    ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || goto :failed
)
".venv\Scripts\python.exe" make_icon.py || goto :failed
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --log-level WARN --onefile --windowed --name AgentGateway ^
    --icon icon.ico --add-data "icon.ico;." --add-data "ui.html;." --paths .. --exclude-module tkinter ^
    --hidden-import pystray._win32 --exclude-module pytest app.py || goto :failed
echo.
echo Done: %cd%\dist\AgentGateway.exe
exit /b 0
:failed
echo Build failed. Read the messages above.
exit /b 1
