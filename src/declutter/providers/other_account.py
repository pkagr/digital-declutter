"""The second mailbox shown next to Gmail on the Move page, where mail is dragged to.

Outlook.com / Hotmail needs a Microsoft sign-in (Microsoft no longer accepts passwords over IMAP), which
in turn needs your own free app registration. Most other providers (Yahoo, iCloud, AOL, Zoho, Fastmail,
another Gmail) accept an app password over IMAP. Mail is copied with IMAP APPEND, keeping the original
date and read state; every copy is recorded, so the same mail is never uploaded twice to one folder.
"""
from __future__ import annotations

import base64
import imaplib
import re
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import dataclass

from ..config import Settings
from ..util import load_env
from . import gmail_imap, outlook
from .base import Progress, check_stop, no_progress

# key: (display name, IMAP host, page where an app password is created)
PROVIDERS = {
    "outlook": ("Outlook.com / Hotmail", outlook.OUTLOOK_IMAP_HOST, ""),
    "yahoo": ("Yahoo Mail", "imap.mail.yahoo.com", "https://login.yahoo.com/myaccount/security/"),
    "icloud": ("iCloud Mail", "imap.mail.me.com", "https://account.apple.com/account/manage"),
    "gmail": ("Another Gmail account", "imap.gmail.com", "https://myaccount.google.com/apppasswords"),
    "aol": ("AOL Mail", "imap.aol.com", "https://login.aol.com/myaccount/security/"),
    "fastmail": ("Fastmail", "imap.fastmail.com", "https://app.fastmail.com/settings/security/apps"),
    "zoho": ("Zoho Mail", "imap.zoho.com", "https://accounts.zoho.com/home#security/app_password"),
    "imap": ("Other provider (IMAP)", "", ""),
}
ID_SEARCH_LIMIT = 20  # above this, map Gmail ids to IMAP UIDs with one FETCH instead of a SEARCH each


class SignInNeeded(Exception):
    """Microsoft sign-in has expired or never happened; the Move page shows the sign-in button."""


@dataclass
class Folder:
    name: str  # full path, e.g. "Archive/Bank"
    leaf: str  # last part, e.g. "Bank"
    depth: int
    count: int | None = None


# ---------------------------------------------------------------- IMAP folder-name helpers

def mutf7_decode(text: str) -> str:
    """IMAP folder names use "modified UTF-7" for non-ASCII characters (RFC 3501 5.1.3)."""
    out, i = [], 0
    while i < len(text):
        if text[i] == "&":
            j = text.find("-", i)
            if j < 0:
                return text
            if j == i + 1:
                out.append("&")
            else:
                chunk = text[i + 1:j].replace(",", "/")
                out.append(base64.b64decode(chunk + "=" * (-len(chunk) % 4)).decode("utf-16-be", "replace"))
            i = j + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def mutf7_encode(text: str) -> str:
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            b64 = base64.b64encode("".join(pending).encode("utf-16-be")).decode().rstrip("=")
            out.append("&" + b64.replace("/", ",") + "-")
            pending.clear()

    for ch in text:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            pending.append(ch)
    flush()
    return "".join(out)


def quote(name: str) -> str:
    encoded = mutf7_encode(name)
    return '"' + encoded.replace("\\", "\\\\").replace('"', '\\"') + '"'


def parse_list(lines: list) -> list[tuple[str, str, list[str]]]:
    """LIST output -> (name, delimiter, flags), skipping folders that can't hold mail."""
    out = []
    for line in lines or []:
        if isinstance(line, tuple):  # name sent as a literal
            meta, name = line[0].decode("utf-8", "replace"), line[1].decode("utf-8", "replace")
            m = re.match(r'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL)', meta)
        else:
            text = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line or "")
            m = re.match(r'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)$', text)
            name = m.group("name").strip() if m else ""
        if not m:
            continue
        flags = m.group("flags").split()
        if "\\Noselect" in flags or "\\NonExistent" in flags:
            continue
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        delim = m.group("delim").strip('"') if m.group("delim") != "NIL" else ""
        out.append((mutf7_decode(name), delim, flags))
    return out


SPECIAL_ORDER = {"inbox": 0, "\\Sent": 1, "\\Archive": 2, "\\Drafts": 3, "\\Junk": 8, "\\Trash": 9}


# ---------------------------------------------------------------- the account

class ImapAccount:
    """An IMAP mailbox reached with an app password, or Outlook.com with a Microsoft sign-in."""

    def __init__(self, settings: Settings, env: dict | None = None):
        env = load_env(settings.env_path) if env is None else env
        self.settings = settings
        self.kind = env.get("DEST_KIND") or ("outlook" if env.get("OUTLOOK_CLIENT_ID") else "")
        if self.kind == "outlook":
            self.address = env.get("OUTLOOK_ADDRESS", "") or env.get("DEST_ADDRESS", "")
            self.host = outlook.OUTLOOK_IMAP_HOST
        else:
            self.address = env.get("DEST_ADDRESS", "") or ("" if self.kind else env.get("OUTLOOK_ADDRESS", ""))
            self.host = env.get("DEST_HOST", "") or PROVIDERS.get(self.kind, ("", "", ""))[1]
        self.client_id = env.get("OUTLOOK_CLIENT_ID", "")
        self.password = env.get("DEST_APP_PASSWORD", "").replace(" ", "")

    @property
    def name(self) -> str:
        return PROVIDERS.get(self.kind, (self.kind,))[0]

    @property
    def configured(self) -> bool:
        if self.kind == "outlook":
            return bool(self.address and self.client_id)
        return bool(self.kind and self.address and self.host and self.password)

    def needs_sign_in(self) -> bool:
        return self.kind == "outlook" and not outlook.silent_token(self.settings, self.client_id)

    def connect(self):
        if not self.configured:
            raise SignInNeeded("The other account is not set up yet.")
        imap = imaplib.IMAP4_SSL(self.host, timeout=60)
        try:
            if self.kind == "outlook":
                token = outlook.silent_token(self.settings, self.client_id)
                if not token:
                    raise SignInNeeded("Sign in to Microsoft again.")
                auth = f"user={self.address}\x01auth=Bearer {token}\x01\x01".encode()
                imap.authenticate("XOAUTH2", lambda _: auth)
            else:
                imap.login(self.address, self.password)
        except imaplib.IMAP4.error as exc:
            imap.shutdown()
            raise gmail_imap.ImapError(f"Could not sign in to {self.address}: {exc}. "
                                       "Check the address and app password.") from exc
        except BaseException:
            imap.shutdown()
            raise
        return imap

    def folders(self, counts: bool = True) -> list[Folder]:
        imap = self.connect()
        try:
            _typ, lines = imap.list()
            found = []
            for name, delim, flags in parse_list(lines):
                parts = name.split(delim) if delim else [name]
                rank = next((v for k, v in SPECIAL_ORDER.items() if k in flags or name.lower() == k), 5)
                folder = Folder(name, parts[-1], len(parts) - 1)
                if counts:
                    typ, data = imap.status(quote(name), "(MESSAGES)")
                    m = re.search(rb"MESSAGES (\d+)", data[0] or b"") if typ == "OK" and data else None
                    folder.count = int(m.group(1)) if m else None
                found.append((rank, name.lower(), folder))
            return [f for _r, _n, f in sorted(found, key=lambda t: (t[0], t[1]))]
        finally:
            _logout(imap)

    def create_folder(self, name: str) -> None:
        imap = self.connect()
        try:
            typ, data = imap.create(quote(name))
            if typ != "OK":
                raise gmail_imap.ImapError(f"Could not create folder {name}: {data}")
        finally:
            _logout(imap)

    def messages(self, folder: str, limit: int = 50) -> list[dict]:
        """The newest messages in a folder, for a quick look at what is already there."""
        imap = self.connect()
        try:
            typ, _ = imap.select(quote(folder), readonly=True)
            if typ != "OK":
                raise gmail_imap.ImapError(f"Folder {folder} was not found.")
            _typ, data = imap.uid("SEARCH", None, "ALL")
            uids = (data[0] or b"").split()[-limit:]
            if not uids:
                return []
            _typ, data = imap.uid("FETCH", b",".join(uids).decode(),
                                  "(RFC822.SIZE INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
            out = []
            for rec in gmail_imap.parse_fetch(data or []):
                headers = {h["name"]: h["value"] for h in gmail_imap._decode_headers(rec["header"])}
                out.append({"subject": headers.get("Subject", ""), "sender": headers.get("From", ""),
                            "ts": rec["ts"], "size": rec["size"]})
            return sorted(out, key=lambda m: m["ts"], reverse=True)
        finally:
            _logout(imap)

    def dest_key(self, folder: str) -> str:
        return f"{self.address.lower()}/{folder}"

    def copy(self, conn: sqlite3.Connection, ids: Sequence[str], folder: str,
             progress: Progress = no_progress, stop: threading.Event | None = None) -> tuple[int, int]:
        """Copy Gmail messages (by id) into folder. Returns (copied now, copied before)."""
        src = gmail_imap.login(self.settings)
        try:
            special = gmail_imap.special_folders(src)
            if "ALL" not in special:
                raise gmail_imap.ImapError("Could not find Gmail's All Mail folder over IMAP.")
            src.select(special["ALL"], readonly=True)
            progress("Finding the mails in Gmail", 0, len(ids))
            uids = gmail_uids(src, ids, stop)
            dst = self.connect()
            try:
                _typ, existing = dst.list('""', quote(folder))
                if not existing or existing == [None]:
                    dst.create(quote(folder))
                return outlook.copy_messages(src, dst, quote(folder), conn, self.dest_key(folder), uids,
                                             progress, stop)
            finally:
                _logout(dst)
        finally:
            _logout(src)


def gmail_uids(src, ids: Sequence[str], stop: threading.Event | None = None) -> list[int]:
    """Map Gmail message ids (hex X-GM-MSGID) to UIDs in the selected All Mail folder."""
    want = {int(i, 16) for i in ids}
    uids: list[int] = []
    if len(want) <= ID_SEARCH_LIMIT:
        for msgid in want:
            check_stop(stop)
            typ, data = src.uid("SEARCH", None, "X-GM-MSGID", str(msgid))
            if typ == "OK" and data and data[0]:
                uids.extend(int(u) for u in data[0].split())
    else:
        _typ, data = src.uid("FETCH", "1:*", "(X-GM-MSGID)")
        for item in data or []:
            text = item[0] if isinstance(item, tuple) else item
            if not isinstance(text, bytes):
                continue
            uid_m, id_m = re.search(rb"UID (\d+)", text), re.search(rb"X-GM-MSGID (\d+)", text)
            if uid_m and id_m and int(id_m.group(1)) in want:
                uids.append(int(uid_m.group(1)))
    return sorted(set(uids))


def copied_ids(conn: sqlite3.Connection, ids: Sequence[str], dest_key: str) -> list[str]:
    """The ids from ids that are known to be in the destination folder."""
    done = {r[0] for r in conn.execute("SELECT msgid FROM copied WHERE dest = ?", (dest_key,))}
    return [i for i in ids if i in done]


def _logout(imap) -> None:
    try:
        imap.logout()
    except Exception:  # noqa: BLE001, S110 - the connection may already be closed
        pass


def load(settings: Settings):
    if load_env(settings.env_path).get("DEST_KIND") == "demo":
        from ..demo import DemoAccount
        return DemoAccount(settings)
    return ImapAccount(settings)
