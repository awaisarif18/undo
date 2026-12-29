"""Prove that this computer's AWS key can add backups but can't read, delete or unlock them.

Run with: uv run python aws/check_key.py (needs UNDO_VAULT_BUCKET). Leaves one tiny locked file under backups/checks/.
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import ClientError

bucket = os.environ.get("UNDO_VAULT_BUCKET") or sys.exit("Set UNDO_VAULT_BUCKET first.")
s3 = boto3.Session(profile_name="undo-vault").client("s3")
item = {"Bucket": bucket, "Key": "backups/checks/key-check.txt"}
version = s3.put_object(**item, Body=b"check", ChecksumAlgorithm="SHA256")["VersionId"]
lock = s3.get_object_retention(**item, VersionId=version)["Retention"]
print(f"ok       upload, locked in {lock['Mode']} mode until {lock['RetainUntilDate']:%Y-%m-%d %H:%M} UTC")

soon = datetime.now(timezone.utc) + timedelta(minutes=1)
forbidden = {
    "read a backup": lambda: s3.get_object(**item),
    "list backups": lambda: s3.list_objects_v2(Bucket=bucket),
    "hide a backup": lambda: s3.delete_object(**item),
    "delete a backup": lambda: s3.delete_object(**item, VersionId=version),
    "shorten a lock": lambda: s3.put_object_retention(
        **item, VersionId=version, BypassGovernanceRetention=True,
        Retention={"Mode": "GOVERNANCE", "RetainUntilDate": soon}),
    "turn off locking": lambda: s3.put_object_lock_configuration(
        Bucket=bucket, ObjectLockConfiguration={"ObjectLockEnabled": "Enabled"}),
    "change clean-up rules": lambda: s3.delete_bucket_lifecycle(Bucket=bucket),
}
for name, attempt in forbidden.items():
    try:
        attempt()
    except ClientError as error:
        code = error.response["Error"]["Code"]
        if code != "AccessDenied":
            sys.exit(f"PROBLEM  {name}: expected AccessDenied, got {code}")
        print(f"refused  {name}")
    else:
        sys.exit(f"PROBLEM  this key was allowed to {name}. Stop and check its permissions.")
print("This key is safe to keep on this computer.")
