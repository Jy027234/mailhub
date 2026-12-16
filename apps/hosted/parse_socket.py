"""Run the desktop document worker unchanged in a networkless container."""

import os
import socketserver
import subprocess
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import BoundedSemaphore

LIMIT = 25 * 1024**2
SLOTS = BoundedSemaphore(2)
SOCKET = Path("/run/parser/worker.sock")
WORKER = Path(__file__).with_name("parsecore_worker.py")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        suffix = self.path.removeprefix("/parse/")
        if suffix not in (
            ".pdf",
            ".png",
            ".jpg",
            ".jpeg",
            ".gif",
            ".docx",
            ".xls",
            ".xlsx",
            ".xlsm",
        ):
            self.send_error(400)
            return
        size = self.headers.get("Content-Length", "")
        if not size.isdigit() or not 0 < int(size) <= LIMIT:
            self.send_error(413)
            return
        if not SLOTS.acquire(blocking=False):
            self.send_error(429)
            return
        try:
            self.connection.settimeout(10)
            data = self.rfile.read(int(size))
            if len(data) != int(size):
                self.send_error(400)
                return
            try:
                output = subprocess.run(
                    [sys.executable, "-I", "-B", str(WORKER), suffix],
                    input=data,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env={
                        "HOME": "/tmp",
                        "LANG": "C.UTF-8",
                        "OMP_NUM_THREADS": "2",
                        "OPENBLAS_NUM_THREADS": "1",
                    },
                    cwd="/tmp",
                    timeout=90,
                    check=True,
                ).stdout
            except (subprocess.SubprocessError, OSError):
                self.send_error(503)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(output)))
            self.end_headers()
            self.wfile.write(output)
        finally:
            SLOTS.release()


if __name__ == "__main__":
    os.umask(0o077)
    if SOCKET.is_socket():
        SOCKET.unlink()
    with socketserver.ThreadingUnixStreamServer(str(SOCKET), Handler) as server:
        server.serve_forever()
