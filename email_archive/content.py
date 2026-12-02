"""Searchable text derived from canonical messages."""

import re
from html.parser import HTMLParser

from .storage import parse_mail


class HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head", "template"}:
            self.hidden += 1
        elif not self.hidden and tag in {"p", "br", "li", "div", "tr", "blockquote", "section"}:
            self.text.append("\n")

    def handle_endtag(self, tag):
        if self.hidden and tag in {"script", "style", "head", "template"}:
            self.hidden -= 1
        elif not self.hidden and tag in {"td", "th"}:
            self.text.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data)


def visible_text(part):
    try:
        body = part.get_content()
    except (LookupError, ValueError):
        body = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
    if part.get_content_type() == "text/html":
        parser = HTMLText()
        try:
            parser.feed(body)
            parser.close()
            return "".join(parser.text)
        except (AssertionError, ValueError):
            return re.sub(r"<[^>]+>", " ", body)
    return body


def read_content(root, row):
    mail = parse_mail((root / row["path"]).read_bytes())
    body = mail.get_body(preferencelist=("plain", "html"))
    text = visible_text(body).strip() if body else ""
    if not text:
        alternate = mail.get_body(preferencelist=("html",))
        text = visible_text(alternate).strip() if alternate else ""
    return {
        "subject": str(mail.get("Subject", "")),
        "sender": str(mail.get("From", "")),
        "recipients": ", ".join(str(item) for header in ("To", "Cc", "Bcc") for item in mail.get_all(header, [])),
        "body": text,
    }
