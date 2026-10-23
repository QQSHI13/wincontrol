# Changelog

## [3.0.0] - 2026-10-23

Packaged as an **MCP server** and added a user-facing presence indicator.

### Added
- **MCP transport** (`mcp_server.py`) — stdio JSON-RPC 2.0, no third-party MCP SDK
  required (implements `initialize`, `ping`, `tools/list`, `tools/call`). 23 tools.
- **Presence overlay** (`presence_overlay.py`) — the answer to "how does the user know
  an agent is operating":
  - pulsing cursor halo + crosshair ticks + per-action label
  - always-on-top badge with live action text, **Stop** / **Unlock** buttons, never
    steals focus (`WS_EX_NOACTIVATE`)
  - **Ctrl+Alt+Q** global panic hotkey (works without focus)
  - `WDA_EXCLUDEFROMCAPTURE` on both windows, so the user sees the indicator but the
    agent's own screenshots stay clean (`--capturable` to disable for debugging)
  - auto-starts on MCP connect, auto-exits a few seconds after disconnect
- **Panic lock** — while `input.lock` exists every input tool refuses with
  `blocked_by: user_panic_lock`; screenshots keep working.
- **Window tools** — `list_windows`, `get_active_window`, `focus_window`,
  `move_window`, `launch_app`, `notify`.
- **New input tools** — `zoom`, `drag` with interpolated path, `scroll` in four
  directions, `mouse_down`/`mouse_up`, `type_text` with unicode support,
  `paste_text` (clipboard, restores the user's clipboard), `press_key` with repeat,
  `hold_key`, `cursor_position`, `wait`.
- **Multi-monitor support** — `monitor` parameter on capture and input tools
  (0 = all combined, 1 = primary); captures and actions report the same space.

### Fixed
- **DPI scaling bug** — the process is now per-monitor DPI-aware. Previously, on a
  display with scaling != 100% (this machine is 150%), `GetSystemMetrics` and
  `mouse_event` operated in virtualised logical pixels while `mss` captured the
  physical bitmap, so every click landed scaled wrong.
- **Unicode input crash** — MCP stdout/stdin now forced to UTF-8; Windows Python
  otherwise encoded with the ANSI code page (cp936) and raised on CJK tool output.
- **`VkKeyScan` failures on non-ASCII** — `type_text` routes non-ASCII through the
  clipboard instead of emitting invalid virtual keys.
- **Stale server on restart** — Windows `SO_REUSEADDR` let a dying v2 server keep
  answering on :8767 alongside a new one; HTTP server now fails loudly on a busy port.
- **`/enter` combo handling** — modifiers are matched case-insensitively and reused
  the same key-name tables as `press_key`.

### Changed
- **`server.py` reduced to a thin HTTP wrapper**: all logic moved to
  `wincontrol_core.py`, shared with the MCP server so the two transports cannot drift.
- `server.py` is now threaded (`ThreadingHTTPServer`) and binds with a proper
  `Content-Length` response, so HTTP/1.1 clients stop hanging.
- Startup scripts split into `--http` / `--overlay` / `--all`; `stop.sh` also clears
  the panic lock and event log.
- Docs rewritten around the MCP tool surface; HTTP documented as the legacy transport.

### Migration
- The HTTP API stays **v2-compatible** (`/capture`, `/move`, `/click`, `/drag`,
  `/scroll`, `/enter` all unchanged). New endpoints are additive.
- Coordinates are now physical pixels in a DPI-aware process. On a scaled display,
  old hardcoded coordinates that happened to "work" by being coincidentally scaled
  will now land where they literally said — pass real screenshot pixels.

## [2.0.1] - 2026-06-13

### Fixed
- **YAML frontmatter added**: Added `---` frontmatter block with `name` and `description` to SKILL.md
  - This makes OpenClaw's skill loader detect the skill properly
  - Previously the skill was silently discarded because the loader requires both fields from frontmatter

## [2.0.0] - 2026-05-14

### Added
- **Quality parameter for `/capture`**: Optional quality override (1-100)
  - Body: `{"quality": 60}` for faster/smaller captures
  - Defaults to 90 if not specified
  - Response includes `quality` field: `{"ok": true, "path": "...", "quality": 60}`

### Changed
- **Updated docs**: README and SKILL.md now document quality feature
- **Gitignore**: Added `.gitignore` to exclude `screenshot.jpg`

## [1.5.0] - 2026-04-12

### Added
- **Cursor movement endpoint**: `POST /move` - Move mouse cursor without clicking
  - Body: `{"x": 500, "y": 300}`
  - Useful for hovering before clicking or UI traversal

## [1.4.0] - 2026-04-12

### Changed
- **Single screenshot file**: Saves to `screenshot.jpg` in skill folder, overwritten each capture
  - No more numbered frame files
  - Simpler to consume from other tools
- **Simplified capture response**: Removed `frame` counter and `screen` dimensions from `/capture` endpoint
  - Response is now simply: `{"ok": true, "path": "..."}`
- **Removed endpoint**: `GET /frames` - no longer needed with single screenshot
- **License**: MIT-0 (ClawHub requires all skills to be MIT-0)

### API Changes
**Before:**
```bash
POST /capture  # Returns {"path": ".../frames/frame_000001.jpg", "frame": 1, "screen": {...}}
GET /frames    # List all frames
```

**After:**
```bash
POST /capture  # Returns {"path": ".../screenshot.jpg"}
# GET /frames removed
```

## [1.3.0] - 2026-04-11

### Changed
- **Native Windows support**: No longer requires WSL
  - Screenshots saved to user's `Pictures/WinControl/` folder
  - Added `start.bat` for easy native Windows startup
  - WSL still supported as legacy mode
- **Auto-cleanup**: All screenshots deleted when server stops (Ctrl+C)
  - Tracks created files and cleans up on SIGINT, SIGTERM, or normal exit
  - Uses `atexit` and signal handlers for reliable cleanup
- **Better error handling**:
  - Input validation for coordinates, buttons, and key arrays
  - Proper HTTP status codes (400, 404, 413, 500)
  - Graceful fallbacks for screen detection and file operations
  - Request body size limit (10MB)
- **New endpoint**: `GET /frames` - List all captured frames

### Added
- `start.bat` - Native Windows start script
- Frame persistence tracking - remembers highest frame number across restarts

### Removed
- Hardcoded WSL paths - now uses `%USERPROFILE%\Pictures\WinControl`
- Manual cleanup required - now automatic

## [1.2.0] - 2026-04-11

### Changed
- **Unified keyboard API**: Merged `/type`, `/key`, and `/combo` into single `/enter` endpoint
  - Accepts a list of keys that can be text, special keys, or modifier combinations
  - Automatically detects intent: text strings are typed, modifiers trigger combos

### API Changes
**Before:**
```bash
POST /type  -d '{"text": "Hello"}'
POST /key   -d '{"key": "Enter"}'
POST /combo -d '{"keys": ["Ctrl", "C"]}'
```

**After:**
```bash
POST /enter -d '{"keys": ["Hello"]}'           # Type text
POST /enter -d '{"keys": ["Enter"]}'           # Press key
POST /enter -d '{"keys": ["Ctrl", "C"]}'       # Key combo
POST /enter -d '{"keys": ["Hello", "Enter"]}'  # Mixed sequence
```

### Removed
- `POST /type` endpoint (replaced by `/enter`)
- `POST /key` endpoint (replaced by `/enter`)
- `POST /combo` endpoint (replaced by `/enter`)

## [1.1.0] - 2026-04-09

### Changed
- **Simplified API**: Removed `/screen` and `/frames` endpoints
- **Enhanced `/capture`**: Now returns screen dimensions directly in the response
  - Added `screen: {width, height}` field to capture response
- **On-demand capture only**: No background thread, captures only when POSTed

### API Changes
**Before:**
```bash
GET /screen    # Get dimensions
curl -X POST /capture  # Returns {path, frame}
```

**After:**
```bash
curl -X POST /capture  # Returns {path, frame, screen}
```

### Removed
- `GET /screen` endpoint (functionality merged into `/capture`)
- `GET /frames` endpoint (no longer needed with on-demand capture)

## [1.0.0] - 2026-04-09

### Initial Release
- AI remote control for Windows desktop
- On-demand screenshot capture via `POST /capture`
- Mouse control: click, drag, scroll
- Keyboard control: type, key press, combinations
- WSL integration: saves frames to `/tmp/wincontrol/`
- HTTP API on port 8767
