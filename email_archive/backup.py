"""Verify that a separately copied archive can be read and restored."""

import json
from contextlib import closing
from hashlib import file_digest

from .exporter import check_local
from .index import archive_fingerprint
from .storage import ArchiveError, atomic_write, database, json_text, message_record, now


def sha_file(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def verify_backup(root, db, backup):
    root, backup = root.resolve(), backup.resolve()
    report_path = root / "manifests" / "backup-verification.json"
    report = {"verified": False, "checked_at": now(), "backup": str(backup)}
    try:
        if root.is_relative_to(backup) or backup.is_relative_to(root):
            raise ArchiveError("Use a backup folder outside the primary archive.")
        try:
            primary = json.loads((root / "manifests" / "verification.json").read_bytes())
        except (OSError, ValueError):
            raise ArchiveError("Run Gmail verification before checking a backup.") from None
        if not primary.get("integrity_verified", primary.get("verified")) \
                or primary.get("archive_sha256") != archive_fingerprint(db):
            raise ArchiveError("Run Gmail verification on the current archive before checking a backup.")
        database_path = "database/archive.sqlite3"
        paths = [database_path, *(f"manifests/{name}" for name in (
            "export.json", "inventory.jsonl", "messages.jsonl", "verification.json",
        ))]
        for row in db.execute("SELECT * FROM messages"):
            record = message_record(row)
            paths.append(record["path"])
            paths.extend(part["path"] for part in record["attachments"])
        for path in paths:
            copy = backup / path
            if not copy.is_file() or not copy.resolve().is_relative_to(backup) or copy.samefile(root / path):
                raise ArchiveError("Backup is missing files or references the primary archive.")
        for path in paths[1:5]:
            if sha_file(backup / path) != sha_file(root / path):
                raise ArchiveError("The backup manifests differ from the primary archive.")
        current = check_local(root, db)
        with closing(database(backup, readonly=True)) as copy_db:
            copy_matches = archive_fingerprint(copy_db) == primary["archive_sha256"]
            result = check_local(backup, copy_db)
        verified = all(
            item["database_integrity"] == ["ok"] and not item["issues"] for item in (result, current)
        ) and copy_matches
        report.update(verified=verified, archive_sha256=primary["archive_sha256"],
                      gmail_snapshot_history_id=primary["gmail_snapshot_history_id"],
                      gmail_mime_review_pending=bool(primary.get("local", {}).get("mime_warnings")),
                      separate_filesystem=root.stat().st_dev != backup.stat().st_dev,
                      primary_local=current, backup_local=result, backup_database_matches=copy_matches)
        return verified
    except (ArchiveError, OSError) as exc:
        report["error"] = str(exc)
        raise
    finally:
        atomic_write(report_path, (json_text(report) + "\n").encode())
