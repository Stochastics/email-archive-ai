import base64
import json
import tempfile
import unittest
from contextlib import closing
from email import policy
from email.message import EmailMessage
from pathlib import Path

from email_archive.exporter import export_archive, verify_archive
from email_archive.gmail import GmailError
from email_archive.storage import ArchiveError, database


def synthetic(message_id, thread="thread1", labels=("INBOX",), attachment=False):
    mail = EmailMessage(policy=policy.SMTP)
    mail["From"] = "sender@example.invalid"
    mail["To"] = "archive@example.invalid"
    mail["Date"] = "Tue, 01 Apr 2025 12:01:00 +0000"
    mail["Subject"] = f"Synthetic {message_id}"
    mail["Message-ID"] = f"<{message_id}@example.invalid>"
    mail["X-Test-Header"] = "Original header"
    mail.set_content(f"Test message {message_id}")
    if attachment:
        mail.add_attachment(b"\x00\xfftest", maintype="application", subtype="octet-stream",
                            filename="../../synthetic.bin")
    raw = mail.as_bytes()
    return {
        "id": message_id, "threadId": thread, "labelIds": list(labels), "historyId": "99",
        "internalDate": "1743508860000", "raw": base64.urlsafe_b64encode(raw).decode().rstrip("="),
    }, raw


class FakeGmail:
    def __init__(self):
        self.email = "archive@example.invalid"
        self.history = "100"
        self.records = {}
        for mid, labels in (("a", ["INBOX"]), ("b", ["SENT"]), ("c", ["SPAM"]), ("d", ["TRASH"]),
                            ("e", ["DRAFT"]), ("f", ["DRAFT"])):
            self.records[mid] = synthetic(mid, labels=labels, attachment=mid == "a")
        self.message_ids = ["a", "b", "c", "d", "e"]
        self.drafts = {"draft1": "e", "draft2": "f"}
        self.calls = []
        self.interrupt_listing = False
        self.invalid_token = False
        self.interrupt_id = None

    def profile(self):
        return {"emailAddress": self.email, "historyId": self.history}

    def labels(self):
        return [{"id": "INBOX", "name": "INBOX"}]

    def list_page(self, source, token):
        self.calls.append((source, token))
        if source == "messages":
            if token == "second":
                if self.interrupt_listing:
                    self.interrupt_listing = False
                    raise ArchiveError("Synthetic interrupted listing")
                if self.invalid_token:
                    self.invalid_token = False
                    raise GmailError(400, "list messages")
                return {"messages": [self.summary(mid) for mid in self.message_ids[2:]]}
            return {"messages": [self.summary(mid) for mid in self.message_ids[:2]],
                    "nextPageToken": "second"}
        return {"drafts": [{"id": did, "message": self.summary(mid)} for did, mid in self.drafts.items()]}

    def summary(self, mid):
        return {field: self.records[mid][0][field] for field in ("id", "threadId")}

    def message(self, mid):
        self.calls.append(("get", mid))
        if mid == self.interrupt_id:
            self.interrupt_id = None
            raise ArchiveError("Synthetic interruption")
        if mid not in self.records:
            raise GmailError(404, "get message")
        return self.records[mid][0]

    def draft(self, did):
        self.calls.append(("draft", did))
        return {"id": did, "message": self.records[self.drafts[did]][0]}


class ExportTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        self.db = self.enterContext(closing(database(self.root)))
        self.gmail = FakeGmail()

    def download(self, **options):
        return export_archive(self.root, self.db, self.gmail, progress=lambda _: None, **options)

    def verify(self):
        return verify_archive(self.root, self.db, self.gmail, progress=lambda _: None)

    def test_download_verify_and_repair(self):
        self.assertTrue(self.download())
        self.assertTrue(self.verify())
        self.assertEqual(self.gmail.calls.count(("draft", "draft1")), 1)
        self.assertNotIn(("get", "e"), self.gmail.calls)
        rows = self.db.execute("SELECT * FROM messages ORDER BY id").fetchall()
        self.assertEqual(len(rows), 6)
        for row in rows:
            self.assertEqual((self.root / row["path"]).read_bytes(), self.gmail.records[row["id"]][1])
            self.assertEqual(row["thread_id"], "thread1")
            self.assertEqual(row["internal_date_ms"], 1743508860000)
        part = json.loads(rows[0]["attachments"])[0]
        self.assertEqual(part["filename"], "../../synthetic.bin")
        path = self.root / part["path"]
        self.assertEqual(path.read_bytes(), b"\x00\xfftest")
        path.write_bytes(b"broken")
        self.assertFalse(self.verify())
        self.assertTrue(self.download(repair=True))
        self.assertTrue(self.verify())
        self.assertEqual(self.gmail.calls.count(("get", "a")), 2)
        self.assertEqual(self.gmail.calls.count(("get", "b")), 1)

    def test_resumes_listing_and_download(self):
        self.gmail.interrupt_listing = True
        with self.assertRaises(ArchiveError):
            self.download()
        self.gmail.interrupt_id = "b"
        with self.assertRaises(ArchiveError):
            self.download()
        self.assertTrue(self.download())
        self.assertEqual(self.gmail.calls.count(("messages", None)), 1)
        self.assertEqual(self.gmail.calls.count(("messages", "second")), 2)
        self.assertEqual(self.gmail.calls.count(("get", "a")), 1)
        self.assertEqual(self.gmail.calls.count(("get", "b")), 2)
        self.assertTrue(self.verify())

    def test_draft_ids_are_preserved_and_used_safely(self):
        draft_id, message_id, thread_id = "draft:r-1", "msg-a:r-1", "thread-a:r-1"
        self.gmail.records[message_id] = synthetic(message_id, thread=thread_id, labels=["DRAFT"],
                                                  attachment=True)
        self.gmail.drafts[draft_id] = message_id
        self.assertTrue(self.download())
        self.assertTrue(self.verify())
        row = self.db.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        self.assertEqual(row["thread_id"], thread_id)
        self.assertEqual(row["draft_id"], draft_id)
        self.assertEqual((self.root / row["path"]).read_bytes(), self.gmail.records[message_id][1])
        self.assertNotIn(":", row["path"])
        self.assertNotIn(":", json.loads(row["attachments"])[0]["path"])

    def test_gmail_mime_warning_is_distinct_from_archive_damage(self):
        metadata, _ = self.gmail.records["a"]
        raw = b"Subject: Missing separator\r\nThis body begins without a blank line\r\n"
        metadata["raw"] = base64.urlsafe_b64encode(raw).decode()
        self.assertTrue(self.download())
        self.assertFalse(self.verify())
        report_path = self.root / "manifests/verification.json"
        report = json.loads(report_path.read_bytes())
        self.assertTrue(report["integrity_verified"])
        self.assertFalse(report["local"]["issues"])
        self.assertEqual([item["id"] for item in report["local"]["mime_warnings"]], ["a"])

        saved = self.db.execute("SELECT path FROM messages WHERE id = 'a'").fetchone()[0]
        (self.root / saved).write_bytes(raw.replace(b"body", b"Body"))
        self.assertFalse(self.verify())
        report = json.loads(report_path.read_bytes())
        self.assertFalse(report["integrity_verified"])
        self.assertIn("SHA-256", report["local"]["issues"][0]["error"])

    def test_stale_page_token_restarts_scan(self):
        self.gmail.interrupt_listing = True
        with self.assertRaises(ArchiveError):
            self.download()
        self.gmail.invalid_token = True
        self.assertTrue(self.download())
        self.assertEqual(self.gmail.calls.count(("messages", None)), 2)

    def test_new_and_disappeared_mail_must_be_reconciled(self):
        self.assertTrue(self.download())
        self.gmail.records["g"] = synthetic("g")
        self.gmail.message_ids.remove("a")
        self.gmail.message_ids.append("g")
        self.assertFalse(self.verify())
        self.assertTrue(self.download())
        self.assertTrue(self.verify())
        report = json.loads((self.root / "manifests/verification.json").read_bytes())
        self.assertEqual(report["archived_no_longer_in_gmail"], ["a"])

    def test_unstable_mailbox_cannot_pass(self):
        self.assertTrue(self.download())
        original = self.gmail.list_page

        def changed(*args):
            self.gmail.history += "0"
            return original(*args)

        self.gmail.list_page = changed
        self.assertFalse(self.verify())

    def test_refuses_another_oauth_account(self):
        self.assertTrue(self.download())
        self.gmail.email = "other@example.invalid"
        with self.assertRaises(ArchiveError):
            self.download()

    def test_reports_draft_version_replaced_while_downloading(self):
        old_draft = self.gmail.draft
        self.gmail.records["g"] = synthetic("g", labels=["DRAFT"])
        self.gmail.draft = lambda did: (
            {"id": did, "message": self.gmail.records["g"][0]} if did == "draft1" else old_draft(did)
        )
        self.assertFalse(self.download())
        self.assertEqual(self.db.execute("SELECT status FROM inventory WHERE id='e'").fetchone()[0], "missing")
        self.assertFalse(self.verify())
        self.gmail.message_ids.remove("e")
        self.gmail.drafts["draft1"] = "g"
        self.assertTrue(self.download())
        self.assertTrue(self.verify())
        report = json.loads((self.root / "manifests/verification.json").read_bytes())
        self.assertEqual([row["id"] for row in report["previously_listed_now_unavailable"]], ["e"])


if __name__ == "__main__":
    unittest.main()
