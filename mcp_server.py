#!/usr/bin/env python3
"""
WinControl MCP server - Windows desktop control over the Model Context Protocol.

Transport: stdio, newline-delimited JSON-RPC 2.0. No third-party MCP SDK is
required (the Windows Python here has no `mcp` package), so this speaks the
protocol directly. stdout carries ONLY protocol messages; all logging goes to
stderr.

Tool surface follows the conventions of Anthropic's computer-use toolset
(screenshot-pixel coordinates, origin top-left, separate type / key / scroll /
drag members) plus the Windows-specific tools a desktop agent actually needs
(window enumeration, focus, launch, lock).

Safety: every input tool is refused while `input.lock` exists. The user can set
it instantly with the Ctrl+Alt+Q panic hotkey handled by presence_overlay.py.
"""
from __future__ import annotations

import base64
import json
import sys
import time
import traceback

# JSON-RPC is UTF-8 on the wire. Windows Python would otherwise encode stdout
# with the ANSI code page (cp936 here), which crashes on CJK/emoji in tool
# results or window titles.
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Anything the core prints must never reach stdout (it would corrupt the
# protocol stream), so redirect stdout to stderr around the import.
_real_stdout = sys.stdout
sys.stdout = sys.stderr

import wincontrol_core as core  # noqa: E402

sys.stdout = _real_stdout

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "wincontrol", "version": "3.0.0"}

MAX_QUALITY = 100


def log(msg):
    print(f"[wincontrol-mcp] {msg}", file=sys.stderr, flush=True)


# ========== TOOL DEFINITIONS ==========

def _coord_props(required_xy=True):
    return {
        "x": {"type": "integer", "description": "X coordinate in screenshot pixels (monitor-local, origin top-left)."},
        "y": {"type": "integer", "description": "Y coordinate in screenshot pixels (monitor-local, origin top-left)."},
    }


TOOLS = [
    {
        "name": "screenshot",
        "description": (
            "Capture the screen and return it as an image. This is how you see what is "
            "on screen before deciding what to click. Coordinates you pass to the other "
            "tools are in the pixel space of THIS image (origin top-left), so always "
            "take a fresh screenshot after actions that change the layout."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "quality": {"type": "integer", "minimum": 1, "maximum": MAX_QUALITY,
                            "description": "JPEG quality 1-100. Lower is smaller/faster; use ~60 for reading text, ~85 for dense UI."},
                "monitor": {"type": "integer", "minimum": 0,
                            "description": "Monitor index: 0 = all monitors combined, 1 = primary. Default 1."},
            },
        },
        "annotations": {"readOnlyHint": True, "title": "Screenshot"},
    },
    {
        "name": "zoom",
        "description": (
            "Capture a rectangular region at higher effective resolution. Use it when "
            "text or icons in the full screenshot are too small to read reliably. The "
            "returned image's top-left is the region origin; coordinates for tools stay "
            "in the FULL screenshot space, so add the region offset back before clicking."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "Region left edge (monitor pixels)."},
                "y": {"type": "integer", "description": "Region top edge (monitor pixels)."},
                "width": {"type": "integer", "description": "Region width."},
                "height": {"type": "integer", "description": "Region height."},
                "quality": {"type": "integer", "minimum": 1, "maximum": MAX_QUALITY},
                "monitor": {"type": "integer", "minimum": 0},
            },
            "required": ["x", "y", "width", "height"],
        },
        "annotations": {"readOnlyHint": True, "title": "Zoom region"},
    },
    {
        "name": "screen_info",
        "description": "Report monitor geometry, DPI scale, coordinate convention and whether input is currently locked. Call this first if clicking seems offset.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "title": "Screen info"},
    },
    {
        "name": "click",
        "description": (
            "Click at a coordinate. Supports right/middle, multi-click (double=2, "
            "triple=3) and modifier keys. The mouse visibly moves there first, so the "
            "user sees the action."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_coord_props(),
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "clicks": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1,
                           "description": "2 = double-click, 3 = triple-click."},
                "modifiers": {"type": "string",
                              "description": "Optional held modifiers, e.g. 'ctrl', 'shift', 'ctrl+shift'."},
                "monitor": {"type": "integer", "minimum": 0, "default": 1},
            },
            "required": ["x", "y"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "title": "Click"},
    },
    {
        "name": "move_mouse",
        "description": "Move the pointer without clicking (hover to reveal tooltips/menus).",
        "inputSchema": {
            "type": "object",
            "properties": {**_coord_props(), "monitor": {"type": "integer", "minimum": 0, "default": 1}},
            "required": ["x", "y"],
        },
        "annotations": {"readOnlyHint": False, "title": "Move mouse"},
    },
    {
        "name": "drag",
        "description": "Press at (x1,y1), move along a smooth path, and release at (x2,y2). Use for sliders, selections, moving files/windows.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x1": {"type": "integer"}, "y1": {"type": "integer"},
                "x2": {"type": "integer"}, "y2": {"type": "integer"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "duration_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 400,
                                "description": "Total drag duration; longer is more reliable for picky targets."},
                "monitor": {"type": "integer", "minimum": 0, "default": 1},
            },
            "required": ["x1", "y1", "x2", "y2"],
        },
        "annotations": {"readOnlyHint": False, "title": "Drag"},
    },
    {
        "name": "scroll",
        "description": "Scroll the wheel at a position (or at the current pointer if x/y omitted).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"}, "y": {"type": "integer"},
                "direction": {"type": "string", "enum": ["up", "down", "left", "right"], "default": "down"},
                "amount": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3,
                           "description": "Wheel notches; 3 is a typical screen-ish scroll."},
                "monitor": {"type": "integer", "minimum": 0, "default": 1},
            },
        },
        "annotations": {"readOnlyHint": False, "title": "Scroll"},
    },
    {
        "name": "mouse_down",
        "description": "Press and hold a mouse button (pair with mouse_up for long selections or timeline scrubbing).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"}, "y": {"type": "integer"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
            },
        },
        "annotations": {"readOnlyHint": False, "title": "Mouse down"},
    },
    {
        "name": "mouse_up",
        "description": "Release a held mouse button.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"}, "y": {"type": "integer"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
            },
        },
        "annotations": {"readOnlyHint": False, "title": "Mouse up"},
    },
    {
        "name": "type_text",
        "description": (
            "Type literal text into the focused window. ASCII goes through key events; "
            "non-ASCII (Chinese, emoji) is routed through the clipboard automatically. "
            "Click the target field first so it has focus."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to type."},
                "interval_ms": {"type": "integer", "minimum": 0, "maximum": 500, "default": 0,
                                "description": "Delay between characters (helps autocomplete-heavy fields)."},
            },
            "required": ["text"],
        },
        "annotations": {"readOnlyHint": False, "title": "Type text"},
    },
    {
        "name": "paste_text",
        "description": "Unicode-safe text entry via clipboard (Ctrl+V), restoring the user's clipboard afterwards. Use for CJK, emoji, or long text.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "annotations": {"readOnlyHint": False, "title": "Paste text"},
    },
    {
        "name": "press_key",
        "description": "Press a key or key combo, e.g. 'Return', 'Escape', 'ctrl+s', 'alt+Tab', 'ctrl+shift+t'. Repeat for held arrows/tabs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keys": {"type": "string", "description": "Key or '+'-joined combo."},
                "repeat": {"type": "integer", "minimum": 1, "maximum": 100, "default": 1},
            },
            "required": ["keys"],
        },
        "annotations": {"readOnlyHint": False, "title": "Press key"},
    },
    {
        "name": "hold_key",
        "description": "Hold a key/combo down for a duration (e.g. hold shift while scrolling, or a game-style hold).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keys": {"type": "string"},
                "duration_ms": {"type": "integer", "minimum": 1, "maximum": 300000, "default": 1000},
            },
            "required": ["keys"],
        },
        "annotations": {"readOnlyHint": False, "title": "Hold key"},
    },
    {
        "name": "cursor_position",
        "description": "Current pointer coordinates, to verify where the mouse actually is.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "title": "Cursor position"},
    },
    {
        "name": "wait",
        "description": "Sleep, then optionally screenshot. Use after launching apps or triggering animations instead of polling rapidly.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "duration_ms": {"type": "integer", "minimum": 1, "maximum": 300000, "default": 1000},
                "screenshot": {"type": "boolean", "default": False, "description": "Also capture the screen after waiting."},
            },
        },
        "annotations": {"readOnlyHint": True, "title": "Wait"},
    },
    {
        "name": "list_windows",
        "description": "Enumerate open top-level windows (title, class, process, rect). Far cheaper and more reliable than hunting for windows in a screenshot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "visible_only": {"type": "boolean", "default": True},
            },
        },
        "annotations": {"readOnlyHint": True, "title": "List windows"},
    },
    {
        "name": "get_active_window",
        "description": "Which window currently has focus, plus its rect and process.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "title": "Active window"},
    },
    {
        "name": "focus_window",
        "description": "Bring a window to the foreground by exact hwnd or by case-insensitive title substring. Restores minimized windows.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Window title substring, or hwnd as a number."},
            },
            "required": ["target"],
        },
        "annotations": {"readOnlyHint": False, "title": "Focus window"},
    },
    {
        "name": "move_window",
        "description": "Move (and optionally resize) a window on the desktop.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "x": {"type": "integer"}, "y": {"type": "integer"},
                "width": {"type": "integer"}, "height": {"type": "integer"},
            },
            "required": ["target", "x", "y"],
        },
        "annotations": {"readOnlyHint": False, "title": "Move window"},
    },
    {
        "name": "launch_app",
        "description": "Launch a program, or open a file/URL with its default handler (os.startfile).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Executable, document path, or URL."},
                "args": {"type": "array", "items": {"type": "string"}},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 60, "default": 0},
            },
            "required": ["path"],
        },
        "annotations": {"readOnlyHint": False, "title": "Launch app"},
    },
    {
        "name": "notify",
        "description": "Show a Windows toast notification. Use it to tell the user something without hijacking their chat.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "message": {"type": "string"},
                "duration_ms": {"type": "integer", "minimum": 1000, "maximum": 30000, "default": 5000},
            },
            "required": ["title", "message"],
        },
        "annotations": {"readOnlyHint": True, "title": "Notify"},
    },
    {
        "name": "lock_input",
        "description": (
            "Engage the panic lock so no further mouse/keyboard actions are performed. "
            "The agent should call this when the user says stop, or the user can hit "
            "Ctrl+Alt+Q themselves. Actions then fail until unlock_input."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
        },
        "annotations": {"readOnlyHint": False, "title": "Lock input"},
    },
    {
        "name": "unlock_input",
        "description": "Clear the panic lock so desktop control can resume.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": False, "title": "Unlock input"},
    },
    {
        "name": "overlay_status",
        "description": (
            "Report whether the on-screen 'an agent is controlling this PC' overlay "
            "is running. The overlay shows the user a cursor halo, the current action "
            "and a Stop button; it starts automatically when a client connects."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "title": "Overlay status"},
    },
    {
        "name": "start_overlay",
        "description": "Start the presence overlay if it is not already running (normally automatic on connect).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "idle_ms": {"type": "integer", "minimum": 200, "maximum": 60000, "default": 2200,
                            "description": "Hide the halo this long after the last action."},
            },
        },
        "annotations": {"readOnlyHint": False, "title": "Start overlay"},
    },
    {
        "name": "stop_overlay",
        "description": "Stop the presence overlay (the user loses the visual indicator that you are operating).",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": False, "title": "Stop overlay"},
    },
]


# ========== TOOL DISPATCH ==========

def _image_result(res):
    if not res.get("ok"):
        return _text_result(json.dumps(res, ensure_ascii=False), is_error=True)
    return {
        "content": [
            {
                "type": "image",
                "data": res["image_b64"],
                "mimeType": res.get("mimeType", "image/jpeg"),
            },
            {
                "type": "text",
                "text": json.dumps(
                    {k: v for k, v in res.items() if k != "image_b64"},
                    ensure_ascii=False,
                ),
            },
        ]
    }


def _text_result(text, is_error=False):
    out = {"content": [{"type": "text", "text": text}]}
    if is_error:
        out["isError"] = True
    return out


def call_tool(name, args):
    args = args or {}

    if name == "screenshot":
        return _image_result(core.capture_base64(
            quality=args.get("quality"), monitor=int(args.get("monitor", 1))))

    if name == "zoom":
        region = {k: int(args[k]) for k in ("x", "y", "width", "height")}
        if region["width"] <= 0 or region["height"] <= 0:
            return _text_result("width/height must be positive", is_error=True)
        return _image_result(core.capture_base64(
            quality=args.get("quality", 95),
            monitor=int(args.get("monitor", 1)),
            region=region,
        ))

    if name == "screen_info":
        return _text_result(json.dumps(core.screen_info(), ensure_ascii=False, indent=2))

    if name == "click":
        return _text_result(json.dumps(core.handle_click(
            args.get("x"), args.get("y"),
            button=args.get("button", "left"),
            clicks=int(args.get("clicks", 1)),
            monitor=int(args.get("monitor", 1)),
            modifiers=args.get("modifiers"),
        ), ensure_ascii=False))

    if name == "move_mouse":
        return _text_result(json.dumps(core.handle_move(
            args.get("x"), args.get("y"), monitor=int(args.get("monitor", 1))),
            ensure_ascii=False))

    if name == "drag":
        return _text_result(json.dumps(core.handle_drag(
            args.get("x1"), args.get("y1"), args.get("x2"), args.get("y2"),
            button=args.get("button", "left"),
            duration_ms=int(args.get("duration_ms", 400)),
            monitor=int(args.get("monitor", 1)),
        ), ensure_ascii=False))

    if name == "scroll":
        return _text_result(json.dumps(core.handle_scroll(
            args.get("x"), args.get("y"),
            direction=args.get("direction", "down"),
            amount=int(args.get("amount", 3)),
            monitor=int(args.get("monitor", 1)),
        ), ensure_ascii=False))

    if name == "mouse_down":
        return _text_result(json.dumps(core.handle_mouse_down(
            args.get("x"), args.get("y"), button=args.get("button", "left")),
            ensure_ascii=False))

    if name == "mouse_up":
        return _text_result(json.dumps(core.handle_mouse_up(
            args.get("x"), args.get("y"), button=args.get("button", "left")),
            ensure_ascii=False))

    if name == "type_text":
        return _text_result(json.dumps(core.handle_type(
            args.get("text", ""), interval_ms=int(args.get("interval_ms", 0))),
            ensure_ascii=False))

    if name == "paste_text":
        return _text_result(json.dumps(
            core.paste_text(args.get("text", "")), ensure_ascii=False))

    if name == "press_key":
        return _text_result(json.dumps(core.handle_press(
            args.get("keys", ""), repeat=int(args.get("repeat", 1))),
            ensure_ascii=False))

    if name == "hold_key":
        return _text_result(json.dumps(core.handle_hold(
            args.get("keys", ""), duration_ms=int(args.get("duration_ms", 1000))),
            ensure_ascii=False))

    if name == "cursor_position":
        return _text_result(json.dumps(core.cursor_position(), ensure_ascii=False))

    if name == "wait":
        ms = max(1, min(300000, int(args.get("duration_ms", 1000))))
        time.sleep(ms / 1000.0)
        if args.get("screenshot"):
            res = core.capture_base64(quality=args.get("quality"))
            return _image_result(res)
        return _text_result(json.dumps({"ok": True, "waited_ms": ms}))

    if name == "list_windows":
        return _text_result(json.dumps(
            core.list_windows(visible_only=bool(args.get("visible_only", True))),
            ensure_ascii=False))

    if name == "get_active_window":
        return _text_result(json.dumps(core.get_active_window(), ensure_ascii=False))

    if name == "focus_window":
        return _text_result(json.dumps(
            core.focus_window(args.get("target", "")), ensure_ascii=False))

    if name == "move_window":
        return _text_result(json.dumps(core.move_window(
            args.get("target", ""), args.get("x", 0), args.get("y", 0),
            width=args.get("width"), height=args.get("height")), ensure_ascii=False))

    if name == "launch_app":
        return _text_result(json.dumps(core.launch_app(
            args.get("path", ""), args=args.get("args"),
            wait_seconds=float(args.get("wait_seconds", 0))), ensure_ascii=False))

    if name == "notify":
        return _text_result(json.dumps(core.notify(
            args.get("title", "WinControl"),
            args.get("message", ""),
            duration_ms=int(args.get("duration_ms", 5000))), ensure_ascii=False))

    if name == "lock_input":
        return _text_result(json.dumps(
            core.set_input_lock(True, args.get("reason", "agent requested")),
            ensure_ascii=False))

    if name == "unlock_input":
        return _text_result(json.dumps(core.set_input_lock(False), ensure_ascii=False))

    if name == "overlay_status":
        return _text_result(json.dumps({
            "ok": True,
            "running": core.overlay_running(),
            "pid": core._overlay_pid(),
            "disabled_by_user": core.overlay_disabled(),
            "input_locked": core.input_locked(),
        }, ensure_ascii=False))

    if name == "start_overlay":
        return _text_result(json.dumps(
            core.start_overlay_forced(idle_ms=int(args.get("idle_ms", 2200))),
            ensure_ascii=False))

    if name == "stop_overlay":
        return _text_result(json.dumps(core.stop_overlay(), ensure_ascii=False))

    return _text_result(f"unknown tool '{name}'", is_error=True)


# ========== JSON-RPC / MCP PLUMBING ==========

def send(obj):
    _real_stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    _real_stdout.flush()


def send_result(msg_id, result):
    send({"jsonrpc": "2.0", "id": msg_id, "result": result})


def send_error(msg_id, code, message, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    send({"jsonrpc": "2.0", "id": msg_id, "error": err})


def handle(msg):
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications: no id, no response.
    if msg_id is None:
        if method == "notifications/initialized":
            log("client initialized")
        return

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested else PROTOCOL_VERSION
        log(f"initialize from {params.get('clientInfo', {}).get('name', '?')} "
            f"protocol={version}")
        core.emit_presence("mcp_connect",
                           client=params.get("clientInfo", {}).get("name"))
        # Bring up the on-screen "an agent is driving this PC" overlay so the
        # human is never surprised by a moving mouse.
        try:
            ov = core.ensure_overlay()
            log(f"overlay: {ov}")
        except Exception as e:
            log(f"overlay autostart failed: {e}")
        send_result(msg_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": (
                "Windows desktop control. Coordinates are screenshot pixels "
                "(origin top-left) of the monitor you captured. Screenshot first, "
                "then act; screenshot again to verify. Input is refused while the "
                "user's panic lock is engaged (Ctrl+Alt+Q)."
            ),
        })
        return

    if method == "ping":
        send_result(msg_id, {})
        return

    if method == "tools/list":
        send_result(msg_id, {"tools": TOOLS})
        return

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        started = time.time()
        try:
            result = call_tool(name, args)
        except Exception as e:
            log(f"tool '{name}' raised: {e}\n{traceback.format_exc()}")
            result = _text_result(f"{name} failed: {e}", is_error=True)
        ms = int((time.time() - started) * 1000)
        log(f"tools/call {name} -> {'error' if result.get('isError') else 'ok'} ({ms}ms)")
        send_result(msg_id, result)
        return

    if method == "shutdown":
        send_result(msg_id, {})
        return

    if method in ("resources/list", "prompts/list"):
        send_result(msg_id, {method.split("/")[0]: []})
        return

    send_error(msg_id, -32601, f"method not found: {method}")


def main():
    log(f"starting v{SERVER_INFO['version']} (pid {__import__('os').getpid()})")
    try:
        info = core.screen_info()
        log(f"screen {info['primary']['width']}x{info['primary']['height']} "
            f"dpi_scale={info['dpi_scale']} locked={info['input_locked']}")
    except Exception as e:
        log(f"screen probe failed: {e}")

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            send_error(None, -32700, f"parse error: {e}")
            continue

        # Batched requests are permitted by JSON-RPC.
        if isinstance(msg, list):
            for m in msg:
                try:
                    handle(m)
                except Exception as e:
                    log(f"handler error: {e}\n{traceback.format_exc()}")
            continue

        try:
            handle(msg)
        except Exception as e:
            log(f"handler error: {e}\n{traceback.format_exc()}")
            if msg.get("id") is not None:
                send_error(msg["id"], -32603, str(e))

    log("stdin closed, exiting")
    try:
        core.emit_presence("mcp_disconnect")
    except Exception:
        pass


if __name__ == "__main__":
    main()
