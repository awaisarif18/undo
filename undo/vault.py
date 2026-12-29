"""Copies backups to a locked S3 bucket that this computer can add to but not delete from."""

import os
from datetime import datetime, timezone
from pathlib import Path

import boto3
from boto3.exceptions import Boto3Error
from botocore.exceptions import BotoCoreError, ClientError

from undo.sandbox import UndoError

PROFILE = "undo-vault"


def lock_in_vault(backup: Path, database: str) -> str | None:
    """Upload a backup and confirm it is locked. Returns None if no vault is set up."""
    bucket = os.environ.get("UNDO_VAULT_BUCKET")
    if not bucket:
        return None
    key = f"backups/{database}/{datetime.now(timezone.utc):%Y-%m-%dT%H%M%SZ}-{backup.name}"
    try:
        s3 = boto3.Session(profile_name=PROFILE).client("s3")
        with backup.open("rb") as body:
            version = s3.put_object(Bucket=bucket, Key=key, Body=body, ChecksumAlgorithm="SHA256")["VersionId"]
        until = s3.get_object_retention(Bucket=bucket, Key=key, VersionId=version)["Retention"]["RetainUntilDate"]
    except (Boto3Error, BotoCoreError, ClientError, KeyError) as error:
        raise UndoError(f"the backup could not be locked in the vault: {error}")
    if until <= datetime.now(timezone.utc):
        raise UndoError("the vault accepted the backup but did not lock it")
    return f"s3://{bucket}/{key} (locked until {until:%Y-%m-%d %H:%M} UTC)"
