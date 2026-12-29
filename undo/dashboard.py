"""A read-only page showing databases, backups and history."""

from datetime import datetime
from html import escape

from undo import databases, history
from undo.approval import STYLE
from undo.databases import folder


def _table(headings: list[str], rows: list[list]) -> str:
    if not rows:
        return "<p>Nothing yet.</p>"
    head = "".join(f"<th>{heading}</th>" for heading in headings)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(cell))}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><tr>{head}</tr>{body}</table>"


def page() -> str:
    known = [databases.load(name) for name in databases.names()]
    backups = sorted((folder() / "backups").glob("*/*.dump"), key=lambda file: file.stat().st_mtime, reverse=True)
    return f"""{STYLE}<h1>Undo</h1><h2>Databases</h2>{_table(
        ["Name", "Address", "Passphrase", "Allowed difference", "Warnings"],
        [[d.name, d.description, "Yes" if d.locked else "No", f"{d.tolerance_percent}%",
          ", ".join(rule["message"] for rule in d.warnings) or "None"] for d in known])}
<h2>Recent history</h2>{_table(
        ["Time", "Database", "ID", "Event", "Risk", "Reason"],
        [[line["time"][:19].replace("T", " "), line["database"], line["id"], line["event"],
          line.get("risk", ""), line.get("reason", "")] for line in history.recent()])}
<h2>Backups on this computer</h2>{_table(
        ["Made", "Database", "ID", "Size"],
        [[f"{datetime.fromtimestamp(file.stat().st_mtime):%Y-%m-%d %H:%M}", file.parent.name, file.stem,
          f"{file.stat().st_size / 1024:,.0f} KB"] for file in backups[:100]])}"""
