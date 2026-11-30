"""Synthetic mailbox for trying the UI (and taking screenshots) without connecting an account."""
from __future__ import annotations

import random
import sqlite3
import time
from typing import ClassVar

from . import store

BULK = [
    ("deals@shop.example", "Example Shop", "CATEGORY_PROMOTIONS", ["Flash sale: {n}% off", "New arrivals this week",
                                                                   "Your weekend coupon"], 900, 120_000),
    ("news@daily-news.example", "Daily News", "CATEGORY_UPDATES", ["Morning briefing", "Evening digest"], 1400, 60_000),
    ("notify@social.example", "Social", "CATEGORY_SOCIAL", ["{n} people viewed your profile", "New connection"],
     700, 40_000),
    ("offers@travel.example", "Travel Deals", "CATEGORY_PROMOTIONS", ["Fares from ${n}", "Last-minute escapes"],
     500, 90_000),
    ("hello@fitness-app.example", "Fitness App", "CATEGORY_PROMOTIONS", ["Your weekly summary", "Try Pro free"],
     300, 70_000),
    ("digest@forum.example", "Community Forum", "CATEGORY_FORUMS", ["Top threads this week", "Re: Weekend meetup"],
     800, 30_000),
]
KEEP = [
    ("statements@bank.example", "Example Bank", "CATEGORY_UPDATES", ["Your monthly statement is ready",
                                                                     "Payment received"], 120, 180_000),
    ("orders@store.example", "Online Store", "CATEGORY_UPDATES", ["Order #{n} confirmation", "Your receipt"],
     260, 50_000),
    ("noreply@clinic.example", "City Clinic", "CATEGORY_UPDATES", ["Appointment reminder", "Lab results available"],
     40, 45_000),
]
PEOPLE = [("alex@mail.example", "Alex"), ("sam@mail.example", "Sam"), ("jo@mail.example", "Jo")]


def build(conn: sqlite3.Connection, seed: int = 7) -> int:
    rnd = random.Random(seed)  # noqa: S311 - reproducible fake data, not security
    now = int(time.time())
    n = 0

    def add(sender, name, labels, subject, size, age_days, unsub, thread=None):
        nonlocal n
        n += 1
        mid = f"demo{n:06x}"
        msg = {"id": mid, "threadId": thread or mid, "sizeEstimate": size,
               "internalDate": str((now - age_days * 86400) * 1000), "labelIds": labels,
               "payload": {"mimeType": "multipart/alternative", "headers": [
                   {"name": "From", "value": f"{name} <{sender}>"}, {"name": "Subject", "value": subject}]
                   + ([{"name": "List-Unsubscribe", "value": "<mailto:u@x.example>"}] if unsub else [])}}
        conn.execute("INSERT OR IGNORE INTO ids(id) VALUES (?)", (mid,))
        store.store_message(conn, msg)

    for sender, name, cat, subjects, count, avg in BULK + KEEP:
        unsub = (sender, name, cat, subjects, count, avg) in BULK
        for _ in range(count):
            subject = rnd.choice(subjects).format(n=rnd.randint(10, 90))
            labels = ["INBOX", cat] + (["IMPORTANT"] if rnd.random() < 0.15 else [])
            add(sender, name, labels, subject, int(rnd.gauss(avg, avg / 4)) + 2000, rnd.randint(1, 4000), unsub)
    for addr, name in PEOPLE:
        for t in range(40):
            thread = f"t-{addr}-{t}"
            subject = rnd.choice(["Trip photos", "Weekend plans", "Documents you asked for", "Happy birthday!"])
            big = subject in ("Trip photos", "Documents you asked for")
            add(addr, name, ["INBOX", "CATEGORY_PERSONAL"] + (["STARRED"] if rnd.random() < 0.1 else []),
                subject, rnd.randint(4, 18) * 1_048_576 if big else 20_000, rnd.randint(10, 5000), False, thread)
            add("me@mail.example", "Me", ["SENT"], f"Re: {subject}", 15_000, rnd.randint(10, 5000), False, thread)
    conn.commit()
    return n


class DemoAccount:
    """A pretend second mailbox for the demo, so the Move page can be tried without a real account."""

    kind, name, address, configured = "demo", "Demo mailbox", "you@other-mail.example", True
    _folders: ClassVar[dict[str, list[dict]]] = {"Inbox": [], "Archive": [], "Archive/Receipts": [], "Bank": []}

    def __init__(self, settings):
        self.settings = settings

    def needs_sign_in(self) -> bool:
        return False

    def folders(self):
        from .providers.other_account import Folder
        return [Folder(n, n.split("/")[-1], n.count("/"), len(m)) for n, m in self._folders.items()]

    def create_folder(self, name: str) -> None:
        self._folders.setdefault(name, [])

    def messages(self, folder: str, limit: int = 50) -> list[dict]:
        return list(reversed(self._folders.get(folder, [])))[:limit]

    def dest_key(self, folder: str) -> str:
        return f"{self.address}/{folder}"

    def copy(self, conn, ids, folder, progress=None, stop=None):
        store.with_temp_ids(conn, ids)
        rows = conn.execute("SELECT m.id, subject, sender_email, internal_ts, size FROM messages m "
                            "JOIN temp.sel s ON s.id = m.id").fetchall()
        done = {r[0] for r in conn.execute("SELECT msgid FROM copied WHERE dest = ?", (self.dest_key(folder),))}
        copied = 0
        for i, (mid, subject, sender, ts, size) in enumerate(rows):
            if mid in done:
                continue
            self._folders.setdefault(folder, []).append({"subject": subject, "sender": sender, "ts": ts, "size": size})
            conn.execute("INSERT OR IGNORE INTO copied(msgid, dest) VALUES (?, ?)", (mid, self.dest_key(folder)))
            copied += 1
            if progress and i % 20 == 0:
                progress(f"Copying to {folder}", i, len(rows))
                time.sleep(0.05)
        conn.commit()
        return copied, len(rows) - copied
