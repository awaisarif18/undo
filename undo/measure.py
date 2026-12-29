"""Run a change inside an open transaction and measure what it really did."""

from dataclasses import dataclass, field

import psycopg
from psycopg import sql

OURS = r"n.nspname !~ '^pg_' AND n.nspname NOT IN ('information_schema', 'undo_before')"

TABLES = f"""
SELECT format('%I.%I', n.nspname, c.relname), c.oid
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind = 'r' AND {OURS}"""

# Every object as (name, definition). Parts of a table are named "<kind> <table>.<part>".
OBJECTS = f"""
WITH n AS (SELECT oid, nspname FROM pg_namespace n WHERE {OURS}),
     c AS (SELECT c.*, format('%I.%I', n.nspname, c.relname) AS name FROM pg_class c JOIN n ON n.oid = c.relnamespace)
SELECT 'schema ' || quote_ident(nspname), '' FROM n
UNION ALL SELECT
    CASE relkind WHEN 'v' THEN 'view ' WHEN 'm' THEN 'materialized view ' WHEN 'S' THEN 'sequence ' ELSE 'table ' END || name,
    CASE WHEN relkind IN ('v', 'm') THEN pg_get_viewdef(oid) ELSE concat(relrowsecurity, relforcerowsecurity) END
    FROM c WHERE relkind IN ('r', 'p', 'f', 'v', 'm', 'S')
UNION ALL SELECT format('column %s.%I', c.name, attname),
    concat_ws(' ', format_type(atttypid, atttypmod), attnotnull, attidentity, attgenerated, pg_get_expr(adbin, adrelid))
    FROM c JOIN pg_attribute a ON attrelid = c.oid LEFT JOIN pg_attrdef ON adrelid = attrelid AND adnum = attnum
    WHERE relkind IN ('r', 'p', 'f') AND attnum > 0 AND NOT attisdropped
UNION ALL SELECT format('index %s.%I', c.name, i.relname), pg_get_indexdef(indexrelid)
    FROM c JOIN pg_index ON indrelid = c.oid JOIN pg_class i ON i.oid = indexrelid
UNION ALL SELECT format('constraint %s.%I', c.name, conname), pg_get_constraintdef(k.oid)
    FROM c JOIN pg_constraint k ON conrelid = c.oid
UNION ALL SELECT format('trigger %s.%I', c.name, tgname), concat(tgenabled, pg_get_triggerdef(t.oid))
    FROM c JOIN pg_trigger t ON tgrelid = c.oid WHERE NOT tgisinternal
UNION ALL SELECT format('policy %s.%I', c.name, polname),
    concat_ws(' ', polcmd, polpermissive, polroles, pg_get_expr(polqual, polrelid), pg_get_expr(polwithcheck, polrelid))
    FROM c JOIN pg_policy ON polrelid = c.oid
UNION ALL SELECT format('function %I.%I(%s)', nspname, proname, pg_get_function_identity_arguments(p.oid)),
    CASE WHEN prokind IN ('f', 'p') THEN pg_get_functiondef(p.oid) END
    FROM pg_proc p JOIN n ON n.oid = pronamespace
UNION ALL SELECT format('type %I.%I', nspname, typname),
    (SELECT string_agg(enumlabel, ',' ORDER BY enumsortorder) FROM pg_enum WHERE enumtypid = t.oid)
    FROM pg_type t JOIN n ON n.oid = typnamespace WHERE typtype IN ('e', 'd')"""

LINKS = """
SELECT DISTINCT format('%I.%I', cn.nspname, c.relname), format('%I.%I', pn.nspname, p.relname)
FROM pg_constraint k
JOIN pg_class c ON c.oid = conrelid JOIN pg_namespace cn ON cn.oid = c.relnamespace
JOIN pg_class p ON p.oid = confrelid JOIN pg_namespace pn ON pn.oid = p.relnamespace
WHERE contype = 'f' AND conrelid <> confrelid"""


@dataclass
class Effect:
    rows: dict[str, tuple[int, int, int]]  # table -> (inserted, updated, deleted)
    added: list[str]
    removed: list[str]
    changed: list[str]
    before: dict[str, int] = field(compare=False)  # table -> row count before the change


def run_and_measure(conn: psycopg.Connection, change: str) -> Effect:
    """The caller must open a REPEATABLE READ transaction, then commit or roll back."""
    before, old = _count(conn), dict(conn.execute(OBJECTS).fetchall())
    # Postgres refuses COMMIT, VACUUM and similar inside EXECUTE, so the change can't escape this transaction.
    block = sql.SQL("BEGIN EXECUTE {}; END").format(change).as_string(conn)
    conn.execute(sql.SQL("DO {}").format(block))
    conn.execute("SET CONSTRAINTS ALL IMMEDIATE")  # surface delayed failures now, not at commit
    after, new = _count(conn), dict(conn.execute(OBJECTS).fetchall())
    stats = {
        name: (inserted, updated)
        for name, inserted, updated in conn.execute(
            "SELECT format('%I.%I', schemaname, relname), n_tup_ins, n_tup_upd FROM pg_stat_xact_user_tables"
        )
    }
    rows = {}
    for table in sorted(before.keys() | after.keys()):
        had, has = before.get(table, 0), after.get(table, 0)
        inserted, updated = stats.get(table, (0, 0))
        effect = (inserted, updated, had + inserted - has)
        if any(effect):
            rows[table] = effect
    return Effect(
        rows=rows,
        added=sorted(new.keys() - old.keys()),
        removed=sorted(old.keys() - new.keys()),
        changed=sorted(k for k in old.keys() & new.keys() if old[k] != new[k]),
        before=before,
    )


def rehearse(copy: str, change: str) -> tuple[Effect, str]:
    """Run the change on a copy and return its effect and a readable report."""
    with psycopg.connect(copy, options="-c statement_timeout=60s") as conn:
        links = conn.execute(LINKS).fetchall()
        saved = dict(conn.execute(TABLES).fetchall())
        conn.execute("CREATE SCHEMA undo_before")
        for table, oid in saved.items():
            conn.execute(f'CREATE TABLE undo_before."{oid}" AS SELECT * FROM ONLY {table}')
        conn.commit()

        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        effect = run_and_measure(conn, change)
        report = _report(conn, effect, links, saved)
        conn.rollback()
    return effect, report


def summary(effect: Effect) -> str:
    lines = [
        f"  {table}: {inserted:,} added, {updated:,} updated, {deleted:,} deleted (had {effect.before.get(table, 0):,})"
        for table, (inserted, updated, deleted) in effect.rows.items()
    ]
    for verb in ("added", "removed", "changed"):
        names = getattr(effect, verb)
        whole = tuple(name.removeprefix("table ") + "." for name in names if name.startswith("table "))
        # A new or dropped table already implies its columns, indexes and so on.
        lines += [f"  {verb}: {name}" for name in names if not name.split(" ", 1)[1].startswith(whole)]
    return "\n".join(lines) or "  nothing"


def _count(conn) -> dict[str, int]:
    tables = conn.execute(TABLES).fetchall()
    return {name: conn.execute(f"SELECT count(*) FROM ONLY {name}").fetchone()[0] for name, _ in tables}


def _risk(effect: Effect) -> tuple[str, list[str]]:
    high = []
    if effect.removed:
        high.append("something is removed from the database structure")
    if sum(deleted > 0 for _, _, deleted in effect.rows.values()) > 1:
        high.append("rows are deleted from more than one table")
    for table, (_, updated, deleted) in effect.rows.items():
        had = effect.before.get(table, 0)
        if had and max(updated, deleted) * 2 >= had:
            high.append(f"at least half of {table} is affected")
    if high:
        return "HIGH", high
    if effect.changed or any(updated or deleted for _, updated, deleted in effect.rows.values()):
        return "MEDIUM", ["existing data or structure is changed"]
    if not effect.rows and not effect.added:
        return "MEDIUM", ["Undo couldn't see any effect, so review the SQL itself"]
    return "LOW", ["it only adds things"]


def _report(conn, effect: Effect, links, saved: dict[str, int]) -> str:
    risk, reasons = _risk(effect)
    lines = [f"RISK: {risk} ({'; '.join(reasons)})", "", "What happened on the copy:", summary(effect)]

    deleted = {table for table, (_, _, count) in effect.rows.items() if count}
    linked = [f"  {child} rows are linked to {parent}" for child, parent in links if {child, parent} <= deleted]
    if linked:
        lines += ["", "Linked deletes:", *linked]

    for name in effect.removed:
        for table, oid in saved.items():
            if name.startswith(f"column {table}.") and f"table {table}" not in effect.removed:
                column = name.removeprefix(f"column {table}.")
                lost = conn.execute(f'SELECT count({column}) FROM undo_before."{oid}"').fetchone()[0]
                lines += ["", f"Dropping {table}.{column} loses {lost:,} stored values."]

    for table, (_, updated, removed) in effect.rows.items():
        if table in saved and f"table {table}" not in effect.removed and (updated or removed):
            examples = _examples(conn, table, saved[table])
            if examples:
                lines += ["", f"Examples from {table} (text is hidden as ***):", *examples]
    return "\n".join(lines)


def _examples(conn, table: str, oid: int) -> list[str]:
    key = [row[0] for row in conn.execute(
        "SELECT attname FROM pg_index JOIN pg_attribute ON attrelid = indrelid AND attnum = ANY (indkey)"
        " WHERE indisprimary AND indrelid = %s", [oid])]
    if not key:
        return []
    match = sql.SQL(" AND ").join(sql.SQL("b.{0} = a.{0}").format(sql.Identifier(k)) for k in key)
    order = sql.SQL(", ").join(sql.SQL("b.{}").format(sql.Identifier(k)) for k in key)
    pairs = conn.execute(sql.SQL(
        'SELECT to_jsonb(b), to_jsonb(a) FROM undo_before.{} b LEFT JOIN ONLY {} a ON {}'
        " WHERE a.ctid IS NULL OR to_jsonb(b) <> to_jsonb(a) ORDER BY {} LIMIT 3"
    ).format(sql.Identifier(str(oid)), sql.SQL(table), match, order)).fetchall()

    lines = []
    for old, new in pairs:
        row = ", ".join(f"{k}={_hide(old[k])}" for k in key if k in old)
        if new is None:
            lines.append(f"  deleted {row}")
        else:
            changes = [f"{k}: {_hide(old.get(k))} -> {_hide(new.get(k))}" for k in old | new if old.get(k) != new.get(k)]
            lines.append(f"  updated {row}: {', '.join(changes)}")
    return lines


def _hide(value) -> str:
    return str(value) if value is None or isinstance(value, (bool, int, float)) else "***"
