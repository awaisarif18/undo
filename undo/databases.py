"""The databases Undo knows, their settings and their logins."""

import base64
import hashlib
import json
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

import keyring
from cryptography.fernet import Fernet, InvalidToken
from keyring.errors import KeyringError
from psycopg.conninfo import conninfo_to_dict

from undo.sandbox import UndoError


def folder() -> Path:
    return Path(os.environ.get("UNDO_HOME") or Path.home() / ".undo")


@dataclass
class Database:
    name: str
    read_url: str = field(repr=False)  # for rehearsals and backups
    locked: dict | None = field(default=None, repr=False)  # the powerful login, encrypted with the passphrase
    warnings: list[dict] = field(default_factory=list)
    tolerance_percent: float = 0

    @property
    def description(self) -> str:
        info = conninfo_to_dict(self.read_url)
        return f"{info.get('dbname', '')} on {info.get('host', '')}"

    def unlock(self, passphrase: str) -> str:
        """Return the login that can change the database."""
        if self.locked is None:
            return self.read_url  # UNDO_DATABASE_URL: one login, no passphrase
        try:
            return _cipher(passphrase, self.locked["salt"]).decrypt(self.locked["login"]).decode()
        except InvalidToken:
            raise UndoError("Wrong passphrase.")


def _cipher(passphrase: str, salt: str) -> Fernet:
    key = hashlib.scrypt(passphrase.encode(), salt=bytes.fromhex(salt), n=2**16, r=8, p=1, maxmem=2**27, dklen=32)
    return Fernet(base64.urlsafe_b64encode(key))


def _read() -> dict:
    file = folder() / "databases.json"
    try:
        return json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
    except ValueError as error:
        raise UndoError(f"{file} is not valid JSON: {error}")


def _write(entries: dict) -> None:
    folder().mkdir(parents=True, exist_ok=True)
    (folder() / "databases.json").write_text(json.dumps(entries, indent=2), encoding="utf-8")


def names() -> list[str]:
    return [*_read(), *(["default"] if os.environ.get("UNDO_DATABASE_URL") else [])]


def load(name: str = "") -> Database:
    known = names()
    if not known:
        raise UndoError("No database is set up. Ask the user to run: undo-mcp add NAME")
    if not name and len(known) > 1:
        raise UndoError(f"Say which database to use: {', '.join(known)}")
    name = name or known[0]
    if name not in known:
        raise UndoError(f"Unknown database. Undo knows: {', '.join(known)}")
    if name == "default":
        return Database(name, os.environ["UNDO_DATABASE_URL"])
    try:
        read_url = keyring.get_password("undo", name)
    except KeyringError as error:
        raise UndoError(f"The password store on this computer can't be used: {error}")
    if not read_url:
        raise UndoError(f"The login for {name} is missing. Ask the user to run: undo-mcp add {name}")
    try:
        return Database(name, read_url, **_read()[name])
    except TypeError as error:
        raise UndoError(f"databases.json has a setting Undo doesn't know: {error}")


def save(name: str, write_url: str, read_url: str, passphrase: str) -> None:
    if name == "default" or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", name):
        raise UndoError("Use a short name with small letters, numbers, - or _. The name 'default' is taken.")
    if len(passphrase) < 12:
        raise UndoError("Use a passphrase of at least 12 characters, such as four random words.")
    salt = secrets.token_hex(16)
    entries = _read()
    entries[name] = {"warnings": [], "tolerance_percent": 0, **entries.get(name, {}), "locked": {
        "salt": salt, "login": _cipher(passphrase, salt).encrypt(write_url.encode()).decode()}}
    keyring.set_password("undo", name, read_url)
    _write(entries)


def remove(name: str) -> None:
    entries = _read()
    if name not in entries:
        raise UndoError(f"{name} isn't set up.")
    del entries[name]
    _write(entries)
    keyring.delete_password("undo", name)
