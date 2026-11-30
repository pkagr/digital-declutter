"""Fast Gmail metadata scan over IMAP (an app password is required).

Fetches headers, size, date and labels for 1,000 messages per command, so a whole mailbox takes
minutes instead of hours. Folders are opened read-only, so nothing is marked as read. Message IDs
are the hex X-GM-MSGID, identical to Gmail API IDs, so the API provider can act on the results.
"""
from __future__ import annotations

import imaplib
import re
import sqlite3
import threading
import time
from collections.abc import Iterable
from datetime import datetime

from .. import store
from ..config import Settings
from ..util import chunked, load_env
from .base import Progress, check_stop, no_progress

IMAP_HOST = "imap.gmail.com"
IMAP_CHUNK = 1000
FLAG_LABELS = {"\\Inbox": "INBOX", "\\Sent": "SENT", "\\Starred": "STARRED",
               "\\Important": "IMPORTANT", "\\Draft": "DRAFT"}
CATEGORY_SEARCHES = {"CATEGORY_PROMOTIONS": "category:promotions", "CATEGORY_SOCIAL": "category:social",
                     "CATEGORY_UPDATES": "category:updates", "CATEGORY_FORUMS": "category:forums",
                     "CATEGORY_PERSONAL": "category:primary"}
FETCH_ITEMS = ("(X-GM-MSGID X-GM-THRID X-GM-LABELS FLAGS RFC822.SIZE INTERNALDATE "
               "BODY.PEEK[HEADER.FIELDS (FROM SUBJECT LIST-UNSUBSCRIBE)])")


class ImapError(RuntimeError):
    pass


def _tokens(text: str) -> list[str]:
    return [q.replace('\\"', '"').replace("\\\\", "\\") if q else a
            for q, a in re.findall(r'"((?:[^"\\]|\\.)*)"|([^\s()]+)', text)]


def parse_fetch(data: list) -> list[dict]:
    """Turn imaplib FETCH output into records: uid, msgid, thrid, labels, flags, size, ts, header."""
    chunks: list[tuple[bytes, bytes]] = []
    for item in data:
        if isinstance(item, tuple):
            chunks.append((item[0], item[1]))
        elif isinstance(item, bytes) and chunks:
            chunks[-1] = (chunks[-1][0] + item, chunks[-1][1])
    records = []
    for meta_b, header in chunks:
        meta = meta_b.decode("utf-8", "replace")

        def num(key: str, meta: str = meta) -> int:
            m = re.search(rf"{key} (\d+)", meta)
            return int(m.group(1)) if m else 0

        labels_m = re.search(r'X-GM-LABELS \(((?:"(?:[^"\\]|\\.)*"|[^()"])*)\)', meta)
        flags_m = re.search(r"FLAGS \(([^)]*)\)", meta)
        date_m = re.search(r'INTERNALDATE "([^"]+)"', meta)
        ts = 0
        if date_m:
            try:
                ts = int(datetime.strptime(date_m.group(1).strip(), "%d-%b-%Y %H:%M:%S %z").timestamp())
            except ValueError:
                pass
        records.append({
            "uid": num("UID"), "msgid": num("X-GM-MSGID"), "thrid": num("X-GM-THRID"),
            "size": num("RFC822.SIZE"), "ts": ts, "header": header or b"",
            "labels": _tokens(labels_m.group(1)) if labels_m else [],
            "flags": flags_m.group(1).split() if flags_m else [],
        })
    return records


def _decode_headers(raw: bytes) -> list[dict]:
    import email
    from email import policy
    from email.header import decode_header, make_header

    msg = email.message_from_bytes(raw, policy=policy.compat32)
    out = []
    for name in ("From", "Subject", "List-Unsubscribe"):
        value = msg.get(name)
        if value is None:
            continue
        try:
            value = str(make_header(decode_header(str(value))))
        except Exception:  # noqa: BLE001 - keep the raw value if it is malformed
            value = str(value)
        out.append({"name": name, "value": " ".join(value.split())})
    return out


def record_to_message(rec: dict, extra_labels: Iterable[str] = ()) -> dict:
    """Shape an IMAP record like a Gmail API metadata response so store.store_message() can save it."""
    labels = {FLAG_LABELS.get(lbl, lbl) for lbl in rec["labels"]}
    if "\\Flagged" in rec["flags"]:
        labels.add("STARRED")
    labels.update(extra_labels)
    return {
        "id": format(rec["msgid"], "x"), "threadId": format(rec["thrid"], "x"),
        "sizeEstimate": rec["size"], "internalDate": str(rec["ts"] * 1000),
        "labelIds": sorted(labels),
        "payload": {"mimeType": "", "headers": _decode_headers(rec["header"])},
    }


def special_folders(imap) -> dict[str, str]:
    """Find All Mail / Spam / Trash by their special-use flags (folder names are localised)."""
    found = {}
    _typ, lines = imap.list()
    for line in lines or []:
        text = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
        m = re.match(r'\((?P<flags>[^)]*)\) "[^"]*" (?P<name>.+)$', text)
        if not m:
            continue
        name = m.group("name").strip()
        for flag, key in (("\\All", "ALL"), ("\\Junk", "SPAM"), ("\\Trash", "TRASH")):
            if flag in m.group("flags").split():
                found[key] = name if name.startswith('"') else f'"{name}"'
    return found


def check_login(settings: Settings) -> str:
    """Log in and out once; returns a short status for the Setup page."""
    imap = login(settings)
    try:
        folders = special_folders(imap)
    finally:
        imap.logout()
    return "Connected. Found folders: " + ", ".join(sorted(folders))


def login(settings: Settings):
    env = load_env(settings.env_path)
    address = env.get("GMAIL_ADDRESS", "")
    password = env.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if not address or not password:
        raise ImapError(f"Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in {settings.env_path} (see README).")
    imap = imaplib.IMAP4_SSL(IMAP_HOST)
    try:
        imap.login(address, password)
    except imaplib.IMAP4.error as exc:
        raise ImapError("Gmail IMAP login failed. Check the address and app password "
                        "(your normal password will not work).") from exc
    return imap


def scan(settings: Settings, conn: sqlite3.Connection, progress: Progress = no_progress,
         stop: threading.Event | None = None) -> int:
    imap = login(settings)
    try:
        folders = special_folders(imap)
        if "ALL" not in folders:
            raise ImapError("Could not find the All Mail folder over IMAP.")
        seen: set[str] = set()
        complete = True
        for key in ("ALL", "SPAM", "TRASH"):
            if key not in folders:
                complete = False
                continue
            typ, _ = imap.select(folders[key], readonly=True)
            if typ != "OK":
                complete = False
                continue
            _typ, data = imap.uid("SEARCH", None, "ALL")
            uids = [int(u) for u in (data[0] or b"").split()]
            extra: dict[int, set[str]] = {}
            nice = folders[key].strip('"').replace("[Gmail]/", "")
            if key == "ALL":
                progress(f"Finding Gmail categories in {nice}", 0, 0)
                for label, raw in CATEGORY_SEARCHES.items():
                    _typ, cdata = imap.uid("SEARCH", "X-GM-RAW", f'"{raw}"')
                    for u in (cdata[0] or b"").split():
                        extra.setdefault(int(u), set()).add(label)
            folder_label = {"SPAM": "SPAM", "TRASH": "TRASH"}.get(key)
            done, start = 0, time.time()
            # Newest first, so recent mail is browsable in the UI while older mail is still loading.
            for end in range(len(uids), 0, -IMAP_CHUNK):
                check_stop(stop)
                chunk = uids[max(0, end - IMAP_CHUNK):end]
                typ, data = imap.uid("FETCH", f"{chunk[0]}:{chunk[-1]}", FETCH_ITEMS)
                if typ != "OK":
                    complete = False
                    continue
                for rec in parse_fetch(data):
                    if not rec["msgid"]:
                        continue
                    labels = set(extra.get(rec["uid"], ()))
                    if folder_label:
                        labels.add(folder_label)
                    msg = record_to_message(rec, labels)
                    conn.execute("INSERT OR IGNORE INTO ids(id) VALUES (?)", (msg["id"],))
                    store.store_message(conn, msg)
                    seen.add(msg["id"])
                conn.commit()
                done += len(chunk)
                rate = done / max(time.time() - start, 1e-6)
                progress(f"Reading {nice} ({rate:,.0f} messages/s)", done, len(uids))
        if complete and seen:
            # Mail deleted elsewhere: drop it so the cache matches the mailbox.
            stale = [r[0] for r in conn.execute("SELECT id FROM ids") if r[0] not in seen]
            for chunk in chunked(stale, 500):
                marks = ",".join("?" * len(chunk))
                conn.execute(f"DELETE FROM messages WHERE id IN ({marks})", list(chunk))
                conn.execute(f"DELETE FROM ids WHERE id IN ({marks})", list(chunk))
            conn.commit()
        return len(seen)
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001, S110 - the connection may already be closed
            pass


# ---------------------------------------------------------------- emptying Trash (permanent)

EMPTY_CHUNK = 500


def trash_count(settings: Settings) -> int:
    """How many messages Gmail's Trash folder holds right now (read-only check)."""
    imap = login(settings)
    try:
        folder = special_folders(imap).get("TRASH")
        if not folder:
            raise ImapError("Could not find the Trash folder over IMAP.")
        typ, data = imap.select(folder, readonly=True)
        if typ != "OK":
            raise ImapError("Could not open the Trash folder.")
        return int((data[0] or b"0").decode())
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001, S110 - the connection may already be closed
            pass


def sync_trash(settings: Settings, conn: sqlite3.Connection) -> int:
    """Make the cache's idea of Trash match Gmail's (read-only on Gmail). Returns the live count.

    Rows the cache marks as in Trash but which Gmail no longer has (e.g. after an interrupted Empty
    Trash, or Trash emptied in Gmail itself) are removed from the cache.
    """
    imap = login(settings)
    try:
        folder = special_folders(imap).get("TRASH")
        if not folder:
            raise ImapError("Could not find the Trash folder over IMAP.")
        typ, _ = imap.select(folder, readonly=True)
        if typ != "OK":
            raise ImapError("Could not open the Trash folder.")
        live: set[str] = set()
        _typ, data = imap.uid("SEARCH", None, "ALL")
        uids = (data[0] or b"").split()
        for chunk in chunked(uids, IMAP_CHUNK):
            typ, data = imap.uid("FETCH", b",".join(chunk).decode(), "(X-GM-MSGID)")
            for item in data or []:
                raw = item[0] if isinstance(item, tuple) else item
                m = re.search(rb"X-GM-MSGID (\d+)", raw or b"")
                if m:
                    live.add(format(int(m.group(1)), "x"))
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001, S110 - the connection may already be closed
            pass
    gone = [r[0] for r in conn.execute("SELECT id FROM messages WHERE labels LIKE '%,TRASH,%'") if r[0] not in live]
    for chunk in chunked(gone, 500):
        marks = ",".join("?" * len(chunk))
        conn.execute(f"DELETE FROM messages WHERE id IN ({marks})", list(chunk))
        conn.execute(f"DELETE FROM ids WHERE id IN ({marks})", list(chunk))
    conn.commit()
    return len(uids)


def empty_trash(settings: Settings, conn: sqlite3.Connection, progress: Progress = no_progress,
                stop: threading.Event | None = None, retries: int = 4) -> int:
    """Permanently delete everything in Gmail's Trash folder (and only there). Returns the count.

    This is the one irreversible operation in the tool. It acts on the Trash folder alone, the
    same as Gmail's "Empty Trash now" link, so mail outside Trash can never be affected. Gmail
    sometimes answers a large EXPUNGE with a transient "System Error"; the work continues after
    reconnecting, because whatever was already deleted is gone and the rest is simply still in Trash.
    """
    deleted = total = 0
    attempt = 0
    finished = False
    while not finished:
        imap = login(settings)
        try:
            folder = special_folders(imap).get("TRASH")
            if not folder:
                raise ImapError("Could not find the Trash folder over IMAP.")
            typ, _ = imap.select(folder)  # read-write
            if typ != "OK":
                raise ImapError("Could not open the Trash folder.")
            _typ, data = imap.uid("SEARCH", None, "ALL")
            uids = (data[0] or b"").split()
            if not total:
                total = len(uids)
            progress("Emptying Trash", deleted, total)
            for chunk in chunked(uids, EMPTY_CHUNK):
                check_stop(stop)
                typ, _ = imap.uid("STORE", b",".join(chunk).decode(), "+FLAGS.SILENT", r"(\Deleted)")
                if typ != "OK":
                    raise ImapError("Gmail refused to mark messages in Trash as deleted.")
                imap.expunge()
                deleted += len(chunk)
                progress("Emptying Trash", min(deleted, total), total)
            finished = True
        except (imaplib.IMAP4.abort, imaplib.IMAP4.error, OSError) as exc:
            attempt += 1
            if attempt > retries:
                raise ImapError(f"Gmail kept failing while emptying Trash ({exc}). "
                                f"{deleted:,} were deleted; run Empty Trash again for the rest.") from exc
            progress(f"Gmail hiccup, retrying ({attempt}/{retries})", min(deleted, total), total)
            time.sleep(min(2 ** attempt, 20))
        finally:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001, S110 - the connection may already be closed
                pass
    # Trash is empty now, so the cache should no longer list anything as being in it.
    conn.execute("DELETE FROM ids WHERE id IN (SELECT id FROM messages WHERE labels LIKE '%,TRASH,%')")
    conn.execute("DELETE FROM messages WHERE labels LIKE '%,TRASH,%'")
    conn.commit()
    return deleted


def list_labels(settings: Settings) -> list[str]:
    """User-created Gmail labels (IMAP folders outside [Gmail]/ and INBOX)."""
    imap = login(settings)
    try:
        _typ, lines = imap.list()
        out = []
        for line in lines or []:
            text = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
            m = re.match(r'\((?P<flags>[^)]*)\) "[^"]*" (?P<name>.+)$', text)
            if not m or "\\Noselect" in m.group("flags"):
                continue
            name = m.group("name").strip().strip('"')
            if name.upper() == "INBOX" or name.startswith("[Gmail]"):
                continue
            out.append(name)
        return sorted(out, key=str.lower)
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001, S110
            pass
