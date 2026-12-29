"""Daily backup of every database: python -m undo.backup. Exits with an error if any isn't tested and locked."""

import os
import sys
import tempfile
from pathlib import Path

import psycopg

from undo import databases
from undo.sandbox import UndoError, copy_of
from undo.vault import lock_in_vault


def main() -> None:
    if not databases.names() or not os.environ.get("UNDO_VAULT_BUCKET"):
        sys.exit("Set up a database with undo-mcp add, and set UNDO_VAULT_BUCKET, first.")
    failed = False
    for name in databases.names():
        with tempfile.TemporaryDirectory() as folder:
            backup = Path(folder) / "daily.dump"
            try:
                with copy_of(databases.load(name).read_url, backup):
                    pass  # reaching this point means the backup was restored successfully
                print(f"{name}: backed up to {lock_in_vault(backup, name)}")
            except (UndoError, psycopg.Error) as error:
                print(f"{name}: backup failed: {error}", file=sys.stderr)
                failed = True
    sys.exit(failed)


if __name__ == "__main__":
    main()
