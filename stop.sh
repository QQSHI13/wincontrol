#!/bin/bash
# Stop WinControl: presence overlay, HTTP server, and any stray MCP servers.
set -uo pipefail
cd "$(dirname "$0")"

PWSH='/mnt/c/Program Files/PowerShell/7/pwsh.exe'

echo "Stopping WinControl..."

# 1. Presence overlay (recorded pid).
if [ -f overlay.pid ]; then
    python.exe -c "
import wincontrol_core as core, json
print('overlay:', json.dumps(core.stop_overlay()))
" 2>&1 | grep -v "binary file\|Deprecation\|with mss" | tail -1
    rm -f overlay.pid
else
    echo "overlay: not running (no overlay.pid)"
fi

# 2. HTTP server only. MCP servers are owned by the client that spawned them, so
#    killing those would just make the client respawn them (and break live tools).
if [ -x "$PWSH" ]; then
    "$PWSH" -NoProfile -Command "
        \$procs = Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" |
            Where-Object { \$_.CommandLine -like '*wincontrol*server.py' }
        if (\$procs) {
            \$procs | ForEach-Object { Write-Output ('killing pid ' + \$_.ProcessId + ' (http server)') }
            \$procs | ForEach-Object { Stop-Process -Id \$_.ProcessId -Force -ErrorAction SilentlyContinue }
        } else {
            Write-Output 'no wincontrol http server process'
        }
        \$mcp = Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" |
            Where-Object { \$_.CommandLine -like '*wincontrol*mcp_server.py' }
        if (\$mcp) {
            Write-Output ('note: ' + \$mcp.Count + ' MCP server(s) left alone (client-owned)')
        }
    " 2>&1 | grep -v "binary file" | tail -8
fi

# 3. Runtime state.
rm -f input.lock presence_events.jsonl presence_events.jsonl.1
rm -rf /tmp/wincontrol/*.jpg 2>/dev/null
rm -f screenshot.jpg selftest.jpg 2>/dev/null

# 4. Verify.
if curl -s --max-time 1 http://localhost:8767/ping >/dev/null 2>&1; then
    echo "WARNING: HTTP server may still be responding on 8767"
else
    echo "ok: HTTP API stopped"
fi
echo "done"
