"""Vercel serverless entry. Every /api/* request is rewritten here (see vercel.json) and handled by server.route()."""
import os
import sys
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import server  # noqa: E402  (importing runs no server; that's behind __main__)


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        code, body = server.api_response(self.path)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        if code == 200:  # short shared cache so many viewers don't each hit the upstream sources
            self.send_header("Cache-Control", "public, s-maxage=10, stale-while-revalidate=20")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass
