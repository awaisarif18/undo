"""Temporary Postgres containers holding a copy of the live database."""

import os
import secrets
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

MAX_BYTES = 1024**3
LIFETIME_SECONDS = 900  # the container deletes itself after this, even if Undo crashes


class UndoError(Exception):
    """A problem worth explaining to the user."""


def docker(*args: str, **env: str) -> str:
    # Secrets go through the environment so they don't show up in process lists.
    result = subprocess.run(
        ["docker", *args], env={**os.environ, **env}, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if result.returncode:
        raise UndoError(result.stderr.strip()[-1000:])
    return result.stdout.strip()


@contextmanager
def temporary_postgres(version: int):
    """Yield (container name, superuser connection string)."""
    name, password = f"undo-copy-{secrets.token_hex(6)}", secrets.token_hex(16)
    try:
        docker(
            "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD",
            "-p", "127.0.0.1::5432", "--add-host", "host.docker.internal:host-gateway",
            "--entrypoint", "timeout", f"postgres:{version}",
            "-s", "INT", str(LIFETIME_SECONDS), "docker-entrypoint.sh", "postgres", "-c", "fsync=off",
            POSTGRES_PASSWORD=password,
        )
        deadline = time.monotonic() + 60
        while True:
            try:
                docker("exec", name, "pg_isready", "-q", "-h", "127.0.0.1")
                break
            except UndoError:
                if time.monotonic() > deadline:
                    raise UndoError("The temporary database did not start within 60 seconds.")
                time.sleep(0.3)
        port = docker("port", name, "5432").rsplit(":", 1)[1]
        yield name, make_conninfo(host="127.0.0.1", port=port, user="postgres", password=password, dbname="postgres")
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], stdin=subprocess.DEVNULL, capture_output=True)


@contextmanager
def copy_of(live: str, backup: Path):
    """Yield a connection string to a copy of `live`. Also saves the dump it was restored from."""
    with psycopg.connect(live, connect_timeout=10) as conn:
        version = conn.info.server_version // 10000
        size = conn.execute("SELECT pg_database_size(current_database())").fetchone()[0]
    if size > MAX_BYTES:
        raise UndoError(f"The database is {size / 1024**3:.1f} GB. Undo can only rehearse up to 1 GB.")

    source = live
    if conninfo_to_dict(live).get("host") in ("localhost", "127.0.0.1"):
        source = make_conninfo(live, host="host.docker.internal", hostaddr=None)

    with temporary_postgres(version) as (name, admin):
        # The copy belongs to an ordinary user, so rehearsed SQL can't run programs or read files.
        password = secrets.token_hex(16)
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f"CREATE ROLE undo LOGIN PASSWORD '{password}'")
            conn.execute("CREATE DATABASE copy OWNER undo")
        docker(
            "exec", "-e", "SOURCE", name, "sh", "-c",
            'pg_dump -Fc --no-owner --no-acl --no-comments --no-publications --no-subscriptions'
            ' -f /tmp/db.dump -d "$SOURCE"',
            SOURCE=source,
        )
        docker("exec", name, "pg_restore", "--exit-on-error", "--no-owner", "-U", "undo", "-d", "copy", "/tmp/db.dump")
        backup.parent.mkdir(parents=True, exist_ok=True)
        docker("cp", f"{name}:/tmp/db.dump", str(backup))
        yield make_conninfo(admin, user="undo", password=password, dbname="copy")
