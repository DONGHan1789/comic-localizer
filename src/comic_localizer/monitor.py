from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import re
from urllib.parse import urlsplit
import webbrowser


def serve(job, progress, port, open_browser):
    dashboard = files(__package__).joinpath("dashboard.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            route = urlsplit(self.path).path
            if route == "/":
                self.reply("text/html; charset=utf-8", dashboard)
                return
            if route == "/progress.json":
                snapshot = progress.snapshot()
                snapshot["review_ready"] = (job / "review.html").is_file()
                self.reply("application/json; charset=utf-8", json.dumps(snapshot, ensure_ascii=False).encode())
                return
            if route == "/review.html" or re.fullmatch(r"/pages/p\d+\.png", route):
                path = (job / route.lstrip("/")).resolve()
                if path.is_relative_to(job.resolve()) and path.is_file():
                    content = "image/png" if route.endswith(".png") else "text/html; charset=utf-8"
                    self.reply(content, path.read_bytes())
                    return
            self.send_error(404)

        def reply(self, content_type, body):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(url, flush=True)
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
