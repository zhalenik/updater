"""No shared storage or credentials. Runs only on the private parser network."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .limits import MAX_BYTES, MAX_OUTPUT

slot = threading.BoundedSemaphore(1)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(25)

    def send(self, status, data=b""):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.send(200 if self.path == "/health/" else 404)

    def do_POST(self):
        length = self.headers.get("Content-Length", "")
        if self.path not in ("/xls", "/xlsx", "/pdf") or not length.isdecimal() or len(length) > 9:
            self.send(400)
            return
        if not 0 < int(length) <= MAX_BYTES:
            self.send(413)
            return
        if not slot.acquire(timeout=6):
            self.send(503)
            return
        try:
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                self.send(400)
                return
            try:
                child = subprocess.run(
                    [sys.executable, "-B", "-m", "catalog.decode", self.path[1:]],
                    input=raw,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=23,
                    check=True,
                    env={"PATH": os.defpath, "LANG": "C.UTF-8"},
                )
                if len(child.stdout) > MAX_OUTPUT:
                    raise ValueError()
                self.send(200, child.stdout)
            except (subprocess.SubprocessError, ValueError):
                self.send(
                    200,
                    json.dumps(
                        {"error": "Превышен лимит обработки. Упростите книгу или разделите её на части."}
                    ).encode(),
                )
        finally:
            slot.release()


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8081), Handler).serve_forever()
