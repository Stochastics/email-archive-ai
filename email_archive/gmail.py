"""Read-only Gmail transport and desktop OAuth."""

import json
import random
import re
import time
from email.utils import parsedate_to_datetime
from urllib.parse import quote

from .storage import ArchiveError, atomic_write


SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
RETRY_CODES = {408, 429, 500, 502, 503, 504}
RATE_LIMIT_REASONS = {
    "rateLimitExceeded", "userRateLimitExceeded", "backendError",
    "RATE_LIMIT_EXCEEDED", "USER_RATE_LIMIT_EXCEEDED",
}


class GmailError(ArchiveError):
    def __init__(self, status, operation, reasons=()):
        self.status = status
        detail = f" ({', '.join(reasons)})" if reasons else ""
        super().__init__(f"Gmail {operation} returned HTTP {status}{detail}.")


def error_reasons(response):
    try:
        error = response.json().get("error", {})
        candidates = [item.get("reason") for field in ("errors", "details")
                      for item in (error.get(field) or []) if isinstance(item, dict)]
        candidates.append(error.get("status"))
    except (ValueError, AttributeError, TypeError):
        return ()
    return tuple(dict.fromkeys(value for value in candidates
                               if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", value)))


class Gmail:
    def __init__(self, session, attempts=7, sleep=time.sleep, transport_errors=(OSError,), refresh_errors=()):
        self.session = session
        self.attempts = attempts
        self.sleep = sleep
        self.transport_errors = transport_errors
        self.refresh_errors = refresh_errors

    def get(self, operation, path, **params):
        for attempt in range(self.attempts):
            retry_after = None
            try:
                response = self.session.get(f"{API}/{path}", params=params, timeout=(15, 120))
                if response.ok:
                    try:
                        return response.json()
                    except ValueError:
                        error = ArchiveError(f"Gmail {operation} returned invalid JSON.")
                else:
                    reasons = error_reasons(response)
                    error = GmailError(response.status_code, operation, reasons)
                    if response.status_code == 401:
                        raise ArchiveError("Gmail authorization expired. Run auth --reauthorize.")
                    limited = response.status_code == 403 and RATE_LIMIT_REASONS.intersection(reasons)
                    if response.status_code not in RETRY_CODES and not limited:
                        raise error
                    retry_after = response.headers.get("Retry-After")
            except self.refresh_errors as exc:
                if not exc.retryable:
                    raise ArchiveError("Gmail authorization expired or was revoked. Run auth --reauthorize.") from None
                error = ArchiveError(f"Gmail {operation} could not refresh authorization.")
            except self.transport_errors:
                error = ArchiveError(f"Gmail {operation} failed due to a connection error or timeout.")
            if attempt == self.attempts - 1:
                raise error
            delay = 0
            if retry_after:
                try:
                    delay = float(retry_after) if retry_after.isdecimal() else (
                        parsedate_to_datetime(retry_after).timestamp() - time.time()
                    )
                except (ValueError, OverflowError):
                    pass
            self.sleep(max(delay, min(60, 2 ** attempt) + random.random()))

    def profile(self):
        return self.get("profile", "profile")

    def labels(self):
        return self.get("list labels", "labels")["labels"]

    def list_page(self, source, token):
        params = {"includeSpamTrash": "true", "maxResults": 500}
        if token:
            params["pageToken"] = token
        return self.get(f"list {source}", source, **params)

    def message(self, message_id):
        return self.get("get message", f"messages/{quote(message_id, safe='')}", format="raw")

    def draft(self, draft_id):
        return self.get("get draft", f"drafts/{quote(draft_id, safe='')}", format="raw")


def connect(root, interactive=False, reauthorize=False, verify_account=None):
    try:
        from google.auth.exceptions import RefreshError, TransportError
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from requests.exceptions import ChunkedEncodingError, ConnectionError, Timeout
    except ImportError:
        raise ArchiveError("Install Gmail dependencies with python -m pip install -r requirements.txt.") from None

    token = root / "secrets" / "token.json"
    client = root / "secrets" / "credentials.json"
    new_token = interactive and (reauthorize or not token.exists())
    if new_token:
        if not client.is_file():
            raise ArchiveError(f"Save your desktop OAuth client file to {client}.")
        try:
            flow = InstalledAppFlow.from_client_secrets_file(client, scopes=[SCOPE])
            creds = flow.run_local_server(
                host="127.0.0.1", port=0, access_type="offline", prompt="consent"
            )
        except Exception as exc:
            raise ArchiveError(f"Desktop authorization failed ({type(exc).__name__}).") from None
        if set(creds.granted_scopes or creds.scopes or ()) != {SCOPE} or not creds.refresh_token:
            raise ArchiveError("Google did not return a refresh token limited to Gmail read-only access.")
    else:
        if not token.is_file():
            raise ArchiveError("Run auth to connect your Gmail account first.")
        try:
            info = json.loads(token.read_bytes())
            scopes = info.get("scopes", [])
            if set(scopes) != {SCOPE}:
                raise ArchiveError("Stored Gmail scopes differ from gmail.readonly. Run auth --reauthorize.")
            creds = Credentials.from_authorized_user_info(info, scopes=[SCOPE])
        except (ValueError, TypeError, AttributeError):
            raise ArchiveError("The local OAuth token is invalid. Run auth --reauthorize.") from None
    gmail = Gmail(AuthorizedSession(creds),
                 transport_errors=(ConnectionError, Timeout, ChunkedEncodingError, TransportError),
                 refresh_errors=(RefreshError,))
    if verify_account:
        verify_account(gmail.profile())
    if new_token:
        atomic_write(token, creds.to_json().encode())
    return gmail
