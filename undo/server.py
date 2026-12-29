"""Undo's MCP server: rehearse a database change, then apply it once the user approves."""

import secrets
from datetime import datetime
from functools import partial
from pathlib import Path

import psycopg
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from undo import databases, history
from undo.approval import Request, open_page
from undo.databases import Database
from undo.measure import Effect, close_enough, rehearse, run_and_measure, summary
from undo.recover import backup_path, compare, find_backup
from undo.sandbox import UndoError, copy_of, restore_as_new
from undo.vault import lock_in_vault

mcp = MCPServer("Undo", instructions=(
    "Use Undo for every change to the user's Postgres databases. Rehearse first, explain the report"
    " in plain language, and call apply_change only if the user wants to go ahead."
    " If data was lost by mistake, use list_backups, then restore_lost_rows or recover."
))
requests: dict[str, Request] = {}


def _explain(error: Exception) -> str:
    # Postgres puts row values in the error's detail, so pass on only the main message.
    message = isinstance(error, psycopg.Error) and error.diag.message_primary
    return message or str(error)


def _load(name: str) -> Database:
    try:
        return databases.load(name)
    except UndoError as error:
        raise ToolError(str(error))


def _rehearse(database: Database, sql: str, reason: str, detail: str) -> str:
    request_id = secrets.token_hex(4)
    backup = backup_path(database.name, request_id)
    try:
        with copy_of(database.read_url, backup) as copy:
            effect, report = rehearse(copy, sql, database.warnings)
    except (UndoError, psycopg.Error) as error:
        backup.unlink(missing_ok=True)
        raise ToolError(f"The rehearsal failed and nothing was changed: {_explain(error)}")
    run = partial(_apply, database, sql, effect, backup)
    requests[request_id] = Request(request_id, database, reason, detail, report, run)
    history.record("rehearsed", database.name, request_id, reason=reason, sql=history.hide_text(detail),
                   risk=report.split("\n", 1)[0], rows=effect.rows)
    return f"Rehearsal ID: {request_id}\n{report}\n\nThe live database has not been changed."


def _apply(database: Database, sql: str, expected: Effect, backup: Path, login: str) -> tuple[str, str]:
    saved_in = f"Backup from before the change: {backup}"
    locked = lock_in_vault(backup, database.name)
    if locked:
        saved_in += f"\nLocked copy: {locked}"
    with psycopg.connect(login, connect_timeout=10, options="-c lock_timeout=5s -c statement_timeout=60s") as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtext('undo'))").fetchone()[0]:
            raise UndoError("another Undo change is running")
        effect = run_and_measure(conn, sql)
        if not close_enough(expected, effect, database.tolerance_percent):
            conn.rollback()
            return "cancelled", (
                "CANCELLED. The live result didn't match the rehearsal, so nothing was changed.\n"
                f"Expected:\n{summary(expected)}\nGot:\n{summary(effect)}\nRehearse again."
            )
        try:
            conn.commit()
        except psycopg.OperationalError:
            return "unknown", f"UNKNOWN. The connection failed while saving. Check the database. {saved_in}"
    return "saved", f"SAVED. The live result matched the rehearsal.\n{summary(effect)}\n{saved_in}"


@mcp.tool()
def rehearse_change(sql: str, reason: str, database: str = "") -> str:
    """Run SQL on a temporary copy of the database and report what it would really do.

    The live database is not changed. `reason` is shown to the user when they are asked to approve.
    `database` is needed only if several are set up.
    """
    return _rehearse(_load(database), sql, reason, detail=sql)


@mcp.tool()
def apply_change(request_id: str) -> str:
    """Carry out a rehearsed change or a prepared recovery, using its ID.

    The first call opens an approval page in the user's browser. Call again after they approve.
    """
    request = requests.get(request_id)
    if not request:
        raise ToolError("Unknown ID. Rehearse the change first.")
    if request.expired():
        request.login = ""
        raise ToolError("This request has expired. Rehearse the change again.")
    if request.status == "waiting":
        open_page(request.secret, request)
        return "Waiting for approval. The page is open in the user's browser. Ask them to decide there."
    if not request.move("approved", "used"):
        raise ToolError(f"This can't be applied: it is already {request.status}.")

    login, request.login = request.login, ""
    try:
        event, message = request.run(login)
    except (UndoError, OSError, psycopg.Error) as error:
        event, message = "failed", f"FAILED. Nothing was changed: {_explain(error)}"
    history.record(event, request.database.name, request.id)
    if event in ("failed", "unknown"):
        raise ToolError(message)
    return message


@mcp.tool()
def list_backups(database: str = "") -> str:
    """List the backups on this computer, newest first. Every successful rehearsal makes one."""
    name = _load(database).name
    files = sorted(backup_path(name, "x").parent.glob("*.dump"), key=lambda file: file.stat().st_mtime, reverse=True)
    lines = [f"{file.stem}  {datetime.fromtimestamp(file.stat().st_mtime):%Y-%m-%d %H:%M}  {file.stat().st_size / 1024:,.0f} KB"
             for file in files]
    return "\n".join(lines) or f"There are no backups for {name} on this computer."


@mcp.tool()
def recover(backup_id: str, reason: str, database: str = "") -> str:
    """Prepare to restore a whole backup into a new database next to the live one, which is not changed.

    Reports what the backup lacks. Then call apply_change with the returned ID.
    """
    chosen = _load(database)
    request_id = secrets.token_hex(4)
    new_name = f"{chosen.description.split(' on ')[0][:40]}_recovered_{request_id}"
    try:
        backup = find_backup(chosen.name, backup_id)
        report = compare(chosen, backup).report()
    except (UndoError, psycopg.Error) as error:
        raise ToolError(f"The backup could not be checked: {_explain(error)}")

    def run(login: str) -> tuple[str, str]:
        restore_as_new(login, backup, new_name)
        return "recovered", f"RECOVERED into the new database {new_name}. The live database was not changed."

    detail = f"Restore backup {backup_id} into a new database named {new_name}.\nThe live database is not changed."
    requests[request_id] = Request(request_id, chosen, reason, detail, report, run)
    history.record("recovery prepared", chosen.name, request_id, reason=reason, backup=backup_id)
    return f"Recovery ID: {request_id}\n{detail}\n{report}"


@mcp.tool()
def restore_lost_rows(backup_id: str, reason: str, database: str = "") -> str:
    """Rehearse putting back rows that are in a backup but missing from the live database.

    Newer data is kept. Rows that still exist are left as they are, even if they were edited.
    A table that no longer exists can't be filled. Use recover for that.
    Then call apply_change with the returned ID.
    """
    chosen = _load(database)
    try:
        found = compare(chosen, find_backup(chosen.name, backup_id), build_inserts=True)
    except (UndoError, psycopg.Error) as error:
        raise ToolError(f"The backup could not be compared: {_explain(error)}")
    note = ""  # for the agent and for the approval page
    if found.gone:
        note = "\n".join(["\n\nThis can't bring back whole tables:", *found.gone_tables(),
                          "Use recover to restore the whole backup into a new database."])
    if not found.inserts:
        raise ToolError(note.strip() or f"No rows are missing. {found.report()}")
    detail = f"Put back rows from backup {backup_id} that are missing from the live database:\n" + "\n".join(
        f"  {table}: {found.lost[table]:,} rows" for table in found.inserts)
    return _rehearse(chosen, ";\n".join(found.inserts.values()), reason, detail + note) + note


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
