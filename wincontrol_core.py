#!/usr/bin/env python3
"""
WinControl Core - shared capture + input action primitives.

Platform: Windows (win32api + mss + PIL + win32gui).
Imported by the MCP server (mcp_server.py) and the legacy HTTP server
(server.py). No transport concerns live here.

Coordinate system
-----------------
All coordinates are PHYSICAL screen pixels of the captured monitor, origin at
that monitor's top-left — the same convention as Anthropic's computer_20260801
toolset (coordinates are in screenshot pixels, so a coordinate read off a
screenshot maps 1:1 to a click).

The process declares itself per-monitor DPI-aware on import. Without that,
Windows virtualises GetSystemMetrics/mouse_event to logical pixels while mss
captures the physical bitmap, so on any display with scaling != 100% (this
machine is 150%) every click would land scaled wrong.

Human-safety
------------
Every input action is gated by a lock file that the presence overlay can toggle
with Ctrl+Alt+Q (panic stop). Locked -> actions fail instead of moving the mouse.
"""
from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import time

import mss
from PIL import Image

import win32api
import win32clipboard
import win32con
import win32gui
import win32process

try:
    import ctypes

    # 2 = PROCESS_PER_MONITOR_DPI_AWARE
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        ctypes.windll.user32.SetProcessDPIAware()
except Exception:
    pass

DEFAULT_QUALITY = 90
SKILL_DIR = os.path.dirname(os.path.abspath(__file__))
SCREENSHOT_PATH = os.path.join(SKILL_DIR, "screenshot.jpg")
PRESENCE_EVENTS = os.path.join(SKILL_DIR, "presence_events.jsonl")
INPUT_LOCK = os.path.join(SKILL_DIR, "input.lock")
OVERLAY_PID = os.path.join(SKILL_DIR, "overlay.pid")
# Sentinel: the user (or agent, on their behalf) said "stop showing the overlay".
# While this exists, ensure_overlay() refuses to autostart - so a stop survives
# reconnects, reloads and restarts instead of being undone on the next connect.
OVERLAY_OFF = os.path.join(SKILL_DIR, "overlay.off")
OVERLAY_SCRIPT = os.path.join(SKILL_DIR, "presence_overlay.py")
PRESENCE_MAX_BYTES = 512 * 1024

MODIFIERS = {
    "ctrl": win32con.VK_CONTROL, "control": win32con.VK_CONTROL,
    "alt": win32con.VK_MENU, "shift": win32con.VK_SHIFT,
    "win": win32con.VK_LWIN, "windows": win32con.VK_LWIN,
    "cmd": win32con.VK_LWIN, "super": win32con.VK_LWIN,
}

SPECIAL_KEYS = {
    "return": 0x0D, "enter": 0x0D, "escape": 0x1B, "esc": 0x1B,
    "backspace": 0x08, "tab": 0x09, "space": 0x20,
    "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "prior": 0x21, "next": 0x22, "capslock": 0x14,
    "printscreen": 0x2C, "prtsc": 0x2C,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73,
    "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77,
    "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
}

# Keys usable inside a combo string such as "ctrl+shift+t"
COMBO_ALIASES = dict(SPECIAL_KEYS)


# ========== PRESENCE / SAFETY ==========

def emit_presence(kind, **data):
    """Append an event for the presence overlay. Never raises."""
    try:
        # Keep the log bounded; the overlay only cares about recent events.
        try:
            if os.path.getsize(PRESENCE_EVENTS) > PRESENCE_MAX_BYTES:
                os.replace(PRESENCE_EVENTS, PRESENCE_EVENTS + ".1")
        except OSError:
            pass
        rec = {
            "t": round(time.time() * 1000),
            "kind": kind,
            "pid": os.getpid(),
            **data,
        }
        with open(PRESENCE_EVENTS, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def input_locked():
    return os.path.exists(INPUT_LOCK)


def _overlay_pid():
    try:
        with open(OVERLAY_PID, "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:
        return None


def _pid_alive(pid):
    if not pid:
        return False
    try:
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        return False


def overlay_running():
    return _pid_alive(_overlay_pid())


def overlay_disabled():
    """Has the user asked for no overlay? Honoured across reconnects."""
    return os.path.exists(OVERLAY_OFF)


def ensure_overlay(idle_ms=2200):
    """Start the presence overlay if it isn't already running.

    The overlay is what tells the human "an agent is driving your PC", so it is
    started automatically when an MCP client connects rather than being an
    opt-in extra the user has to remember.

    BUT: once the user has turned it off (stop_overlay writes OVERLAY_OFF), we
    must NOT resurrect it on the next connect. Otherwise "stop" only lasts until
    the next reload, which is exactly the kind of thing that makes an indicator
    feel like it cannot be dismissed.
    """
    if overlay_disabled():
        return {"ok": True, "skipped": True,
                "reason": "overlay disabled by user (overlay.off present)"}

    pid = _overlay_pid()
    if _pid_alive(pid):
        return {"ok": True, "already_running": True, "pid": pid}

    if not os.path.exists(OVERLAY_SCRIPT):
        return {"ok": False, "error": f"missing {OVERLAY_SCRIPT}"}

    try:
        flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | \
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.Popen(
            [sys.executable or "python", OVERLAY_SCRIPT, "--idle-ms", str(idle_ms)],
            creationflags=flags,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        with open(OVERLAY_PID, "w", encoding="utf-8") as f:
            f.write(str(proc.pid))
        time.sleep(0.9)  # let Tk build its windows
        alive = _pid_alive(proc.pid)
        emit_presence("overlay_start", pid=proc.pid, ok=alive)
        return {"ok": alive, "pid": proc.pid, "started": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def stop_overlay():
    """Stop the overlay *gracefully*.

    A hard TerminateProcess never lets Tk destroy its layered, per-pixel-alpha
    windows; Windows can then leave their pixels on screen as a "ghost" until
    something repaints that region. So: post WM_CLOSE first and give Tk a moment
    to clean up, and only terminate as a fallback.
    """
    pid = _overlay_pid()
    closed = 0
    try:
        import win32con
        import win32gui
        import win32process

        targets = []

        def cb(hwnd, _):
            try:
                _, wpid = win32process.GetWindowThreadProcessId(hwnd)
                if pid and wpid == pid:
                    targets.append(hwnd)
                elif win32gui.GetWindowText(hwnd) == "WinControl Presence":
                    targets.append(hwnd)
            except Exception:
                pass
            return True

        win32gui.EnumWindows(cb, None)
        for hwnd in targets:
            try:
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
                closed += 1
            except Exception:
                pass
        if targets:
            time.sleep(0.7)  # let Tk unwind and destroy windows
    except Exception:
        pass

    if _pid_alive(pid):
        try:
            import ctypes
            PROCESS_TERMINATE = 0x0001
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
            if h:
                ctypes.windll.kernel32.TerminateProcess(h, 0)
                ctypes.windll.kernel32.CloseHandle(h)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # Always drop the stale pid file, dead process or not, so the next
    # ensure_overlay() starts clean instead of trusting a corpse.
    try:
        os.remove(OVERLAY_PID)
    except OSError:
        pass

    # Latch the "off" state so a reconnect/reload cannot bring it back.
    try:
        with open(OVERLAY_OFF, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    except OSError:
        pass

    force_repaint()
    return {
        "ok": True,
        "closed_windows": closed,
        "was_running": bool(closed) or _pid_alive(pid),
        "disabled": True,
    }


def start_overlay_forced(idle_ms=2200):
    """Start the overlay even if the user previously disabled it (explicit ask)."""
    try:
        if os.path.exists(OVERLAY_OFF):
            os.remove(OVERLAY_OFF)
    except OSError:
        pass
    return ensure_overlay(idle_ms=idle_ms)


def force_repaint():
    """Invalidate the whole desktop so no stale overlay pixels can linger."""
    try:
        import ctypes
        u = ctypes.windll.user32
        flags = 0x0001 | 0x0004 | 0x0080 | 0x0100 | 0x0200  # INVALIDATE|ERASE|ALLCHILDREN|UPDATENOW|ERASENOW
        u.RedrawWindow(None, None, None, flags)
        try:
            ctypes.windll.dwmapi.DwmFlush()
        except Exception:
            pass
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def set_input_lock(locked, reason=""):
    try:
        if locked:
            with open(INPUT_LOCK, "w", encoding="utf-8") as f:
                f.write(json.dumps({"since": time.time(), "reason": reason}))
        elif os.path.exists(INPUT_LOCK):
            os.remove(INPUT_LOCK)
        emit_presence("lock", locked=bool(locked), reason=reason)
        return {"ok": True, "locked": bool(locked)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _locked_response(action):
    return {
        "ok": False,
        "error": (
            f"input blocked: the user pressed the panic hotkey (Ctrl+Alt+Q). "
            f"'{action}' was not performed. Ask the user to unlock (Ctrl+Alt+Q "
            f"or the wincontrol_unlock tool) before controlling the mouse/keyboard."
        ),
        "blocked_by": "user_panic_lock",
    }


# ========== SCREEN INFO ==========

def list_monitors():
    with mss.mss() as sct:
        return [
            {
                "index": i,
                "left": m["left"], "top": m["top"],
                "width": m["width"], "height": m["height"],
            }
            for i, m in enumerate(sct.monitors)
        ]


def screen_info():
    dpi_scale = None
    try:
        import ctypes
        dpi = ctypes.windll.user32.GetDpiForSystem()
        dpi_scale = round(dpi / 96.0, 3)
    except Exception:
        pass
    mons = list_monitors()
    primary = mons[1] if len(mons) > 1 else mons[0]
    return {
        "ok": True,
        "primary": {"width": primary["width"], "height": primary["height"]},
        "monitors": mons,
        "dpi_scale": dpi_scale,
        "coordinate_space": "physical pixels, DPI-aware process, origin = monitor top-left",
        "input_locked": input_locked(),
        "screenshot_path": SCREENSHOT_PATH,
    }


# ========== CAPTURE ==========

def capture_jpeg(quality=None, monitor=1, region=None):
    """Capture a monitor (or a region of it) as JPEG bytes.

    region: optional dict with x, y, width, height in monitor-local pixels.
    """
    q = DEFAULT_QUALITY if quality is None else max(1, min(100, int(quality)))
    with mss.mss() as sct:
        mon = dict(sct.monitors[monitor])
        if region:
            mon["left"] += int(region["x"])
            mon["top"] += int(region["y"])
            mon["width"] = int(region["width"])
            mon["height"] = int(region["height"])
        shot = sct.grab(mon)
        im = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=q, optimize=True)
        return buf.getvalue(), im.width, im.height


def capture_base64(quality=None, monitor=1, region=None):
    try:
        data, w, h = capture_jpeg(quality=quality, monitor=monitor, region=region)
        return {
            "ok": True,
            "image_b64": base64.b64encode(data).decode("ascii"),
            "mimeType": "image/jpeg",
            "width": w,
            "height": h,
            "bytes": len(data),
            "quality": DEFAULT_QUALITY if quality is None else int(quality),
        }
    except Exception as e:
        return {"ok": False, "error": f"screen capture failed: {e}"}


def capture_to_file(quality=None, path=None, monitor=1):
    target = path or SCREENSHOT_PATH
    try:
        data, w, h = capture_jpeg(quality=quality, monitor=monitor)
        with open(target, "wb") as f:
            f.write(data)
        return {"ok": True, "path": target, "width": w, "height": h}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ========== COORDINATE MAPPING ==========

def validate_coords(x, y, name="coordinates"):
    try:
        x, y = int(x), int(y)
        if x < 0 or y < 0:
            return None, f"{name} must be non-negative"
        return (x, y), None
    except (TypeError, ValueError):
        return None, f"{name} must be integers"


def _absolute(x, y, monitor=1):
    with mss.mss() as sct:
        mon = sct.monitors[monitor]
    nx = int(round((x + mon["left"]) * 65535 / max(mon["width"], 1)))
    ny = int(round((y + mon["top"]) * 65535 / max(mon["height"], 1)))
    return nx, ny


# ========== MOUSE ==========

def handle_move(x, y, monitor=1):
    if input_locked():
        return _locked_response("mouse_move")
    coords, error = validate_coords(x, y)
    if error:
        return {"ok": False, "error": error}
    x, y = coords
    try:
        nx, ny = _absolute(x, y, monitor)
        win32api.mouse_event(
            win32con.MOUSEEVENTF_ABSOLUTE | win32con.MOUSEEVENTF_MOVE, nx, ny, 0, 0
        )
        emit_presence("move", x=x, y=y)
        return {"ok": True, "x": x, "y": y}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _click_impl(x, y, button, clicks, monitor, modifiers=None):
    coords, error = validate_coords(x, y)
    if error:
        return {"ok": False, "error": error}
    x, y = coords

    buttons = {
        "left": (win32con.MOUSEEVENTF_LEFTDOWN, win32con.MOUSEEVENTF_LEFTUP),
        "right": (win32con.MOUSEEVENTF_RIGHTDOWN, win32con.MOUSEEVENTF_RIGHTUP),
        "middle": (win32con.MOUSEEVENTF_MIDDLEDOWN, win32con.MOUSEEVENTF_MIDDLEUP),
    }
    if button not in buttons:
        return {"ok": False, "error": f"invalid button, use one of {list(buttons)}"}
    try:
        clicks = max(1, min(3, int(clicks)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "clicks must be an integer"}

    held = []
    try:
        nx, ny = _absolute(x, y, monitor)
        down, up = buttons[button]

        if modifiers:
            for m in str(modifiers).lower().replace("+", " ").split():
                if m in MODIFIERS:
                    win32api.keybd_event(MODIFIERS[m], 0, 0, 0)
                    held.append(MODIFIERS[m])

        win32api.mouse_event(
            win32con.MOUSEEVENTF_ABSOLUTE | win32con.MOUSEEVENTF_MOVE, nx, ny, 0, 0
        )
        for _ in range(clicks):
            win32api.mouse_event(down, nx, ny, 0, 0)
            win32api.mouse_event(up, nx, ny, 0, 0)
            if clicks > 1:
                time.sleep(0.05)

        for vk in reversed(held):
            win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)

        emit_presence(
            "click", x=x, y=y, button=button, clicks=clicks, modifiers=modifiers
        )
        out = {"ok": True, "x": x, "y": y, "button": button, "clicks": clicks}
        if modifiers:
            out["modifiers"] = modifiers
        return out
    except Exception as e:
        for vk in reversed(held):
            try:
                win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
            except Exception:
                pass
        return {"ok": False, "error": str(e)}


def handle_click(x, y, button="left", clicks=1, monitor=1, modifiers=None):
    if input_locked():
        return _locked_response("click")
    return _click_impl(x, y, button, clicks, monitor, modifiers)


def handle_mouse_down(x=None, y=None, button="left", monitor=1):
    """Press and HOLD a mouse button (for slides, timelines, selections)."""
    if input_locked():
        return _locked_response("mouse_down")
    buttons = {
        "left": win32con.MOUSEEVENTF_LEFTDOWN,
        "right": win32con.MOUSEEVENTF_RIGHTDOWN,
        "middle": win32con.MOUSEEVENTF_MIDDLEDOWN,
    }
    if button not in buttons:
        return {"ok": False, "error": "button must be left/right/middle"}
    try:
        move_flag = win32con.MOUSEEVENTF_ABSOLUTE | win32con.MOUSEEVENTF_MOVE
        if x is not None and y is not None:
            coords, error = validate_coords(x, y)
            if error:
                return {"ok": False, "error": error}
            nx, ny = _absolute(coords[0], coords[1], monitor)
            win32api.mouse_event(move_flag, nx, ny, 0, 0)
        win32api.mouse_event(buttons[button], 0, 0, 0, 0)
        emit_presence("mouse_down", x=x, y=y, button=button)
        return {"ok": True, "button": button, "state": "down"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def handle_mouse_up(x=None, y=None, button="left", monitor=1):
    if input_locked():
        return _locked_response("mouse_up")
    buttons = {
        "left": win32con.MOUSEEVENTF_LEFTUP,
        "right": win32con.MOUSEEVENTF_RIGHTUP,
        "middle": win32con.MOUSEEVENTF_MIDDLEUP,
    }
    if button not in buttons:
        return {"ok": False, "error": "button must be left/right/middle"}
    try:
        move_flag = win32con.MOUSEEVENTF_ABSOLUTE | win32con.MOUSEEVENTF_MOVE
        if x is not None and y is not None:
            coords, error = validate_coords(x, y)
            if error:
                return {"ok": False, "error": error}
            nx, ny = _absolute(coords[0], coords[1], monitor)
            win32api.mouse_event(move_flag, nx, ny, 0, 0)
        win32api.mouse_event(buttons[button], 0, 0, 0, 0)
        emit_presence("mouse_up", x=x, y=y, button=button)
        return {"ok": True, "button": button, "state": "up"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def handle_drag(x1, y1, x2, y2, button="left", duration_ms=400, monitor=1):
    if input_locked():
        return _locked_response("drag")
    start, error = validate_coords(x1, y1, "start coordinates")
    if error:
        return {"ok": False, "error": error}
    end, error = validate_coords(x2, y2, "end coordinates")
    if error:
        return {"ok": False, "error": error}
    if button not in ("left", "right", "middle"):
        return {"ok": False, "error": "button must be left/right/middle"}

    try:
        x1, y1 = start
        x2, y2 = end
        nx1, ny1 = _absolute(x1, y1, monitor)
        nx2, ny2 = _absolute(x2, y2, monitor)
        move_flag = win32con.MOUSEEVENTF_ABSOLUTE | win32con.MOUSEEVENTF_MOVE
        down_flag = {
            "left": win32con.MOUSEEVENTF_LEFTDOWN,
            "right": win32con.MOUSEEVENTF_RIGHTDOWN,
            "middle": win32con.MOUSEEVENTF_MIDDLEDOWN,
        }[button]
        up_flag = {
            "left": win32con.MOUSEEVENTF_LEFTUP,
            "right": win32con.MOUSEEVENTF_RIGHTUP,
            "middle": win32con.MOUSEEVENTF_MIDDLEUP,
        }[button]

        win32api.mouse_event(move_flag, nx1, ny1, 0, 0)
        time.sleep(0.02)
        win32api.mouse_event(down_flag, nx1, ny1, 0, 0)
        emit_presence("drag_start", x=x1, y=y1, button=button)

        # Intermediate moves: drag targets (sliders, canvas selections,
        # Explorer drag-and-drop) ignore a teleporting single jump.
        try:
            duration_ms = int(duration_ms)
        except (TypeError, ValueError):
            duration_ms = 400
        steps = max(1, min(120, duration_ms // 10))
        for s in range(1, steps + 1):
            mx = nx1 + (nx2 - nx1) * s // steps
            my = ny1 + (ny2 - ny1) * s // steps
            win32api.mouse_event(move_flag, mx, my, 0, 0)
            time.sleep(0.01)

        win32api.mouse_event(up_flag, nx2, ny2, 0, 0)
        emit_presence("drag_end", x=x2, y=y2, button=button)
        return {"ok": True, "from": [x1, y1], "to": [x2, y2], "button": button}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def handle_scroll(x=None, y=None, direction="down", amount=3, monitor=1):
    if input_locked():
        return _locked_response("scroll")
    if direction not in ("down", "up", "left", "right"):
        return {"ok": False, "error": "direction must be up/down/left/right"}
    try:
        amount = int(amount)
        if not 1 <= amount <= 10:
            return {"ok": False, "error": "amount must be between 1 and 10"}
    except (TypeError, ValueError):
        return {"ok": False, "error": "amount must be an integer"}

    try:
        move_flag = win32con.MOUSEEVENTF_ABSOLUTE | win32con.MOUSEEVENTF_MOVE
        if x is not None and y is not None:
            coords, error = validate_coords(x, y)
            if error:
                return {"ok": False, "error": error}
            nx, ny = _absolute(coords[0], coords[1], monitor)
            win32api.mouse_event(move_flag, nx, ny, 0, 0)
        else:
            px, py = win32api.GetCursorPos()
            coords = (px, py)

        if direction in ("down", "up"):
            flag = win32con.MOUSEEVENTF_WHEEL
            delta = -120 * amount if direction == "down" else 120 * amount
        else:
            flag = win32con.MOUSEEVENTF_HWHEEL
            delta = 120 * amount if direction == "right" else -120 * amount

        win32api.mouse_event(flag, 0, 0, delta, 0)
        emit_presence("scroll", x=coords[0], y=coords[1], direction=direction, amount=amount)
        return {"ok": True, "x": coords[0], "y": coords[1],
                "direction": direction, "amount": amount}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def cursor_position():
    try:
        x, y = win32api.GetCursorPos()
        return {"ok": True, "x": x, "y": y}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ========== KEYBOARD ==========

def _type_char(char):
    if char == " ":
        vk = 0x20
        win32api.keybd_event(vk, 0, 0, 0)
        win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
    elif char.isupper():
        vk = win32api.VkKeyScan(char) & 0xFF
        win32api.keybd_event(win32con.VK_SHIFT, 0, 0, 0)
        win32api.keybd_event(vk, 0, 0, 0)
        win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
        win32api.keybd_event(win32con.VK_SHIFT, 0, win32con.KEYEVENTF_KEYUP, 0)
    else:
        vk = win32api.VkKeyScan(char) & 0xFF if char.isalpha() else ord(char)
        win32api.keybd_event(vk, 0, 0, 0)
        win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)


def handle_type(text, interval_ms=0):
    """Type literal text. ASCII → virtual-key events; anything else → clipboard paste."""
    if input_locked():
        return _locked_response("type")
    if not isinstance(text, str):
        return {"ok": False, "error": "text must be a string"}
    if not text:
        return {"ok": True, "typed": "", "length": 0, "method": "noop"}

    non_ascii = any(ord(c) > 126 for c in text)
    if non_ascii:
        return paste_text(text)

    try:
        for char in text:
            _type_char(char)
            if interval_ms:
                time.sleep(int(interval_ms) / 1000.0)
        emit_presence("type", length=len(text), preview=text[:40])
        return {"ok": True, "typed": text, "length": len(text), "method": "vk_events"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def paste_text(text):
    """Unicode-safe text entry: set the clipboard, send Ctrl+V, restore clipboard.

    Virtual-key events cannot produce CJK or emoji, so anything non-ASCII has to
    go through the clipboard.
    """
    if input_locked():
        return _locked_response("paste_text")

    saved = {}
    try:
        win32clipboard.OpenClipboard()
        try:
            for fmt, key in (
                (win32con.CF_UNICODETEXT, "text"),
                (win32con.CF_TEXT, "text_ansi"),
                (win32con.CF_HDROP, "files"),
            ):
                if win32clipboard.IsClipboardFormatAvailable(fmt):
                    try:
                        saved[key] = (fmt, win32clipboard.GetClipboardData(fmt))
                    except Exception:
                        pass
        finally:
            win32clipboard.CloseClipboard()

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            win32clipboard.CloseClipboard()

        time.sleep(0.05)
        for vk in (win32con.VK_CONTROL,):
            win32api.keybd_event(vk, 0, 0, 0)
        win32api.keybd_event(0x56, 0, 0, 0)  # V
        win32api.keybd_event(0x56, 0, win32con.KEYEVENTF_KEYUP, 0)
        win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)
        time.sleep(0.12)

        emit_presence("paste", length=len(text), preview=text[:40])
        return {
            "ok": True,
            "typed": text,
            "length": len(text),
            "method": "clipboard_paste",
            "clipboard_restored": bool(saved),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if saved:
            try:
                win32clipboard.OpenClipboard()
                try:
                    win32clipboard.EmptyClipboard()
                    for key in ("text", "text_ansi"):
                        if key in saved:
                            fmt, val = saved[key]
                            win32clipboard.SetClipboardData(fmt, val)
                            break
                finally:
                    win32clipboard.CloseClipboard()
            except Exception:
                pass


def handle_press(keys, repeat=1):
    """Press a key or combo, e.g. 'Return', 'ctrl+s', or ['ctrl','shift','t']."""
    if input_locked():
        return _locked_response("press_key")
    if isinstance(keys, str):
        parts = [p for p in keys.lower().replace("_", "").split("+") if p] if "+" in keys else [keys.lower()]
    elif isinstance(keys, list):
        parts = [str(k).lower() for k in keys]
    else:
        return {"ok": False, "error": "keys must be a string or list"}

    if not parts or len(parts) > 5:
        return {"ok": False, "error": "need 1-5 keys"}
    try:
        repeat = max(1, min(100, int(repeat)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "repeat must be an integer"}

    try:
        vks = []
        for p in parts:
            if p in MODIFIERS:
                vks.append(MODIFIERS[p])
            elif p in SPECIAL_KEYS:
                vks.append(SPECIAL_KEYS[p])
            elif len(p) == 1:
                vks.append(win32api.VkKeyScan(p) & 0xFF)
            else:
                return {
                    "ok": False,
                    "error": f"unknown key '{p}'. Known special keys: "
                             f"{sorted(set(SPECIAL_KEYS))}",
                }
        for _ in range(repeat):
            for vk in vks:
                win32api.keybd_event(vk, 0, 0, 0)
            for vk in reversed(vks):
                win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
            if repeat > 1:
                time.sleep(0.03)
        combo = "+".join(parts)
        emit_presence("key", combo=combo, repeat=repeat)
        return {"ok": True, "combo": combo, "repeat": repeat}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def handle_hold(keys, duration_ms=1000):
    """Hold a combo for a duration (e.g. shift-click ranges, scroll-zoom)."""
    if input_locked():
        return _locked_response("hold_key")
    if isinstance(keys, list):
        keys = "+".join(keys)
    if not isinstance(keys, str):
        return {"ok": False, "error": "keys must be a string"}
    parts = [p for p in keys.lower().split("+") if p]
    try:
        duration_ms = max(1, min(300000, int(duration_ms)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "duration_ms must be an integer"}

    vks = []
    for p in parts:
        if p in MODIFIERS:
            vks.append(MODIFIERS[p])
        elif p in SPECIAL_KEYS:
            vks.append(SPECIAL_KEYS[p])
        elif len(p) == 1:
            vks.append(win32api.VkKeyScan(p) & 0xFF)
        else:
            return {"ok": False, "error": f"unknown key '{p}'"}
    try:
        for vk in vks:
            win32api.keybd_event(vk, 0, 0, 0)
        time.sleep(duration_ms / 1000.0)
        for vk in reversed(vks):
            win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
        emit_presence("hold", combo="+".join(parts), duration_ms=duration_ms)
        return {"ok": True, "combo": "+".join(parts), "duration_ms": duration_ms}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def handle_enter(keys):
    """Legacy v2 mixed handler (text typed, special names pressed, combos)."""
    if not isinstance(keys, list):
        return {"ok": False, "error": "keys must be an array"}
    if not keys:
        return {"ok": False, "error": "keys array cannot be empty"}
    if len(keys) > 100:
        return {"ok": False, "error": "too many keys (max 100)"}

    try:
        i = 0
        while i < len(keys):
            if not isinstance(keys[i], str):
                return {"ok": False, "error": f"key at index {i} must be a string"}
            key = keys[i]
            low = key.lower()

            if low in MODIFIERS and i + 1 < len(keys) and keys[i + 1].lower() not in MODIFIERS:
                combo = [low]
                j = i + 1
                while j < len(keys) and keys[j].lower() not in MODIFIERS:
                    combo.append(keys[j].lower())
                    j += 1
                res = handle_press(combo)
                if not res.get("ok"):
                    return res
                i = j
            elif low in SPECIAL_KEYS:
                res = handle_press(low)
                if not res.get("ok"):
                    return res
                i += 1
            else:
                res = handle_type(key)
                if not res.get("ok"):
                    return res
                i += 1
        return {"ok": True, "keys": keys, "count": len(keys)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ========== WINDOWS ==========

def _process_name(pid):
    try:
        import psutil
        return psutil.Process(pid).name()
    except Exception:
        return None


def list_windows(visible_only=True):
    """Enumerate top-level windows with title, class, rect, pid."""
    out = []

    def cb(hwnd, _):
        try:
            if visible_only and not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd)
            if not title.strip():
                return True
            rect = win32gui.GetWindowRect(hwnd)
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            out.append({
                "hwnd": hwnd,
                "title": title,
                "class": win32gui.GetClassName(hwnd),
                "rect": {"x": rect[0], "y": rect[1],
                         "width": rect[2] - rect[0], "height": rect[3] - rect[1]},
                "pid": pid,
                "process": _process_name(pid),
                "minimized": bool(win32gui.IsIconic(hwnd)),
            })
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(cb, None)
        return {"ok": True, "count": len(out), "windows": out}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def get_active_window():
    try:
        hwnd = win32gui.GetForegroundWindow()
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        rect = win32gui.GetWindowRect(hwnd)
        return {
            "ok": True,
            "hwnd": hwnd,
            "title": win32gui.GetWindowText(hwnd),
            "class": win32gui.GetClassName(hwnd),
            "rect": {"x": rect[0], "y": rect[1],
                     "width": rect[2] - rect[0], "height": rect[3] - rect[1]},
            "pid": pid,
            "process": _process_name(pid),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _find_window(target):
    """Resolve a window by hwnd (int) or case-insensitive title substring."""
    if isinstance(target, int) or (isinstance(target, str) and target.isdigit()):
        hwnd = int(target)
        return hwnd if win32gui.IsWindow(hwnd) else None

    needle = str(target).strip().lower()
    if not needle:
        return None
    exact, partial = None, None

    def cb(hwnd, _):
        nonlocal exact, partial
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd)
            low = title.lower()
            if low == needle and exact is None:
                exact = hwnd
            elif needle in low and partial is None:
                partial = hwnd
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return exact or partial


def focus_window(target):
    """Bring a window to the foreground by hwnd or title substring."""
    try:
        hwnd = _find_window(target)
        if not hwnd:
            return {"ok": False, "error": f"no visible window matching '{target}'"}

        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            # Windows blocks SetForegroundWindow from background processes;
            # the ALT-key tap is the documented workaround.
            win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
            win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)

        time.sleep(0.15)
        emit_presence("focus", title=win32gui.GetWindowText(hwnd))
        return {"ok": True, "hwnd": hwnd, "title": win32gui.GetWindowText(hwnd)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def move_window(target, x, y, width=None, height=None):
    try:
        hwnd = _find_window(target)
        if not hwnd:
            return {"ok": False, "error": f"no visible window matching '{target}'"}
        rect = win32gui.GetWindowRect(hwnd)
        w = int(width) if width else rect[2] - rect[0]
        h = int(height) if height else rect[3] - rect[1]
        win32gui.MoveWindow(hwnd, int(x), int(y), w, h, True)
        return {"ok": True, "hwnd": hwnd, "rect": {"x": int(x), "y": int(y),
                                                    "width": w, "height": h}}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def launch_app(path, args=None, wait_seconds=0):
    """Launch a program / open a file or URL with its default handler."""
    try:
        if args:
            proc = subprocess.Popen([path, *args])
            pid = proc.pid
        else:
            os.startfile(path)  # noqa: S606 - documented Windows shell execute
            pid = None
        if wait_seconds:
            time.sleep(float(wait_seconds))
        emit_presence("launch", target=str(path))
        return {"ok": True, "launched": str(path), "pid": pid}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def notify(title, message, duration_ms=5000):
    """Toast notification via a throwaway PowerShell balloon.

    Lets the agent surface something in the user's own notification area
    instead of relying on the model to say it in chat.
    """
    try:
        safe_t = str(title).replace("'", "''")
        safe_m = str(message).replace("'", "''")
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$n=New-Object System.Windows.Forms.NotifyIcon;"
            "$n.Icon=[System.Drawing.SystemIcons]::Information;"
            "$n.Visible=$true;"
            f"$n.ShowBalloonTip({int(duration_ms)},'{safe_t}','{safe_m}',"
            "[System.Windows.Forms.ToolTipIcon]::Info);"
            f"Start-Sleep -Milliseconds {int(duration_ms)};$n.Dispose()"
        )
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {"ok": True, "notified": {"title": title, "message": message}}
    except Exception as e:
        return {"ok": False, "error": str(e)}


if __name__ == "__main__":
    print("WinControl core self-test")
    print(json.dumps(screen_info(), indent=2))
    res = capture_to_file(quality=60, path=os.path.join(SKILL_DIR, "selftest.jpg"))
    print(res)
    sys.exit(0 if res.get("ok") else 1)
