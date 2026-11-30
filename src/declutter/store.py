"""Local metadata cache (SQLite) and the read-only analysis queries used by the CLI and the UI."""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .util import parse_sender, subject_topic

NOT_TRASH = "labels NOT LIKE '%,TRASH,%'"
CATEGORIES = ("CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_UPDATES", "CATEGORY_FORUMS",
              "CATEGORY_PERSONAL", "SENT", "SPAM", "TRASH")

SCHEMA = """
CREATE TABLE IF NOT EXISTS ids (id TEXT PRIMARY KEY, fetched INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    thread_id TEXT,
    sender_email TEXT,
    sender_name TEXT,
    domain TEXT,
    subject TEXT,
    internal_ts INTEGER,
    size INTEGER,
    labels TEXT,
    mime TEXT,
    has_unsub INTEGER,
    imp INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_msg_sender ON messages(sender_email);
CREATE INDEX IF NOT EXISTS idx_msg_domain ON messages(domain);
CREATE INDEX IF NOT EXISTS idx_msg_thread ON messages(thread_id);
CREATE TABLE IF NOT EXISTS copied (msgid TEXT, dest TEXT, PRIMARY KEY (msgid, dest));
CREATE TABLE IF NOT EXISTS actions (
    ts INTEGER, kind TEXT, description TEXT, count INTEGER, bytes INTEGER, failed INTEGER
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS uploads (key TEXT, dest TEXT, name TEXT, size INTEGER, url TEXT,
                                    PRIMARY KEY (key, dest));
"""


def connect(path: Path, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open an existing cache without touching the schema (cheap; used per web request)."""
    conn = sqlite3.connect(path, check_same_thread=check_same_thread, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    conn.create_function("topic", 1, subject_topic, deterministic=True)
    conn.create_function("important_subject", 1, _important_subject, deterministic=True)
    return conn


def _important_subject(subject):
    from .suggest import important_subject

    return important_subject(subject)


def open_db(path: Path, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open the cache, creating or upgrading the schema. WAL lets the UI read while a scan writes."""
    conn = connect(path, check_same_thread)
    conn.executescript(SCHEMA)
    for f in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if f.exists():
            f.chmod(0o600)  # the cache holds senders and subjects: owner-only
    columns = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
    if "imp" not in columns:  # upgrade caches made by older versions
        conn.execute("ALTER TABLE messages ADD COLUMN imp INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE messages SET imp = important_subject(subject)")
        conn.commit()
    from .suggest import rules

    fingerprint = rules().fingerprint
    row = conn.execute("SELECT value FROM meta WHERE key = 'important_rules'").fetchone()
    if not row or row[0] != fingerprint:  # the important-subject rules changed: re-mark cached mail
        conn.execute("UPDATE messages SET imp = important_subject(subject)")
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('important_rules', ?)", (fingerprint,))
        conn.commit()
    if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        conn.execute("PRAGMA journal_mode=WAL")
    return conn


def store_message(conn: sqlite3.Connection, msg: dict) -> None:
    """Save a Gmail API metadata response (or an IMAP record shaped like one)."""
    payload = msg.get("payload", {})
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
    email_addr, name, domain = parse_sender(headers.get("from", ""))
    labels = ",".join(msg.get("labelIds", []))
    subject = headers.get("subject", "")
    conn.execute(
        "INSERT OR REPLACE INTO messages (id, thread_id, sender_email, sender_name, domain, subject, "
        "internal_ts, size, labels, mime, has_unsub, imp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            msg["id"], msg.get("threadId"), email_addr, name, domain,
            subject, int(msg.get("internalDate", 0)) // 1000,
            int(msg.get("sizeEstimate", 0)), f",{labels}," if labels else "",
            payload.get("mimeType", ""), 1 if "list-unsubscribe" in headers else 0,
            _important_subject(subject),
        ),
    )
    conn.execute("UPDATE ids SET fetched = 1 WHERE id = ?", (msg["id"],))


def mark_trashed(conn: sqlite3.Connection, ids: Iterable[str]) -> None:
    conn.executemany("UPDATE messages SET labels = CASE WHEN labels = '' THEN ',TRASH,' "
                     "ELSE labels || 'TRASH,' END WHERE id = ? AND labels NOT LIKE '%,TRASH,%'",
                     ((m,) for m in ids))


def log_action(conn: sqlite3.Connection, kind: str, description: str, count: int, size: int,
               failed: int = 0) -> None:
    conn.execute("INSERT INTO actions VALUES (?,?,?,?,?,?)",
                 (int(time.time()), kind, description, count, size, failed))
    conn.commit()


# ---------------------------------------------------------------- selections

@dataclass
class Selection:
    """A group of cached messages chosen for an action.

    kind: 'sender' (value=email), 'domain' (value=domain), 'label' (value=Gmail label),
    'topic' (value=topic key, scope=sender email or '@domain'), or 'ids' (ids=explicit list).
    Trashed and Starred mail is always excluded; Important is excluded unless include_important.
    """
    kind: str
    value: str = ""
    scope: str = ""
    older_than_days: int | None = None
    include_important: bool = False
    ids: list[str] = field(default_factory=list)


def _scope_clause(scope: str) -> tuple[str, list]:
    if scope.startswith("@"):
        return "domain = ?", [scope[1:].lower()]
    return "sender_email = ?", [scope.lower()]


def select_ids(conn: sqlite3.Connection, sel: Selection, _count_starred: bool = False) -> list[str]:
    where, params = [NOT_TRASH], []
    if not _count_starred:
        where.append("labels NOT LIKE '%,STARRED,%'")
    if not sel.include_important:
        where.append("labels NOT LIKE '%,IMPORTANT,%'")
    if sel.kind == "sender":
        where.append("sender_email = ?")
        params.append(sel.value.lower())
    elif sel.kind == "domain":
        where.append("domain = ?")
        params.append(sel.value.lower().lstrip("@"))
    elif sel.kind == "label":
        where.append("labels LIKE ?")
        params.append(f"%,{sel.value},%")
    elif sel.kind == "topic":
        clause, p = _scope_clause(sel.scope)
        where += [clause, "topic(subject) = ?"]
        params += p + [sel.value]
    elif sel.kind == "ids":
        return _filter_ids(conn, sel.ids, where, params)
    else:
        raise ValueError(f"Unknown selection kind: {sel.kind}")
    if sel.older_than_days:
        where.append("internal_ts < ?")
        params.append(int(time.time()) - sel.older_than_days * 86400)
    return [r[0] for r in conn.execute(f"SELECT id FROM messages WHERE {' AND '.join(where)}", params)]


def excluded_counts(conn: sqlite3.Connection, sel: Selection) -> dict:
    """How many messages a selection leaves out because they are Important or Starred."""
    from dataclasses import replace

    chosen = len(select_ids(conn, sel))
    with_important = len(select_ids(conn, replace(sel, include_important=True)))
    everything = len(select_ids(conn, replace(sel, include_important=True), _count_starred=True))
    return {"important": with_important - chosen, "starred": everything - with_important}


def _filter_ids(conn, ids, where, params) -> list[str]:
    with_temp_ids(conn, ids)
    return [r[0] for r in conn.execute(
        f"SELECT m.id FROM messages m JOIN temp.sel s ON s.id = m.id WHERE {' AND '.join(where)}", params)]


def select_from_patterns(conn: sqlite3.Connection, emails: Sequence[str], domains: Sequence[str],
                         older_than_days: int | None, include_protected: bool) -> list[str]:
    """Senders-file selection used by the CLI (include_protected also includes Starred)."""
    if not emails and not domains:
        return []
    clauses, params = [], []
    if emails:
        clauses.append(f"sender_email IN ({','.join('?' * len(emails))})")
        params += list(emails)
    if domains:
        clauses.append(f"domain IN ({','.join('?' * len(domains))})")
        params += list(domains)
    where = [f"({' OR '.join(clauses)})", NOT_TRASH]
    if not include_protected:
        where += ["labels NOT LIKE '%,STARRED,%'", "labels NOT LIKE '%,IMPORTANT,%'"]
    if older_than_days is not None:
        where.append("internal_ts < ?")
        params.append(int(time.time()) - older_than_days * 86400)
    return [r[0] for r in conn.execute(f"SELECT id FROM messages WHERE {' AND '.join(where)}", params)]


def with_temp_ids(conn: sqlite3.Connection, ids: Iterable[str]) -> None:
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS sel (id TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM temp.sel")
    conn.executemany("INSERT OR IGNORE INTO temp.sel VALUES (?)", ((i,) for i in ids))


def remove_label_cached(conn: sqlite3.Connection, ids: Iterable[str], name: str) -> None:
    with_temp_ids(conn, ids)
    conn.execute("UPDATE messages SET labels = replace(labels, ?, ',') WHERE id IN (SELECT id FROM temp.sel)",
                 (f",{name},",))
    conn.commit()


def add_label_cached(conn: sqlite3.Connection, ids: Iterable[str], name: str) -> None:
    """Record a label just added in Gmail, so pages show it without a new scan."""
    with_temp_ids(conn, ids)
    conn.execute("UPDATE messages SET labels = labels || ? WHERE id IN (SELECT id FROM temp.sel) "
                 "AND labels NOT LIKE ?", (f"{name},", f"%,{name},%"))
    conn.commit()


def summarize_ids(conn: sqlite3.Connection, ids: Sequence[str], top: int = 15) -> dict:
    with_temp_ids(conn, ids)
    count, size = conn.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM messages m "
                               "JOIN temp.sel s ON s.id = m.id").fetchone()
    senders = conn.execute("""SELECT sender_email, COUNT(*), SUM(size) FROM messages m
        JOIN temp.sel s ON s.id = m.id GROUP BY sender_email ORDER BY SUM(size) DESC LIMIT ?""",
                           (top,)).fetchall()
    return {"selected": len(ids), "cached": count, "size": size, "senders": senders}


# ---------------------------------------------------------------- analysis

def overview(conn: sqlite3.Connection) -> dict:
    total = conn.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM messages").fetchone()
    live = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(size),0) FROM messages WHERE {NOT_TRASH}").fetchone()
    pending = conn.execute("SELECT COUNT(*) FROM ids WHERE fetched = 0").fetchone()[0]
    parts = []
    for label in CATEGORIES:
        cond = f"labels LIKE '%,{label},%'" + ("" if label == "TRASH" else f" AND {NOT_TRASH}")
        parts.append(f"SUM(CASE WHEN {cond} THEN 1 ELSE 0 END), SUM(CASE WHEN {cond} THEN size ELSE 0 END)")
    row = conn.execute(f"SELECT {', '.join(parts)} FROM messages").fetchone()
    cats = [{"label": label, "count": row[2 * i] or 0, "size": row[2 * i + 1] or 0}
            for i, label in enumerate(CATEGORIES)]
    years = [{"year": y, "count": c, "size": s} for y, c, s in conn.execute(
        f"""SELECT strftime('%Y', internal_ts, 'unixepoch') y, COUNT(*), SUM(size) FROM messages
            WHERE {NOT_TRASH} AND internal_ts > 0 GROUP BY y ORDER BY y""")]
    history = conn.execute("SELECT ts, kind, description, count, bytes, failed FROM actions "
                           "ORDER BY ts DESC LIMIT 20").fetchall()
    return {"total": total, "live": live, "pending": pending, "categories": cats, "years": years,
            "history": history}


GROUP_SORTS = {"size": "SUM(size) DESC", "count": "COUNT(*) DESC", "recent": "MAX(internal_ts) DESC"}


def groups(conn: sqlite3.Connection, by: str = "sender", search: str = "", category: str = "",
           sort: str = "size", limit: int = 100, offset: int = 0, year: str = "") -> list[dict]:
    key = {"sender": "sender_email", "domain": "domain"}[by]
    where, params = [NOT_TRASH], []
    if search:
        where.append(f"({key} LIKE ? OR sender_name LIKE ?)")
        params += [f"%{search.lower()}%", f"%{search}%"]
    if category:
        where.append("labels LIKE ?")
        params.append(f"%,{category},%")
    if year:
        where.append("strftime('%Y', internal_ts, 'unixepoch') = ?")
        params.append(str(year))
    rows = conn.execute(f"""
        SELECT {key}, COUNT(*), SUM(size), MAX(has_unsub), MIN(internal_ts), MAX(internal_ts),
               SUM(labels LIKE '%,STARRED,%'), SUM(labels LIKE '%,IMPORTANT,%'),
               SUM(labels LIKE '%,CATEGORY_PROMOTIONS,%' OR labels LIKE '%,CATEGORY_SOCIAL,%'),
               COUNT(DISTINCT sender_email), MAX(sender_name), SUM(imp)
        FROM messages WHERE {' AND '.join(where)} GROUP BY {key}
        ORDER BY {GROUP_SORTS.get(sort, GROUP_SORTS['size'])} LIMIT ? OFFSET ?""",
                        params + [limit, offset]).fetchall()
    return [{"key": r[0], "count": r[1], "size": r[2], "unsub": bool(r[3]), "first": r[4], "last": r[5],
             "starred": r[6], "important": r[7], "bulk": r[8], "senders": r[9], "name": r[10],
             "important_hits": r[11]} for r in rows]


def topics(conn: sqlite3.Connection, scope: str, limit: int = 300) -> list[dict]:
    """Conversation topics for one sender (email) or domain ('@domain')."""
    clause, params = _scope_clause(scope)
    rows = conn.execute(f"""
        SELECT topic(subject) t, COUNT(*), SUM(size), MIN(internal_ts), MAX(internal_ts),
               SUM(labels LIKE '%,STARRED,%'),
               SUM(thread_id IN (SELECT thread_id FROM messages WHERE labels LIKE '%,SENT,%')),
               MIN(subject)
        FROM messages WHERE {clause} AND {NOT_TRASH} GROUP BY t ORDER BY SUM(size) DESC LIMIT ?""",
                        params + [limit]).fetchall()
    return [{"topic": r[0], "count": r[1], "size": r[2], "first": r[3], "last": r[4], "starred": r[5],
             "replied": r[6], "example": r[7]} for r in rows]


MESSAGE_SORTS = {"size": "size DESC", "newest": "internal_ts DESC", "oldest": "internal_ts ASC"}


def messages_in(conn: sqlite3.Connection, scope: str, topic: str = "", limit: int = 200,
                sort: str = "size", search: str = "") -> list[dict]:
    clause, params = _scope_clause(scope)
    where = [clause, NOT_TRASH]
    if topic:
        where.append("topic(subject) = ?")
        params.append(topic)
    if search:
        where.append("subject LIKE ?")
        params.append(f"%{search}%")
    rows = conn.execute(f"""SELECT id, internal_ts, size, subject, labels, sender_email FROM messages
        WHERE {' AND '.join(where)} ORDER BY {MESSAGE_SORTS.get(sort, MESSAGE_SORTS['size'])} LIMIT ?""",
                        params + [limit]).fetchall()
    return [{"id": r[0], "ts": r[1], "size": r[2], "subject": r[3], "labels": r[4], "sender": r[5]}
            for r in rows]


def count_in(conn: sqlite3.Connection, scope: str, topic: str = "", search: str = "") -> tuple[int, int]:
    clause, params = _scope_clause(scope)
    where = [clause, NOT_TRASH]
    if topic:
        where.append("topic(subject) = ?")
        params.append(topic)
    if search:
        where.append("subject LIKE ?")
        params.append(f"%{search}%")
    return conn.execute(f"SELECT COUNT(*), COALESCE(SUM(size),0) FROM messages WHERE {' AND '.join(where)}",
                        params).fetchone()


def largest(conn: sqlite3.Connection, min_size: int = 1 << 20, sent_only: bool = False,
            limit: int = 200) -> list[dict]:
    where = [NOT_TRASH, "size >= ?"]
    params: list = [min_size]
    if sent_only:
        where.append("labels LIKE '%,SENT,%'")
    rows = conn.execute(f"""SELECT id, internal_ts, size, sender_email, subject, labels FROM messages
        WHERE {' AND '.join(where)} ORDER BY size DESC LIMIT ?""", params + [limit]).fetchall()
    return [{"id": r[0], "ts": r[1], "size": r[2], "sender": r[3], "subject": r[4], "labels": r[5]}
            for r in rows]
