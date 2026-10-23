#!/bin/bash
# Start WinControl from WSL (runs on Windows Python via PowerShell 7).
#
# WinControl's primary transport is MCP (stdio) - an MCP client spawns
# mcp_server.py itself, so usually you do NOT need this script. Use it when you
# want the legacy HTTP API on port 8767, or want the presence overlay running
# independently of a client.
#
# Usage: ./start.sh [--http] [--overlay] [--all]
set -uo pipefail
cd "$(dirname "$0")"

PWSH='/mnt/c/Program Files/PowerShell/7/pwsh.exe'
ASCII_PATH="//wsl.localhost/$(grep -oP '(?<=^ID=).+' /etc/os-release 2>/dev/null | sed 's/^./\U&/' || echo Ubuntu)/home/$USER/.openclaw/workspace/skills/wincontrol"

want_http=0
want_overlay=0

if [ $# -eq 0 ]; then
    want_http=1
    want_overlay=1
fi
for arg in "$@"; do
    case "$arg" in
        --http)     want_http=1 ;;
        --overlay)  want_overlay=1 ;;
        --all)      want_http=1; want_overlay=1 ;;
        -h|--help)
            sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *) echo "unknown option: $arg (try --help)"; exit 2 ;;
    esac
done

if [ ! -x "$PWSH" ]; then
    echo "ERROR: PowerShell 7 not found at $PWSH" >&2
    exit 1
fi

echo "WinControl"
echo "  skill dir : $(pwd)"
echo ""

# --- dependency check -------------------------------------------------------
"$PWSH" -NoProfile -Command \
  "python -c 'import win32api, win32con, mss, PIL; print(\"deps ok\")'" 2>&1 \
  | grep -v "binary file" | tail -1
if ! "$PWSH" -NoProfile -Command "python -c 'import win32api'" >/dev/null 2>&1; then
    echo "ERROR: Windows Python is missing pywin32/pillow/mss." >&2
    echo "  pip install pywin32 pillow mss" >&2
    exit 1
fi

# --- HTTP API ---------------------------------------------------------------
if [ "$want_http" -eq 1 ]; then
    if curl -s --max-time 2 http://localhost:8767/ping >/dev/null 2>&1; then
        echo "HTTP  : already running on http://localhost:8767"
    else
        echo "HTTP  : starting on http://localhost:8767 ..."
        nohup "$PWSH" -NoProfile -Command "python $ASCII_PATH/server.py" \
            >/tmp/wincontrol-http.log 2>&1 &
        for _ in 1 2 3 4 5; do
            sleep 1
            if curl -s --max-time 2 http://localhost:8767/ping >/dev/null 2>&1; then
                echo "HTTP  : ok -> $(curl -s http://localhost:8767/ping)"
                break
            fi
        done
        if ! curl -s --max-time 2 http://localhost:8767/ping >/dev/null 2>&1; then
            echo "HTTP  : FAILED to start; see /tmp/wincontrol-http.log" >&2
            tail -5 /tmp/wincontrol-http.log 2>/dev/null >&2
        fi
    fi
fi

# --- presence overlay -------------------------------------------------------
if [ "$want_overlay" -eq 1 ]; then
    python.exe -c "
import json, wincontrol_core as core
print('OVL   :', json.dumps(core.ensure_overlay()))
" 2>&1 | grep -v "binary file\|Deprecation\|with mss" | tail -1
fi

echo ""
echo "MCP   : register in your client, e.g."
echo "        [mcpServers.wincontrol]"
echo "        command = \"$(command -v python.exe || echo 'C:\\\\path\\\\to\\\\python.exe')\""
echo "        args = [\"$ASCII_PATH/mcp_server.py\"]"
echo ""
echo "Stop  : ./stop.sh"
