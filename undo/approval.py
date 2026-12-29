"""A local web page where the user, not the agent, approves a change."""

import secrets
import threading
import time
import webbrowser
from dataclasses import dataclass, field
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from undo.measure import Effect

EXPIRES_SECONDS = 3600

PAGE = """<!doctype html><meta charset="utf-8"><title>Undo: approve change</title>
<style>body{{font:16px system-ui;max-width:800px;margin:40px auto;padding:0 16px}}
pre{{background:#f3f3f3;color:#111;padding:12px;white-space:pre-wrap;overflow-wrap:anywhere}}
button{{font-size:16px;padding:10px 20px;margin-right:8px}}</style>
<h1>Approve this database change?</h1>
<p><b>Database:</b> {database}</p><p><b>Reason given by the AI:</b> {reason}</p>
<h2>Exact SQL</h2><pre>{sql}</pre><h2>Rehearsal result</h2><pre>{report}</pre>{action}"""
BUTTONS = """<form method="post"><button name="decision" value="approved">Approve</button>
<button name="decision" value="rejected">Reject</button></form>"""


@dataclass
class Rehearsal:
    database: str
    sql: str
    reason: str
    effect: Effect
    report: str
    backup: Path
    status: str = "waiting"  # waiting -> approved or rejected; approved -> used
    created: float = field(default_factory=time.monotonic)
    # Never return or log this: whoever knows it can approve the change.
    secret: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def move(self, old: str, new: str) -> bool:
        """Change status once, safely, if it is still `old` and hasn't expired."""
        with self.lock:
            if self.status != old or self.expired():
                return False
            self.status = new
            return True

    def expired(self) -> bool:
        return time.monotonic() - self.created > EXPIRES_SECONDS


_pages: dict[str, Rehearsal] = {}
_server: ThreadingHTTPServer | None = None
_start = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._show()

    def do_POST(self):
        body = self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 100)).decode()
        rehearsal = _pages.get(self.path[1:])
        if rehearsal and body in ("decision=approved", "decision=rejected"):
            rehearsal.move("waiting", body.removeprefix("decision="))
        self._show()

    def _show(self):
        rehearsal = _pages.get(self.path[1:])
        if not rehearsal:
            self.send_error(404)
            return
        if rehearsal.expired():
            action = "<h2>This request has expired.</h2>"
        elif rehearsal.status == "waiting":
            action = BUTTONS
        else:
            action = f"<h2>This change is {rehearsal.status}. You can return to the chat.</h2>"
        page = PAGE.format(action=action, **{
            name: escape(getattr(rehearsal, name)) for name in ("database", "reason", "sql", "report")
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, *args):
        pass  # request lines contain the secret


def ask_user(rehearsal: Rehearsal) -> None:
    """Open the approval page in the user's browser."""
    global _server
    with _start:
        if _server is None:
            _server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            threading.Thread(target=_server.serve_forever, daemon=True).start()
    _pages[rehearsal.secret] = rehearsal
    webbrowser.open(f"http://127.0.0.1:{_server.server_port}/{rehearsal.secret}")
