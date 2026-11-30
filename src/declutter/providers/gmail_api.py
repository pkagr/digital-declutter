"""Gmail through the official API. Read-only and modify access use separate OAuth tokens.

Only reversible operations exist here: metadata reads, adding labels, and moving to Trash.
There is deliberately no permanent delete.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence

from .. import store
from ..config import X_FROM, Settings
from ..util import chunked
from .base import Progress, check_stop, no_progress

SCOPE_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
SCOPE_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
TOKEN_NAMES = {SCOPE_READONLY: "readonly", SCOPE_MODIFY: "modify"}

# messages.get costs 5 quota units. Sustained throughput above ~5.5 msgs/s has been seen to trigger
# 403 rateLimitExceeded on new Cloud projects, so the metadata scan paces at 10 messages every 2 s.
BATCH_SIZE = 10
BATCH_INTERVAL = 2.0
MODIFY_BATCH_SIZE = 1000  # messages.batchModify accepts up to 1,000 ids per call
MAX_RETRIES = 6
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded"}
METADATA_HEADERS = ["From", "Subject", "List-Unsubscribe"]

log = logging.getLogger(__name__)


class AuthError(RuntimeError):
    pass


def is_retryable(exception) -> bool:
    from googleapiclient.errors import HttpError

    if not isinstance(exception, HttpError):
        return False
    status = exception.resp.status
    if status in RETRYABLE_STATUS:
        return True
    if status == 403:
        details = getattr(exception, "error_details", None) or []
        reasons = {d.get("reason") for d in details if isinstance(d, dict)}
        return bool(reasons & RATE_LIMIT_REASONS) or any(r in str(exception) for r in RATE_LIMIT_REASONS)
    return False


def run_batched(service, ids: Sequence[str], make_request: Callable[[str], object],
                on_success: Callable[[str, dict], None]) -> list[str]:
    """Run per-message requests in HTTP batches, retrying throttled items. Returns ids that failed."""
    from googleapiclient.errors import HttpError

    pending, attempt = list(ids), 0
    failed: list[str] = []
    while pending and attempt <= MAX_RETRIES:
        retry: list[str] = []

        def callback(request_id, response, exception, retry=retry):
            if exception is None:
                on_success(request_id, response or {})
            elif is_retryable(exception):
                retry.append(request_id)
            elif isinstance(exception, HttpError) and exception.resp.status == 404:
                on_success(request_id, {})  # message no longer exists
            else:
                log.warning("Request for message %s failed: %s", request_id, exception)
                failed.append(request_id)

        batch = service.new_batch_http_request(callback=callback)
        for mid in pending:
            batch.add(make_request(mid), request_id=mid)
        batch.execute()
        pending = retry
        if pending:
            attempt += 1
            time.sleep(min(2 ** (attempt + 1), 60))
    if pending:
        log.warning("Giving up on %d throttled messages for now; rerun to retry them.", len(pending))
    return failed + pending


def batch_modify_with_retry(msgs, ids: list[str], add_label: str = "", remove_label: str = "") -> bool:
    body: dict = {"ids": ids}
    if add_label:
        body["addLabelIds"] = [add_label]
    if remove_label:
        body["removeLabelIds"] = [remove_label]
    for attempt in range(MAX_RETRIES + 1):
        try:
            msgs.batchModify(userId="me", body=body).execute()
            return True
        except Exception as exc:  # noqa: BLE001 - retry throttling, report anything else
            if attempt < MAX_RETRIES and is_retryable(exc):
                time.sleep(min(2 ** (attempt + 2), 60))
                continue
            log.warning("Changing labels (%s) on a batch of %d messages failed: %s", body, len(ids), exc)
            return False
    return False


class GmailApi:
    name = "gmail"

    def __init__(self, settings: Settings, service_factory: Callable[[str], object] | None = None):
        self.settings = settings
        self._factory = service_factory or self._build_service
        # httplib2 connections are not thread-safe, and the web UI serves requests on several threads.
        self._local = threading.local()
        self._creds: dict[str, object] = {}
        self._creds_lock = threading.Lock()

    # ------------------------------------------------------------ auth

    def service(self, scope: str = SCOPE_READONLY):
        services = getattr(self._local, "services", None)
        if services is None:
            services = self._local.services = {}
        if scope == SCOPE_READONLY and SCOPE_MODIFY in services:
            return services[SCOPE_MODIFY]
        if scope not in services:
            services[scope] = self._factory(scope)
        return services[scope]

    def has_token(self, scope: str) -> bool:
        return self.settings.token_path(TOKEN_NAMES[scope]).exists()

    def _build_service(self, scope: str):
        import httplib2
        from google_auth_httplib2 import AuthorizedHttp
        from googleapiclient.discovery import build

        class XFromHttp(AuthorizedHttp):
            def request(self, uri, method="GET", body=None, headers=None, **kwargs):
                headers = dict(headers or {})
                headers.setdefault("X-From", X_FROM)
                return super().request(uri, method, body=body, headers=headers, **kwargs)

        creds = self._credentials(scope)
        return build("gmail", "v1", http=XFromHttp(creds, http=httplib2.Http(timeout=60)),
                     cache_discovery=False)

    def _credentials(self, scope: str):
        """Load (or sign in for) one shared credential per scope; thread-safe, token saved atomically."""
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow

        with self._creds_lock:
            creds = self._creds.get(scope)
            if creds and creds.valid:
                return creds
            token_path = self.settings.token_path(TOKEN_NAMES[scope])
            if creds is None and token_path.exists():
                creds = Credentials.from_authorized_user_file(str(token_path), [scope])
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            if not creds or not creds.valid:
                if not self.settings.credentials_path.exists():
                    raise AuthError(f"Missing {self.settings.credentials_path}. Download your OAuth Desktop "
                                    "client JSON from Google Cloud Console and save it there (see README).")
                flow = InstalledAppFlow.from_client_secrets_file(str(self.settings.credentials_path), [scope])
                creds = flow.run_local_server(port=0)
            tmp = token_path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(creds.to_json())
            os.replace(tmp, token_path)
            self._creds[scope] = creds
            return creds

    # ------------------------------------------------------------ reads

    def list_ids(self, query: str | None, progress: Progress = no_progress,
                 include_spam_trash: bool = False, scope: str = SCOPE_READONLY) -> list[str]:
        service = self.service(scope)
        ids, page_token = [], None
        while True:
            resp = service.users().messages().list(
                userId="me", q=query or None, maxResults=500, pageToken=page_token,
                includeSpamTrash=include_spam_trash,
            ).execute(num_retries=MAX_RETRIES)
            ids.extend(m["id"] for m in resp.get("messages", []))
            page_token = resp.get("nextPageToken")
            progress("Listing messages", len(ids), 0)
            if not page_token:
                return ids

    def scan(self, conn: sqlite3.Connection, query: str | None = None, resume_only: bool = False,
             progress: Progress = no_progress, stop: threading.Event | None = None) -> int:
        """Cache metadata for every message (including Spam and Trash). Resumable."""
        if not resume_only:
            ids = self.list_ids(query, progress, include_spam_trash=True)
            conn.executemany("INSERT OR IGNORE INTO ids(id) VALUES (?)", ((i,) for i in ids))
            conn.commit()
        todo = [r[0] for r in conn.execute("SELECT id FROM ids WHERE fetched = 0")]
        service = self.service(SCOPE_READONLY)
        msgs = service.users().messages()
        done = 0

        def on_success(mid: str, msg: dict) -> None:
            if msg:
                store.store_message(conn, msg)
            else:
                conn.execute("DELETE FROM ids WHERE id = ?", (mid,))

        def make_request(mid: str):
            return msgs.get(userId="me", id=mid, format="metadata", metadataHeaders=METADATA_HEADERS)

        progress("Fetching metadata", 0, len(todo))
        for chunk in chunked(todo, BATCH_SIZE):
            check_stop(stop)
            t0 = time.time()
            failed = run_batched(service, chunk, make_request, on_success)
            conn.commit()
            done += len(chunk) - len(failed)
            progress("Fetching metadata", done, len(todo))
            time.sleep(max(0.0, BATCH_INTERVAL - (time.time() - t0)))
        return done

    def attachment_names(self, message_id: str) -> list[dict]:
        """File names and sizes of a message's attachments (fetched on demand, never stored)."""
        msg = self.service(SCOPE_READONLY).users().messages().get(
            userId="me", id=message_id, format="full",
            fields="payload(filename,mimeType,body/size,parts)").execute()
        out: list[dict] = []

        def walk(part: dict) -> None:
            if part.get("filename"):
                out.append({"name": part["filename"], "mime": part.get("mimeType", ""),
                            "size": part.get("body", {}).get("size", 0)})
            for p in part.get("parts", []) or []:
                walk(p)

        walk(msg.get("payload", {}))
        return out

    def get_full(self, message_id: str) -> dict:
        """The whole message (for viewing only; never stored)."""
        return self.service(SCOPE_READONLY).users().messages().get(
            userId="me", id=message_id, format="full").execute()

    def get_raw(self, message_id: str) -> tuple[bytes, dict]:
        """The original RFC 822 bytes, plus labelIds/threadId/internalDate."""
        from ..viewer import b64url

        msg = self.service(SCOPE_READONLY).users().messages().get(
            userId="me", id=message_id, format="raw").execute()
        return b64url(msg["raw"]), msg

    def insert(self, raw: bytes, label_ids: Sequence[str], thread_id: str = "") -> dict:
        """Add a message to the mailbox as if it had been received (nothing is sent), keeping the date
        from its Date header. Returns the new message's metadata (for the local cache)."""
        import base64

        msgs = self.service(SCOPE_MODIFY).users().messages()
        body: dict = {"raw": base64.urlsafe_b64encode(raw).decode(), "labelIds": list(label_ids)}
        if thread_id:
            body["threadId"] = thread_id
        new = msgs.insert(userId="me", body=body, internalDateSource="dateHeader").execute()
        return msgs.get(userId="me", id=new["id"], format="metadata",
                        metadataHeaders=["From", "Subject", "List-Unsubscribe"]).execute()

    def get_attachment(self, message_id: str, attachment_id: str) -> bytes:
        from ..viewer import b64url

        data = self.service(SCOPE_READONLY).users().messages().attachments().get(
            userId="me", messageId=message_id, id=attachment_id).execute()
        return b64url(data.get("data", ""))

    # ------------------------------------------------------------ reversible writes

    def trash(self, conn: sqlite3.Connection, ids: Sequence[str], progress: Progress = no_progress,
              stop: threading.Event | None = None) -> tuple[int, int]:
        """Add the TRASH label (recoverable for 30 days, same as messages.trash), 1,000 per call."""
        msgs = self.service(SCOPE_MODIFY).users().messages()
        moved = failed = 0
        for chunk in chunked(list(ids), MODIFY_BATCH_SIZE):
            check_stop(stop)
            t0 = time.time()
            if batch_modify_with_retry(msgs, list(chunk), "TRASH"):
                moved += len(chunk)
                store.mark_trashed(conn, chunk)
                conn.commit()
            else:
                failed += len(chunk)
            progress("Moving to Trash", moved, len(ids))
            if moved + failed < len(ids):
                time.sleep(max(0.0, BATCH_INTERVAL - (time.time() - t0)))
        return moved, failed

    def ensure_label(self, name: str) -> str:
        labels = self.service(SCOPE_MODIFY).users().labels()
        for lbl in labels.list(userId="me").execute().get("labels", []):
            if lbl["name"].lower() == name.lower():
                return lbl["id"]
        return labels.create(userId="me", body={"name": name, "labelListVisibility": "labelShow",
                                                "messageListVisibility": "show"}).execute()["id"]

    def unstar(self, ids: Sequence[str]) -> int:
        """Remove the star (reversible: star again in Gmail). Returns how many were changed."""
        msgs = self.service(SCOPE_MODIFY).users().messages()
        return sum(len(chunk) for chunk in chunked(list(ids), MODIFY_BATCH_SIZE)
                   if batch_modify_with_retry(msgs, list(chunk), remove_label="STARRED"))

    def add_label(self, ids: Sequence[str], name: str, progress: Progress = no_progress,
                  stop: threading.Event | None = None) -> int:
        label_id = self.ensure_label(name)
        msgs = self.service(SCOPE_MODIFY).users().messages()
        done = 0
        for chunk in chunked(list(ids), MODIFY_BATCH_SIZE):
            check_stop(stop)
            if batch_modify_with_retry(msgs, list(chunk), label_id):
                done += len(chunk)
            progress(f"Labelling '{name}'", done, len(ids))
            time.sleep(BATCH_INTERVAL)
        return done
