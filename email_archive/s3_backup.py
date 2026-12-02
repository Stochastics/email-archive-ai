"""Copy the verified archive to a private, dedicated S3 bucket."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from .backup import verify_backup
from .index import archive_fingerprint
from .storage import ArchiveError, atomic_write, json_text, now


PUBLIC_ACCESS_BLOCK = {
    "BlockPublicAcls": True, "IgnorePublicAcls": True,
    "BlockPublicPolicy": True, "RestrictPublicBuckets": True,
}
BACKUP_FILES = (
    "originals/*", "attachments/*", "database/archive.sqlite3",
    "manifests/export.json", "manifests/inventory.jsonl",
    "manifests/messages.jsonl", "manifests/verification.json",
    "review/*", "taxonomy.json",
)


def s3_backup(root, db, profile, region, progress=print):
    report_path = root / "manifests" / "verification.json"
    if not report_path.is_file():
        raise ArchiveError("Verify the Gmail archive before backing it up.")
    report = json.loads(report_path.read_bytes())
    if not report.get("integrity_verified", report.get("verified")) \
            or report.get("archive_sha256") != archive_fingerprint(db):
        raise ArchiveError("Verify the current Gmail archive before backing it up.")
    if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise ArchiveError("SQLite is busy. Close the local archive browser and retry the backup.")

    def aws(*args, missing_policy_ok=False):
        try:
            result = subprocess.run(
                ["aws", "--profile", profile, "--region", region, "--no-cli-pager", "--output", "json", *args],
                env={**os.environ, "AWS_CLI_AUTO_PROMPT": "off"}, capture_output=True, text=True,
            )
        except FileNotFoundError:
            raise ArchiveError("Install the AWS CLI before running the S3 backup.") from None
        if result.returncode:
            if missing_policy_ok and "(NoSuchBucketPolicy)" in result.stderr:
                return None
            # Transfer errors can contain filenames. Print the failed AWS operation only.
            detail = result.stderr.strip() if args[0] != "s3" else ""
            raise ArchiveError(f"AWS {' '.join(args[:2])} failed." + (f" {detail}" if detail else ""))
        return json.loads(result.stdout) if result.stdout.strip() else None

    account = aws("sts", "get-caller-identity")["Account"]
    bucket = f"gmail-archive-{account}-{region}"
    progress(f"Using AWS profile {profile}, account {account}, region {region}.")
    existing = aws("s3api", "list-buckets", "--bucket-region", region)["Buckets"]
    if bucket not in {entry["Name"] for entry in existing}:
        location = [] if region == "us-east-1" else [
            "--create-bucket-configuration", f"LocationConstraint={region}",
        ]
        aws("s3api", "create-bucket", "--bucket", bucket,
            "--object-ownership", "BucketOwnerEnforced", *location)
        aws("s3api", "put-public-access-block", "--bucket", bucket, "--expected-bucket-owner", account,
            "--public-access-block-configuration", json_text(PUBLIC_ACCESS_BLOCK))

    owner_args = ("--bucket", bucket, "--expected-bucket-owner", account)
    block = aws("s3api", "get-public-access-block", *owner_args)["PublicAccessBlockConfiguration"]
    if any(block.get(key) is not True for key in PUBLIC_ACCESS_BLOCK):
        raise ArchiveError("Enable all four Block Public Access settings on the backup bucket.")
    ownership = aws("s3api", "get-bucket-ownership-controls", *owner_args)["OwnershipControls"]["Rules"]
    if not any(rule.get("ObjectOwnership") == "BucketOwnerEnforced" for rule in ownership):
        raise ArchiveError("The backup bucket must disable ACLs with Bucket owner enforced.")
    if aws("s3api", "get-bucket-policy", *owner_args, missing_policy_ok=True) is not None:
        raise ArchiveError("The dedicated backup bucket has an access policy. Review that policy before uploading.")
    encryption = aws("s3api", "get-bucket-encryption", *owner_args)["ServerSideEncryptionConfiguration"]
    if not encryption.get("Rules"):
        raise ArchiveError("The backup bucket has no default encryption configuration.")

    stamp = now().replace(":", "").replace("-", "")
    uri = f"s3://{bucket}/gmail-archive/{stamp}/"
    filters = [arg for pattern in BACKUP_FILES for arg in ("--include", pattern)]
    progress(f"Bucket privacy and encryption verified. Uploading to {uri}")
    aws("s3", "sync", str(root), uri, "--no-follow-symlinks", "--only-show-errors",
        "--exclude", "*", *filters)
    progress("Upload complete. Restoring the snapshot to verify it.")
    with tempfile.TemporaryDirectory(prefix="gmail-s3-restore-") as folder:
        restore = Path(folder)
        aws("s3", "sync", uri, str(restore), "--only-show-errors")
        complete = verify_backup(root, db, restore)
        receipt = root / "manifests" / "backup-verification.json"
        result = json.loads(receipt.read_bytes())
        result["s3_uri"] = uri
        result["s3_public_access_block"] = block
        atomic_write(receipt, (json_text(result) + "\n").encode())
    progress(f"S3 restore verification {'passed' if complete else 'needs attention'} · {uri}")
    return complete
