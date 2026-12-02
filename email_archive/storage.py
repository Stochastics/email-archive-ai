"""Canonical MIME files, derived attachments, and archive records."""

import base64
import binascii
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path


class ArchiveError(Exception):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def json_text(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True)


@contextmanager
def atomic_file(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            yield out
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(tmp, path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            tmp.unlink(missing_ok=True)


def atomic_write(path, data):
    with atomic_file(path) as out:
        out.write(data)


@contextmanager
def archive_lock(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / ".archive.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ArchiveError("Another archive command is using this folder.") from None
        yield


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS inventory (
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, draft_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending', error TEXT
);
CREATE TABLE IF NOT EXISTS observed (
    id TEXT PRIMARY KEY, first_seen_at TEXT NOT NULL, draft_id TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, draft_id TEXT,
    internal_date_ms INTEGER, date_utc TEXT, captured_at TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE, byte_count INTEGER NOT NULL, sha256 TEXT NOT NULL,
    metadata TEXT NOT NULL, attachments TEXT NOT NULL, mime_issues TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, internal_date_ms, id);
CREATE INDEX IF NOT EXISTS messages_thread_context ON messages(thread_id, COALESCE(internal_date_ms,-1), id);
"""


def database(root, readonly=False):
    path = root / "database" / "archive.sqlite3"
    if readonly:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    with db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(SCHEMA)
    return db


def setting(db, key, default=None):
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_setting(db, key, value):
    db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json_text(value)))


def gmail_id(value, field):
    if not isinstance(value, str) or not value or value in {".", ".."} or not value.isprintable():
        raise ArchiveError(f"Gmail returned an invalid {field}.")
    return value


def file_key(message_id):
    if re.fullmatch(r"[a-zA-Z0-9_-]{1,200}", message_id):
        return message_id
    return "~" + digest(message_id.encode("utf-8"))


def decode_raw(encoded):
    try:
        if not isinstance(encoded, str) or not encoded:
            raise ValueError
        return base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        raise ArchiveError("Gmail returned invalid raw MIME data.") from None


def message_date(metadata, mail):
    try:
        millis = int(metadata["internalDate"])
        return millis, datetime.fromtimestamp(millis / 1000, timezone.utc)
    except (KeyError, ValueError, OverflowError, TypeError, OSError):
        try:
            date = parsedate_to_datetime(mail["Date"] or "")
            return None, date.replace(tzinfo=date.tzinfo or timezone.utc).astimezone(timezone.utc)
        except (ValueError, OverflowError, TypeError, AttributeError):
            return None, None


def parse_mail(data):
    return BytesParser(policy=policy.default).parsebytes(data)


def attachment_bytes(part):
    if part.get_content_maintype() == "message" and part.is_multipart():
        inner = part.get_payload(0)
        encoding = str(part.get("Content-Transfer-Encoding", "")).lower().strip()
        if encoding in {"base64", "quoted-printable"} and isinstance(inner.get_payload(), str):
            from email.message import Message
            encoded = Message()
            encoded["Content-Transfer-Encoding"] = encoding
            encoded.set_payload(inner.get_payload())
            return encoded.get_payload(decode=True)
        return b"".join(child.as_bytes(policy=policy.SMTP) for child in part.get_payload())
    if part.is_multipart():
        return part.as_bytes(policy=policy.SMTP)
    return part.get_payload(decode=True)


def mime_parts(mail, message_id):
    parts = []
    issues = []
    key = file_key(message_id)

    def visit(part, position):
        name = part.get_filename()
        content_type = part.get_content_type()
        has_file = (
            part.get_content_disposition() in {"attachment", "inline"}
            or name is not None
            or part.get_content_maintype() == "message" and position != "1"
            or part.get_content_maintype() not in {"text", "multipart", "message"}
        )
        # A root inline text declaration is the message body.
        if has_file and not (position == "1" and not name and
                             part.get_content_disposition() == "inline" and
                             part.get_content_maintype() == "text"):
            data = attachment_bytes(part)
            if data is None:
                issues.append(f"part {position} could not be decoded")
            else:
                parts.append(({
                    "part": position,
                    "filename": name or f"part-{position}",
                    "content_type": content_type,
                    "path": f"attachments/{key}/{position}.bin",
                    "bytes": len(data),
                    "sha256": digest(data),
                }, data))
        elif part.is_multipart():
            for index, child in enumerate(part.iter_parts(), 1):
                visit(child, f"{position}.{index}")
        else:
            part.get_payload(decode=True)
        issues.extend(f"part {position}: {type(defect).__name__}" for defect in part.defects)

    visit(mail, "1")
    return parts, issues


def save_message(root, db, message, draft_id):
    metadata = dict(message)
    message_id = gmail_id(metadata.get("id"), "message ID")
    thread_id = gmail_id(metadata.get("threadId"), "thread ID")
    raw = decode_raw(metadata.pop("raw", None))
    try:
        mail = parse_mail(raw)
    except (ValueError, TypeError, LookupError, RecursionError) as exc:
        mail = None
        parts, issues = [], [f"MIME parsing failed ({type(exc).__name__})"]
    millis, date = message_date(metadata, mail or {})
    month = date.strftime("%Y/%m") if date else "undated"
    path = f"originals/{month}/{file_key(message_id)}.eml"
    if mail is not None:
        try:
            parts, issues = mime_parts(mail, message_id)
        except (ValueError, TypeError, LookupError, RecursionError) as exc:
            parts, issues = [], [f"MIME extraction failed ({type(exc).__name__})"]
    atomic_write(root / path, raw)
    for part, data in parts:
        atomic_write(root / part["path"], data)
    with db:
        db.execute(
            "INSERT OR REPLACE INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (message_id, thread_id, draft_id, millis, date.isoformat() if date else None,
             now(), path, len(raw), digest(raw), json_text(metadata),
             json_text([part for part, _ in parts]), json_text(issues)),
        )
        db.execute("UPDATE inventory SET status = 'saved', error = NULL WHERE id = ?", (message_id,))


def message_record(row):
    return {**dict(row), **{
        field: json.loads(row[field]) for field in ("metadata", "attachments", "mime_issues")
    }}


def verify_files(root, records):
    issues = []
    mime_warnings = []
    messages = attachments = 0
    for row in records:
        messages += 1
        try:
            raw = (root / row["path"]).read_bytes()
            if len(raw) != row["byte_count"] or digest(raw) != row["sha256"]:
                issues.append({"id": row["id"], "error": "Original SHA-256 or size mismatch"})
                continue
            parts, defects = mime_parts(parse_mail(raw), row["id"])
            if defects != row["mime_issues"]:
                issues.append({"id": row["id"], "error": "MIME diagnostics differ from download",
                               "details": defects})
            elif defects:
                mime_warnings.append({"id": row["id"], "details": defects})
            if [part for part, _ in parts] != row["attachments"]:
                issues.append({"id": row["id"], "error": "Attachment inventory mismatch"})
            for part in row["attachments"]:
                attachments += 1
                data = (root / part["path"]).read_bytes()
                if len(data) != part["bytes"] or digest(data) != part["sha256"]:
                    issues.append({"id": row["id"], "error": "Attachment SHA-256 or size mismatch",
                                   "part": part["part"]})
        except (OSError, ValueError, TypeError, LookupError, RecursionError) as exc:
            issues.append({"id": row["id"], "error": f"File or MIME check failed ({type(exc).__name__})"})
    return {"messages_checked": messages, "attachments_checked": attachments,
            "issues": issues, "mime_warnings": mime_warnings}


def write_manifest(root, db):
    counts = {row["status"]: row["count"] for row in db.execute(
        "SELECT status, count(*) AS count FROM inventory GROUP BY status"
    )}
    path = root / "manifests" / "inventory.jsonl"
    with atomic_file(path) as out:
        for row in db.execute("SELECT * FROM inventory ORDER BY id"):
            out.write((json_text(dict(row)) + "\n").encode())
    path = root / "manifests" / "messages.jsonl"
    with atomic_file(path) as out:
        for row in db.execute("SELECT * FROM messages ORDER BY id"):
            out.write((json_text(message_record(row)) + "\n").encode())
    report = {
        "version": 1, "generated_at": now(), "account": setting(db, "account"),
        "inventory": setting(db, "scan"), "inventory_counts": counts,
        "messages_ever_archived": db.execute("SELECT count(*) FROM messages").fetchone()[0],
        "messages_ever_listed": db.execute("SELECT count(*) FROM observed").fetchone()[0],
        "labels": setting(db, "labels"), "verification_file": "verification.json",
    }
    atomic_write(root / "manifests" / "export.json", (json_text(report) + "\n").encode())
