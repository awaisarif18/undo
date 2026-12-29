"""The undo-mcp command. With no arguments it runs the MCP server."""

import argparse
import secrets
import sys
import time
from getpass import getpass
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from undo import databases, history
from undo.sandbox import UndoError, restore_as_new

CAN_WRITE = """SELECT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) OR EXISTS (
    SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = relnamespace
    WHERE relkind IN ('r', 'p') AND nspname !~ '^pg_' AND nspname <> 'information_schema'
    AND has_table_privilege(c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE'))"""


def create_reader(write_url: str, name: str) -> str:
    """Create or reset a read-only login and return its address."""
    role, password = f"undo_read_{name}", secrets.token_urlsafe(24)
    with psycopg.connect(write_url, connect_timeout=10) as conn:
        exists = conn.execute("SELECT FROM pg_roles WHERE rolname = %s", [role]).fetchone() is not None
        is_super = conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]
        # Send a hash, so the password never appears in the server's logs.
        hashed = conn.pgconn.encrypt_password(password.encode(), role.encode(), b"scram-sha-256").decode()
        who = sql.Identifier(role)
        conn.execute(sql.SQL("{} ROLE {} LOGIN {} PASSWORD {}").format(
            sql.SQL("ALTER" if exists else "CREATE"), who, sql.SQL("BYPASSRLS" if is_super else ""), sql.Literal(hashed)))
        conn.execute(sql.SQL("GRANT pg_read_all_data TO {}").format(who))
        conn.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(who))
    return make_conninfo(write_url, user=role, password=password)


def add(name: str) -> None:
    print("Typing is hidden. Paste the address and press Enter.")
    write_url = getpass("Database address (postgresql://user:password@host:5432/database): ").strip()
    with psycopg.connect(write_url, connect_timeout=10):
        pass
    read_url = ""
    print(f"\nUndo can create a read-only login, undo_read_{name}, for rehearsals and backups. It can read all data"
          " on this database server but change nothing.")
    if input("Create it? [y/N] ").strip().lower() == "y":
        try:
            read_url = create_reader(write_url, name)
        except psycopg.Error as error:
            print(f"This server didn't allow it: {error.diag.message_primary or error}")
    if not read_url:
        read_url = getpass("Address of a read-only login: ").strip()
    with psycopg.connect(read_url, connect_timeout=10) as conn:
        if conn.execute(CAN_WRITE).fetchone()[0]:
            print("WARNING: that login can change data. Use a read-only one if you can.")
    passphrase = getpass("\nChoose a passphrase (12+ characters). It can't be recovered if you forget it: ")
    if getpass("Type it again: ") != passphrase:
        raise UndoError("The passphrases don't match.")
    databases.save(name, write_url, read_url, passphrase)
    print(f"{name} is ready. Restart your AI app.")


def recover_file(file: Path, name: str) -> None:
    if not file.is_file():
        raise UndoError(f"There is no file {file}.")
    database = databases.load(name)
    print("Only restore backups you made: restoring runs whatever the file contains.")
    login = database.unlock(getpass(f"Passphrase for {database.name}: ") if database.locked else "")
    request_id = secrets.token_hex(4)
    new_name = f"{conninfo_to_dict(login).get('dbname', 'database')[:40]}_recovered_{request_id}"
    restore_as_new(login, file, new_name)
    history.record("recovered", database.name, request_id, reason="Recovered from a file by the user")
    print(f"Restored into the new database {new_name}. The live database was not changed.")


def show_dashboard() -> None:
    from undo.approval import open_page
    from undo.dashboard import page

    open_page(secrets.token_urlsafe(32), page)
    print("The dashboard is open in your browser. Press Ctrl+C to close it.")
    while True:
        time.sleep(3600)


def main() -> None:
    parser = argparse.ArgumentParser(prog="undo-mcp", description="With no command, runs the MCP server.")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("add", help="set up a database").add_argument("name")
    commands.add_parser("remove", help="forget a database's logins").add_argument("name")
    commands.add_parser("backup", help="back up every database to the AWS vault")
    commands.add_parser("dashboard", help="show databases, backups and history")
    restore = commands.add_parser("recover", help="restore a backup file into a new database")
    restore.add_argument("file", type=Path)
    restore.add_argument("--database", default="")
    options = parser.parse_args()
    try:
        if options.command == "add":
            add(options.name)
        elif options.command == "remove":
            databases.remove(options.name)
            print(f"Removed {options.name}. If Undo created the login undo_read_{options.name}, drop it on the server too.")
        elif options.command == "backup":
            from undo.backup import main as backup
            backup()
        elif options.command == "dashboard":
            show_dashboard()
        elif options.command == "recover":
            recover_file(options.file, options.database)
        else:
            from undo.server import main as serve
            serve()
    except (UndoError, psycopg.Error) as error:
        sys.exit(f"Error: {error}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
