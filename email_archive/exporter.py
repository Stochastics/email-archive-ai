"""Resumable enumeration, export, and independent coverage verification."""

from time import monotonic

from .gmail import GmailError
from .index import archive_fingerprint
from .storage import (
    ArchiveError, atomic_write, digest, gmail_id, json_text, message_record, now,
    save_message, set_setting, setting, verify_files, write_manifest,
)


def check_account(db, profile):
    email = profile["emailAddress"]
    bound = setting(db, "account")
    if bound and email.casefold() != bound.casefold():
        raise ArchiveError("The OAuth account differs from the account bound to this archive.")
    return email


def page_entries(gmail, source, token):
    page = gmail.list_page(source, token)
    entries = []
    for item in page.get(source, []):
        msg = item["message"] if source == "drafts" else item
        draft_id = gmail_id(item.get("id"), "draft ID") if source == "drafts" else None
        entries.append((gmail_id(msg.get("id"), f"{source} message ID"),
                        gmail_id(msg.get("threadId"), f"{source} thread ID"), draft_id))
    next_token = page.get("nextPageToken")
    if next_token and next_token == token:
        raise ArchiveError(f"Gmail repeated a {source} page token.")
    return entries, next_token


UPSERT_INVENTORY = """
INSERT INTO inventory(id, thread_id, draft_id) VALUES (?, ?, ?)
ON CONFLICT(id) DO UPDATE SET thread_id = excluded.thread_id,
draft_id = COALESCE(excluded.draft_id, inventory.draft_id)
"""


def start_inventory(db, gmail, profile):
    labels = gmail.labels()
    scan = {
        "started_at": now(), "history_start": profile["historyId"],
        "source": "messages", "token": None, "pages": 0,
    }
    with db:
        set_setting(db, "account", profile["emailAddress"])
        set_setting(db, "labels", labels)
        set_setting(db, "scan", scan)
        db.execute("DELETE FROM inventory")
    return scan


def inventory(db, gmail, scan, progress):
    seen = set()
    while scan["source"]:
        source, token = scan["source"], scan["token"]
        if (source, token) in seen:
            raise ArchiveError(f"Gmail repeated a {source} page token.")
        seen.add((source, token))
        entries, next_token = page_entries(gmail, source, token)
        seen_at = now()
        with db:
            db.executemany(UPSERT_INVENTORY, entries)
            db.executemany("""
                INSERT INTO observed VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET draft_id = COALESCE(excluded.draft_id, observed.draft_id)
            """, ((mid, seen_at, draft_id) for mid, _, draft_id in entries))
            scan["pages"] += 1
            scan["token"] = next_token
            if not next_token:
                scan["source"] = "drafts" if source == "messages" else None
                if scan["source"] is None:
                    scan["listed_at"] = now()
            set_setting(db, "scan", scan)
        count = db.execute("SELECT count(*) FROM inventory").fetchone()[0]
        progress(f"Inventory page {scan['pages']} ({source}) · {count:,} unique messages")


def files_present(root, row, repair):
    try:
        record = message_record(row)
        files = [(row["path"], row["byte_count"], row["sha256"])]
        files.extend((part["path"], part["bytes"], part["sha256"]) for part in record["attachments"])
        return all((root / path).is_file() and (root / path).stat().st_size == size and
                   (not repair or digest((root / path).read_bytes()) == sha)
                   for path, size, sha in files)
    except OSError:
        return False


def download(root, db, gmail, repair, progress):
    total = db.execute("SELECT count(*) FROM inventory").fetchone()[0]
    done = db.execute("SELECT count(*) FROM inventory WHERE status = 'saved'").fetchone()[0]
    missing = 0
    last_id = ""
    last_update = monotonic()
    progress(f"Downloading · {done:,}/{total:,} already saved in this run")
    while True:
        batch = db.execute("""
            SELECT * FROM inventory WHERE status != 'saved' AND id > ?
            ORDER BY id LIMIT 500
        """, (last_id,)).fetchall()
        if not batch:
            break
        for item in batch:
            message_id, thread_id, draft_id = (item[key] for key in ("id", "thread_id", "draft_id"))
            last_id = message_id
            archived = db.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if archived and archived["thread_id"] == thread_id and archived["draft_id"] == draft_id \
                    and files_present(root, archived, repair):
                with db:
                    db.execute("UPDATE inventory SET status = 'saved', error = NULL WHERE id = ?", (message_id,))
            else:
                try:
                    if draft_id:
                        draft = gmail.draft(draft_id)
                        if draft["id"] != draft_id or draft["message"]["id"] != message_id:
                            raise GmailError(410, "get draft version")
                        message = draft["message"]
                    else:
                        message = gmail.message(message_id)
                    if message["id"] != message_id or message["threadId"] != thread_id:
                        raise ArchiveError("Message or thread identifier changed during export. Refresh the inventory.")
                    save_message(root, db, message, draft_id)
                except GmailError as exc:
                    if exc.status not in {404, 410}:
                        raise
                    with db:
                        db.execute("UPDATE inventory SET status = 'missing', error = ? WHERE id = ?",
                                   (str(exc), message_id))
                    missing += 1
                    continue
            done += 1
            if done % 25 == 0 or monotonic() - last_update >= 10:
                progress(f"Downloading · {done:,}/{total:,} saved")
                last_update = monotonic()
    progress(f"Download pass finished · {done:,}/{total:,} saved, {missing:,} unavailable")
    return missing


def export_archive(root, db, gmail, refresh=False, repair=False, progress=print):
    profile = gmail.profile()
    check_account(db, profile)
    invalidate_verification(root)
    scan = setting(db, "scan")
    if not scan or scan.get("finished_at") or refresh or repair:
        scan = start_inventory(db, gmail, profile)
    try:
        try:
            inventory(db, gmail, scan, progress)
        except GmailError as exc:
            if exc.status != 400 or not scan["token"]:
                raise
            progress("Gmail rejected the saved page token. Restarting inventory and reusing saved originals.")
            profile = gmail.profile()
            check_account(db, profile)
            scan = start_inventory(db, gmail, profile)
            inventory(db, gmail, scan, progress)
        missing = download(root, db, gmail, repair, progress)
        with db:
            scan["finished_at"] = now()
            set_setting(db, "scan", scan)
    finally:
        write_manifest(root, db)
    return missing == 0


def invalidate_verification(root):
    report = {"verified": False, "reason": "Export or verification in progress", "checked_at": now()}
    atomic_write(root / "manifests" / "verification.json", (json_text(report) + "\n").encode())


def live_inventory(gmail, progress):
    found = {}
    conflicts = set()
    for source in ("messages", "drafts"):
        token = None
        seen_tokens = set()
        while True:
            entries, token = page_entries(gmail, source, token)
            for message_id, thread_id, draft_id in entries:
                previous = found.get(message_id)
                if previous:
                    if previous[0] != thread_id or previous[1] and draft_id and previous[1] != draft_id:
                        conflicts.add(message_id)
                    draft_id = draft_id or previous[1]
                found[message_id] = (thread_id, draft_id)
            progress(f"Checking Gmail coverage · {len(found):,} unique messages")
            if not token:
                break
            if token in seen_tokens:
                raise ArchiveError(f"Gmail repeated a {source} page token.")
            seen_tokens.add(token)
    return found, sorted(conflicts)


def check_local(root, db):
    integrity = [row[0] for row in db.execute("PRAGMA integrity_check")]
    result = verify_files(root, (message_record(row) for row in db.execute("SELECT * FROM messages ORDER BY id")))
    result["database_integrity"] = integrity
    return result


def verify_archive(root, db, gmail, progress=print):
    if not setting(db, "scan"):
        raise ArchiveError("Run download before verifying the archive.")
    invalidate_verification(root)
    before = gmail.profile()
    account = check_account(db, before)
    live, conflicts = live_inventory(gmail, progress)
    after = gmail.profile()
    check_account(db, after)
    # Gmail identifies a mailbox version by historyId. Require a stable live scan.
    stable = before["historyId"] == after["historyId"]
    archived = {
        row["id"]: (row["thread_id"], row["draft_id"])
        for row in db.execute("SELECT id, thread_id, draft_id FROM messages")
    }
    listed = {
        row["id"]: (row["thread_id"], row["draft_id"])
        for row in db.execute("SELECT id, thread_id, draft_id FROM inventory")
    }
    missing = sorted(live.keys() - archived.keys())
    metadata_mismatches = sorted(mid for mid in live.keys() & archived.keys() if live[mid] != archived[mid])
    inventory_differences = sorted(mid for mid in live.keys() | listed.keys() if live.get(mid) != listed.get(mid))
    previously_unavailable = [dict(row) for row in db.execute("SELECT * FROM observed ORDER BY id")
                              if row["id"] not in live and row["id"] not in archived]
    progress(f"Checking local originals and attachments · {len(archived):,} messages")
    local = check_local(root, db)
    integrity_verified = (
        stable and not conflicts and not missing and not metadata_mismatches
        and not inventory_differences and not local["issues"] and local["database_integrity"] == ["ok"]
        and bool(setting(db, "scan").get("finished_at"))
    )
    verified = integrity_verified and not local["mime_warnings"]
    report = {
        "verified": verified, "integrity_verified": integrity_verified,
        "checked_at": now(), "account": account,
        "archive_sha256": archive_fingerprint(db),
        "gmail_snapshot_history_id": after["historyId"], "gmail_stable_during_scan": stable,
        "gmail_ids": sorted(live), "gmail_count": len(live), "gmail_conflicts": conflicts,
        "missing_from_archive": missing, "metadata_mismatches": metadata_mismatches,
        "inventory_differences": inventory_differences,
        "archived_no_longer_in_gmail": sorted(archived.keys() - live.keys()),
        "previously_listed_now_unavailable": previously_unavailable,
        "local": local,
    }
    atomic_write(root / "manifests" / "verification.json", (json_text(report) + "\n").encode())
    status = ("passed" if verified else "passed file checks, MIME review pending"
              if integrity_verified else "needs attention")
    progress(f"Verification {status} · "
             f"{len(live):,} in Gmail, {len(missing):,} missing, {len(inventory_differences):,} inventory differences, "
             f"{len(local['issues']):,} local issues, {len(local['mime_warnings']):,} original MIME warnings")
    if previously_unavailable:
        progress(f"{len(previously_unavailable):,} previously listed messages or draft versions disappeared before export."
                 " See the verification report.")
    return verified
