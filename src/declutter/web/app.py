"""Local web UI (FastAPI + HTMX). Binds to 127.0.0.1 only; nothing is sent anywhere but Google.

Safety model, same as the CLI:
- A dry run freezes the exact message IDs into a short-lived plan; confirming executes that plan only.
- Trash and label are the only writes (both reversible). Starred mail is never selected.
- Every state-changing request needs the per-launch CSRF token and a localhost Host header.
"""
from __future__ import annotations

import dataclasses
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
import zipfile
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, as_completed, wait
from dataclasses import asdict, dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import __version__, relink, store, suggest, viewer
from ..config import Settings
from ..providers import gmail_imap, onedrive, other_account, outlook
from ..providers.base import Stopped, check_stop
from ..providers.gmail_api import AuthError, GmailApi
from ..util import chunked, human_size, load_env, save_env, subject_topic

HERE = Path(__file__).parent
log = logging.getLogger(__name__)
MEDIA_LIMIT = 5000  # mails per photo/video download
MEDIA_WORKERS = 6  # parallel Gmail fetches / OneDrive uploads; well within both services' limits
GOOGLE_HINT = "If a Google sign-in tab opened in your browser, finish it there (first time only)."
PLAN_TTL = 15 * 60
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "testserver"}


# ---------------------------------------------------------------- state

@dataclass
class QueueItem:
    id: str
    action: str  # "trash" | "label"
    title: str
    selection: store.Selection
    label: str = ""


@dataclass
class Plan:
    token: str
    action: str
    label: str
    ids: list[str]
    summary: dict
    description: str
    created: float = field(default_factory=time.time)
    item_ids: list[str] = field(default_factory=list)


@dataclass
class Job:
    kind: str = ""
    message: str = ""
    done: int = 0
    total: int = 0
    state: str = "idle"  # idle | waiting | running | done | error | stopped
    result: str = ""
    started: float = 0.0
    notice: str = ""
    hint: str = ""
    link: str = ""
    action: str = ""  # "trash" | "label" | "" — lets the page update the rows it changed
    detail: str = ""  # e.g. "78 mails", shown while waiting
    download: str = ""  # file in the downloads folder, offered when the job is done
    url: str = ""  # e.g. the OneDrive album, opened in a new tab
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    announced: bool = False


class JobRunner:
    """Background jobs: run one at a time, in order, on a worker thread with its own DB connection.

    New jobs never get refused; they wait their turn. One worker keeps Gmail's per-user rate limits
    predictable and avoids two jobs fighting over the same messages.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.current: Job | None = None
        self.waiting: list[tuple[Job, object]] = []
        self.finished: list[Job] = []
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._worker: threading.Thread | None = None

    @property
    def job(self) -> Job:
        """The job to show: the running one, else the most recently finished one."""
        if self.current:
            return self.current
        return self.finished[-1] if self.finished else Job()

    @property
    def busy(self) -> bool:
        return self.current is not None or bool(self.waiting)

    @property
    def queued(self) -> list[Job]:
        return [j for j, _ in self.waiting]

    def start(self, kind: str, fn, hint: str = "", action: str = "", detail: str = "") -> Job:
        job = Job(kind=kind, message="Waiting for the job before it…", state="waiting", hint=hint,
                  action=action, detail=detail)
        with self._wake:
            self.waiting.append((job, fn))
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._loop, daemon=True)
                self._worker.start()
            self._wake.notify()
        return job

    def unannounced(self) -> list[Job]:
        with self._lock:
            out = [j for j in self.finished if not j.announced]
            for j in out:
                j.announced = True
            return out

    def progress(self, message: str, done: int, total: int) -> None:
        if self.current:
            self.current.message, self.current.done, self.current.total = message, done, total

    def _loop(self) -> None:
        while True:
            with self._wake:
                while not self.waiting:
                    if not self._wake.wait(timeout=60):
                        self._worker = None
                        return
                job, fn = self.waiting.pop(0)
                self.stop.clear()
                job.state, job.message, job.started = "running", "Starting...", time.time()
                self.current = job
            self._run(job, fn)
            with self._lock:
                self.current = None
                self.finished = (self.finished + [job])[-20:]

    def _run(self, job: Job, fn) -> None:
        conn = store.open_db(self.settings.db_path, check_same_thread=False)
        try:
            job.result = fn(conn, self) or "Done."
            job.state = "done"
        except Stopped:
            job.state, job.result = "stopped", "Stopped. Progress so far is saved."
        except AuthError:
            job.state, job.link = "error", "/setup"
            job.result = ("Google sign-in is not set up yet, so nothing was changed. "
                          "Add the sign-in file in Setup (step 1), then try again.")
        except gmail_imap.ImapError as exc:
            job.state, job.link = "error", "/setup"
            job.result = f"{exc} Nothing was changed."
        except Exception as exc:  # noqa: BLE001 - surface any failure in the UI
            job.state, job.result = "error", f"{type(exc).__name__}: {exc}"
        finally:
            conn.close()


SYSTEM_LABELS = {"INBOX", "SENT", "STARRED", "IMPORTANT", "UNREAD", "DRAFT", "SPAM", "TRASH", "CHAT",
                 "\\Seen", "\\Draft", "\\Muted"}


def _try(fn, *args):
    """fn(*args), or None if it fails (logged); for per-mail steps where one failure shouldn't stop the rest."""
    try:
        return fn(*args)
    except Stopped:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("%s failed: %s", getattr(fn, "__name__", "step"), exc)
        return None


def _user_labels(labels: str) -> list[str]:
    return [lbl for lbl in (labels or "").strip(",").split(",")
            if lbl and lbl not in SYSTEM_LABELS and not lbl.startswith("CATEGORY_")]


def _years(first: int | None, last: int | None) -> str:
    a = datetime.fromtimestamp(first).year if first else None
    b = datetime.fromtimestamp(last).year if last else None
    if not a or not b:
        return str(a or b or "")
    return str(a) if a == b else f"{a}–{b}"


# ---------------------------------------------------------------- app

def create_app(settings: Settings, api: GmailApi | None = None, other=None) -> FastAPI:
    """other: a factory returning the second mail account (tests and the demo pass a fake)."""
    app = FastAPI(title="digital-declutter", version=__version__, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["size"] = human_size
    templates.env.filters["date"] = lambda ts: datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else ""
    templates.env.filters["dt"] = lambda ts: datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
    templates.env.filters["year"] = lambda ts: datetime.fromtimestamp(ts).strftime("%Y") if ts else ""
    templates.env.filters["years"] = _years
    templates.env.filters["userlabels"] = _user_labels
    templates.env.filters["label"] = lambda s: s.replace("CATEGORY_", "").title()
    # Cache-busting for /static: browsers pick up new CSS/JS after an upgrade without a hard refresh.
    templates.env.globals["asset_v"] = str(int(max((HERE / "static" / f).stat().st_mtime
                                                   for f in ("app.js", "style.css"))))

    suggest.use_rules(settings.home)  # built-in rules + the data folder's rules.toml
    store.open_db(settings.db_path).close()  # create/upgrade the schema once, not per request

    state = app.state
    state.settings = settings
    state.api = api or GmailApi(settings)
    state.other = other or (lambda: other_account.load(settings))
    state.jobs = JobRunner(settings)
    state.queue: list[QueueItem] = []
    state.plans: dict[str, Plan] = {}
    state.csrf = secrets.token_urlsafe(32)
    queue_path = settings.home / "queue.json"

    def save_queue() -> None:
        data = [{"id": q.id, "action": q.action, "title": q.title, "label": q.label,
                 "selection": asdict(q.selection)} for q in state.queue]
        fd = os.open(queue_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    def load_queue() -> None:
        try:
            for d in json.loads(queue_path.read_text(encoding="utf-8")):
                state.queue.append(QueueItem(d["id"], d["action"], d["title"],
                                             store.Selection(**d["selection"]), d.get("label", "")))
        except (OSError, ValueError, KeyError, TypeError):
            pass

    load_queue()

    def build_plans(conn, items: list, action: str) -> list:
        plans = []
        for label in sorted({q.label for q in items}):
            group = [q for q in items if q.label == label]
            ids: list[str] = []
            seen: set[str] = set()
            for q in group:
                for mid in store.select_ids(conn, q.selection):
                    if mid not in seen:
                        seen.add(mid)
                        ids.append(mid)
            summary = store.summarize_ids(conn, ids)
            summary["excluded_important"] = summary["excluded_starred"] = 0
            for q in (i for i in group if i.selection.kind != "ids"):
                ex = store.excluded_counts(conn, q.selection)
                summary["excluded_important"] += ex["important"]
                summary["excluded_starred"] += ex["starred"]
            plan = Plan(secrets.token_urlsafe(16), action, label, ids, summary,
                        "; ".join(q.title for q in group)[:500], item_ids=[q.id for q in group])
            state.plans[plan.token] = plan
            plans.append(plan)
        return plans

    def selection_items(form, action: str, label: str) -> list:
        """Queue items for what is ticked on a page: senders/domains (key) or message ids."""
        kind = form.get("kind", "sender")
        include_important = form.get("include_important") == "true"
        if kind == "ids":
            ids = [i for i in (form.get("ids") or "").split(",") if i][:50000]
            if not ids:
                return []
            return [QueueItem(uuid.uuid4().hex[:10], action, form.get("title") or f"{len(ids)} selected mails",
                              store.Selection(kind="ids", ids=ids, include_important=True), label)]
        if kind == "topic":
            scope, topic = form.get("scope", ""), form.get("key", "")
            if not scope or not topic:
                return []
            return [QueueItem(uuid.uuid4().hex[:10], action, f"{scope} · {topic}",
                              store.Selection(kind="topic", scope=scope, value=topic,
                                              include_important=include_important), label)]
        if kind not in ("sender", "domain"):
            raise HTTPException(400, "Bad selection")
        return [QueueItem(uuid.uuid4().hex[:10], action, f"{kind}: {key}",
                          store.Selection(kind=kind, value=key, include_important=include_important), label)
                for key in form.getlist("key")]

    def queued_markers(kind: str) -> set:
        if kind == "ids":
            return {i for q in state.queue if q.selection.kind == "ids" for i in q.selection.ids}
        return {q.selection.value for q in state.queue if q.selection.kind == kind}

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in ALLOWED_HOSTS:
            return PlainTextResponse("Forbidden host", status_code=400)
        response = await call_next(request)
        if request.url.path.startswith("/message/") and request.url.path.endswith("/body"):
            remote = request.query_params.get("remote") == "1"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; font-src data:; "
                f"img-src 'self' data:{' https: http:' if remote else ''}; frame-ancestors 'self'; "
                "form-action 'none'; base-uri 'none'; sandbox")
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Cache-Control"] = "no-store"
            return response
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    def db():
        # FastAPI may open this on one worker thread and use it on another; each request uses it serially.
        conn = store.connect(settings.db_path, check_same_thread=False)
        try:
            yield conn
        finally:
            conn.close()

    def csrf(request: Request):
        if not secrets.compare_digest(request.headers.get("x-csrf-token", ""), state.csrf):
            raise HTTPException(403, "Missing or invalid CSRF token")

    def setup_status() -> dict:
        env = load_env(settings.env_path)
        return {
            "credentials": settings.credentials_path.exists(),
            "read_token": settings.token_path("readonly").exists(),
            "modify_token": settings.token_path("modify").exists(),
            "imap": bool(env.get("GMAIL_ADDRESS") and env.get("GMAIL_APP_PASSWORD")),
            "gmail_address": env.get("GMAIL_ADDRESS", ""),
            "outlook": other_account.ImapAccount(settings, env).configured,
            "outlook_address": other_account.ImapAccount(settings, env).address,
        }

    def render(request: Request, name: str, **ctx) -> HTMLResponse:
        response = _render(request, name, **ctx)
        if name == "_job.html":
            finished = state.jobs.unannounced()
            if finished:
                # Tell the open page once per job, so it can update its rows and counts without reloading.
                response.headers["HX-Trigger"] = json.dumps({"job-finished": {"jobs": [
                    {"id": j.id, "kind": j.kind, "state": j.state, "action": j.action} for j in finished]}})
        return response

    def _render(request: Request, name: str, **ctx) -> HTMLResponse:
        status = setup_status()
        ctx.setdefault("setup", status)
        ctx.update(setup_ready=status["credentials"] or status["imap"])
        ctx.setdefault("here", request.url.path + (f"?{request.url.query}" if request.url.query else ""))
        ctx.update(csrf=state.csrf, queue_len=len(state.queue), job=state.jobs.job, jobs=state.jobs,
                   version=__version__, path=request.url.path)
        return templates.TemplateResponse(request, name, ctx)

    def prune_plans() -> None:
        now = time.time()
        for token in [t for t, p in state.plans.items() if now - p.created > PLAN_TTL]:
            del state.plans[token]

    # ------------------------------------------------------------ pages

    @app.get("/")
    def landing(conn: sqlite3.Connection = Depends(db)):
        """Getting started until Google sign-in is added and a scan has run; then the suggestions."""
        scanned = conn.execute("SELECT 1 FROM messages LIMIT 1").fetchone()
        ready = setup_status()["credentials"] and scanned
        return RedirectResponse("/suggestions" if ready else "/setup", status_code=303)

    @app.get("/overview", response_class=HTMLResponse)
    def overview(request: Request, conn: sqlite3.Connection = Depends(db)):
        ov = store.overview(conn)
        env = load_env(settings.env_path)
        top_senders = store.groups(conn, by="sender", sort="size", limit=8) if ov["total"][0] else []
        for g in top_senders:
            suggest.annotate(g)
        big = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(size),0) FROM messages WHERE {store.NOT_TRASH} "
                           "AND size >= 5242880").fetchone()
        sent = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(size),0) FROM messages WHERE {store.NOT_TRASH} "
                            "AND labels LIKE '%,SENT,%' AND size >= 1048576").fetchone()
        max_cat = max([c["size"] for c in ov["categories"]] + [1])
        max_year = max([y["size"] for y in ov["years"]] + [1])
        deletes = suggest.suggestions(conn, limit=400, only="delete") if ov["total"][0] else []
        return render(request, "overview.html", ov=ov, max_cat=max_cat, max_year=max_year,
                      delete_size=sum(g["size"] for g in deletes), delete_count=sum(g["count"] for g in deletes),
                      delete_groups=len(deletes), top_senders=top_senders, big=big, sent=sent,
                      has_credentials=settings.credentials_path.exists(),
                      has_imap=bool(env.get("GMAIL_ADDRESS") and env.get("GMAIL_APP_PASSWORD")),
                      home=settings.home)

    @app.get("/groups", response_class=HTMLResponse)
    def groups_page(request: Request, by: str = "sender", q: str = "", category: str = "", sort: str = "size",
                    page: int = 0, year: str = "", conn: sqlite3.Connection = Depends(db)):
        by = by if by in ("sender", "domain") else "sender"
        year = year if year.isdigit() and len(year) == 4 else ""
        rows = store.groups(conn, by=by, search=q, category=category, sort=sort, limit=100, offset=page * 100,
                            year=year)
        for g in rows:
            suggest.annotate(g)
        ctx = dict(rows=rows, by=by, q=q, category=category, sort=sort, page=page, year=year,
                   categories=[c for c in store.CATEGORIES if c != "TRASH"])
        if request.headers.get("hx-request") and request.headers.get("hx-target") == "group-rows":
            return render(request, "_group_rows.html", **ctx)
        return render(request, "groups.html", **ctx)

    @app.get("/topics", response_class=HTMLResponse)
    def topics_partial(request: Request, scope: str, conn: sqlite3.Connection = Depends(db)):
        return render(request, "_topics.html", scope=scope, topics=store.topics(conn, scope))

    @app.get("/messages", response_class=HTMLResponse)
    def messages_partial(request: Request, scope: str, topic: str = "", conn: sqlite3.Connection = Depends(db)):
        return render(request, "_messages.html", rows=store.messages_in(conn, scope, topic), scope=scope)

    @app.get("/mail", response_class=HTMLResponse)
    def mail_page(request: Request, scope: str, topic: str = "", sort: str = "size", q: str = "",
                  conn: sqlite3.Connection = Depends(db)):
        sort = sort if sort in store.MESSAGE_SORTS else "size"
        rows = store.messages_in(conn, scope, topic, limit=1000, sort=sort, search=q)
        total, total_size = store.count_in(conn, scope, topic, q)
        by = "domain" if scope.startswith("@") else "sender"
        return render(request, "mail.html", rows=rows, scope=scope, topic=topic, sort=sort, q=q, by=by,
                      total=total, total_size=total_size, queued=queued_markers("ids"))

    # ------------------------------------------------------------ message viewer (fetched live, never stored)

    message_cache: OrderedDict = OrderedDict()
    cache_lock = threading.Lock()
    fetch_locks: dict[str, threading.Lock] = {}

    def full_message(message_id: str) -> dict:
        with cache_lock:
            if message_id in message_cache:
                message_cache.move_to_end(message_id)
                return message_cache[message_id]
            lock = fetch_locks.setdefault(message_id, threading.Lock())
        with lock:  # many parallel image requests share one fetch
            with cache_lock:
                if message_id in message_cache:
                    return message_cache[message_id]
            msg = state.api.get_full(message_id)
            with cache_lock:
                message_cache[message_id] = msg
                while len(message_cache) > 10:
                    message_cache.popitem(last=False)
                fetch_locks.pop(message_id, None)
            return msg

    def valid_id(message_id: str) -> str:
        if not message_id.isalnum() or len(message_id) > 32:
            raise HTTPException(400, "Bad message id")
        return message_id

    @app.get("/message/{message_id}", response_class=HTMLResponse)
    def message_page(request: Request, message_id: str, conn: sqlite3.Connection = Depends(db)):
        valid_id(message_id)
        row = conn.execute("SELECT sender_email, domain, subject, internal_ts, size, labels FROM messages "
                           "WHERE id = ?", (message_id,)).fetchone()
        try:
            msg = viewer.parse_message(full_message(message_id))
            error = ""
        except AuthError:
            msg, error = None, "Google sign-in is not set up yet (Setup, step 1), so the content can't be shown."
        except Exception as exc:  # noqa: BLE001
            msg, error = None, f"Could not load this message from Gmail: {exc}"
        context = {}
        if row:
            sender, domain, subject = row[0], row[1], row[2]
            context = {
                "sender": sender, "domain": domain, "topic": subject_topic(subject),
                "sender_stats": store.count_in(conn, sender),
                "domain_stats": store.count_in(conn, "@" + domain) if domain else (0, 0),
                "topic_stats": store.count_in(conn, sender, subject_topic(subject)),
            }
            groups = store.groups(conn, by="sender", search=sender, limit=1)
            if groups:
                g = suggest.annotate(groups[0])
                context.update(suggestion=g["suggestion"], reason=g["reason"], category=g["category"])
        labels = (msg["labels"] if msg else (row[5].strip(",").split(",") if row else []))
        images = [p for p in (msg["parts"] if msg else []) if p["mime"] in viewer.INLINE_IMAGE_TYPES]
        files = [p for p in (msg["parts"] if msg else []) if p not in images]
        if context.get("domain") in suggest.rules().personal_domains:
            context["domain"] = ""  # "everything from @gmail.com" would mean thousands of different people
        user_labels = _user_labels(row[5]) if row else []
        return render(request, "message.html", msg=msg, row=row, error=error, ctx=context, user_labels=user_labels,
                      starred="STARRED" in labels, important="IMPORTANT" in labels,
                      images=images, files=files, message_id=message_id,
                      media=[p for p in (msg["parts"] if msg else []) if viewer.is_media(p)],
                      queued=message_id in queued_markers("ids"))

    @app.get("/message/{message_id}/preview", response_class=HTMLResponse)
    def message_preview(request: Request, message_id: str, conn: sqlite3.Connection = Depends(db)):
        valid_id(message_id)
        row = conn.execute("SELECT sender_email, subject, internal_ts, size, labels FROM messages WHERE id = ?",
                           (message_id,)).fetchone()
        try:
            msg, error = viewer.parse_message(full_message(message_id)), ""
        except AuthError:
            msg, error = None, "Google sign-in is not set up yet (Setup, step 1), so the content can't be shown."
        except Exception as exc:  # noqa: BLE001
            msg, error = None, f"Could not load this message from Gmail: {exc}"
        labels = row[4] if row else ""
        images = [p for p in (msg["parts"] if msg else []) if p["mime"] in viewer.INLINE_IMAGE_TYPES]
        return render(request, "_preview.html", msg=msg, row=row, error=error, message_id=message_id,
                      starred=",STARRED," in labels, trashed=",TRASH," in labels, images=images,
                      media=[p for p in (msg["parts"] if msg else []) if viewer.is_media(p)],
                      files=[p for p in (msg["parts"] if msg else []) if p not in images],
                      user_labels=_user_labels(labels))

    @app.post("/message/{message_id}/trash", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def message_trash(message_id: str, conn: sqlite3.Connection = Depends(db)):
        """One mail, seen in the preview: move it to Trash right away (recoverable for 30 days)."""
        valid_id(message_id)
        row = conn.execute("SELECT labels, size, subject FROM messages WHERE id = ?", (message_id,)).fetchone()
        if row and ",STARRED," in row[0]:
            return HTMLResponse('<span class="added warn">Starred mail is always kept.</span>')
        try:
            moved, _failed = state.api.trash(conn, [message_id])
        except AuthError:
            return HTMLResponse('<span class="added warn">Set up Google sign-in first (Setup, step 1).</span>')
        if not moved:
            return HTMLResponse('<span class="added warn">Gmail did not accept the change; try again.</span>')
        store.log_action(conn, "trash", f"Mail: {(row[2] if row else message_id)[:80]}", 1, row[1] if row else 0)
        return HTMLResponse('<span class="added" data-trashed="1">Moved to Trash.</span>',
                            headers={"HX-Trigger": "mail-trashed"})

    @app.get("/message/{message_id}/text", response_class=HTMLResponse)
    def message_text(message_id: str):
        """Plain-text fallback, safe to put straight into the page (escaped)."""
        from html import escape

        valid_id(message_id)
        text = viewer.readable_text(viewer.parse_message(full_message(message_id)))
        inner = escape(text) or '<span class="muted">(No text in this message.)</span>'
        return HTMLResponse(f'<div class="textbody">{inner}</div>')

    @app.get("/message/{message_id}/body", response_class=HTMLResponse)
    def message_body(message_id: str, remote: str = ""):
        valid_id(message_id)
        msg = viewer.parse_message(full_message(message_id))
        if msg["html"]:
            body = viewer.rewrite_cid_images(msg["html"], message_id, msg["parts"])
        else:
            from html import escape
            body = ('<pre style="white-space:pre-wrap;font:14px/1.5 -apple-system,Segoe UI,sans-serif;margin:0">'
                    + escape(msg["text"] or "(This message has no text body.)") + "</pre>")
        return HTMLResponse('<!doctype html><meta charset="utf-8"><base target="_blank">'
                            '<style>body{margin:12px;font:14px/1.5 -apple-system,Segoe UI,sans-serif;}'
                            'img{max-width:100%;height:auto}</style>' + body)

    def part_data(message_id: str, part: dict) -> bytes:
        body = part.get("body", {}) or {}
        return (state.api.get_attachment(message_id, body["attachmentId"]) if body.get("attachmentId")
                else viewer.b64url(body.get("data", "")))

    def media_parts(raw: dict, media_only: bool = True) -> list[tuple[dict, dict]]:
        """(summary, raw part) for each photo or video (or, with media_only=False, every attachment)."""
        wanted = viewer.is_media if media_only else viewer.is_attachment
        out = []
        for p in viewer.parse_message(raw)["parts"]:
            part = viewer.find_part(raw, p["part_id"]) if wanted(p) else None
            if part is not None:
                out.append((p, part))
        return out

    def zip_media(zf: zipfile.ZipFile, name: str, data: bytes, ts: int | None) -> None:
        # Each file carries when the photo was taken (else the mail's date) instead of today's date,
        # so photo apps (OneDrive, Apple Photos) put it in the right place once unzipped.
        shot = viewer.photo_taken(data)
        stamp = shot.timetuple()[:6] if shot else time.localtime(max(ts, 315532800) if ts else time.time())[:6]
        # Photos and videos are already compressed; storing them is as small and much faster.
        zf.writestr(zipfile.ZipInfo(name, date_time=stamp), data, compress_type=zipfile.ZIP_STORED)

    def add_media(zf: zipfile.ZipFile, message_id: str, raw: dict, taken: set[str],
                  prefix: str = "", ts: int | None = None) -> tuple[int, int]:
        """Write one message's photos and videos into zf. Returns (files, bytes)."""
        count = total = 0
        for p, part in media_parts(raw):
            data = part_data(message_id, part)
            zip_media(zf, viewer.zip_name(prefix + p["filename"], taken), data, ts)
            count, total = count + 1, total + len(data)
        return count, total

    def fetch_mails(ids: list[str], stop: threading.Event):
        """Yield (id, full message) in order, fetching the next few from Gmail in parallel."""
        def get(mid: str):
            try:
                return mid, state.api.get_full(mid)
            except Exception:  # noqa: BLE001 - a deleted or unreadable mail is just skipped
                return mid, None

        with ThreadPoolExecutor(MEDIA_WORKERS) as pool:
            for chunk in chunked(ids, MEDIA_WORKERS * 2):
                check_stop(stop)
                for mid, raw in pool.map(get, chunk):
                    if raw is not None:
                        yield mid, raw

    def run_parallel(tasks, fn, stop: threading.Event):
        """Run fn(task) for each task on MEDIA_WORKERS threads; yield (task, result) as each finishes.
        At most twice that many are in flight, so memory stays bounded for big selections."""
        with ThreadPoolExecutor(MEDIA_WORKERS) as pool:
            pending: set = set()
            for task in tasks:
                check_stop(stop)
                pending.add(pool.submit(lambda t=task: (t, fn(t))))
                if len(pending) >= MEDIA_WORKERS * 2:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for f in done:
                        yield f.result()
            for f in as_completed(pending):
                check_stop(stop)
                yield f.result()

    @app.get("/message/{message_id}/media.zip")
    def message_media_zip(message_id: str, conn: sqlite3.Connection = Depends(db)):
        valid_id(message_id)
        row = conn.execute("SELECT subject, internal_ts FROM messages WHERE id = ?", (message_id,)).fetchone()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            count, _ = add_media(zf, message_id, full_message(message_id), set(), ts=row[1] if row else None)
        if not count:
            raise HTTPException(404, "This mail has no photos or videos")
        name = viewer.safe_filename(f"{(row[0] if row else '') or 'mail'}"[:60] + " - photos.zip")
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    def downloads_dir() -> Path:
        folder = settings.home / "downloads"
        folder.mkdir(exist_ok=True)
        folder.chmod(0o700)
        return folder

    @app.post("/selection/media", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    async def selection_media(request: Request):
        form = await request.form()
        items = selection_items(form, "trash", "")
        conn = store.connect(settings.db_path)
        try:
            ids: list[str] = []
            seen: set[str] = set()
            for q in items:  # saving copies is harmless, so starred and important mail is included
                sel = dataclasses.replace(q.selection, include_important=True)
                for mid in store.select_ids(conn, sel, _count_starred=True):
                    if mid not in seen:
                        seen.add(mid)
                        ids.append(mid)
            store.with_temp_ids(conn, ids)
            dates = dict(conn.execute("SELECT m.id, m.internal_ts FROM messages m JOIN temp.sel s ON s.id = m.id"))
        finally:
            conn.close()
        if not ids:
            return HTMLResponse('<span class="added warn">Select at least one row first.</span>')
        ids = ids[:MEDIA_LIMIT]
        title = form.get("title") or (items[0].title if len(items) == 1 else f"{len(ids)} mails")

        def work(conn, runner: JobRunner):
            stamp = time.strftime("%Y%m%d-%H%M%S")
            path = downloads_dir() / viewer.safe_filename(f"{title[:50]} - photos and videos {stamp}.zip")
            tmp = path.with_suffix(".part")
            files = size = 0
            seen = 0

            def tasks():
                nonlocal seen
                for i, (mid, raw) in enumerate(fetch_mails(ids, runner.stop)):
                    seen = i + 1
                    runner.progress(f"Collecting photos and videos · {files:,} found ({human_size(size)})",
                                    seen, len(ids))
                    ts = dates.get(mid)
                    prefix = time.strftime("%Y-%m-%d ", time.localtime(ts)) if ts else ""
                    for p, part in media_parts(raw):
                        yield mid, part, prefix + p["filename"], ts

            taken: set[str] = set()
            try:
                with zipfile.ZipFile(tmp, "w", allowZip64=True) as zf:
                    for (_mid, _part, name, ts), data in run_parallel(
                            tasks(), lambda t: part_data(t[0], t[1]), runner.stop):
                        zip_media(zf, viewer.zip_name(name, taken), data, ts)
                        files, size = files + 1, size + len(data)
                        runner.progress(f"Collecting photos and videos · {files:,} found ({human_size(size)})",
                                        seen, len(ids))
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            if not files:
                tmp.unlink(missing_ok=True)
                return f"No photos or videos found in {len(ids):,} mails."
            tmp.replace(path)
            path.chmod(0o600)
            runner.current.download = path.name
            return (f"Saved {files:,} photos and videos ({human_size(size)}) from {len(ids):,} mails. "
                    "Gmail was not changed.")

        state.jobs.start("Download photos & videos", work, GOOGLE_HINT, detail=f"{len(ids):,} mails")
        return HTMLResponse(f'<span class="added">Collecting photos and videos from {len(ids):,} mails in the '
                            'background — a download button appears at the top when the zip is ready.</span>',
                            headers={"HX-Trigger": "job-started"})

    # ------------------------------------------------------------ photos and videos -> OneDrive album

    onedrive_sign_in: dict = {}

    def media_ids(form) -> list[str]:
        """Message ids for what is ticked (rows, senders, a topic…), starred/important included."""
        conn = store.connect(settings.db_path)
        try:
            ids: list[str] = []
            seen: set[str] = set()
            for q in selection_items(form, "trash", ""):
                sel = dataclasses.replace(q.selection, include_important=True)
                for mid in store.select_ids(conn, sel, _count_starred=True):
                    if mid not in seen:
                        seen.add(mid)
                        ids.append(mid)
            return ids[:MEDIA_LIMIT]
        finally:
            conn.close()

    def onedrive_dialog(request: Request, plan: Plan, error: str = ""):
        client_id = load_env(settings.env_path).get("OUTLOOK_CLIENT_ID", "")
        ctx = {"plan": plan, "error": error, "client_id": client_id, "signing_in": None, "ready": False}
        if client_id:
            if onedrive_sign_in.get("status", {}).get("ok"):
                onedrive_sign_in.clear()
            elif "error" in onedrive_sign_in.get("status", {}):
                ctx["error"] = f"Microsoft sign-in failed: {onedrive_sign_in['status']['error']}"
                onedrive_sign_in.clear()
            elif onedrive_sign_in:
                ctx["signing_in"] = onedrive_sign_in["flow"]
            if not ctx["signing_in"]:
                try:
                    ctx["ready"] = onedrive.OneDrive(settings, client_id).signed_in()
                except Exception as exc:  # noqa: BLE001
                    ctx["error"] = str(exc)
        return render(request, "_onedrive.html", **ctx)

    @app.post("/onedrive/dialog", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    async def onedrive_open(request: Request):
        prune_plans()
        form = await request.form()
        ids = media_ids(form)
        if not ids:
            return render(request, "_notice.html", kind="error", text="Select some mail first.")
        title = (form.get("title") or f"{len(ids)} mails").replace("Selected mails from ", "")
        conn = store.connect(settings.db_path)
        try:
            summary = store.summarize_ids(conn, ids, top=5)
        finally:
            conn.close()
        plan = Plan(secrets.token_urlsafe(16), "onedrive", title[:80], ids, summary, title)
        state.plans[plan.token] = plan
        return onedrive_dialog(request, plan)

    @app.get("/onedrive/dialog/{token}", response_class=HTMLResponse)
    def onedrive_refresh(request: Request, token: str):
        plan = state.plans.get(token)
        if plan is None:
            return render(request, "_notice.html", kind="error", text="This dialog expired; open it again.")
        return onedrive_dialog(request, plan)

    @app.post("/onedrive/signin/{token}", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def onedrive_signin(request: Request, token: str):
        plan = state.plans.get(token)
        client_id = load_env(settings.env_path).get("OUTLOOK_CLIENT_ID", "")
        if plan is None or not client_id:
            return render(request, "_notice.html", kind="error", text="This dialog expired; open it again.")
        try:
            flow, _thread, status = outlook.start_device_sign_in(settings, client_id, onedrive.SCOPES)
        except Exception as exc:  # noqa: BLE001
            return onedrive_dialog(request, plan, f"Could not start Microsoft sign-in: {exc}")
        onedrive_sign_in.clear()
        onedrive_sign_in.update(flow=flow, status=status)
        return onedrive_dialog(request, plan)

    def onedrive_job(client_id: str, ids: list[str], description: str, folder: str, *, album: str = "",
                     media_only: bool = True, after: str = "keep"):
        """Background job: upload the attachments of ids (photos/videos only, or all) to a OneDrive folder,
        in parallel; optionally add them to an album. Then, for mails whose attachments are all in OneDrive:
        after="links" replaces them in Gmail with links (a rebuilt copy is added, the original trashed);
        after="trash" moves the mails to Trash. Starred mail is never changed."""
        dest = f"onedrive:{folder}"
        what = "photos and videos" if media_only else "attachments"

        def work(conn, runner: JobRunner):
            drive = onedrive.OneDrive(settings, client_id)
            folder_url = (drive.ensure_folder(folder) or {}).get("webUrl", "")
            store.with_temp_ids(conn, ids)
            dates = dict(conn.execute("SELECT m.id, m.internal_ts FROM messages m JOIN temp.sel s ON s.id = m.id"))
            starred = {r[0] for r in conn.execute("SELECT m.id FROM messages m JOIN temp.sel s ON s.id = m.id "
                                                  "WHERE labels LIKE '%,STARRED,%'")}
            done = {r[0] for r in conn.execute("SELECT msgid FROM copied WHERE dest = ?", (dest,))}
            item_ids: list[str] = []
            uploaded = skipped = size = seen = 0
            parts_of: dict[str, set[str]] = {}  # mail id -> keys of the attachments it has
            names: dict[str, tuple[str, int]] = {}  # key -> (file name, size)
            no_files: list[str] = []

            def status() -> str:
                return f"Uploading {what} · {uploaded:,} sent ({human_size(size)})"

            def tasks():
                nonlocal skipped, seen
                for i, (mid, raw) in enumerate(fetch_mails(ids, runner.stop)):
                    seen = i + 1
                    runner.progress(status(), seen, len(ids))
                    mail_date = datetime.fromtimestamp(dates[mid]) if dates.get(mid) else datetime.now()
                    taken: set[str] = set()
                    parts = media_parts(raw, media_only)
                    if not parts:
                        no_files.append(mid)
                    for p, part in parts:
                        key = f"{mid}:{p['part_id']}"
                        parts_of.setdefault(mid, set()).add(key)
                        names[key] = (p["filename"], p.get("size") or 0)
                        if key in done:
                            skipped += 1
                            continue
                        yield key, mid, part, viewer.zip_name(p["filename"], taken), mail_date

            def upload(task) -> tuple[dict, int]:
                _key, mid, part, name, mail_date = task
                data = part_data(mid, part)
                return drive.upload(folder, name, data, viewer.photo_taken(data) or mail_date), len(data)

            for (key, *_), (item, nbytes) in run_parallel(tasks(), upload, runner.stop):
                item_ids.append(item["id"])
                done.add(key)
                conn.execute("INSERT OR IGNORE INTO copied(msgid, dest) VALUES (?, ?)", (key, dest))
                conn.execute("INSERT OR REPLACE INTO uploads VALUES (?, ?, ?, ?, ?)",
                             (key, dest, item.get("name", names.get(key, ("", 0))[0]), nbytes, item.get("webUrl", "")))
                conn.commit()
                uploaded, size = uploaded + 1, size + nbytes
                runner.progress(status(), seen, len(ids))

            result = (f"Uploaded {uploaded:,} {what} ({human_size(size)}) to OneDrive › {folder}"
                      + (f"; {skipped:,} were already there" if skipped else ""))
            if album and item_ids:
                runner.progress("Adding them to the album", len(ids), len(ids))
                runner.current.url = drive.add_to_album(album, item_ids).get("webUrl", "")
                result += f", and to the album “{album}”"
            elif not album:
                runner.current.url = folder_url
            drive_cache["folders"].pop(folder, None)  # it has new files now
            if uploaded:
                store.log_action(conn, "copy", f"{description} -> OneDrive {folder}", uploaded, size)
            if no_files:
                result += f". {len(no_files):,} mail{'s' if len(no_files) != 1 else ''} had no {what}"
            if after == "links":
                return result + replace_with_links(conn, runner, parts_of, done, starred, names, dest, folder,
                                                   folder_url, what)
            if after != "trash":
                return result + ". Gmail was not changed."
            safe = [m for m, keys in parts_of.items() if keys <= done and m not in starred]
            moved, failed = state.api.trash(conn, safe, runner.progress, runner.stop) if safe else (0, 0)
            store.log_action(conn, "trash", f"attachments saved to OneDrive {folder}", moved, 0, failed)
            kept = len(ids) - moved
            return (result + f". Moved {moved:,} mail{'s' if moved != 1 else ''} whose {what} are all in OneDrive "
                    f"to Trash" + (f"; {kept:,} stayed in Gmail (no {what}, starred, or not uploaded)"
                                   if kept else "") + ".")

        return work

    def replace_with_links(conn, runner: JobRunner, parts_of: dict, done: set, starred: set, names: dict,
                           dest: str, folder: str, folder_url: str, what: str) -> str:
        """Swap uploaded attachments for OneDrive links: add a rebuilt copy of each mail, then trash the
        original only once the copy is safely in Gmail."""
        eligible = [m for m, keys in parts_of.items() if keys <= done and m not in starred]
        if not eligible:
            return ". No mail had all its " + what + " in OneDrive, so Gmail was not changed."
        urls = {k: (n, z, u) for k, n, z, u in conn.execute("SELECT key, name, size, url FROM uploads WHERE dest = ?",
                                                            (dest,))}
        where = f"OneDrive › {folder}"

        def relink_one(mid: str):
            raw, meta = state.api.get_raw(mid)
            moved = {}
            for key in parts_of[mid]:
                name, size = names.get(key, ("attachment", 0))
                _n, stored_size, url = urls.get(key, (name, size, ""))
                moved[key.split(":", 1)[1]] = relink.Moved(name, stored_size or size, url or folder_url, where)
            new_raw = relink.replace_attachments(raw, moved)
            labels = [lb for lb in meta.get("labelIds", []) if lb not in ("TRASH", "SPAM", "DRAFT", "CHAT")]
            try:
                new = state.api.insert(new_raw, labels, meta.get("threadId", ""))
            except Exception:  # noqa: BLE001 - some system labels can't be set on insert; keep the user's own
                new = state.api.insert(new_raw, [lb for lb in labels if lb in ("INBOX", "UNREAD", "STARRED",
                                                                                "IMPORTANT") or not lb.isupper()],
                                       meta.get("threadId", ""))
            return new, len(raw) - len(new_raw)

        replaced, saved, problems = [], 0, 0
        for mid, result in run_parallel(eligible, lambda m: _try(relink_one, m), runner.stop):
            if result is None or result[0].get("id") in (None, mid):  # failed, or Gmail kept only the original
                problems += 1
                continue
            new, freed = result
            conn.execute("INSERT OR IGNORE INTO ids(id) VALUES (?)", (new["id"],))
            store.store_message(conn, new)
            conn.commit()
            replaced.append(mid)
            saved += freed
            runner.progress(f"Replacing attachments with links · {len(replaced):,} mails", len(replaced),
                            len(eligible))
        moved, failed = state.api.trash(conn, replaced, runner.progress, runner.stop) if replaced else (0, 0)
        store.log_action(conn, "relink", f"attachments replaced by links to {where}", moved, saved, failed + problems)
        text = (f". Replaced the {what} in {moved:,} mail{'s' if moved != 1 else ''} with OneDrive links "
                f"(frees {human_size(saved)} once Trash is emptied; originals are in Trash for 30 days)")
        kept = len(parts_of) - moved
        if kept:
            text += f"; {kept:,} stayed as they were (starred, not all uploaded, or Gmail refused)"
        return text + "."

    @app.post("/onedrive/send/{token}", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def onedrive_send(request: Request, token: str, album: str = Form(...)):
        plan = state.plans.pop(token, None)
        client_id = load_env(settings.env_path).get("OUTLOOK_CLIENT_ID", "")
        album = " ".join(re.sub(r'[\\/:*?"<>|#%]+', " ", album).split())[:100]
        if plan is None or not client_id:
            return render(request, "_notice.html", kind="error", text="This dialog expired; open it again.")
        if not album:
            state.plans[token] = plan
            return onedrive_dialog(request, plan, "Give the album a name.")
        work = onedrive_job(client_id, plan.ids, plan.description, f"Pictures/From Gmail/{album}", album=album)
        state.jobs.start(f"Send to OneDrive album “{album}”", work, detail=f"{len(plan.ids):,} mails")
        return render(request, "_job.html")

    @app.get("/downloads/{name}")
    def download_file(name: str):
        folder = downloads_dir()
        if name not in {f.name for f in folder.iterdir() if f.is_file()}:
            raise HTTPException(404, "No such file")
        return FileResponse(folder / name, filename=name, media_type="application/zip")

    @app.get("/message/{message_id}/part/{part_id}")
    def message_part(message_id: str, part_id: str, download: str = ""):
        valid_id(message_id)
        if not all(c.isdigit() or c == "." for c in part_id):
            raise HTTPException(400, "Bad part id")
        raw = full_message(message_id)
        part = viewer.find_part(raw, part_id)
        if part is None:
            raise HTTPException(404, "No such attachment")
        data = part_data(message_id, part)
        mime = (part.get("mimeType") or "application/octet-stream").lower()
        name = viewer.safe_filename(part.get("filename") or f"attachment-{part_id}")
        inline = mime in viewer.INLINE_TYPES and not download
        headers = {"Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{name}"',
                   "Cache-Control": "private, max-age=600"}
        return Response(data, media_type=mime if inline else "application/octet-stream", headers=headers)

    @app.get("/suggestions", response_class=HTMLResponse)
    def suggestions_page(request: Request, by: str = "sender", only: str = "delete",
                         conn: sqlite3.Connection = Depends(db)):
        by = by if by in ("sender", "domain") else "sender"
        only = only if only in ("delete", "review", "keep") else "delete"
        everything = suggest.suggestions(conn, by=by, limit=400)
        tabs = {k: {"count": 0, "size": 0} for k in ("delete", "review", "keep")}
        for g in everything:
            tabs[g["suggestion"]]["count"] += 1
            tabs[g["suggestion"]]["size"] += g["size"]
        rows = [g for g in everything if g["suggestion"] == only]
        return render(request, "suggestions.html", rows=rows, by=by, only=only, tabs=tabs,
                      queued=queued_markers(by))

    @app.get("/attachments", response_class=HTMLResponse)
    def attachments_page(request: Request, min_mb: float = 1.0, sent_only: bool = False,
                         conn: sqlite3.Connection = Depends(db)):
        rows = store.largest(conn, int(min_mb * 1024 * 1024), sent_only, limit=300)
        return render(request, "attachments.html", rows=rows, min_mb=min_mb, sent_only=sent_only,
                      queued=queued_markers("ids"))

    @app.get("/attachments/{message_id}/files", response_class=HTMLResponse)
    def attachment_files(request: Request, message_id: str):
        try:
            files = state.api.attachment_names(message_id)
            error = ""
        except Exception as exc:  # noqa: BLE001
            files, error = [], str(exc)
        return render(request, "_files.html", files=files, error=error)

    @app.get("/queue", response_class=HTMLResponse)
    def queue_page(request: Request):
        return render(request, "queue.html", items=state.queue, plan=None)

    def label_counts(conn: sqlite3.Connection) -> list[tuple[str, int, int]]:
        """Your Gmail labels with mail count and size, from the cache (instant, no Gmail call)."""
        totals: dict[str, list[int]] = {}
        for labels, count, size in conn.execute(f"SELECT labels, COUNT(*), COALESCE(SUM(size),0) FROM messages "
                                                f"WHERE {store.NOT_TRASH} GROUP BY labels"):
            for name in _user_labels(labels):
                t = totals.setdefault(name, [0, 0])
                t[0] += count
                t[1] += size
        return sorted(((n, c, z) for n, (c, z) in totals.items()), key=lambda t: t[0].lower())

    @app.post("/label/trash-plan", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def label_trash_plan(request: Request, label: str = Form(...), conn: sqlite3.Connection = Depends(db)):
        """Review for moving every mail with a label to Trash (starred mail is always kept)."""
        prune_plans()
        label = label.strip()
        if not label or label in SYSTEM_LABELS or label.startswith("CATEGORY_"):
            return render(request, "_notice.html", kind="error", text="Choose one of your own labels.")
        item = QueueItem(uuid.uuid4().hex[:10], "trash", f"label {label}",
                         store.Selection(kind="label", value=label, include_important=True), "")
        return render(request, "_plan.html", plans=build_plans(conn, [item], "trash"), message="", modal=True)

    @app.post("/unstar", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def unstar(request: Request, ids: str = Form(""), scope: str = Form(""), topic: str = Form(""),
               conn: sqlite3.Connection = Depends(db)):
        """Remove the star from mails (one, or every starred one from a sender/domain), so they can be
        selected for Trash. Reversible: star them again in Gmail."""
        if scope:
            clause, params = store._scope_clause(scope)
            where = [clause, store.NOT_TRASH, "labels LIKE '%,STARRED,%'"]
            if topic:
                where.append("topic(subject) = ?")
                params.append(topic)
            picked = [r[0] for r in conn.execute(f"SELECT id FROM messages WHERE {' AND '.join(where)}", params)]
        else:
            picked = [i for i in ids.split(",") if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", i)][:1000]
        if not picked:
            return HTMLResponse('<span class="tag warntag">nothing starred</span>')
        try:
            done = state.api.unstar(picked)
        except AuthError:
            return HTMLResponse('<span class="tag warntag">needs Google sign-in (Setup, step 1)</span>')
        except Exception as exc:  # noqa: BLE001
            return HTMLResponse(f'<span class="tag warntag" title="{escape(str(exc))}">could not unstar</span>')
        if done < len(picked):
            return HTMLResponse('<span class="tag warntag">Gmail refused; try again</span>')
        store.remove_label_cached(conn, picked, "STARRED")
        store.log_action(conn, "unstar", f"{scope or 'selected mails'}{' · ' + topic if topic else ''}", done, 0)
        response = HTMLResponse(f'<span class="tag oktag">☆ unstarred{f" {done:,}" if scope else ""}</span>')
        response.headers["HX-Trigger"] = json.dumps({"mail-unstarred": {"ids": picked, "bulk": bool(scope)}})
        return response

    @app.get("/labels", response_class=HTMLResponse)
    def labels_page(request: Request, conn: sqlite3.Connection = Depends(db)):
        history = conn.execute("SELECT ts, description, count FROM actions WHERE kind IN ('label','copy') "
                               "ORDER BY ts DESC LIMIT 30").fetchall()
        return render(request, "labels.html", history=history, labels=label_counts(conn))

    @app.get("/scan", response_class=HTMLResponse)
    def scan_page(request: Request, conn: sqlite3.Connection = Depends(db)):
        env = load_env(settings.env_path)
        return render(request, "scan.html", ov=store.overview(conn),
                      has_credentials=settings.credentials_path.exists(),
                      has_imap=bool(env.get("GMAIL_ADDRESS") and env.get("GMAIL_APP_PASSWORD")))

    @app.get("/setup", response_class=HTMLResponse)
    def setup_page(request: Request, conn: sqlite3.Connection = Depends(db)):
        cached = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(size),0) FROM messages "
                              f"WHERE {store.NOT_TRASH}").fetchone()
        return render(request, "setup.html", home=settings.home, cached=cached,
                      credentials_path=settings.credentials_path, rules_path=settings.home / suggest.USER_RULES)

    @app.post("/setup/credentials", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    async def setup_credentials(request: Request, file: UploadFile = File(...)):
        raw = await file.read(65536)
        try:
            data = json.loads(raw)
            client = data.get("installed") or {}
            if not client.get("client_id") or not client.get("client_secret"):
                raise ValueError
        except (ValueError, AttributeError):
            return render(request, "_notice.html", kind="error",
                          text="That file is not a Google OAuth *Desktop app* client JSON. "
                               "Create a client of type “Desktop app” and download its JSON (step 4).")
        fd = os.open(settings.credentials_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        response = render(request, "_notice.html", kind="ok",
                          text="Saved ✓ The first scan or action opens a Google sign-in window in your browser.")
        response.headers["HX-Trigger-After-Settle"] = "setup-saved"  # the page moves on to the next step
        return response

    @app.post("/setup/imap", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def setup_imap(request: Request, address: str = Form(...), password: str = Form("")):
        address, password = address.strip(), password.replace(" ", "").strip()
        if "@" not in address:
            return render(request, "_notice.html", kind="error", text="Enter your full Gmail address.")
        updates = {"GMAIL_ADDRESS": address}
        if password:
            if len(password) != 16 or not password.isalpha():
                return render(request, "_notice.html", kind="error",
                              text="A Google app password is 16 letters (spaces are fine). "
                                   "Your normal Google password will not work here.")
            updates["GMAIL_APP_PASSWORD"] = password
        try:
            save_env(settings.env_path, updates)
            message = gmail_imap.check_login(settings)
            response = render(request, "_notice.html", kind="ok", text=f"Saved and tested ✓ {message}")
            response.headers["HX-Trigger-After-Settle"] = "setup-saved"
            return response
        except Exception as exc:  # noqa: BLE001
            return render(request, "_notice.html", kind="error", text=f"Saved, but the test failed: {exc}")

    @app.get("/job", response_class=HTMLResponse)
    def job_partial(request: Request):
        return render(request, "_job.html")

    # ------------------------------------------------------------ queue

    @app.post("/queue/add", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def queue_add(request: Request, kind: str = Form(...), value: str = Form(""), scope: str = Form(""),
                  ids: str = Form(""), title: str = Form(""), action: str = Form("trash"),
                  label: str = Form(""), older_than_days: int = Form(0), include_important: bool = Form(False)):
        if kind not in ("sender", "domain", "topic", "ids") or action not in ("trash", "label"):
            raise HTTPException(400, "Bad selection")
        if action == "label" and not label.strip():
            return HTMLResponse('<span class="added warn">Type a label name first.</span>')
        if kind == "ids" and not any(ids.split(",")):
            return HTMLResponse('<span class="added warn">Select at least one message first.</span>')
        sel = store.Selection(kind=kind, value=value, scope=scope, older_than_days=older_than_days or None,
                              include_important=include_important,
                              ids=[i for i in ids.split(",") if i][:50000])
        state.queue.append(QueueItem(uuid.uuid4().hex[:10], action, title or value or f"{len(sel.ids)} messages",
                                     sel, label.strip()))
        save_queue()
        what = "Trash" if action == "trash" else f"label “{label.strip()}”"
        return HTMLResponse(f'<span class="added">Added to the review queue for {what} '
                            f'({len(state.queue)} in queue). <a href="/queue">Review and confirm →</a></span>',
                            headers={"HX-Trigger": "queue-changed"})

    @app.post("/queue/add-many", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    async def queue_add_many(request: Request):
        form = await request.form()
        by = form.get("by", "sender")
        action, label = form.get("action", "trash"), (form.get("label") or "").strip()
        include_important = form.get("include_important") == "true"
        keys = form.getlist("key")
        if action not in ("trash", "label"):
            raise HTTPException(400, "Bad action")
        if not keys:
            return HTMLResponse('<span class="added warn">Select at least one row first.</span>')
        if action == "label" and not label:
            return HTMLResponse('<span class="added warn">Type a label name first.</span>')
        for key in keys:
            state.queue.append(QueueItem(uuid.uuid4().hex[:10], action, f"{by}: {key}",
                                         store.Selection(kind=by, value=key, include_important=include_important),
                                         label))
        save_queue()
        what = "Trash" if action == "trash" else f"label “{label}”"
        return HTMLResponse(f'<span class="added">Added {len(keys)} to the review queue for {what}. '
                            f'<a href="/queue">Review and confirm →</a></span>',
                            headers={"HX-Trigger": "queue-changed"})

    async def _selection_form(request: Request):
        form = await request.form()
        action, label = form.get("action", "trash"), (form.get("label") or "").strip()
        if action not in ("trash", "label"):
            raise HTTPException(400, "Bad action")
        if action == "label" and not label:
            return None, '<span class="added warn">Type a label name first.</span>'
        items = selection_items(form, action, label)
        if not items:
            return None, '<span class="added warn">Select at least one row first.</span>'
        return (items, action), ""

    @app.post("/selection/queue", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    async def selection_queue(request: Request):
        got, warn = await _selection_form(request)
        if not got:
            return HTMLResponse(warn)
        state.queue.extend(got[0])
        save_queue()
        return HTMLResponse(f'<span class="added">Added to the review queue ({len(state.queue)} items). '
                            f'<a href="/queue">Open queue →</a></span>', headers={"HX-Trigger": "queue-changed"})

    @app.post("/selection/plan", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    async def selection_plan(request: Request):
        prune_plans()
        got, warn = await _selection_form(request)
        if not got:
            return HTMLResponse(warn)
        items, action = got
        conn = store.connect(settings.db_path)
        try:
            plans = build_plans(conn, items, action)
        finally:
            conn.close()
        return render(request, "_plan.html", plans=plans, message="", modal=True)

    @app.post("/queue/{item_id}/remove", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def queue_remove(request: Request, item_id: str):
        state.queue[:] = [q for q in state.queue if q.id != item_id]
        save_queue()
        return render(request, "_queue_items.html", items=state.queue)

    @app.post("/queue/{item_id}/important", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def queue_toggle_important(request: Request, item_id: str):
        for q in state.queue:
            if q.id == item_id:
                q.selection.include_important = not q.selection.include_important
        save_queue()
        return render(request, "_queue_items.html", items=state.queue)

    @app.post("/queue/clear", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def queue_clear(request: Request):
        state.queue.clear()
        save_queue()
        return render(request, "_queue_items.html", items=state.queue)

    @app.post("/queue/dryrun", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def queue_dryrun(request: Request, action: str = Form("trash"), conn: sqlite3.Connection = Depends(db)):
        prune_plans()
        items = [q for q in state.queue if q.action == action]
        if not items:
            return render(request, "_plan.html", plan=None, message=f"No '{action}' items in the queue.")
        plans = build_plans(conn, items, action)
        return render(request, "_plan.html", plans=plans, message="")

    @app.post("/plans/{token}/execute", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def plan_execute(request: Request, token: str, confirm: str = Form(""), then_trash: str = Form("")):
        prune_plans()
        plan = state.plans.get(token)
        if plan is None:
            return render(request, "_notice.html", kind="error",
                          text="This dry run expired or was already used. Run the dry run again.")
        if not plan.ids:
            return render(request, "_notice.html", kind="error", text="Nothing to do.")
        del state.plans[token]

        if plan.action == "copy":
            return start_copy(request, plan, then_trash == "1")

        def work(conn, runner: JobRunner):
            if plan.action == "trash":
                moved, failed = state.api.trash(conn, plan.ids, runner.progress, runner.stop)
                store.log_action(conn, "trash", plan.description, moved, plan.summary["size"], failed)
                state.queue[:] = [q for q in state.queue if q.id not in plan.item_ids]
                save_queue()
                return (f"Moved {moved:,} messages ({human_size(plan.summary['size'])}) to Trash"
                        + (f"; {failed:,} failed" if failed else "") + ". Space is freed when Trash is emptied.")
            done = state.api.add_label(plan.ids, plan.label, runner.progress, runner.stop)
            store.add_label_cached(conn, plan.ids, plan.label)
            store.log_action(conn, "label", f"{plan.label} <- {plan.description}", done, plan.summary["size"],
                             len(plan.ids) - done)
            state.queue[:] = [q for q in state.queue if q.id not in plan.item_ids]
            save_queue()
            return f"Labelled {done:,} messages '{plan.label}'."

        kind = "Move to Trash" if plan.action == "trash" else f"Label “{plan.label}”"
        n = len(plan.ids)
        job = state.jobs.start(kind, work, GOOGLE_HINT, action=plan.action,
                               detail=f"{n:,} mail{'s' if n != 1 else ''}")
        response = render(request, "_job.html")
        response.headers["X-Job-Id"] = job.id
        return response

    def start_copy(request: Request, plan: Plan, move: bool):
        acct = state.other()
        where = f"{acct.address} › {plan.label}"

        def work(conn, runner: JobRunner):
            copied, before = acct.copy(conn, plan.ids, plan.label, runner.progress, runner.stop)
            store.log_action(conn, "copy", f"{plan.description} -> {where}", copied, plan.summary["size"])
            safe = other_account.copied_ids(conn, plan.ids, acct.dest_key(plan.label))
            result = f"Copied {copied:,} mails to {where}" + (f" ({before:,} were already there)" if before else "")
            missing = len(plan.ids) - len(safe)
            if missing:
                result += f". {missing:,} could not be found in Gmail and were left alone"
            if not move:
                return result + ". Gmail was not changed."
            store.with_temp_ids(conn, safe)
            starred = {r[0] for r in conn.execute("SELECT m.id FROM messages m JOIN temp.sel s ON s.id = m.id "
                                                  "WHERE labels LIKE '%,STARRED,%'")}
            to_trash = [i for i in safe if i not in starred]
            moved, failed = state.api.trash(conn, to_trash, runner.progress, runner.stop) if to_trash else (0, 0)
            store.log_action(conn, "trash", f"moved to {where}", moved, 0, failed)
            result += f". Moved the {moved:,} Gmail copies to Trash"
            if starred:
                result += f"; {len(starred):,} starred mails stay in Gmail too"
            return result + (f"; {failed:,} could not be trashed" if failed else "") + "."

        verb = "Move" if move else "Copy"
        job = state.jobs.start(f"{verb} to {where}", work,
                               GOOGLE_HINT if move else "", action="move" if move else "copy",
                               detail=f"{len(plan.ids):,} mails")
        response = render(request, "_job.html")
        response.headers["X-Job-Id"] = job.id
        response.headers["X-Job-Action"] = job.action
        return response

    # ------------------------------------------------------------ labels by search, copy, scan

    @app.post("/label-search/dryrun", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def label_search_dryrun(request: Request, query: str = Form(...), label: str = Form(...),
                            conn: sqlite3.Connection = Depends(db)):
        prune_plans()
        if not query.strip() or not label.strip():
            return render(request, "_notice.html", kind="error", text="Both a search and a label name are needed.")
        try:
            ids = state.api.list_ids(query.strip())
        except Exception as exc:  # noqa: BLE001
            return render(request, "_notice.html", kind="error", text=str(exc))
        plan = Plan(secrets.token_urlsafe(16), "label", label.strip(), ids, store.summarize_ids(conn, ids),
                    f"search: {query.strip()}")
        state.plans[plan.token] = plan
        return render(request, "_plan.html", plans=[plan], message="")

    # ------------------------------------------------------------ move mail to another account

    MOVE_LIMIT = 500
    folder_cache: dict = {"key": "", "at": 0.0, "folders": []}
    sign_in: dict = {}

    def source_where(kind: str, value: str, q: str) -> tuple[list[str], list]:
        where, params = [store.NOT_TRASH], []
        if kind == "label" and value:
            where.append("labels LIKE ?")
            params.append(f"%,{value},%")
        elif kind == "sender" and value:
            where.append("sender_email = ?")
            params.append(value.lower())
        elif kind == "domain" and value:
            where.append("domain = ?")
            params.append(value.lower().lstrip("@"))
        if q:
            where.append("(subject LIKE ? OR sender_email LIKE ?)")
            params += [f"%{q}%", f"%{q}%"]
        return where, params

    def source_ids(conn: sqlite3.Connection, kind: str, value: str, q: str = "") -> list[str]:
        where, params = source_where(kind, value, q)
        return [r[0] for r in conn.execute(f"SELECT id FROM messages WHERE {' AND '.join(where)}", params)]

    @app.get("/move", response_class=HTMLResponse)
    def move_page(request: Request, kind: str = "", value: str = "", q: str = "", sort: str = "newest",
                  conn: sqlite3.Connection = Depends(db)):
        kind = kind if kind in ("label", "sender", "domain") else ""
        rows, total = [], (0, 0)
        if kind or q:
            where, params = source_where(kind, value, q)
            clause = " AND ".join(where)
            total = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(size),0) FROM messages WHERE {clause}",
                                 params).fetchone()
            order = store.MESSAGE_SORTS.get(sort, store.MESSAGE_SORTS["newest"])
            rows = [dict(zip(("id", "ts", "size", "subject", "labels", "sender"), r, strict=True))
                    for r in conn.execute(
                        f"SELECT id, internal_ts, size, subject, labels, sender_email FROM messages WHERE {clause} "
                        f"ORDER BY {order} LIMIT ?", params + [MOVE_LIMIT])]
        senders = conn.execute(f"SELECT sender_email, COUNT(*), SUM(size) FROM messages WHERE {store.NOT_TRASH} "
                               "GROUP BY sender_email ORDER BY SUM(size) DESC LIMIT 15").fetchall()
        title = {"label": f"Label {value}", "sender": value, "domain": f"@{value.lstrip('@')}"}.get(kind, "")
        if q:
            title = f"{title} · “{q}”" if title else f"Search “{q}”"
        return render(request, "move.html", kind=kind, value=value, q=q, sort=sort, rows=rows, total=total,
                      title=title, labels=label_counts(conn), senders=senders)

    def account_pane(request: Request, fresh: bool = False, edit: bool = False, error: str = ""):
        move_tab["tab"] = "account"
        acct = state.other()
        ctx = {"acct": acct, "providers": other_account.PROVIDERS, "edit": edit, "error": error,
               "signing_in": None, "folders": [], "needs_sign_in": False}
        if edit or not acct.configured:
            return render(request, "_dest.html", **ctx)
        if sign_in:
            if "ok" in sign_in["status"]:
                sign_in.clear()
                fresh = True
            elif "error" in sign_in["status"]:
                ctx["error"] = f"Microsoft sign-in failed: {sign_in['status']['error']}"
                sign_in.clear()
                ctx["needs_sign_in"] = True
                return render(request, "_dest.html", **ctx)
            else:
                ctx["signing_in"] = sign_in["flow"]
                return render(request, "_dest.html", **ctx)
        key = f"{acct.kind}:{acct.address}"
        if fresh or folder_cache["key"] != key or time.time() - folder_cache["at"] > 120:
            try:
                if acct.needs_sign_in():
                    ctx["needs_sign_in"] = True
                    return render(request, "_dest.html", **ctx)
                folder_cache.update(key=key, at=time.time(), folders=acct.folders())
            except other_account.SignInNeeded:
                ctx["needs_sign_in"] = True
                return render(request, "_dest.html", **ctx)
            except Exception as exc:  # noqa: BLE001 - show it next to the account
                ctx["error"] = str(exc)
                ctx["edit"] = acct.kind != "outlook"
                return render(request, "_dest.html", **ctx)
        ctx["folders"] = folder_cache["folders"]
        return render(request, "_dest.html", **ctx)

    @app.get("/move/account", response_class=HTMLResponse)
    def move_account(request: Request, fresh: bool = False, edit: bool = False):
        return account_pane(request, fresh=fresh, edit=edit)

    @app.post("/move/account", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def move_account_save(request: Request, provider: str = Form(...), address: str = Form(""),
                          password: str = Form(""), host: str = Form(""), client_id: str = Form("")):
        address, host, client_id, password = address.strip(), host.strip().lower(), client_id.strip(), password.strip()

        def problem(text: str):
            return account_pane(request, edit=True, error=text)

        if provider not in other_account.PROVIDERS:
            return problem("Choose your mail provider.")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address) or len(address) > 254:
            return problem("Enter the full email address of the other account.")
        if provider == "outlook":
            try:
                uuid.UUID(client_id)
            except ValueError:
                return problem("Paste the Application (client) ID; it looks like "
                               "00000000-0000-0000-0000-000000000000. See the steps above.")
            save_env(settings.env_path, {"DEST_KIND": "outlook", "OUTLOOK_ADDRESS": address,
                                         "OUTLOOK_CLIENT_ID": client_id})
        else:
            if provider == "imap" and not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host):
                return problem("Enter the IMAP server name, e.g. imap.example.com.")
            env = load_env(settings.env_path)
            if not password and not (env.get("DEST_ADDRESS") == address and env.get("DEST_APP_PASSWORD")):
                return problem("Enter the app password for that account.")
            updates = {"DEST_KIND": provider, "DEST_ADDRESS": address, "DEST_HOST": host if provider == "imap" else ""}
            if password:
                updates["DEST_APP_PASSWORD"] = password
            save_env(settings.env_path, updates)
        folder_cache["key"] = ""
        return account_pane(request, fresh=True)

    @app.post("/move/signin", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def move_sign_in(request: Request):
        acct = state.other()
        if acct.kind != "outlook" or not acct.configured:
            return account_pane(request, edit=True)
        try:
            flow, _thread, status = outlook.start_device_sign_in(settings, acct.client_id)
        except Exception as exc:  # noqa: BLE001
            return account_pane(request, edit=True, error=f"Could not start Microsoft sign-in: {exc}")
        sign_in.update(flow=flow, status=status)
        return account_pane(request)

    @app.get("/move/folder", response_class=HTMLResponse)
    def move_folder(request: Request, name: str):
        acct = state.other()
        try:
            msgs, error = acct.messages(name), ""
        except Exception as exc:  # noqa: BLE001
            msgs, error = [], str(exc)
        return render(request, "_folder.html", acct=acct, folder=name, msgs=msgs, error=error)

    @app.post("/move/folder", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def move_folder_create(request: Request, name: str = Form(...)):
        name = " ".join(name.split())
        if not name or len(name) > 100 or any(c in name for c in '\\"/*%'):
            return account_pane(request, error='Folder names can\'t be empty or contain / \\ " * %.')
        try:
            state.other().create_folder(name)
        except Exception as exc:  # noqa: BLE001
            return account_pane(request, error=str(exc))
        return account_pane(request, fresh=True)

    # ------------------------------------------------------------ OneDrive as a drop target on the Move page

    move_tab = {"tab": "account"}

    @app.get("/move/dest", response_class=HTMLResponse)
    def move_dest(request: Request):
        """The right-hand pane, on the tab used last (mail account or OneDrive)."""
        return onedrive_pane(request) if move_tab["tab"] == "onedrive" else account_pane(request)

    def clean_path(path: str) -> str:
        parts = [" ".join(p.split()) for p in path.replace("\\", "/").split("/")]
        if any(p in (".", "..") for p in parts):
            raise HTTPException(400, "Bad folder")
        return "/".join(p for p in parts if p)

    drive_cache: dict = {"key": "", "drive": None, "folders": {}, "loading": {}}
    drive_lock = threading.Lock()
    FOLDER_TTL = 60.0
    prefetch_pool = ThreadPoolExecutor(6)

    def shared_drive(client_id: str):
        """One OneDrive client for the whole app: the sign-in stays in memory and connections stay open."""
        if drive_cache["key"] != client_id or drive_cache["drive"] is None:
            drive_cache.update(key=client_id, drive=onedrive.OneDrive(settings, client_id), folders={}, loading={})
        return drive_cache["drive"]

    def _load_folder(drive, path: str):
        try:
            here, subs = drive.folders(path)
            drive_cache["folders"][path] = (time.time(), here, subs)
            return here, subs
        finally:
            with drive_lock:
                drive_cache["loading"].pop(path, None)

    def folder_future(drive, path: str, fresh: bool = False):
        """A future for the folder's listing: cached, already loading (shared), or started now."""
        with drive_lock:
            hit = drive_cache["folders"].get(path)
            if hit and not fresh and time.time() - hit[0] < FOLDER_TTL:
                done: Future = Future()
                done.set_result((hit[1], hit[2]))
                return done
            loading = drive_cache["loading"].get(path)
            if loading is None:
                loading = drive_cache["loading"][path] = prefetch_pool.submit(_load_folder, drive, path)
            return loading

    def cached_folders(drive, path: str, fresh: bool = False):
        future = folder_future(drive, path, fresh)
        if future.cancel():  # still queued behind background loads: the user is waiting, so load it now
            with drive_lock:  # others asking meanwhile share this load
                drive_cache["loading"][path] = future = Future()
            try:
                result = _load_folder(drive, path)
            except BaseException as exc:
                future.set_exception(exc)
                raise
            future.set_result(result)
            return result
        return future.result(timeout=120)

    def prefetch_folders(drive, path: str, subs: list[dict]) -> None:
        """Load the sub-folders in the background, so opening one is instant."""
        for f in subs[:40]:
            folder_future(drive, f"{path}/{f['name']}" if path else f["name"])

    def onedrive_pane(request: Request, path: str = "", error: str = "", fresh: bool = False):
        move_tab["tab"] = "onedrive"
        client_id = load_env(settings.env_path).get("OUTLOOK_CLIENT_ID", "")
        ctx = {"od_path": path, "error": error, "client_id": client_id, "signing_in": None, "ready": False,
               "od_here": {}, "subs": [], "crumbs": []}
        if not client_id:
            return render(request, "_dest_onedrive.html", **ctx)
        if onedrive_sign_in.get("status", {}).get("ok"):
            onedrive_sign_in.clear()
        elif "error" in onedrive_sign_in.get("status", {}):
            ctx["error"] = f"Microsoft sign-in failed: {onedrive_sign_in['status']['error']}"
            onedrive_sign_in.clear()
        elif onedrive_sign_in:
            ctx["signing_in"] = onedrive_sign_in["flow"]
            return render(request, "_dest_onedrive.html", **ctx)
        drive = shared_drive(client_id)
        try:
            if not drive.signed_in():
                return render(request, "_dest_onedrive.html", **ctx)
            ctx["od_here"], ctx["subs"] = cached_folders(drive, path, fresh)
            ctx["ready"] = True
            prefetch_folders(drive, path, ctx["subs"])
        except Exception as exc:  # noqa: BLE001 - e.g. a folder that was deleted meanwhile
            ctx["error"] = str(exc)
            if path:
                return onedrive_pane(request, "", f"{exc} Showing the top of OneDrive instead.")
        parts = path.split("/") if path else []
        ctx["crumbs"] = [("/".join(parts[:i + 1]), name) for i, name in enumerate(parts)]
        return render(request, "_dest_onedrive.html", **ctx)

    @app.get("/move/onedrive", response_class=HTMLResponse)
    def move_onedrive(request: Request, path: str = "", fresh: bool = False):
        return onedrive_pane(request, clean_path(path), fresh=fresh)

    @app.get("/move/account/tab", response_class=HTMLResponse)
    def move_account_tab(request: Request):
        move_tab["tab"] = "account"
        return account_pane(request)

    @app.post("/move/onedrive/signin", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def move_onedrive_signin(request: Request):
        client_id = load_env(settings.env_path).get("OUTLOOK_CLIENT_ID", "")
        if not client_id:
            return onedrive_pane(request)
        try:
            flow, _thread, status = outlook.start_device_sign_in(settings, client_id, onedrive.SCOPES)
        except Exception as exc:  # noqa: BLE001
            return onedrive_pane(request, error=f"Could not start Microsoft sign-in: {exc}")
        onedrive_sign_in.clear()
        onedrive_sign_in.update(flow=flow, status=status)
        return onedrive_pane(request)

    @app.post("/move/onedrive/folder", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def move_onedrive_folder(request: Request, path: str = Form(""), name: str = Form(...)):
        path, name = clean_path(path), " ".join(name.split())
        if not name or len(name) > 100 or any(c in name for c in '\\/:*?"<>|#%') or name in (".", ".."):
            return onedrive_pane(request, path, 'Folder names can\'t be empty or contain \\ / : * ? " < > | # %.')
        try:
            shared_drive(load_env(settings.env_path).get("OUTLOOK_CLIENT_ID", "")).create_folder(path, name)
        except Exception as exc:  # noqa: BLE001
            return onedrive_pane(request, path, str(exc))
        drive_cache["folders"].pop(path, None)  # the parent now has one more sub-folder
        return onedrive_pane(request, f"{path}/{name}" if path else name)

    @app.post("/move/onedrive/plan", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def move_onedrive_plan(request: Request, folder: str = Form(""), kind: str = Form("ids"), value: str = Form(""),
                           ids: str = Form(""), q: str = Form(""), conn: sqlite3.Connection = Depends(db)):
        prune_plans()
        folder = clean_path(folder)
        picked, description = selection_for_move(conn, kind, value, ids, q)
        if not picked:
            return render(request, "_notice.html", kind="error", text="Select some mail first.")
        summary = store.summarize_ids(conn, picked, top=6)
        summary["starred"] = conn.execute("SELECT COUNT(*) FROM messages m JOIN temp.sel s ON s.id = m.id "
                                          "WHERE labels LIKE '%,STARRED,%'").fetchone()[0]
        plan = Plan(secrets.token_urlsafe(16), "onedrive-folder", folder, picked[:MEDIA_LIMIT], summary, description)
        state.plans[plan.token] = plan
        return render(request, "_od_plan.html", plan=plan)

    @app.post("/onedrive/send/{token}/folder", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def onedrive_send_folder(request: Request, token: str, what: str = Form("all"), after: str = Form("links")):
        plan = state.plans.get(token)
        client_id = load_env(settings.env_path).get("OUTLOOK_CLIENT_ID", "")
        if plan is None or plan.action != "onedrive-folder" or not client_id:
            return render(request, "_notice.html", kind="error", text="This dialog expired; drop the mail again.")
        media_only = what == "media"
        after = after if after in ("keep", "trash", "links") else "keep"
        if media_only and after == "trash":
            return render(request, "_notice.html", kind="error",
                          text="To move mails to Trash, upload all their attachments (not only photos), "
                               "so nothing is lost.")
        del state.plans[token]
        work = onedrive_job(client_id, plan.ids, plan.description, plan.label or "From Gmail",
                            media_only=media_only, after=after)
        changes = after != "keep"
        job = state.jobs.start(f"Upload to OneDrive › {plan.label or 'From Gmail'}", work,
                               GOOGLE_HINT if changes else "", action="move" if changes else "copy",
                               detail=f"{len(plan.ids):,} mails")
        response = render(request, "_job.html")
        response.headers["X-Job-Id"] = job.id
        response.headers["X-Job-Action"] = job.action
        return response

    def selection_for_move(conn: sqlite3.Connection, kind: str, value: str, ids: str, q: str):
        if kind == "ids":
            picked = [i for i in ids.split(",") if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", i)][:50000]
            return picked, f"{len(picked):,} selected mail{'s' if len(picked) != 1 else ''}"
        if kind in ("label", "sender", "domain"):
            return (source_ids(conn, kind, value, q),
                    {"label": f"label {value}", "sender": value, "domain": f"@{value}"}[kind])
        return [], ""

    @app.post("/move/plan", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def move_plan(request: Request, folder: str = Form(...), kind: str = Form("ids"), value: str = Form(""),
                  ids: str = Form(""), q: str = Form(""), conn: sqlite3.Connection = Depends(db)):
        prune_plans()
        acct = state.other()
        if not acct.configured:
            return render(request, "_notice.html", kind="error", text="Connect the other account first (right side).")
        picked, description = selection_for_move(conn, kind, value, ids, q)
        if not picked:
            return render(request, "_notice.html", kind="error", text="Select some mail first.")
        summary = store.summarize_ids(conn, picked, top=6)
        summary["starred"] = conn.execute("SELECT COUNT(*) FROM messages m JOIN temp.sel s ON s.id = m.id "
                                          "WHERE labels LIKE '%,STARRED,%'").fetchone()[0]
        summary["already"] = len(other_account.copied_ids(conn, picked, acct.dest_key(folder)))
        plan = Plan(secrets.token_urlsafe(16), "copy", folder, picked, summary, description)
        state.plans[plan.token] = plan
        return render(request, "_move_plan.html", plan=plan, acct=acct)

    # ------------------------------------------------------------ empty Trash (the only permanent action)

    empty_tokens: dict[str, float] = {}

    @app.post("/trash/review", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def trash_review(request: Request, conn: sqlite3.Connection = Depends(db)):
        status = setup_status()
        count, error = None, ""
        if status["imap"]:
            try:
                count = gmail_imap.sync_trash(settings, conn)  # also corrects the cache's Trash numbers
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
        cached = conn.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM messages "
                              "WHERE labels LIKE '%,TRASH,%'").fetchone()
        if not status["imap"]:
            return render(request, "_empty_trash.html", count=None, cached=cached, token="", error="")
        token = secrets.token_urlsafe(16)
        now = time.time()
        for t in [t for t, ts in empty_tokens.items() if now - ts > PLAN_TTL]:
            del empty_tokens[t]
        empty_tokens[token] = now
        response = render(request, "_empty_trash.html", count=count, cached=cached, token=token, error=error)
        response.headers["HX-Trigger"] = "mail-trashed"  # Trash numbers may have been corrected
        return response

    @app.post("/trash/empty/{token}", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def trash_empty(request: Request, token: str, understood: str = Form("")):
        if empty_tokens.pop(token, None) is None:
            return render(request, "_notice.html", kind="error", text="This review expired. Open Empty Trash again.")
        if understood != "yes":
            return render(request, "_notice.html", kind="error", text="Tick the box to confirm.")

        def work(conn, runner: JobRunner):
            n = gmail_imap.empty_trash(settings, conn, runner.progress, runner.stop)
            store.log_action(conn, "empty-trash", "Permanently deleted everything in Gmail Trash", n, 0)
            return f"Permanently deleted {n:,} messages from Gmail Trash. The space is freed now."

        state.jobs.start("Empty Trash", work, detail="permanent")
        return render(request, "_job.html")

    @app.post("/scan/start", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def scan_start(request: Request, mode: str = Form("api_resume")):
        if mode not in ("api_full", "api_resume", "imap"):
            raise HTTPException(400, "Unknown scan mode")

        def work(conn, runner: JobRunner):
            if mode == "imap":
                n = gmail_imap.scan(settings, conn, runner.progress, runner.stop)
                return f"IMAP scan complete: {n:,} messages cached."
            n = state.api.scan(conn, None, mode == "api_resume", runner.progress, runner.stop)
            return f"Scan complete: {n:,} messages fetched."

        hint = ("You can keep browsing: every page shows what has been loaded so far, newest mail first."
                if mode == "imap" else GOOGLE_HINT)
        if any(j.kind.endswith("scan") for j in state.jobs.queued) or (
                state.jobs.current and state.jobs.current.kind.endswith("scan")):
            return render(request, "_notice.html", kind="warn", text="A scan is already running or waiting.")
        state.jobs.start("IMAP scan" if mode == "imap" else "Gmail API scan", work, hint)
        return render(request, "_job.html")

    @app.post("/job/stop", response_class=HTMLResponse, dependencies=[Depends(csrf)])
    def job_stop(request: Request):
        state.jobs.stop.set()
        return render(request, "_job.html")

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "version": __version__, "job": asdict(state.jobs.job)["state"],
                "waiting": len(state.jobs.waiting)}

    @app.get("/favicon.ico")
    def favicon():
        return Response(status_code=204)

    return app
