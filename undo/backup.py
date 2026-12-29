"""Daily backup: python -m undo.backup. Exits with an error if the backup isn't tested and locked."""

import os
import sys
import tempfile
from pathlib import Path

import psycopg

from undo.sandbox import UndoError, copy_of
from undo.vault import lock_in_vault


def main() -> None:
    live = os.environ.get("UNDO_DATABASE_URL")
    if not live or not os.environ.get("UNDO_VAULT_BUCKET"):
        sys.exit("Set UNDO_DATABASE_URL and UNDO_VAULT_BUCKET first.")
    with tempfile.TemporaryDirectory() as folder:
        backup = Path(folder) / "daily.dump"
        try:
            with copy_of(live, backup):
                pass  # reaching this point means the backup was restored successfully
            print(f"Backed up to {lock_in_vault(backup)}")
        except (UndoError, psycopg.Error) as error:
            sys.exit(f"Backup failed: {error}")


if __name__ == "__main__":
    main()
