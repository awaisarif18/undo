"""Temporary Postgres containers holding a copy of the live database."""

import os
import secrets
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

MAX_BYTES = 1024**3
NETWORK = "undo"  # containers on it can't reach each other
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
        docker("network", "inspect", NETWORK)
    except UndoError:
        try:
            docker("network", "create", "-o", "com.docker.network.bridge.enable_icc=false", NETWORK)
        except UndoError:
            docker("network", "inspect", NETWORK)  # fine if another Undo created it at the same moment
    try:
        docker(
            "run", "-d", "--rm", "--name", name, "--network", NETWORK, "-e", "POSTGRES_PASSWORD",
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


def cut_network(name: str) -> None:
    """Stop the container from reaching anything. This computer can still connect to its published port."""
    docker("run", "--rm", "--network", f"container:{name}", "--cap-add", "NET_ADMIN",
           "busybox:1.37", "ip", "route", "del", "default")
    docker("exec", "-u", "root", name, "sh", "-c", ": > /etc/resolv.conf")


@contextmanager
def _sandbox(version: int):
    """Yield (container name, connection string) for an empty database owned by an ordinary user."""
    with temporary_postgres(version) as (name, admin):
        # An ordinary user can't run programs or read files, so neither can rehearsed SQL.
        password = secrets.token_hex(16)
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f"CREATE ROLE undo LOGIN PASSWORD '{password}'")
            conn.execute("CREATE DATABASE copy OWNER undo")
        yield name, make_conninfo(admin, user="undo", password=password, dbname="copy")


def _restore(name: str) -> None:
    cut_network(name)
    docker("exec", name, "pg_restore", "--exit-on-error", "--no-owner", "--no-acl", "-U", "undo", "-d", "copy", "/tmp/db.dump")


def _version(live: str) -> int:
    with psycopg.connect(live, connect_timeout=10) as conn:
        size = conn.execute("SELECT pg_database_size(current_database())").fetchone()[0]
        if size > MAX_BYTES:
            raise UndoError(f"The database is {size / 1024**3:.1f} GB. Undo can only rehearse up to 1 GB.")
        return conn.info.server_version // 10000


def _from_container(url: str) -> str:
    """The same database address, as seen from inside a container."""
    if conninfo_to_dict(url).get("host") in ("localhost", "127.0.0.1"):
        return make_conninfo(url, host="host.docker.internal", hostaddr=None)
    return url


@contextmanager
def copy_of(live: str, backup: Path):
    """Yield a connection string to a copy of `live`. Also saves the dump it was restored from."""
    with _sandbox(_version(live)) as (name, copy):
        docker(
            "exec", "-e", "SOURCE", name, "sh", "-c",
            'pg_dump -Fc --no-owner --no-acl --no-comments --no-publications --no-subscriptions'
            ' -f /tmp/db.dump -d "$SOURCE"',
            SOURCE=_from_container(live),
        )
        _restore(name)
        backup.parent.mkdir(parents=True, exist_ok=True)
        docker("cp", f"{name}:/tmp/db.dump", str(backup))
        yield copy


@contextmanager
def copy_of_backup(live: str, backup: Path):
    """Yield a connection string to a copy restored from `backup`, on the same Postgres version as `live`."""
    with _sandbox(_version(live)) as (name, copy):
        docker("cp", str(backup), f"{name}:/tmp/db.dump")
        _restore(name)
        yield copy


def restore_as_new(live: str, backup: Path, new_name: str) -> None:
    """Restore `backup` into a new database on the live server. Fails if that database already exists."""
    with temporary_postgres(_version(live)) as (name, _), psycopg.connect(live, autocommit=True) as conn:
        docker("cp", str(backup), f"{name}:/tmp/db.dump")
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(new_name)))
        try:
            docker(
                "exec", "-e", "TARGET", name, "sh", "-c",
                'pg_restore --exit-on-error --no-owner --no-acl -d "$TARGET" /tmp/db.dump',
                TARGET=make_conninfo(_from_container(live), dbname=new_name),
            )
        except UndoError:
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(new_name)))
            raise
