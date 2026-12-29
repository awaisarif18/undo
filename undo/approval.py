"""A local web page where the user, not the agent, approves a change."""

import secrets
import threading
import time
import webbrowser
from dataclasses import dataclass, field
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs

from undo import history
from undo.databases import Database
from undo.sandbox import UndoError

EXPIRES_SECONDS = 3600

STYLE = """<!doctype html><meta charset="utf-8"><title>Undo</title>
<style>body{font:16px system-ui;max-width:900px;margin:40px auto;padding:0 16px}
pre{background:#f3f3f3;color:#111;padding:12px;white-space:pre-wrap;overflow-wrap:anywhere}
button,input{font-size:16px;padding:10px;margin-right:8px}
td,th{text-align:left;vertical-align:top;padding:6px 12px 6px 0;border-bottom:1px solid #ccc}</style>"""
PASSPHRASE = """<p><label>Passphrase for {database}<br>
<input type="password" name="passphrase" size="40" autofocus autocomplete="off"></label></p>"""
BUTTONS = """<form method="post">{passphrase}<button name="decision" value="approved">Approve</button>
<button name="decision" value="rejected">Reject</button></form>"""


@dataclass
class Request:
    """Something that would change the live server, waiting for the user."""

    id: str
    database: Database
    reason: str
    detail: str  # the exact SQL, or a description of what Undo will do
    report: str
    run: Callable[[str], tuple[str, str]]  # takes the unlocked login, returns (event, message)
    status: str = "waiting"  # waiting -> approved or rejected; approved -> used
    login: str = field(default="", repr=False)
    created: float = field(default_factory=time.monotonic)
    # Never return or log this: whoever knows it can open the approval page.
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


    def decide(self, decision: str, passphrase: str) -> str:
        """Handle a click on the approval page. Returns a problem to show, if any."""
        if self.status != "waiting" or decision not in ("approved", "rejected"):
            return ""
        if decision == "approved":
            try:
                self.login = self.database.unlock(passphrase)
            except UndoError as error:
                return str(error)
        if self.move("waiting", decision):
            history.record(decision, self.database.name, self.id)
        return ""

    def page(self, problem: str = "") -> str:
        name = escape(self.database.name)
        if self.expired():
            action = "<h2>This request has expired.</h2>"
        elif self.status == "waiting":
            passphrase = PASSPHRASE.format(database=name) if self.database.locked else ""
            action = f"<h2>{escape(problem)}</h2>" + BUTTONS.format(passphrase=passphrase)
        else:
            action = f"<h2>This request is {self.status}. You can return to the chat.</h2>"
        return f"""{STYLE}<h1>Approve this database change?</h1>
<p><b>Database:</b> {name} ({escape(self.database.description)})</p>
<p><b>Reason given by the AI:</b> {escape(self.reason)}</p>
<p><b>Allowed difference from the rehearsal:</b> {self.database.tolerance_percent}%</p>
<h2>What will run</h2><pre>{escape(self.detail)}</pre>
<h2>Rehearsal result</h2><pre>{escape(self.report)}</pre>{action}"""


_pages: dict[str, Request | Callable[[], str]] = {}  # secret -> a request, or a function that returns a page
_server: ThreadingHTTPServer | None = None
_start = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._show()

    def do_POST(self):
        length = min(int(self.headers.get("Content-Length", 0)), 4096)
        form = parse_qs(self.rfile.read(length).decode())
        request = _pages.get(self.path[1:])
        problem = ""
        if isinstance(request, Request):
            problem = request.decide(form.get("decision", [""])[0], form.get("passphrase", [""])[0])
        self._show(problem)

    def _show(self, problem: str = ""):
        found = _pages.get(self.path[1:])
        if not found:
            self.send_error(404)
            return
        page = (found.page(problem) if isinstance(found, Request) else found()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, *args):
        pass  # request lines contain the secret


def open_page(secret: str, content: Request | Callable[[], str]) -> None:
    """Show a page in the user's browser, at an address only they are given."""
    global _server
    with _start:
        if _server is None:
            _server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            threading.Thread(target=_server.serve_forever, daemon=True).start()
    _pages[secret] = content
    webbrowser.open(f"http://127.0.0.1:{_server.server_port}/{secret}")
