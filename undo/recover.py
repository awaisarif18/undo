"""Find, compare and restore the backups Undo made."""

import re
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

import psycopg
from psycopg import sql

from undo.databases import Database, folder
from undo.measure import LINKS, TABLES, columns, primary_key, same_key
from undo.sandbox import UndoError, copy_of_backup

MAX_ROWS = 100_000


def backup_path(database: str, backup_id: str) -> Path:
    return folder() / "backups" / database / f"{backup_id}.dump"


def find_backup(database: str, backup_id: str) -> Path:
    # Only IDs, never paths: restoring runs whatever a backup file contains.
    path = backup_path(database, backup_id)
    if not re.fullmatch(r"[0-9a-f]{8}", backup_id) or not path.is_file():
        raise UndoError(f"There is no backup {backup_id} for {database}.")
    return path


@dataclass
class Difference:
    lost: dict[str, int] = field(default_factory=dict)  # rows in the backup that are missing live
    newer: dict[str, int] = field(default_factory=dict)  # rows live that aren't in the backup
    gone: dict[str, int] = field(default_factory=dict)  # tables in the backup that don't exist live, with their rows
    skipped: list[str] = field(default_factory=list)
    inserts: dict[str, str] = field(default_factory=dict)  # SQL that puts the lost rows back

    def gone_tables(self) -> list[str]:
        return [f"  {table}: the whole table is missing from the live database ({count:,} rows in this backup)" for table, count in self.gone.items()]

    def report(self) -> str:
        lines = self.gone_tables()
        lines += [f"  {table}: {count:,} rows added since this backup are not in it" for table, count in self.newer.items()]
        lines += [f"  {table}: {count:,} rows in this backup are missing from the live database" for table, count in self.lost.items()]
        lines += [f"  {table}: not compared, because it has no matching primary key" for table in self.skipped]
        return "\n".join(["Compared with the live database:", *lines] if lines else ["The same rows exist in both."])


def compare(database: Database, backup: Path, build_inserts: bool = False) -> Difference:
    """Compare which rows exist, by primary key. Edits to rows that exist in both are not detected."""
    found = Difference()
    with (
        copy_of_backup(database.read_url, backup) as copy,
        psycopg.connect(copy) as old,
        psycopg.connect(database.read_url, connect_timeout=10) as new,
    ):
        old_tables, new_tables = (dict(conn.execute(TABLES).fetchall()) for conn in (old, new))
        for table in sorted(old_tables.keys() - new_tables.keys()):
            found.gone[table] = old.execute(sql.SQL("SELECT count(*) FROM ONLY {}").format(sql.SQL(table))).fetchone()[0]
        for table in sorted(old_tables.keys() & new_tables.keys()):
            key = primary_key(old, table)
            if not key or key != primary_key(new, table):
                found.skipped.append(table)
                continue
            name, keys = sql.SQL(table), columns(key)
            old.execute(sql.SQL("CREATE TEMP TABLE live_keys AS SELECT {} FROM {} LIMIT 0").format(keys, name))
            with (
                new.cursor().copy(sql.SQL("COPY (SELECT {} FROM ONLY {}) TO STDOUT").format(keys, name)) as source,
                old.cursor().copy("COPY live_keys FROM STDIN") as target,
            ):
                for data in source:
                    target.write(data)
            same = same_key(key, "b", "k")
            missing = sql.SQL("FROM ONLY {} b WHERE NOT EXISTS (SELECT FROM live_keys k WHERE {})").format(name, same)
            lost = old.execute(sql.SQL("SELECT count(*) ") + missing).fetchone()[0]
            newer = old.execute(sql.SQL(
                "SELECT count(*) FROM live_keys k WHERE NOT EXISTS (SELECT FROM ONLY {} b WHERE {})").format(name, same)).fetchone()[0]
            if newer:
                found.newer[table] = newer
            if lost:
                found.lost[table] = lost
                if build_inserts:
                    if sum(found.lost.values()) > MAX_ROWS:
                        raise UndoError(f"More than {MAX_ROWS:,} rows are missing. Use recover instead.")
                    found.inserts[table] = _insert(old, new, table, missing)
            old.execute("DROP TABLE live_keys")
        parents = old.execute(LINKS).fetchall()
    found.inserts = _parents_first(found.inserts, parents)
    return found


def _insert(old, new, table: str, missing: sql.Composed) -> str:
    listed = "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped AND attgenerated = ''"
    there = {row[0] for row in new.execute(listed, [table])}
    shared = columns([row[0] for row in old.execute(listed, [table]) if row[0] in there])
    rows = old.execute(sql.SQL("SELECT json_agg(b)::text ") + missing).fetchone()[0]
    return sql.SQL(
        "INSERT INTO {0} ({1}) OVERRIDING SYSTEM VALUE SELECT {1} FROM json_populate_recordset(NULL::{0}, {2})"
    ).format(sql.SQL(table), shared, sql.Literal(rows)).as_string(old)


def _parents_first(inserts: dict[str, str], links: list[tuple[str, str]]) -> dict[str, str]:
    order = TopologicalSorter({table: [parent for child, parent in links if child == table] for table in inserts})
    try:
        return {table: inserts[table] for table in order.static_order() if table in inserts}
    except CycleError:
        raise UndoError("These tables link to each other in a circle, so rows can't be put back one table at a time.")
