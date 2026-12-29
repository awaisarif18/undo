"""A record of every request and decision, one JSON line each."""

import json
import re
from datetime import datetime

from undo.databases import folder

QUOTED = re.compile(r"""\$(\w*)\$.*?\$\1\$ | e'(?:[^'\\]|\\.|'')*' | '(?:[^']|'')*'""", re.S | re.I | re.X)


def hide_text(sql: str) -> str:
    """Remove quoted text, which may hold customer data."""
    hidden = QUOTED.sub("***", sql)
    return "(hidden)" if "'" in hidden or "$$" in hidden else hidden


def record(event: str, database: str, request_id: str, **details) -> None:
    folder().mkdir(parents=True, exist_ok=True)
    line = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), "event": event,
            "database": database, "id": request_id, **details}
    with (folder() / "history.jsonl").open("a", encoding="utf-8") as file:
        file.write(json.dumps(line, ensure_ascii=False) + "\n")


def recent(limit: int = 100) -> list[dict]:
    """Newest first."""
    file = folder() / "history.jsonl"
    lines = file.read_text(encoding="utf-8").splitlines() if file.exists() else []
    return [json.loads(line) for line in reversed(lines[-limit:])]
