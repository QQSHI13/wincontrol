#!/usr/bin/env python3
"""
WinControl HTTP server - legacy transport for the desktop control API.

The MCP server (mcp_server.py) is the primary interface; this HTTP API is kept
for existing callers and for anything that can only speak HTTP. All logic lives
in wincontrol_core.py, so both transports behave identically (including the
DPI-awareness fix and the panic-lock gate).

Endpoints (v2-compatible):
  GET  /ping                  health check
  GET  /info                  screen geometry, monitors, DPI, lock state
  POST /capture               {quality?, monitor?} -> writes screenshot.jpg
  POST /move                  {x, y, monitor?}
  POST /click                 {x, y, button?, clicks?, modifiers?, monitor?}
  POST /drag                  {x1, y1, x2, y2, button?, duration_ms?, monitor?}
  POST /scroll                {x?, y?, direction?, amount?, monitor?}
  POST /enter                 {keys: [...]}   legacy mixed text/keys handler
  POST /type                  {text, interval_ms?}
  POST /key                   {keys, repeat?}
  POST /windows               {visible_only?} -> list top-level windows
  POST /focus                 {target}
  POST /lock                  {reason?} / POST /unlock  -> panic lock
"""
from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import wincontrol_core as core

ACTION_PORT = 8767
MAX_BODY = 10 * 1024 * 1024


class ActionHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, data, status=200):
        try:
            payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(payload)
        except Exception as e:
            print(f"[WinControl] response error: {e}", file=sys.stderr)

    def _send_error(self, message, status=400):
        self._send_json({"ok": False, "error": message}, status)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            return None, "invalid Content-Length"
        if length > MAX_BODY:
            return None, "request body too large"
        if length <= 0:
            return {}, None
        try:
            raw = self.rfile.read(length).decode("utf-8")
            return (json.loads(raw) if raw.strip() else {}), None
        except json.JSONDecodeError as e:
            return None, f"invalid JSON: {e}"
        except Exception as e:
            return None, f"failed to read body: {e}"

    def do_POST(self):
        path = urlparse(self.path).path
        data, error = self._read_body()
        if error:
            self._send_error(error, 400)
            return

        try:
            result = self._dispatch(path, data)
        except KeyError as e:
            self._send_error(f"missing parameter: {e}", 400)
            return
        except Exception as e:
            self._send_error(f"server error: {e}", 500)
            return

        if result is None:
            self._send_error(f"unknown endpoint: {path}", 404)
            return
        self._send_json(result)

    def _dispatch(self, path, d):
        mon = int(d.get("monitor", 1))

        if path == "/capture":
            res = core.capture_to_file(quality=d.get("quality"), monitor=mon)
            print(f"[WinControl] capture -> {res.get('ok')}", file=sys.stderr)
            return res

        if path == "/move":
            return core.handle_move(d["x"], d["y"], monitor=mon)

        if path == "/click":
            return core.handle_click(
                d["x"], d["y"],
                button=d.get("button", "left"),
                clicks=int(d.get("clicks", 1)),
                monitor=mon,
                modifiers=d.get("modifiers"),
            )

        if path == "/drag":
            return core.handle_drag(
                d["x1"], d["y1"], d["x2"], d["y2"],
                button=d.get("button", "left"),
                duration_ms=int(d.get("duration_ms", 400)),
                monitor=mon,
            )

        if path == "/scroll":
            return core.handle_scroll(
                d.get("x"), d.get("y"),
                direction=d.get("direction", "down"),
                amount=int(d.get("amount", 3)),
                monitor=mon,
            )

        if path == "/enter":
            return core.handle_enter(d.get("keys", []))

        if path == "/type":
            return core.handle_type(d.get("text", ""),
                                    interval_ms=int(d.get("interval_ms", 0)))

        if path == "/key":
            return core.handle_press(d.get("keys", ""),
                                     repeat=int(d.get("repeat", 1)))

        if path == "/windows":
            return core.list_windows(visible_only=bool(d.get("visible_only", True)))

        if path == "/focus":
            return core.focus_window(d.get("target", ""))

        if path == "/notify":
            return core.notify(d.get("title", "WinControl"), d.get("message", ""))

        if path == "/lock":
            return core.set_input_lock(True, d.get("reason", "http request"))

        if path == "/unlock":
            return core.set_input_lock(False)

        return None

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/ping":
            self._send_json({"ok": True, "transport": "http",
                             "version": "3.0.0",
                             "input_locked": core.input_locked()})
        elif path == "/info":
            self._send_json(core.screen_info())
        else:
            self._send_json({
                "ok": True,
                "transport": "http",
                "endpoints": [
                    "GET  /ping                      health check",
                    "GET  /info                      screen + lock info",
                    "POST /capture                   {quality?, monitor?} -> screenshot.jpg",
                    "POST /move                      {x, y, monitor?}",
                    "POST /click                     {x, y, button?, clicks?, modifiers?, monitor?}",
                    "POST /drag                      {x1,y1,x2,y2, button?, duration_ms?, monitor?}",
                    "POST /scroll                    {x?, y?, direction?, amount?, monitor?}",
                    "POST /enter                     {keys: []} legacy mixed handler",
                    "POST /type                      {text, interval_ms?}",
                    "POST /key                       {keys, repeat?}",
                    "POST /windows                   {visible_only?}",
                    "POST /focus                     {target}",
                    "POST /notify                    {title, message}",
                    "POST /lock | /unlock            panic lock toggle",
                    "",
                    "The MCP transport (mcp_server.py) exposes the fuller tool set.",
                ],
            })

    def log_message(self, fmt, *args):
        print(f"[WinControl] {self.log_date_time_string()} {fmt % args}",
              file=sys.stderr)


def main():
    info = core.screen_info()
    prim = info["primary"]
    print(f"[WinControl] HTTP API on http://localhost:{ACTION_PORT}")
    print(f"[WinControl] screen {prim['width']}x{prim['height']} "
          f"dpi_scale={info['dpi_scale']}")
    print(f"[WinControl] screenshot -> {core.SCREENSHOT_PATH}")
    print(f"[WinControl] input_locked={info['input_locked']}")
    try:
        server = ThreadingHTTPServer(("localhost", ACTION_PORT), ActionHandler)
    except OSError as e:
        if "Address already in use" in str(e):
            print(f"[WinControl] port {ACTION_PORT} already in use - "
                  f"another instance is running")
        else:
            print(f"[WinControl] server error: {e}")
        return 1
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[WinControl] shutting down")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
