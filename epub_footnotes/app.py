"""The app: a small page in the browser, served only to this computer."""
import json
import secrets
import tempfile
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .book import EpubError
from .convert import (DEFAULT_FONT, HERE, MARGINS, NO_LATEX, NUMBERING, PAGE_SIZES, SPACING,
                      Options, convert, find_lualatex)

MAX_SIZE = 1 << 30


def choices(table):
    return [[key, value if isinstance(value, str) else value[0]] for key, value in table.items()]


class Handler(BaseHTTPRequestHandler):
    # Set by `make_server`. The secret keeps other websites from using the app.
    secret = folder = None
    one_at_a_time = threading.Lock()

    def log_message(self, *args):
        pass

    def reply(self, body, kind="application/json", status=200, headers=()):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def route(self):
        """The path after the secret, or None if the secret is wrong."""
        parts = urlsplit(self.path).path.strip("/").split("/")
        if not secrets.compare_digest(parts[0].encode(), self.secret.encode()):
            self.reply({"error": "Not found"}, status=404)
            return None
        return parts[1:]

    def do_GET(self):
        route = self.route()
        if route == []:
            settings = {
                "page": choices(PAGE_SIZES), "margins": choices(MARGINS),
                "spacing": choices(SPACING), "numbering": choices(NUMBERING),
                "font": DEFAULT_FONT, "problem": None if find_lualatex() else NO_LATEX,
            }
            page = (HERE / "app.html").read_text(encoding="utf-8")
            page = page.replace("/*SETTINGS*/", json.dumps(settings).replace("<", "\\u003c"))
            self.reply(page.encode(), "text/html; charset=utf-8")
        elif route and route[0] == "pdf" and len(route) == 3:
            path = self.folder / f"{int(route[1])}.pdf" if route[1].isdigit() else None
            if path and path.exists():
                name = quote(unquote(route[2]))
                self.reply(path.read_bytes(), "application/pdf",
                           headers=[("Content-Disposition", f"inline; filename*=UTF-8''{name}")])
            else:
                self.reply({"error": "Not found"}, status=404)
        elif route is not None:
            self.reply({"error": "Not found"}, status=404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if self.route() != ["convert"]:
            return
        if not 0 < length <= MAX_SIZE:
            return self.reply({"error": "The file is empty or too large."}, status=400)
        with self.one_at_a_time:
            number = len(list(self.folder.glob("*.epub")))
            source, target = self.folder / f"{number}.epub", self.folder / f"{number}.pdf"
            with open(source, "wb") as out:
                while length:
                    chunk = self.rfile.read(min(length, 1 << 20))
                    if not chunk:
                        return
                    out.write(chunk)
                    length -= len(chunk)
            try:
                asked = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
                result = convert(source, target, Options(
                    page=asked.get("page", "book"), font=asked.get("font", "").strip() or DEFAULT_FONT,
                    size=float(asked.get("size", 11)), margins=asked.get("margins", "normal"),
                    spacing=asked.get("spacing", "normal"),
                    numbering=asked.get("numbering", "original"),
                    justify=asked.get("justify") != "no", contents=asked.get("contents") != "no"))
                self.reply({"id": number, "pages": result.pages, "notes": result.notes,
                            "misplaced": result.misplaced, "warnings": result.warnings})
            except (EpubError, ValueError) as err:
                self.reply({"error": str(err)}, status=400)
            except Exception as err:
                traceback.print_exc()
                self.reply({"error": f"Something went wrong with this book: {err}"}, status=500)


def make_server(folder):
    handler = type("AppHandler", (Handler,), {
        "secret": secrets.token_urlsafe(16), "folder": Path(folder)})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    return server, f"http://127.0.0.1:{server.server_port}/{handler.secret}/"


def run():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        server, address = make_server(folder)
        print(f"The app is open in your browser at {address}\nPress Ctrl+C here to quit.")
        webbrowser.open(address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print()
