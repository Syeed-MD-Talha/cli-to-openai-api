# Agent Gateway (desktop app)

A Windows app that runs the gateway and the test API without a terminal. Give users one file: `dist\AgentGateway.exe`.

- **Home:** a live picture of the connection from your software to Claude Code, the base URL and gateway key, and recent requests (time, model and result only, never messages)
- **Models:** the available models with the efforts each one accepts. Click an effort to copy `model:effort`
- **Settings:** start with Windows, colour, default model and effort, ports, new gateway key

Closing the window keeps it running in the tray (this can be turned off). Quit from the tray icon. Opening a newer version closes an older one that is still running.

The window is one web page, `ui.html`, shown with Microsoft Edge WebView2 (part of Windows 11 and nearly all Windows 10 PCs). It follows the light or dark setting in Windows.

## What each user needs
1. Windows 10 or 11
2. [Claude Code](https://code.claude.com/docs/en/setup) installed. New models appear when it is updated
3. To be signed in to Claude Code with **their own** account (a Claude plan or an API key). The app never sees or stores the login

## Good to know
- Use your own Claude account, and don't share your gateway key or login with anyone.
- The exe is unsigned, so Windows may show a "Windows protected your PC" warning. Choose **More info**, then **Run anyway**.
- This is an independent project, not made or endorsed by Anthropic. See Anthropic's [legal and compliance page](https://code.claude.com/docs/en/legal-and-compliance) for the rules on using Claude Code.

## Build and test
```powershell
.\build.bat
.\.venv\Scripts\python.exe -m pytest -q tests
```
To rename it, change `APP_NAME` in `core.py` (and `--name` in `build.bat`). To use your own logo, replace `icon.ico`.

User files are in `%APPDATA%\AgentGateway`.
