"""Loopback-only workbench. The CLI and HTTP share one pipeline."""
import json
import re
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .flow import InvoiceFlow, log
from .ingest import MAX_BYTES

ASSETS = Path(__file__).with_name("static")
SAMPLES = Path("data/invoices")
EXTENSIONS = {".pdf", ".txt", ".json", ".csv", ".xml"}


def make_server(db_path, port=0):
    flow = InvoiceFlow(db_path)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.info(json.dumps({"agent": "web", "event": "request", "line": fmt % args}))

        def allowed(self):
            return self.headers.get("Host") in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}

        def send_bytes(self, status, mime, body):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def json(self, value, status=200):
            self.send_bytes(status, "application/json; charset=utf-8", json.dumps(value).encode())

        def do_GET(self):
            if not self.allowed():
                return self.json({"error": "Invalid local host."}, 403)
            path = urlparse(self.path).path
            mapping = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
                       "/app.js": ("app.js", "application/javascript")}
            if path in mapping:
                name, mime = mapping[path]
                return self.send_bytes(200, mime + "; charset=utf-8", (ASSETS / name).read_bytes())
            if path == "/api/history":
                return self.json(flow.history())
            if path == "/api/samples":
                return self.json(sorted(p.name for p in SAMPLES.iterdir() if p.is_file() and p.suffix in EXTENSIONS)
                                 if SAMPLES.is_dir() else [])
            return self.json({"error": "Not found."}, 404)

        def do_POST(self):
            parsed = urlparse(self.path)
            if parsed.path not in {"/api/run", "/api/sample"}:
                return self.json({"error": "Not found."}, 404)
            if not self.allowed() or self.headers.get("Origin") != f"http://{self.headers.get('Host')}":
                return self.json({"error": "Only the local console can run invoices."}, 403)
            name = parse_qs(parsed.query).get("name", [""])[0]
            suffix = Path(name).suffix.lower()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,119}", name) or suffix not in EXTENSIONS:
                return self.json({"error": "Choose a supported invoice file with a simple name."}, 400)
            if parsed.path == "/api/sample":
                sample = SAMPLES / name
                if not sample.is_file() or sample.is_symlink():
                    return self.json({"error": "Fixture not found."}, 404)
                return self.json(flow.run(sample))
            if self.headers.get("Content-Type") != "application/octet-stream":
                return self.json({"error": "Invalid upload content type."}, 415)
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                size = 0
            if not 0 < size <= MAX_BYTES:
                return self.json({"error": "Upload must be 1 byte–5 MB."}, 413)
            with tempfile.TemporaryDirectory() as dir_name:
                target = Path(dir_name) / name
                self.connection.settimeout(10)
                content = self.rfile.read(size)
                if len(content) != size:
                    return self.json({"error": "Upload was interrupted."}, 400)
                target.write_bytes(content)
                return self.json(flow.run(target))

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(db_path, port):
    with make_server(db_path, port) as httpd:
        print(f"Local simulation: http://127.0.0.1:{httpd.server_port}", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
