#!/usr/bin/env python3
"""Trivial POST-echo upstream for the pay_mcp crypto smoke.

`obol sell mcp` proxies the buyer's tool arguments to an upstream via HTTP POST
and resells the response as a paid MCP tool. For the smoke we only need an
upstream that always returns 200 so the paid tool succeeds and settlement fires
— the payment path is upstream-agnostic. (The obol `quant` demo would be the
"real service" here, but it needs the local model, which is paused while the
k3d stack runs; this echo stands in and keeps the smoke deterministic.)

Run: python3 smoke_echo_upstream.py [port]   (default 8088, binds 127.0.0.1)
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class Echo(BaseHTTPRequestHandler):
    def _send(self, payload: bytes) -> None:
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("content-length", 0) or 0)
        raw = self.rfile.read(n) if n else b""
        self._send(json.dumps({
            "ok": True,
            "upstream": "smoke-echo",
            "received": raw.decode("utf-8", "replace")[:500],
        }).encode())

    def do_GET(self) -> None:  # noqa: N802
        self._send(b'{"ok":true,"upstream":"smoke-echo"}')

    def log_message(self, *args) -> None:  # silence access logs
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8088
    HTTPServer(("127.0.0.1", port), Echo).serve_forever()
