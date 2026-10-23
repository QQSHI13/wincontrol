# WinControl

Windows desktop control for AI agents — screenshots, mouse, keyboard, and window
management, exposed as an **MCP server**, with an on-screen overlay that shows the
human when an agent is operating and a **Ctrl+Alt+Q** panic stop.

[![ClawHub](https://img.shields.io/badge/ClawHub-wincontrol-blue)](https://clawhub.ai)

## What It Does

- **MCP server** (23 tools) — works with any MCP client; no third-party SDK required
- **Screenshots on demand**, returned inline as images, with region zoom
- **Mouse + keyboard**: click/right/double/triple, drag, four-way scroll, unicode typing
- **Window control**: enumerate, focus, move, launch apps — far more reliable than
  hunting for windows in screenshots
- **Presence overlay**: cursor halo + action badge + Stop button, so the user always
  knows an agent is driving. Excluded from the agent's own captures.
- **Panic lock**: Ctrl+Alt+Q from anywhere blocks all input instantly
- **HTTP API** (legacy, port 8767) — still fully v2-compatible
- **DPI-correct** on scaled displays; multi-monitor aware

## Quick Start — MCP

```powershell
pip install pywin32 pillow mss
```

Add to your MCP client config (`~/.config/fox-agent/config.toml` for fox-agent):

```toml
[mcpServers.wincontrol]
command = "python"
args = ["C:\\path\\to\\skills\\wincontrol\\mcp_server.py"]
```

From WSL, point `command` at Windows Python and use a `//wsl.localhost/...` path —
see [SKILL.md](SKILL.md). The presence overlay starts automatically on connect.

## Quick Start — HTTP (legacy)

```bash
python server.py                      # Windows
./start.sh --http                     # WSL

curl http://localhost:8767/ping
curl -X POST http://localhost:8767/capture -H "Content-Type: application/json" -d '{"quality": 60}'
```

## Files

| File | Role |
|---|---|
| `wincontrol_core.py` | All logic — shared by both transports |
| `mcp_server.py` | MCP server over stdio (primary) |
| `server.py` | HTTP API, thin wrapper over core |
| `presence_overlay.py` | The "agent is operating" indicator + panic hotkey |

Full tool reference, coordinate conventions and troubleshooting: **[SKILL.md](SKILL.md)**.
Version history: **[CHANGELOG.md](CHANGELOG.md)**.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT-0
