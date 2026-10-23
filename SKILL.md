---
name: wincontrol
description: Windows desktop control for AI agents — screenshots, mouse, keyboard, windows — exposed as an MCP server, with an on-screen overlay that shows the user when an agent is operating and a Ctrl+Alt+Q panic stop.
---

# WinControl

Windows desktop control for AI agents. Ships as an **MCP server** (primary) plus a
thin HTTP API (legacy callers), and an **on-screen presence overlay** so the human
always knows when an agent is driving their machine.

## The three pieces

| File | Role |
|---|---|
| `wincontrol_core.py` | All capture/input/window logic. Shared by both transports, so they can never drift apart. |
| `mcp_server.py` | MCP server over stdio (JSON-RPC 2.0). **This is the primary interface.** |
| `server.py` | HTTP API on port 8767 (legacy v2-compatible, now a thin wrapper over core). |
| `presence_overlay.py` | The user-facing indicator: cursor halo, action badge, Stop/Unlock, Ctrl+Alt+Q panic hotkey. Auto-started on MCP connect. |

## Setup

Dependencies run on **Windows Python** (needs `win32api`/`mss`):

```powershell
pip install pywin32 pillow mss
```

`psutil` is optional (used only to show process names in `list_windows`).

### Register as an MCP server

In `~/.config/fox-agent/config.toml` (or any MCP client config):

```toml
[mcpServers.wincontrol]
command = "/mnt/c/Users/Lenovo/AppData/Local/Microsoft/WindowsApps/python.exe"
args = ["//wsl.localhost/Ubuntu/home/qq/.openclaw/workspace/skills/wincontrol/mcp_server.py"]
```

Run `/reload` in fox-agent afterwards. On a native-Windows client:

```toml
[mcpServers.wincontrol]
command = "python"
args = ["C:\\Users\\<you>\\.openclaw\\workspace\\skills\\wincontrol\\mcp_server.py"]
```

The overlay starts automatically when the first client connects, and exits a few
seconds after the last one disconnects.

## Coordinate system

**All coordinates are physical screen pixels of the captured monitor, origin at that
monitor's top-left** — i.e. the pixel space of the screenshot you just took. A
coordinate read off a screenshot maps 1:1 to a click.

The process declares itself per-monitor DPI-aware on import. This matters: on a
display with 150% scaling (like this machine), a DPI-*unaware* process gets
virtualised logical pixels from `GetSystemMetrics`/`mouse_event` while `mss` still
captures the physical bitmap, so every click lands at 2/3 of the intended spot.
`screen_info` reports `dpi_scale` if you ever need to check.

Multi-monitor: pass `monitor` (0 = all combined, 1 = primary). Capture and act on the
same index.

## Tool surface (23 tools)

### Vision
| Tool | Purpose |
|---|---|
| `screenshot` | Capture → returns a JPEG image. `quality` (1-100), `monitor`. |
| `zoom` | Capture a region at high effective resolution, for text too small to read. Coordinates stay in **full-screenshot space** — add the region offset back before clicking. |
| `screen_info` | Monitor geometry, DPI scale, lock state. First call when clicks look offset. |

### Mouse
| Tool | Purpose |
|---|---|
| `click` | `x,y`, `button` (left/right/middle), `clicks` (2=double, 3=triple), `modifiers` ("ctrl", "shift", "ctrl+shift"). |
| `move_mouse` | Hover without clicking (tooltips, menus). |
| `drag` | `x1,y1 → x2,y2`, smooth interpolated path, `duration_ms`. |
| `scroll` | At `x,y` (or the current pointer if omitted), `direction` up/down/left/right, `amount` 1-10. |
| `mouse_down` / `mouse_up` | Hold-and-release, for long selections or slider scrubbing. |
| `cursor_position` | Where the pointer actually is. |

### Keyboard
| Tool | Purpose |
|---|---|
| `type_text` | Literal text. ASCII → key events; non-ASCII (CJK, emoji) auto-routed via clipboard. |
| `paste_text` | Force clipboard-paste path; restores the user's clipboard afterwards. |
| `press_key` | `"Return"`, `"Escape"`, `"ctrl+s"`, `"alt+Tab"`, `"ctrl+shift+t"`; `repeat` up to 100. |
| `hold_key` | Hold a combo down for a duration. |
| `wait` | Sleep, optionally screenshot after. Use instead of polling fast. |

### Windows & apps
| Tool | Purpose |
|---|---|
| `list_windows` | Titles, class, process, rect. Cheaper and far more reliable than hunting in a screenshot. |
| `get_active_window` | What has focus. |
| `focus_window` | By hwnd or case-insensitive title substring; restores minimized. |
| `move_window` | Move/resize. |
| `launch_app` | Program, document path, or URL via shell execute. |
| `notify` | Windows toast notification. |

### Presence & safety
| Tool | Purpose |
|---|---|
| `overlay_status` | Is the "agent is operating" overlay up, and who is attached. |
| `start_overlay` / `stop_overlay` | Manual control (normally automatic). |
| `lock_input` / `unlock_input` | The panic lock. |

## The presence overlay (user-facing)

This is the answer to "how does the human know an agent is in control":

- **Cursor halo** — a pulsing ring with crosshair ticks around the pointer, plus a
  label for the current action (`click 880,560`, `typing 24 chars: …`, `scroll down 3`).
  It hides after `--idle-ms` of no actions, so it is not a permanent overlay.
- **Badge** (top right, always on top while attached) — *"Agent (nova) is controlling
  this PC"*, live last action, **Stop** and **Unlock** buttons, and the hotkey hint.
  It never steals focus (`WS_EX_NOACTIVATE`), so it can't eat your keystrokes.
- **Ctrl+Alt+Q** — global panic hotkey. Toggles the input lock from anywhere, no focus
  needed. Locked ⇒ every input tool refuses with `blocked_by: user_panic_lock`, while
  screenshots keep working (so the agent can still see, but not touch).
- **Capture exclusion** — both overlay windows are set `WDA_EXCLUDEFROMCAPTURE`, so the
  user sees the indicator but the agent's own screenshots stay clean. Debug with
  `--capturable`.

```bash
# normal (excluded from the agent's own captures)
python presence_overlay.py

# visible in screenshots, for debugging the overlay itself
python presence_overlay.py --capturable --idle-ms 20000
```

State lives in the skill folder: `presence_events.jsonl` (action log the overlay
tails, auto-rotated), `input.lock` (panic lock), `overlay.pid`.

## HTTP API (legacy)

Still works, same semantics, port 8767:

```
GET  /ping              GET  /info
POST /capture           {quality?, monitor?} -> writes screenshot.jpg
POST /move              {x, y, monitor?}
POST /click             {x, y, button?, clicks?, modifiers?, monitor?}
POST /drag              {x1,y1,x2,y2, button?, duration_ms?, monitor?}
POST /scroll            {x?, y?, direction?, amount?, monitor?}
POST /enter             {keys: []}   legacy mixed text/keys handler
POST /type              {text, interval_ms?}
POST /key               {keys, repeat?}
POST /windows           {visible_only?}
POST /focus             {target}
POST /notify            {title, message}
POST /lock | /unlock    panic lock toggle
```

Start: `./start.sh` (WSL) or `start.bat` (native Windows). `./stop.sh` to stop.
The HTTP API writes `screenshot.jpg` to the skill folder; the MCP `screenshot` tool
returns the image inline and does not touch the filesystem.

## Recommended agent loop

1. `list_windows` → is the target app even open? Focus it with `focus_window` rather
   than clicking its taskbar icon.
2. `screenshot` → look.
3. `zoom` if the text you need is small.
4. One action (`click` / `type_text` / `press_key`).
5. `screenshot` again → verify. Never chain many blind actions in a row.
6. If the user says stop, call `lock_input` immediately.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Clicks land offset / scaled | DPI. `screen_info` should show `dpi_scale`; the core is DPI-aware, so an offset means you captured one `monitor` and clicked another, or used the `zoom` region origin as the coordinate origin. |
| `blocked_by: user_panic_lock` | The user hit Ctrl+Alt+Q or Stop. Ask them to unlock; do not try to clear the lock yourself. |
| CJK/emoji won't type | `type_text` handles this by pasting, but the target field must have focus first. |
| `drag` doesn't grab | Increase `duration_ms` (picky targets need the interpolated path). |
| Overlay not visible | Check `overlay_status`; start with `start_overlay`. If you are looking at a *screenshot* of it, that is expected — it is excluded from capture. |
| Port 8767 busy | Old v2 process still alive. `./stop.sh`, or `Get-CimInstance Win32_Process -Filter "Name='python.exe'"` to find it. Windows `SO_REUSEADDR` lets two servers bind the same port and the stale one keeps answering. |

## Security

- Binds localhost only; **no authentication** — anything with local access can drive
  the desktop.
- The panic lock is cooperative: it gates this tool, not the OS. It is a safety and
  UX affordance, not a sandbox.
- Screenshots can contain anything on screen. Treat them as private data.
- Prefer the overlay + a human in the loop for anything destructive.

## Version

3.0.0 — MCP transport, presence overlay, panic lock, DPI fix, window tools.
2.0.1 — HTTP-only capture + actions.
