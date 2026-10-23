#!/usr/bin/env python3
"""
WinControl presence overlay - shows the human when an agent is driving their PC.

Two windows:

1. **Cursor halo** - a full-screen, click-through layer that draws a pulsing ring
   around the pointer plus a short label for each action ("click 412,300",
   "type ...", "scroll"). Bounded by an idle timeout, so it disappears when the
   agent stops.

2. **Badge** - a small always-on-top panel listing the controlling client, the
   last action, and buttons: **Stop** (engage panic lock) / **Unlock**. It never
   takes focus (WS_EX_NOACTIVATE), so it cannot steal keystrokes from whatever
   the user is typing in.

Both windows are set WDA_EXCLUDEFROMCAPTURE, so the agent's own screenshots do
not contain the overlay - the agent still sees the real desktop, while the user
sees the overlay. Set WINCONTROL_OVERLAY_CAPTURABLE=1 to disable that for
testing.

Panic hotkey: **Ctrl+Alt+Q** toggles the input lock from anywhere, no focus
needed. While locked, wincontrol_core refuses every mouse/keyboard action.

Run:  python presence_overlay.py [--idle-ms 2000] [--no-badge]
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
import threading
import time
import tkinter as tk
from tkinter import font as tkfont

import wincontrol_core as core

EXCLUDE_FROM_CAPTURE = os.environ.get("WINCONTROL_OVERLAY_CAPTURABLE") != "1"

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
WDA_EXCLUDEFROMCAPTURE = 0x00000011
WDA_NONE = 0x00000000

VK_CONTROL, VK_MENU, VK_Q = 0x11, 0x12, 0x51

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

SINGLE_INSTANCE_MUTEX = "WinControlPresenceOverlay_Mutex_v1"


def write_own_pid():
    """Record this process's pid so stop_overlay() targets the real overlay.

    Required because subprocess.Popen often returns a launcher stub's pid (the
    WindowsApps python.exe shim forks the actual interpreter), leaving the pid
    file pointing at a process that exits immediately.
    """
    try:
        with open(core.OVERLAY_PID, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception as e:
        print(f"[presence] could not write pid file: {e}", file=sys.stderr)


def claim_single_instance():
    """Ensure only one overlay exists, whatever the pid file says.

    The pid file can go stale (deleted, or a launcher process that exits while
    its child lives on), so the real guard is a named kernel mutex. A second
    overlay exits immediately instead of drawing a duplicate badge.
    """
    try:
        kernel32.CreateMutexW(None, True, SINGLE_INSTANCE_MUTEX)
        already = kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
        if already:
            print("[presence] another overlay instance is already running; "
                  "exiting", file=sys.stderr, flush=True)
            sys.exit(0)
    except Exception as e:
        print(f"[presence] mutex check failed (continuing): {e}", file=sys.stderr)


def _hwnd_of(widget):
    """Top-level HWND for a Tk widget (GetParent handles overrideredirect)."""
    wid = widget.winfo_id()
    parent = user32.GetParent(wid)
    return parent if parent else wid


def _make_click_through(widget):
    try:
        hwnd = _hwnd_of(widget)
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(
            hwnd, GWL_EXSTYLE,
            ex | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
        )
    except Exception as e:
        print(f"[presence] click-through failed: {e}", file=sys.stderr)


def _make_no_activate(widget):
    try:
        hwnd = _hwnd_of(widget)
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
    except Exception as e:
        print(f"[presence] no-activate failed: {e}", file=sys.stderr)


def _exclude_from_capture(widget, name):
    """Hide the window from screen-capture APIs so agent screenshots stay clean."""
    try:
        hwnd = _hwnd_of(widget)
        flag = WDA_EXCLUDEFROMCAPTURE if EXCLUDE_FROM_CAPTURE else WDA_NONE
        ok = user32.SetWindowDisplayAffinity(hwnd, flag)
        print(
            f"[presence] {name} capture-exclusion="
            f"{'on' if EXCLUDE_FROM_CAPTURE else 'off'} ({'ok' if ok else 'refused'})",
            file=sys.stderr,
        )
    except Exception as e:
        print(f"[presence] capture exclusion failed for {name}: {e}", file=sys.stderr)


class EventTail:
    """Incrementally read the presence event jsonl written by wincontrol_core."""

    def __init__(self, path):
        self.path = path
        self.pos = 0
        self.buf = ""
        # Start at end of any pre-existing log: only show actions from now on.
        try:
            self.pos = os.path.getsize(path)
        except OSError:
            pass

    def poll(self):
        events = []
        try:
            size = os.path.getsize(self.path)
            if size < self.pos:  # truncated/rotated
                self.pos = 0
            if size == self.pos:
                return events
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(self.pos)
                chunk = f.read()
                self.pos = f.tell()
        except OSError:
            return events

        self.buf += chunk
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
        return events


def describe(ev):
    kind = ev.get("kind")
    if kind == "move":
        return f"move {ev.get('x')},{ev.get('y')}", ev.get("x"), ev.get("y")
    if kind == "click":
        mods = (ev.get("modifiers") or "")
        clk = ev.get("clicks", 1)
        label = {"left": "click", "right": "right-click", "middle": "middle-click"}.get(
            ev.get("button"), "click")
        if clk == 2:
            label = "double-click"
        elif clk == 3:
            label = "triple-click"
        prefix = f"{mods}+" if mods else ""
        return f"{prefix}{label} {ev.get('x')},{ev.get('y')}", ev.get("x"), ev.get("y")
    if kind == "drag_start":
        return f"drag from {ev.get('x')},{ev.get('y')}", ev.get("x"), ev.get("y")
    if kind == "drag_end":
        return f"drop at {ev.get('x')},{ev.get('y')}", ev.get("x"), ev.get("y")
    if kind == "scroll":
        return f"scroll {ev.get('direction')} {ev.get('amount')}", ev.get("x"), ev.get("y")
    if kind == "type":
        preview = (ev.get("preview") or "").replace("\n", " ")
        n = ev.get("length", 0)
        return f"typing {n} chars: {preview!r}", None, None
    if kind == "paste":
        n = ev.get("length", 0)
        return f"pasting {n} chars", None, None
    if kind == "key":
        return f"key {ev.get('combo')}" + (
            f" x{ev.get('repeat')}" if (ev.get("repeat") or 1) > 1 else ""), None, None
    if kind == "hold":
        return f"holding {ev.get('combo')} {ev.get('duration_ms')}ms", None, None
    if kind == "focus":
        return f"focus: {str(ev.get('title'))[:40]}", None, None
    if kind == "launch":
        return f"launch: {str(ev.get('target'))[:40]}", None, None
    if kind == "mcp_connect":
        return f"agent connected: {ev.get('client') or 'unknown'}", None, None
    if kind == "lock":
        return ("panic stop engaged" if ev.get("locked") else "input unlocked"), None, None
    if kind == "mouse_down":
        return f"mouse down {ev.get('button')}", ev.get("x"), ev.get("y")
    if kind == "mouse_up":
        return f"mouse up {ev.get('button')}", ev.get("x"), ev.get("y")
    return str(kind), None, None


class Overlay:
    def __init__(self, idle_ms=2200, show_badge=True):
        self.idle_ms = idle_ms
        self.keep_badge = show_badge
        self.tail = EventTail(core.PRESENCE_EVENTS)

        info = core.screen_info()
        mons = info["monitors"]
        primary = mons[1] if len(mons) > 1 else mons[0]
        self.sw = primary["width"]
        self.sh = primary["height"]

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title("WinControl Presence")

        self.last_event = 0.0
        self.last_label = ""
        self.pings = []          # (x, y, kind, expire_time)
        self.client = None
        self.locked = core.input_locked()
        self.running = True
        self.disconnected_at = None

        self._build_halo()
        self._build_badge()

        threading.Thread(target=self._hotkey_loop, daemon=True).start()
        self.root.after(50, self._tick)

    # ---------- windows ----------

    def _build_halo(self):
        self.halo = tk.Toplevel(self.root)
        self.halo.overrideredirect(True)
        self.halo.attributes("-topmost", True)
        key = "#010203"
        try:
            self.halo.attributes("-transparentcolor", key)
        except tk.TclError:
            pass
        self.halo.configure(bg=key)
        self.halo.geometry(f"{self.sw}x{self.sh}+0+0")
        self.canvas = tk.Canvas(
            self.halo, width=self.sw, height=self.sh,
            bg=key, highlightthickness=0, bd=0,
        )
        self.canvas.pack()
        self.halo.withdraw()

        f = tkfont.Font(family="Segoe UI", size=10, weight="bold")
        self.label_font = f
        self.bg_key = key

        self.halo.update_idletasks()
        _make_click_through(self.halo)
        _exclude_from_capture(self.halo, "halo")

    def _build_badge(self):
        self.badge = tk.Toplevel(self.root)
        self.badge.overrideredirect(True)
        self.badge.attributes("-topmost", True)
        self.badge.configure(bg="#1b1d22")

        wrap = tk.Frame(self.badge, bg="#1b1d22", padx=12, pady=8)
        wrap.pack()

        head = tk.Frame(wrap, bg="#1b1d22")
        head.pack(fill="x")
        self.dot = tk.Label(head, text="\u25cf", fg="#4ade80", bg="#1b1d22",
                            font=("Segoe UI", 12))
        self.dot.pack(side="left")
        self.title_lbl = tk.Label(
            head, text="Agent is controlling this PC", fg="#f3f4f6", bg="#1b1d22",
            font=("Segoe UI", 10, "bold"),
        )
        self.title_lbl.pack(side="left", padx=(6, 0))

        self.detail_lbl = tk.Label(
            wrap, text="waiting for actions\u2026", fg="#9ca3af", bg="#1b1d22",
            font=("Segoe UI", 9), anchor="w", justify="left", wraplength=280,
        )
        self.detail_lbl.pack(fill="x", pady=(4, 6))

        btns = tk.Frame(wrap, bg="#1b1d22")
        btns.pack(fill="x")
        self.stop_btn = tk.Button(
            btns, text="Stop", command=self._engage_lock, bg="#7f1d1d", fg="#ffffff",
            activebackground="#991b1b", activeforeground="#ffffff", bd=0,
            padx=12, pady=3, font=("Segoe UI", 9, "bold"), cursor="hand2",
        )
        self.stop_btn.pack(side="left")
        self.unlock_btn = tk.Button(
            btns, text="Unlock", command=self._release_lock, bg="#1f2937", fg="#d1d5db",
            activebackground="#374151", activeforeground="#ffffff", bd=0,
            padx=12, pady=3, font=("Segoe UI", 9), cursor="hand2",
        )
        self.unlock_btn.pack(side="left", padx=(6, 0))

        self.hint_lbl = tk.Label(
            wrap, text="Ctrl+Alt+Q = panic stop", fg="#6b7280", bg="#1b1d22",
            font=("Segoe UI", 8), anchor="w",
        )
        self.hint_lbl.pack(fill="x", pady=(6, 0))

        self.badge.update_idletasks()
        self._place_badge()
        _make_no_activate(self.badge)
        _exclude_from_capture(self.badge, "badge")

    def _place_badge(self):
        w = self.badge.winfo_width() or 300
        h = self.badge.winfo_height() or 110
        self.badge.geometry(f"+{max(8, self.sw - w - 24)}+24")

    # ---------- lock ----------

    def _engage_lock(self):
        core.set_input_lock(True, "user pressed Stop in the presence badge")
        self.locked = True
        self.last_event = time.time()
        self._refresh_badge()

    def _release_lock(self):
        core.set_input_lock(False)
        self.locked = False
        self.last_event = time.time()
        self._refresh_badge()

    def _toggle_lock(self):
        if self.locked:
            self._release_lock()
        else:
            self._engage_lock()

    def _hotkey_loop(self):
        """Poll Ctrl+Alt+Q globally (no focus required, no extra deps)."""
        was_down = False
        while self.running:
            try:
                down = (
                    user32.GetAsyncKeyState(VK_CONTROL) & 0x8000
                    and user32.GetAsyncKeyState(VK_MENU) & 0x8000
                    and user32.GetAsyncKeyState(VK_Q) & 0x8000
                )
            except Exception:
                down = False
            if down and not was_down:
                self.root.after(0, self._toggle_lock)
            was_down = bool(down)
            time.sleep(0.05)

    # ---------- rendering ----------

    def _cursor(self):
        try:
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            return pt.x, pt.y
        except Exception:
            return self.sw // 2, self.sh // 2

    def _refresh_badge(self):
        if self.locked:
            self.dot.config(fg="#ef4444")
            self.title_lbl.config(text="PAUSED \u2014 input locked by user")
            self.stop_btn.config(state="disabled", bg="#3f3f46")
            self.unlock_btn.config(state="normal", bg="#065f46", fg="#d1fae5")
        else:
            self.dot.config(fg="#4ade80")
            who = f"Agent ({self.client})" if self.client else "Agent"
            self.title_lbl.config(text=f"{who} is controlling this PC")
            self.stop_btn.config(state="normal", bg="#7f1d1d")
            self.unlock_btn.config(state="disabled", bg="#1f2937", fg="#4b5563")
        self.badge.update_idletasks()
        self._place_badge()

    def _tick(self):
        if not self.running:
            return
        now = time.time()

        for ev in self.tail.poll():
            label, x, y = describe(ev)
            self.last_label = label
            self.last_event = now
            kind = ev.get("kind")
            if kind == "mcp_connect":
                self.client = ev.get("client")
                self.disconnected_at = None
            if kind == "mcp_disconnect":
                self.disconnected_at = now
            if kind == "lock":
                self.locked = bool(ev.get("locked"))
            if x is not None and y is not None:
                self.pings.append([x, y, kind, now + 0.9])
            self._refresh_badge()

        active = (now - self.last_event) * 1000 < self.idle_ms

        # No agent attached any more -> the indicator has nothing to say. Exit
        # after a short grace period so a reconnect (or a /reload) does not make
        # the badge flicker. A user-engaged panic lock keeps it alive.
        if self.disconnected_at and not self.locked:
            if now - self.disconnected_at > 4.0:
                print("[presence] agent disconnected, exiting",
                      file=sys.stderr, flush=True)
                self.root.after(0, self.root.quit)
                return

        # The badge is the standing "an agent is here" indicator: it stays up
        # whenever the overlay is running, not only during actions.
        if self.keep_badge or active or self.locked:
            if not self.badge.winfo_ismapped():
                self.badge.deiconify()
                self.badge.attributes("-topmost", True)
        else:
            if self.badge.winfo_ismapped():
                self.badge.withdraw()

        if active or self.locked:
            if self.last_label:
                self.detail_lbl.config(text=self.last_label[:90])
        elif not self.locked:
            self.detail_lbl.config(text="standing by for actions\u2026")

        # Halo: ring around the cursor while actions are happening.
        self.pings = [p for p in self.pings if p[3] > now]
        if active and not self.locked:
            if not self.halo.winfo_ismapped():
                self.halo.deiconify()
                self.halo.attributes("-topmost", True)
            self._draw(now)
        else:
            if self.halo.winfo_ismapped():
                self.halo.withdraw()

        self.root.after(33, self._tick)

    def _draw(self, now):
        c = self.canvas
        c.delete("all")
        cx, cy = self._cursor()

        # Pulsing ring following the pointer.
        age = (now - self.last_event)
        pulse = 1.0 + 0.25 * abs(((now * 2.2) % 2) - 1)
        r = int(26 * pulse)
        c.create_oval(cx - r, cy - r, cx + r, cy + r,
                      outline="#38bdf8", width=3)
        c.create_oval(cx - 5, cy - 5, cx + 5, cy + 5,
                      outline="#38bdf8", width=2)
        # Cross-hair ticks so the exact click point is unmistakable.
        for dx1, dy1, dx2, dy2 in ((cx - r - 8, cy, cx - r + 6, cy),
                                    (cx + r - 6, cy, cx + r + 8, cy),
                                    (cx, cy - r - 8, cx, cy - r + 6),
                                    (cx, cy + r - 6, cx, cy + r + 8)):
            c.create_line(dx1, dy1, dx2, dy2, fill="#38bdf8", width=2)

        # Action label, offset so it never sits under the pointer.
        if self.last_label and age < 2.0:
            lx, ly = cx + r + 16, cy - 10
            if lx > self.sw - 320:
                lx = cx - r - 16 - 300
            if ly < 8:
                ly = cy + r + 12
            tid = c.create_text(lx, ly, text=self.last_label, anchor="nw",
                                fill="#e5e7eb", font=self.label_font)
            box = c.bbox(tid)
            if box:
                rect = c.create_rectangle(box[0] - 6, box[1] - 3,
                                           box[2] + 6, box[3] + 3,
                                           fill="#111827", outline="#38bdf8")
                c.tag_lower(rect, tid)

        # Transient marks at each clicked position.
        colours = {"click": "#fbbf24", "drag_start": "#f472b6",
                   "drag_end": "#f472b6", "mouse_down": "#a78bfa",
                   "mouse_up": "#a78bfa"}
        for px, py, kind, expire in self.pings:
            frac = max(0.0, (expire - now) / 0.9)
            rr = int(18 + (1 - frac) * 26)
            colour = colours.get(kind, "#38bdf8")
            try:
                stipple = "" if frac > 0.4 else "gray50"
                c.create_oval(px - rr, py - rr, px + rr, py + rr,
                              outline=colour, width=2, stipple=stipple or None)
            except tk.TclError:
                pass

    def run(self):
        self._refresh_badge()
        print(f"[presence] overlay ready ({self.sw}x{self.sh}); "
              f"capture-exclusion={'on' if EXCLUDE_FROM_CAPTURE else 'off'}",
              file=sys.stderr, flush=True)
        core.emit_presence("overlay_ready")
        try:
            self.root.mainloop()
        finally:
            self.running = False


def main():
    global EXCLUDE_FROM_CAPTURE
    ap = argparse.ArgumentParser(description="WinControl presence overlay")
    ap.add_argument("--idle-ms", type=int, default=2200,
                    help="hide the overlay this long after the last action")
    ap.add_argument("--no-badge", action="store_true",
                    help="let the badge hide while idle (default: it stays up)")
    ap.add_argument("--capturable", action="store_true",
                    help="let screen-capture APIs see the overlay (debugging only; "
                         "normally it is excluded so agent screenshots stay clean)")
    args = ap.parse_args()
    if args.capturable:
        EXCLUDE_FROM_CAPTURE = False

    claim_single_instance()
    write_own_pid()
    Overlay(idle_ms=args.idle_ms, show_badge=not args.no_badge).run()


if __name__ == "__main__":
    main()
