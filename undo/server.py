"""Undo's MCP server: rehearse a database change, then apply it once the user approves."""

import os
import secrets
from pathlib import Path

import psycopg
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from undo.approval import Rehearsal, ask_user
from undo.measure import rehearse, run_and_measure, summary
from undo.sandbox import UndoError, copy_of
from undo.vault import lock_in_vault

BACKUPS = Path.home() / ".undo" / "backups"

mcp = MCPServer("Undo", instructions=(
    "Use Undo for every change to the user's Postgres database. Rehearse first, explain the report"
    " in plain language, and call apply_change only if the user wants to go ahead."
))
rehearsals: dict[str, Rehearsal] = {}


def _live() -> str:
    url = os.environ.get("UNDO_DATABASE_URL")
    if not url:
        raise ToolError("UNDO_DATABASE_URL is not set.")
    return url


def _explain(error: Exception) -> str:
    # Postgres puts row values in the error's detail, so pass on only the main message.
    message = isinstance(error, psycopg.Error) and error.diag.message_primary
    return message or str(error)


@mcp.tool()
def rehearse_change(sql: str, reason: str) -> str:
    """Run SQL on a temporary copy of the database and report what it would really do.

    The live database is not changed. `reason` is shown to the user when they are asked to approve.
    """
    live, rehearsal_id = _live(), secrets.token_hex(4)
    backup = BACKUPS / f"{rehearsal_id}.dump"
    try:
        with copy_of(live, backup) as copy:
            effect, report = rehearse(copy, sql)
    except (UndoError, psycopg.Error) as error:
        backup.unlink(missing_ok=True)
        raise ToolError(f"The rehearsal failed and nothing was changed: {_explain(error)}")
    info = psycopg.conninfo.conninfo_to_dict(live)
    database = f"{info.get('dbname', '')} on {info.get('host', '')}"
    rehearsals[rehearsal_id] = Rehearsal(database, sql, reason, effect, report, backup)
    return f"Rehearsal ID: {rehearsal_id}\n{report}\n\nThe live database has not been changed."


@mcp.tool()
def apply_change(rehearsal_id: str) -> str:
    """Apply a rehearsed change to the live database.

    The first call opens an approval page in the user's browser. Call again after they approve.
    """
    rehearsal = rehearsals.get(rehearsal_id)
    if not rehearsal:
        raise ToolError("Unknown rehearsal ID. Rehearse the change first.")
    if rehearsal.expired():
        raise ToolError("This rehearsal has expired. Rehearse the change again.")
    if rehearsal.status == "waiting":
        ask_user(rehearsal)
        return "Waiting for approval. The page is open in the user's browser. Ask them to decide there."
    if not rehearsal.move("approved", "used"):
        raise ToolError(f"This change can't be applied: it is already {rehearsal.status}.")

    backup = f"Backup from before the change: {rehearsal.backup}"
    committing = False
    try:
        locked = lock_in_vault(rehearsal.backup)
        if locked:
            backup += f"\nLocked copy: {locked}"
        with psycopg.connect(
            _live(), connect_timeout=10, options="-c lock_timeout=5s -c statement_timeout=60s"
        ) as conn:
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtext('undo'))").fetchone()[0]:
                raise UndoError("another Undo change is running")
            effect = run_and_measure(conn, rehearsal.sql)
            if effect != rehearsal.effect:
                conn.rollback()
                return (
                    "CANCELLED. The live result didn't match the rehearsal, so nothing was changed.\n"
                    f"Expected:\n{summary(rehearsal.effect)}\nGot:\n{summary(effect)}\nRehearse again."
                )
            committing = True
            conn.commit()
    except (UndoError, OSError, psycopg.Error) as error:
        if committing and isinstance(error, psycopg.OperationalError):
            raise ToolError(f"UNKNOWN. The connection failed while saving. Check the database. {backup}")
        raise ToolError(f"FAILED. Nothing was changed: {_explain(error)}")
    return f"SAVED. The live result matched the rehearsal exactly.\n{summary(effect)}\n{backup}"


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
