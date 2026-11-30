import time

import pytest

from declutter import store
from declutter.config import Settings


def make_msg(mid, sender, size, labels, days_old=0, unsub=False, subject=None, thread=None):
    headers = [{"name": "From", "value": sender}, {"name": "Subject", "value": subject or f"subj {mid}"}]
    if unsub:
        headers.append({"name": "List-Unsubscribe", "value": "<mailto:x@y>"})
    return {
        "id": mid, "threadId": thread or mid, "sizeEstimate": size, "labelIds": labels,
        "internalDate": str(int((time.time() - days_old * 86400) * 1000)),
        "payload": {"mimeType": "multipart/mixed", "headers": headers},
    }


SEED = [
    make_msg("a", "Shop <Deals@Shop.com>", 1000, ["INBOX", "CATEGORY_PROMOTIONS"], 400, unsub=True),
    make_msg("b", "deals@shop.com", 2000, ["INBOX", "STARRED"], 400),
    make_msg("c", "news@shop.com", 3000, ["INBOX"], 10),
    make_msg("d", "deals@shop.com", 4000, ["TRASH"], 400),
    make_msg("e", "friend@mail.com", 5000, ["INBOX", "IMPORTANT"], 400),
    make_msg("f", "deals@shop.com", 6000, ["INBOX", "CATEGORY_PROMOTIONS", "IMPORTANT"], 30, unsub=True,
             subject="Re: [Club] Big sale 2024"),
]


@pytest.fixture
def settings(tmp_path):
    return Settings.load(tmp_path / "home")


@pytest.fixture
def db(settings):
    conn = store.open_db(settings.db_path)
    for m in SEED:
        conn.execute("INSERT INTO ids(id) VALUES (?)", (m["id"],))
        store.store_message(conn, m)
    conn.commit()
    yield conn
    conn.close()
