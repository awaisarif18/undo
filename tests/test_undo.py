"""End-to-end tests against disposable Postgres containers. Docker must be running."""

import re
from datetime import datetime, timedelta, timezone
import urllib.parse
import urllib.request
from pathlib import Path

import anyio
import psycopg
import pytest
from mcp import Client
from psycopg.conninfo import make_conninfo

from undo import approval, server, vault
from undo.sandbox import docker, temporary_postgres

SHOP = (Path(__file__).parent.parent / "demo" / "shop.sql").read_text()
FINGERPRINT = """SELECT (SELECT md5(string_agg(u::text, '' ORDER BY id)) FROM users u),
    (SELECT md5(string_agg(p::text, '' ORDER BY id)) FROM products p),
    (SELECT count(*) FROM orders), (SELECT count(*) FROM payments)"""


@pytest.fixture(scope="session")
def postgres():
    with temporary_postgres(17) as (name, admin):
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute("CREATE DATABASE shop")
        with psycopg.connect(make_conninfo(admin, dbname="shop")) as conn:
            conn.execute(SHOP)
        yield name, admin


@pytest.fixture
def live(postgres, monkeypatch, tmp_path):
    """A fresh shop database that Undo treats as live."""
    _, admin = postgres
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS live WITH (FORCE)")
        conn.execute("CREATE DATABASE live TEMPLATE shop")
    url = make_conninfo(admin, dbname="live")
    monkeypatch.setenv("UNDO_DATABASE_URL", url)
    monkeypatch.delenv("UNDO_VAULT_BUCKET", raising=False)
    monkeypatch.setattr(server, "BACKUPS", tmp_path)
    return url


@pytest.fixture
def pages(monkeypatch):
    """Approval links Undo opened, instead of opening a real browser."""
    opened = []
    monkeypatch.setattr(approval.webbrowser, "open", opened.append)
    return opened


def query(url, statement):
    with psycopg.connect(url) as conn:
        return conn.execute(statement).fetchone()


def call(tool, **arguments):
    async def run():
        async with Client(server.mcp) as client:
            return await client.call_tool(tool, arguments)

    result = anyio.run(run)
    return result.is_error, result.content[0].text


def rehearse(sql):
    failed, text = call("rehearse_change", sql=sql, reason="test")
    assert not failed, text
    return re.search(r"Rehearsal ID: (\w+)", text)[1], text


def decide(page, decision):
    data = urllib.parse.urlencode({"decision": decision}).encode()
    return urllib.request.urlopen(page, data).read().decode()


@pytest.mark.parametrize("sql, expected", [
    ("DELETE FROM payments", ["public.payments: 0 added, 0 updated, 3,000 deleted"]),
    ("DELETE FROM users WHERE NOT active", [
        "public.users: 0 added, 0 updated, 250 deleted", "public.orders: 0 added, 0 updated, 750 deleted",
        "public.payments: 0 added, 0 updated, 750 deleted", "public.orders rows are linked to public.users"]),
    ("ALTER TABLE users DROP COLUMN phone", ["Dropping public.users.phone loses 1,000 stored values"]),
    ("UPDATE products SET price = price * 10", [
        "public.products: 0 added, 50 updated, 0 deleted", "price: 5.0 -> 50.0"]),
    ("TRUNCATE users CASCADE", ["public.users: 0 added, 0 updated, 1,000 deleted", "3,000 deleted (had 3,000)"]),
], ids=["unfiltered delete", "linked delete", "dropped column", "wrong prices", "wiped table"])
def test_disaster_is_reported_and_live_is_untouched(live, sql, expected):
    before = query(live, FINGERPRINT)
    _, report = rehearse(sql)
    assert "RISK: HIGH" in report
    for text in expected:
        assert text in report
    assert query(live, FINGERPRINT) == before


@pytest.mark.parametrize("sql, message", [
    ("DELETE FROM users; COMMIT", "transaction commands"),
    ("DELETE FROM nowhere", "does not exist"),
    ("COPY users TO PROGRAM 'cat'", "permission denied"),
    ("INSERT INTO users VALUES (5000, 'user1@example.com', '', true)", "duplicate key"),
], ids=["escape attempt", "broken", "runs a program", "constraint"])
def test_bad_sql_is_refused_and_cleaned_up(live, tmp_path, sql, message):
    before = query(live, FINGERPRINT)
    failed, text = call("rehearse_change", sql=sql, reason="test")
    assert failed and message in text and "user1@example.com" not in text
    assert query(live, FINGERPRINT) == before
    assert not list(tmp_path.iterdir())
    # Only the "live" server's own container is left.
    assert len(docker("ps", "-aq", "--filter", "name=undo-copy-").split()) == 1


def test_stored_text_is_hidden_from_the_agent(live):
    _, report = rehearse("UPDATE users SET email = 'new-' || email, phone = NULL WHERE id = 1")
    assert "email: *** -> ***" in report and "phone: *** -> None" in report
    assert "example.com" not in report and "555-" not in report


def test_approved_change_is_saved_once(live, pages):
    rehearsal_id, report = rehearse("DELETE FROM users WHERE NOT active")
    failed, waiting = call("apply_change", rehearsal_id=rehearsal_id)
    assert not failed and "Waiting for approval" in waiting
    assert query(live, "SELECT count(*) FROM users") == (1000,)

    secret = server.rehearsals[rehearsal_id].secret
    assert secret in pages[0]
    assert secret not in report + waiting
    page = urllib.request.urlopen(pages[0]).read().decode()
    assert "DELETE FROM users WHERE NOT active" in page and "250 deleted" in page

    decide(pages[0], "approved")
    failed, text = call("apply_change", rehearsal_id=rehearsal_id)
    assert not failed and text.startswith("SAVED")
    assert query(live, "SELECT count(*) FROM users") == (750,)
    assert call("apply_change", rehearsal_id=rehearsal_id)[0]


def test_rejected_and_expired_changes_are_blocked(live, pages):
    rehearsal_id, _ = rehearse("DELETE FROM payments")
    call("apply_change", rehearsal_id=rehearsal_id)
    decide(pages[0], "rejected")
    decide(pages[0], "approved")  # a decision can't be changed
    failed, text = call("apply_change", rehearsal_id=rehearsal_id)
    assert failed and "rejected" in text

    rehearsal = server.rehearsals[rehearsal_id]
    rehearsal.status = "approved"
    rehearsal.created -= approval.EXPIRES_SECONDS + 1
    failed, text = call("apply_change", rehearsal_id=rehearsal_id)
    assert failed and "expired" in text
    assert query(live, "SELECT count(*) FROM payments") == (3000,)


def test_mismatch_with_the_rehearsal_is_cancelled(live, pages):
    rehearsal_id, _ = rehearse("DELETE FROM users WHERE NOT active")
    call("apply_change", rehearsal_id=rehearsal_id)
    decide(pages[0], "approved")
    with psycopg.connect(live) as conn:
        conn.execute("UPDATE users SET active = false WHERE id = 1")
    before = query(live, FINGERPRINT)
    failed, text = call("apply_change", rehearsal_id=rehearsal_id)
    assert not failed and text.startswith("CANCELLED")
    assert query(live, FINGERPRINT) == before


def test_backup_restores_into_a_new_database(postgres, live):
    name, admin = postgres
    rehearsal_id, _ = rehearse("DELETE FROM payments")
    docker("cp", str(server.rehearsals[rehearsal_id].backup), f"{name}:/tmp/restore.dump")
    docker("exec", name, "dropdb", "-U", "postgres", "--if-exists", "recovered")
    docker("exec", name, "createdb", "-U", "postgres", "recovered")
    docker("exec", name, "pg_restore", "-U", "postgres", "--no-owner", "-d", "recovered", "/tmp/restore.dump")
    assert query(make_conninfo(admin, dbname="recovered"), FINGERPRINT) == query(live, FINGERPRINT)


@pytest.mark.parametrize("locked_for, saved", [(7, True), (-1, False), (None, False)],
                         ids=["locked", "not locked", "upload refused"])
def test_change_is_applied_only_with_a_locked_backup(live, pages, monkeypatch, locked_for, saved):
    class FakeS3:
        def __init__(self, **_): pass
        def client(self, _): return self

        def put_object(self, Body, **_):
            assert Body.read(5) == b"PGDMP"
            if locked_for is None:
                raise vault.ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")
            return {"VersionId": "1"}

        def get_object_retention(self, **_):
            return {"Retention": {"RetainUntilDate": datetime.now(timezone.utc) + timedelta(days=locked_for)}}

    monkeypatch.setenv("UNDO_VAULT_BUCKET", "vault")
    monkeypatch.setattr(vault.boto3, "Session", FakeS3)
    rehearsal_id, _ = rehearse("DELETE FROM payments")
    call("apply_change", rehearsal_id=rehearsal_id)
    decide(pages[0], "approved")
    failed, text = call("apply_change", rehearsal_id=rehearsal_id)
    assert failed != saved and ("Locked copy: s3://vault/backups/" in text) == saved
    assert query(live, "SELECT count(*) FROM payments") == ((0,) if saved else (3000,))
