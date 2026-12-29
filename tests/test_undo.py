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

from undo import approval, cli, dashboard, databases, history, sandbox, server, vault
from undo.recover import backup_path
from undo.sandbox import UndoError, docker, temporary_postgres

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
    monkeypatch.setenv("UNDO_HOME", str(tmp_path))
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


def decide(page, decision, passphrase=""):
    data = urllib.parse.urlencode({"decision": decision, "passphrase": passphrase}).encode()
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
    assert not list(tmp_path.rglob("*.dump"))
    # Only the "live" server's own container is left.
    assert len(docker("ps", "-aq", "--filter", "name=undo-copy-").split()) == 1


def test_stored_text_is_hidden_from_the_agent(live):
    _, report = rehearse("UPDATE users SET email = 'new-' || email, phone = NULL WHERE id = 1")
    assert "email: *** -> ***" in report and "phone: *** -> None" in report
    assert "example.com" not in report and "555-" not in report


def test_approved_change_is_saved_once(live, pages):
    rehearsal_id, report = rehearse("DELETE FROM users WHERE NOT active")
    failed, waiting = call("apply_change", request_id=rehearsal_id)
    assert not failed and "Waiting for approval" in waiting
    assert query(live, "SELECT count(*) FROM users") == (1000,)

    secret = server.requests[rehearsal_id].secret
    assert secret in pages[0]
    assert secret not in report + waiting
    page = urllib.request.urlopen(pages[0]).read().decode()
    assert "DELETE FROM users WHERE NOT active" in page and "250 deleted" in page

    decide(pages[0], "approved")
    failed, text = call("apply_change", request_id=rehearsal_id)
    assert not failed and text.startswith("SAVED")
    assert query(live, "SELECT count(*) FROM users") == (750,)
    assert call("apply_change", request_id=rehearsal_id)[0]


def test_rejected_and_expired_changes_are_blocked(live, pages):
    rehearsal_id, _ = rehearse("DELETE FROM payments")
    call("apply_change", request_id=rehearsal_id)
    decide(pages[0], "rejected")
    decide(pages[0], "approved")  # a decision can't be changed
    failed, text = call("apply_change", request_id=rehearsal_id)
    assert failed and "rejected" in text

    rehearsal = server.requests[rehearsal_id]
    rehearsal.status = "approved"
    rehearsal.created -= approval.EXPIRES_SECONDS + 1
    failed, text = call("apply_change", request_id=rehearsal_id)
    assert failed and "expired" in text
    assert query(live, "SELECT count(*) FROM payments") == (3000,)


def test_mismatch_with_the_rehearsal_is_cancelled(live, pages):
    rehearsal_id, _ = rehearse("DELETE FROM users WHERE NOT active")
    call("apply_change", request_id=rehearsal_id)
    decide(pages[0], "approved")
    with psycopg.connect(live) as conn:
        conn.execute("UPDATE users SET active = false WHERE id = 1")
    before = query(live, FINGERPRINT)
    failed, text = call("apply_change", request_id=rehearsal_id)
    assert not failed and text.startswith("CANCELLED")
    assert query(live, FINGERPRINT) == before


def test_backup_restores_into_a_new_database(postgres, live):
    name, admin = postgres
    rehearsal_id, _ = rehearse("DELETE FROM payments")
    docker("cp", str(backup_path("default", rehearsal_id)), f"{name}:/tmp/restore.dump")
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
    call("apply_change", request_id=rehearsal_id)
    decide(pages[0], "approved")
    failed, text = call("apply_change", request_id=rehearsal_id)
    assert failed != saved and ("Locked copy: s3://vault/backups/default/" in text) == saved
    assert query(live, "SELECT count(*) FROM payments") == ((0,) if saved else (3000,))


PASSPHRASE = "correct horse battery"


@pytest.fixture
def shop(live, monkeypatch):
    """The live database set up with `undo-mcp add shop`: a read-only login and a passphrase."""
    store = {}
    monkeypatch.setattr(databases.keyring, "set_password", lambda service, name, value: store.update({name: value}))
    monkeypatch.setattr(databases.keyring, "get_password", lambda service, name: store.get(name))
    monkeypatch.delenv("UNDO_DATABASE_URL")
    typed = iter([live, PASSPHRASE, PASSPHRASE])
    monkeypatch.setattr(cli, "getpass", lambda _: next(typed))
    monkeypatch.setattr("builtins.input", lambda _: "y")
    cli.add("shop")
    return databases.load("shop")


def approve(request_id, pages, passphrase=PASSPHRASE):
    call("apply_change", request_id=request_id)
    page = decide(pages[-1], "approved", passphrase)
    return page, *call("apply_change", request_id=request_id)


def configure(**settings):
    entries = databases._read()
    entries["shop"].update(settings)
    databases._write(entries)


def test_passphrase_protects_the_powerful_login(shop, live, pages, tmp_path):
    rehearsal_id, _ = rehearse("DELETE FROM payments")  # rehearsing needs no passphrase
    page, failed, text = approve(rehearsal_id, pages, "wrong passphrase")
    assert "Wrong passphrase" in page and "Waiting for approval" in text
    assert query(live, "SELECT count(*) FROM payments") == (3000,)

    password = databases.conninfo_to_dict(live)["password"]
    for file in tmp_path.rglob("*"):
        assert file.is_dir() or password.encode() not in file.read_bytes()
    with pytest.raises(psycopg.errors.InsufficientPrivilege), psycopg.connect(shop.read_url) as conn:
        conn.execute("SET default_transaction_read_only = off")
        conn.commit()
        conn.execute("DELETE FROM payments")

    _, failed, text = approve(rehearsal_id, pages)
    assert not failed and text.startswith("SAVED")
    assert server.requests[rehearsal_id].login == ""
    assert query(live, "SELECT count(*) FROM payments") == (0,)


def test_history_records_decisions_without_private_text(shop, pages, tmp_path):
    rehearsal_id, _ = rehearse("UPDATE users SET phone = $$secret-phone$$ WHERE email = 'user1@example.com'")
    approve(rehearsal_id, pages)
    assert [line["event"] for line in history.recent()] == ["saved", "approved", "rehearsed"]
    text = (tmp_path / "history.jsonl").read_text()
    assert "UPDATE users" in text and "example.com" not in text and "secret-phone" not in text

    history.record("rehearsed", "shop", "x", reason="<script>bad</script>")
    page = dashboard.page()
    assert "<script>" not in page and rehearsal_id in page and "password" not in page and "undo_read_" not in page


def test_lost_rows_come_back_and_newer_rows_stay(shop, live, pages):
    before = query(live, FINGERPRINT)
    rehearsal_id, _ = rehearse("DELETE FROM users WHERE NOT active")
    approve(rehearsal_id, pages)
    with psycopg.connect(live) as conn:
        conn.execute("INSERT INTO orders VALUES (9001, 1, 1, now())")
    assert rehearsal_id in call("list_backups")[1]

    failed, text = call("restore_lost_rows", backup_id=rehearsal_id, reason="undo")
    assert not failed and "public.payments: 750 added" in text and "example.com" not in text
    _, failed, text = approve(re.search(r"Rehearsal ID: (\w+)", text)[1], pages)
    assert text.startswith("SAVED"), text
    assert query(live, "SELECT count(*) FROM orders WHERE id = 9001") == (1,)
    with psycopg.connect(live) as conn:
        conn.execute("DELETE FROM orders WHERE id = 9001")
    assert query(live, FINGERPRINT) == before


def test_a_dropped_table_is_reported_as_missing(shop, live, pages):
    rehearsal_id, _ = rehearse("DROP TABLE payments")
    approve(rehearsal_id, pages)
    failed, text = call("restore_lost_rows", backup_id=rehearsal_id, reason="undo")
    assert failed and "public.payments: the whole table is missing" in text and "3,000 rows" in text
    assert "Use recover" in text and "same rows" not in text
    failed, text = call("recover", backup_id=rehearsal_id, reason="undo")
    assert not failed and "public.payments: the whole table is missing" in text


def test_lost_rows_come_back_without_hiding_a_dropped_table(shop, live, pages):
    rehearsal_id, _ = rehearse("DELETE FROM users WHERE NOT active; DROP TABLE payments")
    approve(rehearsal_id, pages)
    failed, text = call("restore_lost_rows", backup_id=rehearsal_id, reason="undo")
    assert not failed and "public.orders: 750 added" in text
    assert "public.payments: the whole table is missing" in text and "Use recover" in text
    page, _, text = approve(re.search(r"Rehearsal ID: (\w+)", text)[1], pages)
    assert "public.payments: the whole table is missing" in page
    assert text.startswith("SAVED"), text
    assert query(live, "SELECT count(*) FROM orders") == (3000,)


def test_recover_makes_a_new_database(shop, live, pages):
    before = query(live, FINGERPRINT)
    rehearsal_id, _ = rehearse("DELETE FROM payments")
    approve(rehearsal_id, pages)
    with psycopg.connect(live) as conn:
        conn.execute("INSERT INTO orders VALUES (9001, 1, 1, now())")
    for bad in ("00000000", "../shop/" + rehearsal_id, str(backup_path("shop", rehearsal_id))):
        assert call("recover", backup_id=bad, reason="x")[0]

    failed, text = call("recover", backup_id=rehearsal_id, reason="undo")
    assert "public.orders: 1 rows added since this backup are not in it" in text
    assert "public.payments: 3,000 rows in this backup are missing" in text
    _, failed, text = approve(re.search(r"Recovery ID: (\w+)", text)[1], pages)
    assert not failed and text.startswith("RECOVERED")
    recovered = re.search(r"live_recovered_\w+", text)[0]
    assert query(make_conninfo(live, dbname=recovered), FINGERPRINT) == before
    with pytest.raises(psycopg.errors.DuplicateDatabase):
        sandbox.restore_as_new(live, backup_path("shop", rehearsal_id), recovered)
    assert query(make_conninfo(live, dbname=recovered), FINGERPRINT) == before


def test_warnings_and_allowed_difference(shop, live, pages):
    configure(tolerance_percent=1, warnings=[{
        "message": "Recent customers", "table": "public.users",
        "where": "id IN (SELECT user_id FROM orders WHERE id <= 10)"}])
    _, report = rehearse("DELETE FROM users WHERE id = 2")
    assert "RISK: HIGH (Recent customers: 1 rows in public.users" in report
    _, report = rehearse("DELETE FROM users WHERE id = 500")
    assert "Recent customers" not in report

    # 200 updates rehearsed: 201 is within 1%, 210 is not.
    for extra, result in ((1, "SAVED"), (10, "CANCELLED")):
        with psycopg.connect(live) as conn:
            conn.execute("UPDATE products SET price = 1")
            conn.execute("UPDATE users SET phone = CASE WHEN id <= 200 THEN 'old' ELSE 'other' END")
        rehearsal_id, _ = rehearse("UPDATE users SET phone = 'new' WHERE phone = 'old'")
        with psycopg.connect(live) as conn:
            conn.execute("UPDATE users SET phone = 'old' WHERE id > %s", [1000 - extra])
        _, _, text = approve(rehearsal_id, pages)
        assert text.startswith(result), text


def test_rehearsal_copy_has_no_network():
    def reaches(name, address):
        try:
            docker("exec", name, "timeout", "3", "bash", "-c", f"exec 3<>/dev/tcp/{address}")
            return True
        except UndoError:
            return False

    with temporary_postgres(17) as (name, admin):
        port = databases.conninfo_to_dict(admin)["port"]
        outside = ["1.1.1.1/443", f"host.docker.internal/{port}"]
        assert all(reaches(name, address) for address in outside)
        sandbox.cut_network(name)
        assert not any(reaches(name, address) for address in outside)
        assert query(admin, "SELECT 1") == (1,)


def test_several_databases_must_be_named(shop, live, monkeypatch):
    monkeypatch.setenv("UNDO_DATABASE_URL", live)
    failed, text = call("list_backups")
    assert failed and "shop, default" in text
    assert not call("list_backups", database="shop")[0]
