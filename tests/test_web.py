import os
import time

import pytest
from fastapi.testclient import TestClient

from declutter.providers import gmail_imap
from declutter.web.app import create_app


class FakeApi:
    def __init__(self):
        self.trashed, self.labelled = [], []

    def trash(self, conn, ids, progress=None, stop=None):
        self.trashed.append(list(ids))
        return len(ids), 0

    def add_label(self, ids, name, progress=None, stop=None):
        self.labelled.append((name, list(ids)))
        return len(ids)

    def list_ids(self, query, *a, **k):
        return ["c"]

    def unstar(self, ids):
        self.unstarred = getattr(self, "unstarred", []) + [sorted(ids)]
        return len(ids)


@pytest.fixture
def app_client(db, settings):
    api = FakeApi()
    app = create_app(settings, api=api)
    client = TestClient(app)
    client.headers["X-CSRF-Token"] = app.state.csrf
    return client, api, app


def wait_job(app):
    for _ in range(250):
        if not app.state.jobs.busy:
            return app.state.jobs.job
        time.sleep(0.02)
    raise AssertionError("job did not finish")


@pytest.mark.parametrize("path", ["/overview", "/groups", "/groups?by=domain&sort=count", "/suggestions?only=",
                                  "/attachments?min_mb=0", "/queue", "/labels", "/scan", "/setup",
                                  "/topics?scope=%40shop.com", "/messages?scope=%40shop.com"])
def test_pages_render(app_client, path):
    client, _, _ = app_client
    r = client.get(path)
    assert r.status_code == 200
    assert "default-src 'self'" in r.headers["content-security-policy"]


def test_rejects_foreign_host_and_missing_csrf(app_client):
    client, api, _ = app_client
    assert client.get("/", headers={"host": "evil.example"}).status_code == 400
    r = client.post("/queue/add", data={"kind": "sender", "value": "deals@shop.com"},
                    headers={"X-CSRF-Token": "wrong"})
    assert r.status_code == 403


def test_trash_needs_review_and_runs_exactly_that_plan(app_client):
    client, api, app = app_client
    client.post("/queue/add", data={"kind": "domain", "value": "shop.com", "include_important": "true"})
    r = client.post("/queue/dryrun", data={"action": "trash"})
    assert "3 messages" in r.text
    token = next(iter(app.state.plans))
    plan_ids = sorted(app.state.plans[token].ids)
    assert plan_ids == ["a", "c", "f"]  # b is starred, d is already in Trash

    assert api.trashed == []  # the review alone changes nothing
    client.post(f"/plans/{token}/execute", data={"confirm": "TRASH"})
    assert wait_job(app).state == "done"
    assert [sorted(x) for x in api.trashed] == [plan_ids]
    assert "expired or was already used" in client.post(f"/plans/{token}/execute", data={"confirm": "TRASH"}).text


def test_label_plan_from_ticked_messages(app_client):
    client, api, app = app_client
    client.post("/queue/add", data={"kind": "ids", "ids": "c,e,b", "action": "label", "label": "Keep-Me",
                                    "include_important": "true"})
    client.post("/queue/dryrun", data={"action": "label"})
    token = next(iter(app.state.plans))
    client.post(f"/plans/{token}/execute", data={"confirm": "LABEL"})
    wait_job(app)
    assert api.labelled == [("Keep-Me", ["c", "e"])]  # starred b is never selected
    # the new label shows up right away (labels page, Move page) without a new scan
    assert "Keep-Me" in client.get("/labels").text and 'data-drag-value="Keep-Me"' in client.get("/move").text


def test_setup_validates_and_stores_secrets_privately(app_client, settings, monkeypatch):
    client, _, _ = app_client
    monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)
    r = client.post("/setup/imap", data={"address": "me@gmail.com", "password": "hunter2!"})
    assert "16 letters" in r.text and not settings.env_path.exists()
    monkeypatch.setattr(gmail_imap, "check_login", lambda s: "Connected.")
    r = client.post("/setup/imap", data={"address": "me@gmail.com", "password": "abcd efgh ijkl mnop"})
    assert "Saved and tested" in r.text
    assert oct(os.stat(settings.env_path).st_mode & 0o777) == "0o600"
    assert "abcdefghijklmnop" not in client.get("/setup").text

    bad = client.post("/setup/credentials", files={"file": ("c.json", b'{"web": {}}', "application/json")})
    assert "Desktop app" in bad.text and not settings.credentials_path.exists()
    good = b'{"installed": {"client_id": "x.apps.googleusercontent.com", "client_secret": "s"}}'
    assert "Saved" in client.post("/setup/credentials", files={"file": ("c.json", good, "application/json")}).text
    assert oct(os.stat(settings.credentials_path).st_mode & 0o777) == "0o600"


def test_missing_google_setup_fails_safely_with_a_pointer_to_setup(app_client, monkeypatch):
    from declutter.providers.gmail_api import AuthError

    client, api, app = app_client

    def no_auth(*a, **k):
        raise AuthError("missing credentials.json")

    monkeypatch.setattr(api, "trash", no_auth)
    client.post("/queue/add", data={"kind": "sender", "value": "deals@shop.com"})
    client.post("/queue/dryrun", data={"action": "trash"})
    token = next(iter(app.state.plans))
    client.post(f"/plans/{token}/execute", data={"confirm": "TRASH"})
    job = wait_job(app)
    assert job.state == "error" and job.link == "/setup" and "nothing was changed" in job.result


def test_suggestions_tabs_and_bulk_add(app_client):
    client, _, app = app_client
    page = client.get("/suggestions?only=review").text
    assert "Safe to delete" in page and "Needs a look" in page and 'name="key"' in page
    assert "Select at least one" in client.post("/queue/add-many", data={"by": "sender", "action": "trash"}).text
    assert "Type a label" in client.post("/queue/add-many", data={"by": "sender", "action": "label",
                                                                  "key": "friend@mail.com"}).text
    r = client.post("/queue/add-many", data={"by": "sender", "action": "trash", "key": ["friend@mail.com"],
                                             "include_important": "true"})
    assert "Review and confirm" in r.text and len(app.state.queue) == 1
    assert app.state.queue[0].selection.include_important


def test_mail_drilldown_lists_messages_and_queues_picked_ids(app_client):
    client, api, app = app_client
    page = client.get("/mail?scope=%40shop.com&sort=newest").text
    assert 'name="pick" value="a"' in page and 'name="pick" value="b" disabled' in page  # b is starred
    assert 'value="d"' not in page  # already in Trash
    topic = client.get("/mail?scope=%40shop.com&topic=Big%20sale%20%23").text
    assert 'value="f"' in topic and 'value="a"' not in topic
    assert "Select at least one" in client.post("/queue/add", data={"kind": "ids", "ids": ""}).text
    r = client.post("/queue/add", data={"kind": "ids", "ids": "a,f", "include_important": "true"})
    assert "Review and confirm" in r.text
    client.post("/queue/dryrun", data={"action": "trash"})
    assert sorted(next(iter(app.state.plans.values())).ids) == ["a", "f"]


def test_direct_trash_from_selection_and_queue_survives_restart(app_client, settings):
    client, api, app = app_client
    # "Move to Trash…" builds a dry run for just the selection, without touching the queue.
    r = client.post("/selection/plan", data={"kind": "ids", "ids": "a,c", "action": "trash"})
    assert "2 messages" in r.text and app.state.queue == []
    assert "Select at least" in client.post("/selection/plan", data={"kind": "sender", "action": "trash"}).text

    # "Add to queue" persists, and queued rows are marked on the page.
    client.post("/selection/queue", data={"kind": "sender", "key": ["friend@mail.com"], "action": "trash"})
    client.post("/selection/queue", data={"kind": "ids", "ids": "c", "action": "trash"})
    assert "in queue" in client.get("/suggestions?only=review").text
    assert 'class=" queued"' in client.get("/mail?scope=%40shop.com").text.replace("  ", " ")
    restarted = create_app(settings, api=FakeApi())
    assert [q.selection.kind for q in restarted.state.queue] == ["sender", "ids"]

    # Executing the direct plan removes nothing from the queue.
    token = next(t for t, p in app.state.plans.items() if sorted(p.ids) == ["a", "c"])
    client.post(f"/plans/{token}/execute", data={"confirm": "TRASH"})
    wait_job(app)
    assert sorted(api.trashed[0]) == ["a", "c"] and len(app.state.queue) == 2


def _b64(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(data).decode().rstrip("=")


FULL_MESSAGE = {
    "id": "a", "threadId": "a", "labelIds": ["INBOX"], "sizeEstimate": 1000,
    "payload": {"mimeType": "multipart/mixed", "headers": [
        {"name": "From", "value": "Shop <deals@shop.com>"}, {"name": "Subject", "value": "=?UTF-8?B?QsO8cm8=?="}],
        "parts": [
            {"partId": "0", "mimeType": "text/html",
             "headers": [{"name": "Content-Type", "value": "text/html; charset=utf-8"}],
             "body": {"data": _b64(b'<p>Hi</p><script>alert(1)</script><img src="cid:logo1">')}},
            {"partId": "1", "mimeType": "image/png", "filename": "logo.png",
             "headers": [{"name": "Content-ID", "value": "<logo1>"}], "body": {"attachmentId": "att1", "size": 4}},
            {"partId": "2", "mimeType": "text/html", "filename": "evil.html",
             "body": {"data": _b64(b"<script>x</script>")}},
        ]},
}


def test_message_viewer_is_sandboxed_and_serves_attachments_safely(app_client, monkeypatch):
    client, api, _ = app_client
    api.get_full = lambda mid: FULL_MESSAGE
    api.get_attachment = lambda mid, att: b"\x89PNG"
    page = client.get("/message/a").text
    assert "Büro" in page and "logo.png" in page and 'sandbox' in page and "Everything from deals@shop.com" in page

    body = client.get("/message/a/body")
    csp = body.headers["content-security-policy"]
    assert "sandbox" in csp and "default-src 'none'" in csp and "frame-ancestors 'self'" in csp
    assert "https:" not in csp and "https:" in client.get("/message/a/body?remote=1").headers["content-security-policy"]
    assert 'src="/message/a/part/1"' in body.text  # cid: image rewritten to our endpoint

    img = client.get("/message/a/part/1")
    assert img.content == b"\x89PNG" and img.headers["content-type"] == "image/png"
    assert img.headers["content-disposition"].startswith("inline")
    html_att = client.get("/message/a/part/2")
    assert html_att.headers["content-type"] == "application/octet-stream"
    assert html_att.headers["content-disposition"].startswith("attachment")
    assert client.get("/message/a/part/1?download=1").headers["content-disposition"].startswith("attachment")
    assert client.get("/message/a/part/..%2F1").status_code in (400, 404)


def test_topic_selection_from_viewer(app_client):
    client, _, app = app_client
    r = client.post("/selection/plan", data={"kind": "topic", "scope": "deals@shop.com", "key": "Big sale #",
                                             "action": "trash", "include_important": "true"})
    assert "1 messages" in r.text or "1 message" in r.text


def test_preview_and_one_click_trash_of_a_single_mail(app_client):
    client, api, _ = app_client
    api.get_full = lambda mid: FULL_MESSAGE
    page = client.get("/message/a/preview").text
    assert "Trash → next" in page and "Keep → next" in page and "logo.png" in page
    assert "Starred mail is always kept" in client.post("/message/b/trash").text and api.trashed == []
    assert "data-trashed" in client.post("/message/a/trash").text and api.trashed == [["a"]]
    assert "in Trash" not in page and "★ kept" in client.get("/message/b/preview").text


def test_empty_trash_needs_review_and_tick(app_client, monkeypatch, settings):
    from declutter.util import save_env

    client, _, app = app_client
    assert "Empty Trash now" in client.post("/trash/review").text  # no app password: points to Gmail
    save_env(settings.env_path, {"GMAIL_ADDRESS": "me@gmail.com", "GMAIL_APP_PASSWORD": "abcdabcdabcdabcd"})
    monkeypatch.setattr(gmail_imap, "sync_trash", lambda s, conn: 12)
    emptied = []
    monkeypatch.setattr(gmail_imap, "empty_trash", lambda s, conn, progress, stop: emptied.append(1) or 12)
    review = client.post("/trash/review").text
    assert "12 messages" in review and "permanent" in review
    token = review.split("/trash/empty/")[1].split('"')[0]
    assert "Tick the box" in client.post(f"/trash/empty/{token}").text and not emptied
    review = client.post("/trash/review").text
    token = review.split("/trash/empty/")[1].split('"')[0]
    client.post(f"/trash/empty/{token}", data={"understood": "yes"})
    assert wait_job(app).state == "done" and emptied == [1]
    assert "expired" in client.post(f"/trash/empty/{token}", data={"understood": "yes"}).text


def test_plain_text_fallback_is_escaped_and_readable(app_client):
    client, api, _ = app_client
    api.get_full = lambda mid: FULL_MESSAGE
    r = client.get("/message/a/text").text
    assert "Hi" in r and "<script" not in r and "alert(1)" not in r  # scripts dropped, nothing executable
    assert 'data-fallback="/message/a/text"' in client.get("/message/a/preview").text


def test_html_to_text_keeps_structure():
    from declutter.viewer import html_to_text

    out = html_to_text("<style>x{}</style><p>Hello &amp; welcome</p>"
                       "<div>Line 2<img alt='Logo'></div><script>bad()</script>")
    assert out.splitlines()[0] == "Hello & welcome" and "Line 2[Logo]" in out
    assert "bad()" not in out and "x{}" not in out


def test_finished_job_is_announced_once_so_the_page_can_update(app_client):
    import json as _json

    client, api, app = app_client
    client.post("/selection/plan", data={"kind": "ids", "ids": "a", "action": "trash"})
    token = next(iter(app.state.plans))
    client.post(f"/plans/{token}/execute")
    wait_job(app)
    first = client.get("/job")
    (finished,) = _json.loads(first.headers["hx-trigger"])["job-finished"]["jobs"]
    assert (finished["kind"], finished["state"], finished["action"]) == ("Move to Trash", "done", "trash")
    assert "hx-trigger" not in client.get("/job").headers  # only once
    assert "mail-trashed" in client.post("/message/c/trash").headers.get("hx-trigger", "")



def test_jobs_queue_up_instead_of_being_refused(app_client):
    import threading as _threading

    client, api, app = app_client
    gate = _threading.Event()
    order = []

    def slow_trash(conn, ids, progress=None, stop=None):
        gate.wait(5)
        order.append(list(ids))
        return len(ids), 0

    api.trash = slow_trash
    ids = []
    for mid in ("a", "c", "f"):
        client.post("/selection/plan", data={"kind": "ids", "ids": mid, "action": "trash"})
        token = next(t for t, p in app.state.plans.items() if p.ids == [mid])
        r = client.post(f"/plans/{token}/execute")
        assert "Another job" not in r.text
        ids.append(r.headers["x-job-id"])
    banner = client.get("/job").text
    assert "Next up" in banner and len(set(ids)) == 3
    gate.set()
    wait_job(app)
    assert order == [["a"], ["c"], ["f"]]  # in order, one at a time


def test_landing_is_get_started_until_signed_in_and_scanned_then_suggestions(app_client, settings, tmp_path):
    from declutter.config import Settings

    fresh = TestClient(create_app(Settings.load(tmp_path / "fresh"), api=FakeApi()))
    r = fresh.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/setup"
    page = fresh.get("/setup").text
    assert "Get started" in page and "What it needs, and why" in page and "rename or move it" in page
    assert "Do step 1" in page  # can't scan before signing in

    client, _, _ = app_client  # has scanned mail, but no Google sign-in file yet
    assert client.get("/", follow_redirects=False).headers["location"] == "/setup"
    settings.credentials_path.write_text('{"installed": {"client_id": "x", "client_secret": "y"}}')
    assert client.get("/", follow_redirects=False).headers["location"] == "/suggestions"
    assert "You're all set" in client.get("/setup").text

    page = client.get("/overview").text
    assert "Biggest senders" in page and "/mail?scope=deals%40shop.com" in page
    assert "/groups?category=CATEGORY_PROMOTIONS" in page and "/groups?year=" in page
    year = __import__("time").strftime("%Y")
    assert "news@shop.com" in client.get(f"/groups?year={year}").text


class FakeAccount:
    kind, name, address, configured = "imap", "Yahoo Mail", "me@yahoo.example", True

    def __init__(self):
        self.copies, self.created = [], []

    def needs_sign_in(self):
        return False

    def folders(self):
        from declutter.providers.other_account import Folder
        return [Folder("Inbox", "Inbox", 0, 3), Folder("Archive/Bank", "Bank", 1, 0)]

    def create_folder(self, name):
        self.created.append(name)

    def messages(self, folder, limit=50):
        return [{"subject": "Hello there", "sender": "x@y.example", "ts": 0, "size": 10}]

    def dest_key(self, folder):
        return f"{self.address}/{folder}"

    def copy(self, conn, ids, folder, progress=None, stop=None):
        self.copies.append((folder, sorted(ids)))
        for i in ids:
            conn.execute("INSERT OR IGNORE INTO copied(msgid, dest) VALUES (?, ?)", (i, self.dest_key(folder)))
        conn.commit()
        return len(ids), 0


@pytest.fixture
def move_client(db, settings):
    api, acct = FakeApi(), FakeAccount()
    app = create_app(settings, api=api, other=lambda: acct)
    client = TestClient(app)
    client.headers["X-CSRF-Token"] = app.state.csrf
    return client, api, acct, app


def test_move_page_shows_gmail_side_and_other_accounts_folders(move_client):
    client, _, _, _ = move_client
    page = client.get("/move?kind=sender&value=deals@shop.com").text
    assert 'data-drag-kind="sender"' in page and 'value="a"' in page and 'value="d"' not in page  # d is in Trash
    pane = client.get("/move/account").text
    assert 'data-drop-folder="Archive/Bank"' in pane and "me@yahoo.example" in pane
    assert "Hello there" in client.get("/move/folder?name=Inbox").text


def test_drop_then_move_copies_first_and_trashes_only_unstarred_copies(move_client):
    client, api, acct, app = move_client
    r = client.post("/move/plan", data={"folder": "Archive/Bank", "kind": "ids", "ids": "a,b,c"})
    assert "3 mails" in r.text and "1 starred mail will be copied" in r.text
    assert acct.copies == [] and api.trashed == []  # the drop alone changes nothing
    token = next(iter(app.state.plans))
    r = client.post(f"/plans/{token}/execute", data={"then_trash": "1"})
    assert r.headers["X-Job-Action"] == "move"
    job = wait_job(app)
    assert job.state == "done", job.result
    assert acct.copies == [("Archive/Bank", ["a", "b", "c"])]
    assert [sorted(x) for x in api.trashed] == [["a", "c"]]  # starred b stays in Gmail


def test_copy_only_and_whole_label_drop(move_client, db):
    client, api, acct, app = move_client
    db.execute("UPDATE messages SET labels = labels || 'Bank,' WHERE id IN ('a', 'c', 'd')")
    db.commit()
    r = client.post("/move/plan", data={"folder": "Inbox", "kind": "label", "value": "Bank"})
    assert "label Bank" in r.text and "2 mails" in r.text  # d is in Trash
    token = next(iter(app.state.plans))
    client.post(f"/plans/{token}/execute", data={"then_trash": ""})
    assert wait_job(app).state == "done"
    assert acct.copies == [("Inbox", ["a", "c"])] and api.trashed == []
    again = client.post("/move/plan", data={"folder": "Inbox", "kind": "ids", "ids": "a"})
    assert "already in that folder" in again.text


def test_connecting_the_other_account_validates_and_keeps_secrets_local(app_client, settings):
    client, _, _ = app_client
    assert "Connect the other account" in client.get("/move/account").text
    r = client.post("/move/account", data={"provider": "outlook", "address": "me@hotmail.com", "client_id": "nope"})
    assert "Application (client) ID" in r.text
    r = client.post("/move/account", data={"provider": "yahoo", "address": "me@yahoo.com"})
    assert "Enter the app password" in r.text
    assert "DEST_APP_PASSWORD" not in (settings.env_path.read_text() if settings.env_path.exists() else "")


def test_trash_everything_with_a_label_after_review_keeps_starred(app_client, db):
    client, api, app = app_client
    db.execute("UPDATE messages SET labels = labels || 'Old-Bank,' WHERE id IN ('b', 'd', 'e', 'f')")
    db.commit()
    assert "Trash all" in client.get("/labels").text
    r = client.post("/label/trash-plan", data={"label": "Old-Bank"})
    assert "2 messages" in r.text and "1</strong> starred" in r.text  # e, f; b starred; d already in Trash
    assert api.trashed == []
    token = next(iter(app.state.plans))
    client.post(f"/plans/{token}/execute")
    assert wait_job(app).state == "done"
    assert [sorted(x) for x in api.trashed] == [["e", "f"]]
    assert "Choose one of your own labels" in client.post("/label/trash-plan", data={"label": "INBOX"}).text


def _media_message(mid):
    import base64
    jpg = base64.urlsafe_b64encode(b"\xff\xd8" + b"x" * 20000).decode()
    return {"id": mid, "threadId": mid, "labelIds": ["INBOX"], "payload": {
        "mimeType": "multipart/mixed", "headers": [{"name": "Subject", "value": "Trip"}],
        "parts": [
            {"partId": "0", "mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(b"hi").decode()}},
            {"partId": "1", "mimeType": "image/jpeg", "filename": "IMG_1.jpg", "body": {"size": 20002, "data": jpg}},
            {"partId": "2", "mimeType": "image/png", "filename": "logo.png", "body": {"size": 300, "data": "AAAA"}},
            {"partId": "3", "mimeType": "application/octet-stream", "filename": "clip.MOV",
             "body": {"size": 50000, "attachmentId": "att-3"}},
        ]}}


def test_photos_and_videos_download_in_one_zip(app_client, settings, db):
    import io
    import zipfile
    client, api, app = app_client
    api.get_full = _media_message
    api.get_attachment = lambda mid, att: b"video-bytes" * 5000
    r = client.get("/message/a/media.zip")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert sorted(zipfile.ZipFile(io.BytesIO(r.content)).namelist()) == ["IMG_1.jpg", "clip.MOV"]  # no logo
    mail_date = time.localtime(db.execute("SELECT internal_ts FROM messages WHERE id='a'").fetchone()[0])[:3]
    assert {i.date_time[:3] for i in zipfile.ZipFile(io.BytesIO(r.content)).infolist()} == {mail_date}  # not today
    assert "Download all (.zip)" in client.get("/message/a").text

    r = client.post("/selection/media", data={"kind": "ids", "ids": "a,c"})
    assert "Collecting photos and videos from 2 mails" in r.text
    job = wait_job(app)
    assert job.state == "done" and job.download.endswith(".zip"), job.result
    zipped = client.get(f"/downloads/{job.download}")
    names = zipfile.ZipFile(io.BytesIO(zipped.content)).namelist()
    assert len(names) == 4 and all(n[:4].isdigit() for n in names)  # dated, and clashing names kept apart
    assert client.get("/downloads/..%2F.env").status_code == 404


def test_send_photos_to_a_onedrive_album_once(app_client, settings, monkeypatch):
    from declutter.providers import onedrive
    from declutter.util import save_env
    client, api, app = app_client
    api.get_full = _media_message
    api.get_attachment = lambda mid, att: b"video-bytes" * 5000
    assert "same one-time Microsoft app ID" in client.post("/onedrive/dialog", data={"kind": "ids", "ids": "a"}).text
    save_env(settings.env_path, {"OUTLOOK_CLIENT_ID": "00000000-0000-0000-0000-000000000001"})

    sent = []

    class FakeDrive:
        def __init__(self, *a, **k):
            pass

        def signed_in(self):
            return True

        def ensure_folder(self, path):
            sent.append(("folder", path))

        def upload(self, folder, name, data, when):
            sent.append((name, when.year))
            return {"id": name}

        def add_to_album(self, name, ids):
            sent.append(("album", name, tuple(ids)))
            return {"webUrl": "https://onedrive.example/album"}

    monkeypatch.setattr(onedrive, "OneDrive", FakeDrive)
    r = client.post("/onedrive/dialog", data={"kind": "ids", "ids": "a", "title": "Trip"})
    assert 'value="Trip"' in r.text and "Send to OneDrive" in r.text
    token = next(t for t, p in app.state.plans.items() if p.action == "onedrive")
    client.post(f"/onedrive/send/{token}", data={"album": "Trip / 2007"})
    job = wait_job(app)
    assert job.state == "done", job.result
    assert ("folder", "Pictures/From Gmail/Trip 2007") in sent and job.url.endswith("/album")
    assert {n for n, *_ in sent if n.endswith((".jpg", ".MOV"))} == {"IMG_1.jpg", "clip.MOV"}  # logo skipped

    sent.clear()  # sending the same mail to the same album again uploads nothing
    client.post("/onedrive/dialog", data={"kind": "ids", "ids": "a", "title": "Trip"})
    token = next(t for t, p in app.state.plans.items() if p.action == "onedrive")
    client.post(f"/onedrive/send/{token}", data={"album": "Trip / 2007"})
    assert "already there" in wait_job(app).result and not [s for s in sent if s[0] != "folder"]


def test_onedrive_uploads_run_in_parallel(app_client, settings, monkeypatch, db):
    import threading

    from declutter.providers import onedrive
    from declutter.util import save_env
    client, api, app = app_client
    api.get_full = _media_message  # 2 photos/videos per mail
    api.get_attachment = lambda mid, att: b"v" * 50000
    save_env(settings.env_path, {"OUTLOOK_CLIENT_ID": "00000000-0000-0000-0000-000000000001"})
    for i in range(6):
        db.execute("INSERT INTO messages (id, sender_email, domain, subject, internal_ts, size, labels) "
                   "VALUES (?, 'p@x.example', 'x.example', 'pics', 0, 1, ',INBOX,')", (f"m{i}",))
    db.commit()
    active, peak, lock = [0], [0], threading.Lock()

    class SlowDrive:
        def __init__(self, *a, **k):
            pass

        def signed_in(self):
            return True

        def ensure_folder(self, path):
            pass

        def upload(self, folder, name, data, when):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.15)
            with lock:
                active[0] -= 1
            return {"id": name}

        def add_to_album(self, name, ids):
            return {"webUrl": ""}

    monkeypatch.setattr(onedrive, "OneDrive", SlowDrive)
    client.post("/onedrive/dialog", data={"kind": "ids", "ids": ",".join(f"m{i}" for i in range(6))})
    token = next(t for t, p in app.state.plans.items() if p.action == "onedrive")
    started = time.time()
    client.post(f"/onedrive/send/{token}", data={"album": "Pics"})
    job = wait_job(app)
    assert job.state == "done" and "Uploaded 12 photos" in job.result, job.result
    assert peak[0] > 1 and time.time() - started < 12 * 0.15  # several at once, faster than one by one


def test_unstar_lets_a_starred_mail_be_trashed(app_client, db):
    client, api, app = app_client
    page = client.get("/mail?scope=deals@shop.com").text
    assert "☆ Unstar" in page and "Unstar all starred" in page
    assert "★ 1 · ☆ Unstar" in client.get("/groups").text  # right on the sender's row
    assert "★ 1 · ☆ Unstar" in client.get("/suggestions?only=keep").text
    client.post("/selection/plan", data={"kind": "ids", "ids": "b", "action": "trash"})
    assert not any(p.ids for p in app.state.plans.values())  # starred b is never selected

    r = client.post("/unstar", data={"ids": "b"})
    assert "unstarred" in r.text and "mail-unstarred" in r.headers["HX-Trigger"]
    assert api.unstarred == [["b"]]
    assert ",STARRED," not in db.execute("SELECT labels FROM messages WHERE id='b'").fetchone()[0]
    r = client.post("/selection/plan", data={"kind": "ids", "ids": "b", "action": "trash"})
    assert "1 messages" in r.text or "1 mail" in r.text

    db.execute("UPDATE messages SET labels = labels || 'STARRED,' WHERE id IN ('a', 'f')")
    db.commit()
    r = client.post("/unstar", data={"scope": "deals@shop.com"})  # every starred mail from the sender
    assert "unstarred 2" in r.text and api.unstarred[-1] == ["a", "f"]


def _raw_for_media_message():
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "x@shop.com", "me@gmail.com", "Trip"
    m["Date"], m["Message-ID"] = "Tue, 10 Mar 2009 10:00:00 +0000", "<trip@shop.com>"
    m.set_content("hi")
    m.add_attachment(b"\xff\xd8" + b"x" * 20000, maintype="image", subtype="jpeg", filename="IMG_1.jpg")
    m.add_attachment(b"tiny", maintype="image", subtype="png", filename="logo.png")
    m.add_attachment(b"video-bytes" * 5000, maintype="application", subtype="octet-stream", filename="clip.MOV")
    return m.as_bytes()


class FakeFolderDrive:
    uploads: list = []

    def __init__(self, *a, **k):
        pass

    def signed_in(self):
        return True

    def folders(self, path=""):
        return {"name": path or "root", "webUrl": "https://onedrive.example/root"}, [
            {"name": "Documents", "folder": {"childCount": 3}}]

    def ensure_folder(self, path):
        return {"webUrl": f"https://onedrive.example/{path}"}

    def upload(self, folder, name, data, when):
        FakeFolderDrive.uploads.append((folder, name))
        return {"id": name, "name": name, "webUrl": f"https://onedrive.example/{folder}/{name}"}


def test_drop_mail_on_a_onedrive_folder_and_replace_attachments_with_links(app_client, settings, monkeypatch, db):
    import email

    from declutter.providers import onedrive
    from declutter.util import save_env
    client, api, app = app_client
    api.get_full = _media_message
    api.get_attachment = lambda mid, att: b"video-bytes" * 5000
    api.get_raw = lambda mid: (_raw_for_media_message(), {"labelIds": ["INBOX", "Trips", "UNREAD"], "threadId": "t1"})
    inserted = []

    def insert(raw, labels, thread_id=""):
        inserted.append((raw, labels, thread_id))
        return {"id": "new1", "threadId": thread_id, "labelIds": labels, "sizeEstimate": len(raw),
                "internalDate": "1236679200000", "payload": {"headers": [
                    {"name": "From", "value": "x@shop.com"}, {"name": "Subject", "value": "Trip"}]}}
    api.insert = insert
    save_env(settings.env_path, {"OUTLOOK_CLIENT_ID": "00000000-0000-0000-0000-000000000001"})
    FakeFolderDrive.uploads = []
    monkeypatch.setattr(onedrive, "OneDrive", FakeFolderDrive)

    pane = client.get("/move/onedrive").text
    assert 'data-drop-folder="Documents"' in pane and 'data-drop-url="/move/onedrive/plan"' in pane
    assert "☁ OneDrive" in client.get("/move/dest").text  # the tab used last is remembered
    r = client.post("/move/onedrive/plan", data={"folder": "Documents", "kind": "ids", "ids": "a,b"})
    assert "OneDrive › Documents" in r.text and "Replace the attachments with OneDrive links" in r.text
    assert "1 starred mail" in r.text
    token = next(t for t, p in app.state.plans.items() if p.action == "onedrive-folder")
    r = client.post(f"/onedrive/send/{token}/folder", data={"what": "media", "after": "trash"})
    assert "upload all their attachments" in r.text  # trashing after a photos-only upload would lose files

    r = client.post(f"/onedrive/send/{token}/folder", data={"what": "all", "after": "links"})
    assert r.headers["X-Job-Action"] == "move"
    job = wait_job(app)
    assert job.state == "done", job.result
    assert {n for _, n in FakeFolderDrive.uploads} == {"IMG_1.jpg", "clip.MOV", "logo.png"}  # every attached file

    assert len(inserted) == 1  # b is starred: uploaded, but the mail itself is never changed
    raw, labels, thread = inserted[0]
    assert labels == ["INBOX", "Trips", "UNREAD"] and thread == "t1"
    new = email.message_from_bytes(raw)
    assert new["Message-ID"] == "<trip@shop.com>" and new["Date"] == "Tue, 10 Mar 2009 10:00:00 +0000"
    assert not [p.get_filename() for p in new.walk() if p.get_filename()]  # every uploaded file is now a link
    body = b"".join(p.get_payload(decode=True) or b"" for p in new.walk() if p.get_content_type() == "text/html")
    assert b"https://onedrive.example/Documents/IMG_1.jpg" in body and b"clip.MOV" in body
    assert api.trashed == [["a"]] and "Replaced the attachments in 1 mail" in job.result
    assert db.execute("SELECT subject FROM messages WHERE id = 'new1'").fetchone() == ("Trip",)

    FakeFolderDrive.uploads = []  # dropping the same mail again uploads nothing twice
    client.post("/move/onedrive/plan", data={"folder": "Documents", "kind": "ids", "ids": "b"})
    token = next(t for t, p in app.state.plans.items() if p.action == "onedrive-folder")
    client.post(f"/onedrive/send/{token}/folder", data={"what": "all", "after": "keep"})
    assert wait_job(app).state == "done" and FakeFolderDrive.uploads == []
