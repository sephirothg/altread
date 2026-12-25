"""Lightweight Mac Mini iMessage HTTP bridge (run on Mac Mini over Tailscale).

Zero external dependencies (Python 3.11+ stdlib). Bind it to your Mac Mini's
Tailscale IP (e.g. 100.x.x.x) so it is only reachable on your tailnet.

Usage on Mac Mini:
    IMESSAGE_API_TOKEN=secret python3 scripts/mac_mini_imessage_bridge.py --host 100.x.x.x --port 8787
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer

APPLESCRIPT = """
on run argv
    set targetHandle to item 1 of argv
    set msgText to item 2 of argv
    tell application "Messages"
        set targetService to 1st account whose service type = iMessage
        set targetBuddy to participant targetHandle of targetService
        send msgText to targetBuddy
    end tell
end run
""".strip()


def send_imessage_local(recipient: str, message: str) -> tuple[bool, str]:
    proc = subprocess.run(
        ["osascript", "-", recipient, message],
        input=APPLESCRIPT,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    if proc.returncode == 0:
        return True, "sent"
    return False, (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()


def make_handler(expected_token: str) -> type[BaseHTTPRequestHandler]:
    class BridgeHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: dict[str, object]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send_json(200, {"status": "ok"})
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/send":
                self._send_json(404, {"error": "not found"})
                return

            if expected_token:
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {expected_token}":
                    self._send_json(401, {"error": "unauthorized"})
                    return

            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                self._send_json(400, {"error": "invalid json"})
                return

            recipient = str(data.get("recipient", "")).strip()
            message = str(data.get("message", "")).strip()
            if not recipient or not message:
                self._send_json(400, {"error": "recipient and message are required"})
                return

            ok, detail = send_imessage_local(recipient, message)
            if ok:
                self._send_json(200, {"status": "sent", "recipient": recipient})
            else:
                self._send_json(500, {"status": "error", "detail": detail})

    return BridgeHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Mac Mini Tailscale iMessage HTTP Bridge")
    parser.add_argument("--host", default="127.0.0.1", help="Bind IP (use Mac Mini Tailscale IP)")
    parser.add_argument("--port", type=int, default=8787, help="Port to listen on")
    parser.add_argument(
        "--token",
        default=os.environ.get("IMESSAGE_API_TOKEN", ""),
        help="Optional Bearer token (or set IMESSAGE_API_TOKEN)",
    )
    args = parser.parse_args()

    server = HTTPServer((args.host, args.port), make_handler(args.token))
    print(f"Mac Mini iMessage bridge listening on http://{args.host}:{args.port}/send")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBridge stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
