import json

import httplib2
from googleapiclient.errors import HttpError

from declutter.providers import gmail_api, gmail_imap, outlook
from declutter.providers.gmail_api import GmailApi


def http_error(status, reason=""):
    body = json.dumps({"error": {"code": status, "message": reason,
                                 "errors": [{"reason": reason, "message": reason}]}}).encode()
    return HttpError(httplib2.Response({"status": status}), body)


def test_rate_limit_403_is_retried_and_other_failures_dont_stop_retries(monkeypatch):
    monkeypatch.setattr(gmail_api.time, "sleep", lambda s: None)
    calls = {"n": 0}

    class FakeBatch:
        def __init__(self, callback):
            self.callback, self.ids = callback, []

        def add(self, _req, request_id):
            self.ids.append(request_id)

        def execute(self):
            calls["n"] += 1
            for mid in self.ids:
                if mid == "bad":
                    self.callback(mid, None, http_error(400, "invalidArgument"))
                elif mid == "slow" and calls["n"] == 1:
                    self.callback(mid, None, http_error(403, "rateLimitExceeded"))
                else:
                    self.callback(mid, {"id": mid}, None)

    class FakeService:
        def new_batch_http_request(self, callback):
            return FakeBatch(callback)

    done = []
    failed = gmail_api.run_batched(FakeService(), ["ok", "slow", "bad"], lambda m: m,
                                   lambda mid, resp: done.append(mid))
    assert sorted(done) == ["ok", "slow"] and failed == ["bad"]
    assert not gmail_api.is_retryable(http_error(403, "insufficientPermissions"))


class FakeGmail:
    """Records batchModify calls; the first call is throttled."""

    def __init__(self):
        self.calls = []

    def users(self):
        return self

    def messages(self):
        return self

    def batchModify(self, userId, body):
        outer = self

        class Req:
            def execute(self):
                outer.calls.append((body["ids"], body["addLabelIds"]))
                if len(outer.calls) == 1:
                    raise http_error(429, "rateLimitExceeded")
                return {}
        return Req()


def test_trash_chunks_retries_throttling_and_marks_cache(db, settings, monkeypatch):
    monkeypatch.setattr(gmail_api.time, "sleep", lambda s: None)
    monkeypatch.setattr(gmail_api, "MODIFY_BATCH_SIZE", 2)
    fake = FakeGmail()
    api = GmailApi(settings, service_factory=lambda scope: fake)
    assert api.trash(db, ["a", "c", "e"]) == (3, 0)
    assert fake.calls == [(["a", "c"], ["TRASH"]), (["a", "c"], ["TRASH"]), (["e"], ["TRASH"])]
    labels = dict(db.execute("SELECT id, labels FROM messages WHERE id IN ('a','c','e')"))
    assert all(",TRASH," in v for v in labels.values())


def test_imap_fetch_parsed_into_api_shaped_message(db):
    from declutter import store

    header = (b"From: =?UTF-8?B?QsO8cm8=?= <News@Shop.com>\r\nSubject: Big\r\n sale\r\n"
              b"List-Unsubscribe: <mailto:u@shop.com>\r\n\r\n")
    data = [
        (b'1 (X-GM-THRID 1700000000000000001 X-GM-MSGID 1700000000000000002 '
         b'X-GM-LABELS ("\\\\Inbox" "\\\\Important" "My Label") UID 42 FLAGS (\\Seen \\Flagged) '
         b'RFC822.SIZE 12345 INTERNALDATE "02-Jan-2020 10:00:00 +0000" '
         b'BODY[HEADER.FIELDS (FROM SUBJECT LIST-UNSUBSCRIBE)] {%d}' % len(header), header),
        b")",
    ]
    (rec,) = gmail_imap.parse_fetch(data)
    assert (rec["uid"], rec["size"], rec["ts"]) == (42, 12345, 1577959200)
    msg = gmail_imap.record_to_message(rec, {"CATEGORY_PROMOTIONS"})
    assert msg["id"] == format(1700000000000000002, "x")
    assert set(msg["labelIds"]) == {"INBOX", "IMPORTANT", "STARRED", "My Label", "CATEGORY_PROMOTIONS"}
    db.execute("INSERT INTO ids(id) VALUES (?)", (msg["id"],))
    store.store_message(db, msg)
    row = db.execute("SELECT sender_email, sender_name, subject, has_unsub FROM messages WHERE id = ?",
                     (msg["id"],)).fetchone()
    assert row == ("news@shop.com", "Büro", "Big sale", 1)


def test_copy_messages_keeps_read_state_and_skips_already_copied(db):
    raw = {1: b"Subject: one\r\n\r\nbody1", 2: b"Subject: two\r\n\r\nbody2"}

    class Src:
        def uid(self, cmd, uids, items):
            out = []
            for u in map(int, uids.split(",")):
                flags = "\\Seen" if u == 1 else ""
                out += [(b'%d (X-GM-MSGID %d FLAGS (%s) INTERNALDATE "02-Jan-2020 10:00:00 +0000" '
                         b'BODY[] {%d}' % (u, 100 + u, flags.encode(), len(raw[u])), raw[u]), b")"]
            return "OK", out

    class Dst:
        def __init__(self):
            self.appended = []

        def append(self, folder, flags, date, msg):
            self.appended.append((folder, flags, msg))
            return "OK", [b"APPEND completed"]

    dst = Dst()
    assert outlook.copy_messages(Src(), dst, '"Bank"', db, "me/Bank", [1, 2]) == (2, 0)
    assert dst.appended == [('"Bank"', "(\\Seen)", raw[1]), ('"Bank"', None, raw[2])]
    assert outlook.copy_messages(Src(), dst, '"Bank"', db, "me/Bank", [1, 2]) == (0, 2)
    assert len(dst.appended) == 2


def test_empty_trash_only_touches_the_trash_folder(db, settings, monkeypatch):
    calls = []

    class FakeImap:
        def list(self):
            return "OK", [b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"',
                          b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"']

        def select(self, folder, readonly=False):
            calls.append(("select", folder, readonly))
            return "OK", [b"3"]

        def uid(self, cmd, *args):
            calls.append((cmd, args))
            return ("OK", [b"7 8 9"]) if cmd == "SEARCH" else ("OK", [None])

        def expunge(self):
            calls.append(("expunge",))
            return "OK", [None]

        def logout(self):
            pass

    monkeypatch.setattr(gmail_imap, "login", lambda s: FakeImap())
    assert gmail_imap.empty_trash(settings, db) == 3
    assert calls[0] == ("select", '"[Gmail]/Trash"', False)
    assert ("STORE", ("7,8,9", "+FLAGS.SILENT", r"(\Deleted)")) in calls and ("expunge",) in calls
    assert db.execute("SELECT COUNT(*) FROM messages WHERE labels LIKE '%,TRASH,%'").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 5  # nothing else removed


def test_empty_trash_survives_a_gmail_system_error(db, settings, monkeypatch):
    import imaplib

    state = {"failed": False, "remaining": [b"1", b"2", b"3"]}

    class FlakyImap:
        def list(self):
            return "OK", [b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"']

        def select(self, folder, readonly=False):
            return "OK", [str(len(state["remaining"])).encode()]

        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return "OK", [b" ".join(state["remaining"])]
            self.pending = args[0].split(",")
            return "OK", [None]

        def expunge(self):
            if not state["failed"]:
                state["failed"] = True
                raise imaplib.IMAP4.abort("command: EXPUNGE => System Error")
            state["remaining"] = [u for u in state["remaining"] if u.decode() not in self.pending]
            return "OK", [None]

        def logout(self):
            pass

    monkeypatch.setattr(gmail_imap, "login", lambda s: FlakyImap())
    monkeypatch.setattr(gmail_imap.time, "sleep", lambda s: None)
    gmail_imap.empty_trash(settings, db)
    assert state["remaining"] == [] and state["failed"]
    assert db.execute("SELECT COUNT(*) FROM messages WHERE labels LIKE '%,TRASH,%'").fetchone()[0] == 0


def test_sync_trash_drops_cache_rows_gmail_no_longer_has(db, settings, monkeypatch):
    class TrashImap:
        def list(self):
            return "OK", [b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"']

        def select(self, folder, readonly=False):
            assert readonly
            return "OK", [b"0"]

        def uid(self, cmd, *args):
            return "OK", [b""] if cmd == "SEARCH" else [None]

        def logout(self):
            pass

    monkeypatch.setattr(gmail_imap, "login", lambda s: TrashImap())
    assert gmail_imap.sync_trash(settings, db) == 0
    assert db.execute("SELECT COUNT(*) FROM messages WHERE labels LIKE '%,TRASH,%'").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 5


def test_folder_names_round_trip_modified_utf7_and_list_parsing():
    from declutter.providers import other_account as oa
    for name in ("Inbox", "Reçus & Factures", "日本", "Bank/2024"):
        assert oa.mutf7_decode(oa.mutf7_encode(name)) == name
    assert oa.mutf7_encode("Reçus & Factures") == "Re&AOc-us &- Factures"
    lines = [b'(\\HasNoChildren) "/" "Inbox"', b'(\\HasChildren \\Noselect) "/" Archive',
             b'(\\HasNoChildren) "/" "Archive/Re&AOc-us"']
    assert [(n, d) for n, d, _ in oa.parse_list(lines)] == [("Inbox", "/"), ("Archive/Reçus", "/")]
    assert oa.quote('a"b') == '"a\\"b"'


def test_gmail_ids_map_to_uids_by_search_or_one_fetch():
    from declutter.providers import other_account as oa

    class Src:
        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return "OK", [{"10": b"7", "1f": b"9"}.get(format(int(args[2]), "x"), b"")]
            return "OK", [b"1 (X-GM-MSGID 16 UID 7)", b"2 (X-GM-MSGID 31 UID 9)", b"3 (X-GM-MSGID 99 UID 11)"]

    assert oa.gmail_uids(Src(), ["10", "1f", "abc"]) == [7, 9]
    oa.ID_SEARCH_LIMIT, old = 1, oa.ID_SEARCH_LIMIT
    try:
        assert oa.gmail_uids(Src(), ["10", "1f"]) == [7, 9]
    finally:
        oa.ID_SEARCH_LIMIT = old


def _jpeg_with_date(value: bytes) -> bytes:
    """Minimal JPEG whose EXIF holds DateTimeOriginal = value (little-endian TIFF)."""
    import struct
    exif_ifd_at = 8 + 2 + 12 + 4
    date_at = exif_ifd_at + 2 + 12 + 4
    tiff = (b"II*\x00" + struct.pack("<I", 8)
            + struct.pack("<H", 1) + struct.pack("<HHII", 0x8769, 4, 1, exif_ifd_at) + b"\x00" * 4
            + struct.pack("<H", 1) + struct.pack("<HHII", 0x9003, 2, len(value), date_at) + b"\x00" * 4
            + value)
    app1 = b"Exif\x00\x00" + tiff
    return b"\xff\xd8\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + b"\xff\xda" + b"\x00" * 10


def test_photo_taken_reads_exif_and_ignores_unset_camera_clocks():
    from datetime import datetime

    from declutter import viewer
    assert viewer.photo_taken(_jpeg_with_date(b"2007:03:04 09:45:16\x00")) == datetime(2007, 3, 4, 9, 45, 16)
    assert viewer.photo_taken(_jpeg_with_date(b"0000:00:00 00:00:00\x00")) is None
    assert viewer.photo_taken(b"\xff\xd8\xff\xda") is None and viewer.photo_taken(b"GIF89a") is None


class FakeGraph:
    """Records Graph calls; answers like OneDrive does."""

    def __init__(self):
        self.calls, self.items, self.albums = [], set(), []

    def request(self, method, url, headers=None, json=None, data=None, timeout=None):
        from types import SimpleNamespace
        self.calls.append((method, url, json, headers or {}))

        def reply(code, body=None):
            return SimpleNamespace(status_code=code, headers={}, json=lambda: body or {}, text="")
        from urllib.parse import unquote
        if method == "GET" and "/root:/" in url:
            path = unquote(url.split("/root:/", 1)[1])
            return reply(200, {"id": path}) if path in self.items else reply(404)
        if method == "POST" and url.endswith("children") and "bundles" not in url:
            parent = unquote(url.split("/root:/", 1)[1].rsplit(":/children", 1)[0]) if "/root:/" in url else ""
            self.items.add(f"{parent}/{json['name']}" if parent else json["name"])
            return reply(201, {"id": json["name"]})
        if url.endswith("createUploadSession"):
            return reply(200, {"uploadUrl": "https://upload.example/session"})
        if url.startswith("https://upload.example"):
            end, total = headers["Content-Range"].split(" ")[1].split("/")
            done = int(end.split("-")[1]) + 1 == int(total)
            return reply(201 if done else 202, {"id": f"item{len(self.calls)}"} if done else {})
        if method == "GET" and "bundles" in url:
            return reply(200, {"value": self.albums})
        if url.endswith("/$batch"):
            return reply(200, {"responses": [{"id": r["id"], "status": 201} for r in json["requests"]]})
        if method == "POST" and url.endswith("/me/drive/bundles"):
            album = {"id": "alb1", "name": json["name"], "webUrl": "https://onedrive.example/alb1"}
            self.albums.append(album)
            return reply(201, album)
        return reply(204)


def test_onedrive_upload_sets_dates_chunks_and_fills_an_album(settings, monkeypatch):
    from datetime import datetime

    from declutter.providers import onedrive, outlook
    monkeypatch.setattr(outlook, "silent_token", lambda *a, **k: "tok")
    monkeypatch.setattr(onedrive, "CHUNK", 4)
    graph = FakeGraph()
    drive = onedrive.OneDrive(settings, "cid", session=graph)
    drive.ensure_folder("Pictures/From Gmail/Holi")
    assert graph.items == {"Pictures", "Pictures/From Gmail", "Pictures/From Gmail/Holi"}

    item = drive.upload("Pictures/From Gmail/Holi", "a b.jpg", b"0123456789", datetime(2007, 3, 4, 9, 45, 16))
    session = next(c for c in graph.calls if c[1].endswith("createUploadSession"))
    assert "Holi/a%20b.jpg" in session[1]
    assert session[2]["item"]["fileSystemInfo"]["createdDateTime"].startswith("2007-03-0")
    puts = [c for c in graph.calls if c[0] == "PUT"]
    assert [p[3]["Content-Range"] for p in puts] == ["bytes 0-3/10", "bytes 4-7/10", "bytes 8-9/10"]
    assert all("Authorization" not in p[3] for p in puts) and item["id"]

    album = drive.add_to_album("Holi", [f"x{i}" for i in range(42)])
    batches = [c[2]["requests"] for c in graph.calls if c[1].endswith("/$batch")]
    assert album["webUrl"] and [len(b) for b in batches] == [20, 20, 1]  # first item creates the album
    assert batches[0][0]["url"] == "/me/drive/bundles/alb1/children"
    drive.add_to_album("holi", ["x99"])  # same album, found by name
    assert len(graph.albums) == 1
    tokens = []
    monkeypatch.setattr(outlook, "silent_token", lambda *a, **k: tokens.append(1) or "tok")
    fresh = onedrive.OneDrive(settings, "cid", session=graph)
    for _ in range(5):
        fresh.call("GET", "/me/drive/root:/Pictures", ok=(200, 404))
    assert len(tokens) == 1  # the saved sign-in is read once, not per request


def test_onedrive_folder_listing_uses_one_request_and_pages_only_big_folders(settings, monkeypatch):
    from types import SimpleNamespace

    from declutter.providers import onedrive, outlook
    monkeypatch.setattr(outlook, "silent_token", lambda *a, **k: "tok")
    calls = []

    class Graph:
        def request(self, method, url, headers=None, **kw):
            calls.append(url)
            if "$expand" in url and "Big" not in url:
                body = {"name": "Docs", "folder": {"childCount": 3},
                        "children": [{"name": "b", "folder": {}}, {"name": "A", "folder": {}}, {"name": "f.pdf"}]}
            elif "$expand" in url:  # a folder with more items than the expanded list holds
                body = {"name": "Big", "folder": {"childCount": 3}, "children": [{"name": "x", "folder": {}}]}
            elif "skip" not in url:
                body = {"value": [{"name": "x", "folder": {}}, {"name": "p.jpg"}], "@odata.nextLink": url + "&skip"}
            else:
                body = {"value": [{"name": "y", "folder": {}}]}
            return SimpleNamespace(status_code=200, headers={}, json=lambda b=body: b, text="")

    drive = onedrive.OneDrive(settings, "cid", session=Graph())
    here, subs = drive.folders("Docs")
    assert [s["name"] for s in subs] == ["A", "b"] and len(calls) == 1 and "children" not in here
    calls.clear()
    _, subs = drive.folders("Big")
    assert [s["name"] for s in subs] == ["x", "y"] and len(calls) == 3
