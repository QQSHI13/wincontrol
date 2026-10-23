@echo off
REM WinControl - native Windows launcher
REM
REM Primary interface is MCP (stdio): your MCP client spawns mcp_server.py itself.
REM This script is for the legacy HTTP API and for running the presence overlay.
REM
REM   start.bat            -> HTTP API on :8767 + presence overlay
REM   start.bat mcp        -> print the MCP config snippet and exit
REM   start.bat overlay    -> presence overlay only

setlocal
cd /d "%~dp0"

python --version >nul 2>&1
if errorlevel 1 (
    echo [WinControl] Python not found on PATH. Install Python 3 first.
    exit /b 1
)

python -c "import win32api, win32con, mss, PIL" >nul 2>&1
if errorlevel 1 (
    echo [WinControl] Installing dependencies...
    pip install pywin32 pillow mss
)

if /I "%~1"=="mcp" goto :mcp
if /I "%~1"=="overlay" goto :overlay

:http
echo [WinControl] Starting HTTP API on http://localhost:8767 ...
start "WinControl HTTP" python "%~dp0server.py"
timeout /t 2 >nul
echo [WinControl] Starting presence overlay...
start "WinControl Overlay" python "%~dp0presence_overlay.py"
echo.
echo [WinControl] Running. Close the spawned windows (or press Ctrl+C in them) to stop.
exit /b 0

:overlay
echo [WinControl] Starting presence overlay...
python "%~dp0presence_overlay.py"
exit /b 0

:mcp
echo Add this to your MCP client config:
echo.
echo [mcpServers.wincontrol]
echo command = "python"
echo args = ["%~dp0mcp_server.py"]
echo.
echo Tools: screenshot, zoom, click, move_mouse, drag, scroll, type_text,
echo        press_key, list_windows, focus_window, launch_app, lock_input, ...
exit /b 0
