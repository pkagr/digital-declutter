"""Copy the messages under a Gmail label into an Outlook.com / Hotmail folder over IMAP.

Full messages are appended with their original date and read state. Copied IDs are recorded in
the cache so reruns never create duplicates. Gmail is never changed: trash the originals separately
after checking the destination.
"""
from __future__ import annotations

import imaplib
import sqlite3
import threading
from collections.abc import Sequence

from ..config import Settings
from ..util import load_env
from . import gmail_imap
from .base import Progress, check_stop, no_progress

OUTLOOK_IMAP_HOST = "outlook.office365.com"
OUTLOOK_AUTHORITY = "https://login.microsoftonline.com/consumers"
OUTLOOK_SCOPES = ["https://outlook.office.com/IMAP.AccessAsUser.All"]
COPY_CHUNK = 50


def _msal(settings: Settings, client_id: str):
    import msal

    cache = msal.SerializableTokenCache()
    token_path = settings.token_path("outlook")
    if token_path.exists():
        cache.deserialize(token_path.read_text())
    return msal.PublicClientApplication(client_id, authority=OUTLOOK_AUTHORITY, token_cache=cache), cache


def _save_cache(settings: Settings, cache) -> None:
    if cache.has_state_changed:
        token_path = settings.token_path("outlook")
        tmp = token_path.with_suffix(".tmp")
        tmp.write_text(cache.serialize())
        tmp.chmod(0o600)
        tmp.replace(token_path)


def silent_token(settings: Settings, client_id: str, scopes: list[str] | None = None) -> str | None:
    """An access token from the cached Microsoft sign-in, or None if the user must sign in again.
    scopes: Outlook mail (default) or e.g. OneDrive's Files.ReadWrite; each needs its own consent."""
    app, cache = _msal(settings, client_id)
    accounts = app.get_accounts()
    result = app.acquire_token_silent(scopes or OUTLOOK_SCOPES, account=accounts[0]) if accounts else None
    if result and "access_token" in result:
        _save_cache(settings, cache)
        return result["access_token"]
    return None


def start_device_sign_in(settings: Settings, client_id: str,
                         scopes: list[str] | None = None) -> tuple[dict, threading.Thread, dict]:
    """Begin Microsoft's device-code sign-in. Returns the flow (code, URL), the waiting thread, and a
    status dict the thread fills in with "ok" or "error" when the user finishes in the browser."""
    app, cache = _msal(settings, client_id)
    flow = app.initiate_device_flow(scopes=scopes or OUTLOOK_SCOPES)
    if "user_code" not in flow:
        raise RuntimeError(f"Could not start Microsoft sign-in: {flow.get('error_description', flow)}")
    status: dict = {}

    def wait() -> None:
        result = app.acquire_token_by_device_flow(flow)
        if "access_token" in result:
            _save_cache(settings, cache)
            status["ok"] = True
        else:
            status["error"] = result.get("error_description") or result.get("error") or "Sign-in failed."

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    return flow, thread, status


def outlook_access_token(settings: Settings, client_id: str, show=print) -> str:
    """Microsoft device-code sign-in (command line); the refresh token is cached (mode 600)."""
    token = silent_token(settings, client_id)
    if token:
        return token
    flow, thread, status = start_device_sign_in(settings, client_id)
    show(flow["message"])
    thread.join()
    if "ok" not in status:
        raise RuntimeError(f"Microsoft sign-in failed: {status.get('error')}")
    token = silent_token(settings, client_id)
    if not token:
        raise RuntimeError("Microsoft sign-in did not return a token.")
    return token


def outlook_login(settings: Settings, show=print):
    env = load_env(settings.env_path)
    address, client_id = env.get("OUTLOOK_ADDRESS", ""), env.get("OUTLOOK_CLIENT_ID", "")
    if not address or not client_id:
        raise RuntimeError(f"Set OUTLOOK_ADDRESS and OUTLOOK_CLIENT_ID in {settings.env_path} (see README).")
    token = outlook_access_token(settings, client_id, show)
    imap = imaplib.IMAP4_SSL(OUTLOOK_IMAP_HOST)
    imap.authenticate("XOAUTH2", lambda _: f"user={address}\x01auth=Bearer {token}\x01\x01".encode())
    return imap, address


def copy_messages(src, dst, folder: str, conn: sqlite3.Connection, dest_key: str, uids: Sequence[int],
                  progress: Progress = no_progress, stop: threading.Event | None = None) -> tuple[int, int]:
    """APPEND each source message (date and read state kept) to dst; skip ones copied before."""
    copied_before = {r[0] for r in conn.execute("SELECT msgid FROM copied WHERE dest = ?", (dest_key,))}
    copied = skipped = done_before = 0
    shown = folder.strip('"')
    progress(f"Copying to {shown}", 0, len(uids))
    for i in range(0, len(uids), COPY_CHUNK):
        check_stop(stop)
        chunk = uids[i:i + COPY_CHUNK]
        typ, data = src.uid("FETCH", ",".join(map(str, chunk)), "(X-GM-MSGID FLAGS INTERNALDATE BODY.PEEK[])")
        if typ != "OK":
            raise RuntimeError(f"Gmail FETCH failed for UIDs {chunk[0]}..{chunk[-1]}")
        for rec in gmail_imap.parse_fetch(data):
            msgid = format(rec["msgid"], "x")
            if msgid in copied_before:
                skipped += 1
                continue
            flags = "(\\Seen)" if "\\Seen" in rec["flags"] else None
            typ, resp = dst.append(folder, flags, imaplib.Time2Internaldate(rec["ts"]), rec["header"])
            if typ != "OK":
                raise RuntimeError(f"Upload to {folder} failed: {resp}")
            conn.execute("INSERT OR IGNORE INTO copied(msgid, dest) VALUES (?, ?)", (msgid, dest_key))
            copied_before.add(msgid)
            copied += 1
            progress(f"Copying to {shown}", min(i + copied + skipped - done_before, len(uids)), len(uids))
        conn.commit()
        done_before = copied + skipped
        progress(f"Copying to {shown}", i + len(chunk), len(uids))
    return copied, skipped


def copy_label(settings: Settings, conn: sqlite3.Connection, gmail_label: str, folder: str,
               progress: Progress = no_progress, stop: threading.Event | None = None,
               show=print) -> tuple[int, int]:
    src = gmail_imap.login(settings)
    try:
        typ, _ = src.select(f'"{gmail_label}"', readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Gmail label '{gmail_label}' not found over IMAP.")
        _typ, data = src.uid("SEARCH", None, "ALL")
        uids = [int(u) for u in (data[0] or b"").split()]
        dst, address = outlook_login(settings, show)
        try:
            _typ, existing = dst.list('""', f'"{folder}"')
            if not existing or existing == [None]:
                dst.create(f'"{folder}"')
            return copy_messages(src, dst, f'"{folder}"', conn, f"{address.lower()}/{folder}", uids,
                                 progress, stop)
        finally:
            dst.logout()
    finally:
        src.logout()
