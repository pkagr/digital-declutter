"""Upload photos and videos to OneDrive (Microsoft Graph) and gather them in an album.

Uses the same Microsoft app registration and account as the Hotmail copy, with its own one-time
consent for OneDrive (Files.ReadWrite). Each file's created/modified dates are set to when the photo
was taken (or the mail's date), so OneDrive's timeline puts it in the right place even when the photo
itself carries no date.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

from ..config import Settings
from . import outlook

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = ["Files.ReadWrite"]
CHUNK = 320 * 1024 * 32  # 10 MiB; Graph wants upload chunks in multiples of 320 KiB (max 60 MiB)
BATCH = 20  # requests per Graph $batch call (Graph's limit)
TOKEN_TTL = 30 * 60  # reuse an access token this long (they last about an hour)
HEADERS = {"X-FROM": "digital-declutter"}


class OneDriveSignInNeeded(Exception):
    """No OneDrive consent yet (or it expired): the UI shows the Microsoft sign-in code."""


class OneDriveError(Exception):
    pass


def iso(when: datetime) -> str:
    if when.tzinfo is None:
        when = when.astimezone()  # photo dates are local camera time
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def item_path(path: str) -> str:
    return quote(path.strip("/"), safe="/")


class OneDrive:
    def __init__(self, settings: Settings, client_id: str, session=None):
        import requests

        self.settings, self.client_id = settings, client_id
        self._session = session
        self._local = threading.local()
        self._requests = requests
        self._lock = threading.Lock()
        self._token_value, self._token_at = "", 0.0

    @property
    def http(self):
        """One HTTP session per thread (uploads run in parallel), unless a test passes its own."""
        if self._session is not None:
            return self._session
        if not hasattr(self._local, "session"):
            self._local.session = self._requests.Session()
        return self._local.session

    def signed_in(self) -> bool:
        try:
            return bool(self._token())
        except OneDriveSignInNeeded:
            return False

    def _token(self, fresh: bool = False) -> str:
        """Reading the saved sign-in takes ~0.4 s, so the access token is kept in memory and reused."""
        with self._lock:
            if fresh or not self._token_value or time.time() - self._token_at > TOKEN_TTL:
                token = outlook.silent_token(self.settings, self.client_id, SCOPES)
                if not token:
                    raise OneDriveSignInNeeded("Sign in to OneDrive first.")
                self._token_value, self._token_at = token, time.time()
            return self._token_value

    def call(self, method: str, url: str, *, auth: bool = True, ok=(200, 201, 202, 204), **kwargs):
        """One Graph request, waiting and retrying when Microsoft asks to slow down."""
        if not url.startswith("http"):
            url = GRAPH + url
        extra = kwargs.pop("headers", {})
        refreshed = False
        for attempt in range(6):
            headers = dict(HEADERS, **extra)
            if auth:
                headers["Authorization"] = f"Bearer {self._token()}"
            resp = self.http.request(method, url, headers=headers, timeout=120, **kwargs)
            if resp.status_code == 401 and auth and not refreshed:  # token expired early: get a new one
                self._token(fresh=True)
                refreshed = True
                continue
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 5:
                time.sleep(min(60, int(resp.headers.get("Retry-After", 2 ** attempt))))
                continue
            if resp.status_code not in ok:
                try:
                    detail = resp.json().get("error", {}).get("message", resp.text[:200])
                except ValueError:
                    detail = resp.text[:200]
                raise OneDriveError(f"OneDrive said {resp.status_code}: {detail}")
            return resp
        raise OneDriveError("OneDrive kept asking to slow down; try again later.")

    def ensure_folder(self, path: str) -> dict:
        """Create path (e.g. "Pictures/From Gmail/Holi") one level at a time if needed."""
        parent, item = "", None
        for name in [p for p in path.strip("/").split("/") if p]:
            full = f"{parent}/{name}" if parent else name
            resp = self.call("GET", f"/me/drive/root:/{item_path(full)}", ok=(200, 404))
            if resp.status_code == 200:
                item = resp.json()
            else:
                where = f"/me/drive/root:/{item_path(parent)}:/children" if parent else "/me/drive/root/children"
                item = self.call("POST", where, json={"name": name, "folder": {},
                                                      "@microsoft.graph.conflictBehavior": "fail"}).json()
            parent = full
        return item or {}

    def folders(self, path: str = "") -> tuple[dict, list[dict]]:
        """The folder at path ("" = top of OneDrive) and its sub-folders, sorted by name.

        One request: the folder with its children expanded. Only if the folder holds more items than
        that returns (very large folders) are the rest fetched page by page."""
        base = f"/me/drive/root:/{item_path(path)}:" if path.strip("/") else "/me/drive/root"
        here = self.call("GET", f"{base}?$select=id,name,webUrl,folder"
                                "&$expand=children($select=id,name,folder)").json()
        children = here.pop("children", None) or []
        total = (here.get("folder") or {}).get("childCount", len(children))
        if len(children) < total:
            children, url = [], f"{base}/children?$select=id,name,folder&$top=1000"
            while url:
                body = self.call("GET", url).json()
                children += body.get("value", [])
                url = body.get("@odata.nextLink", "")
        subs = [c for c in children if "folder" in c]
        return here, sorted(subs, key=lambda c: c["name"].lower())

    def create_folder(self, parent: str, name: str) -> dict:
        where = f"/me/drive/root:/{item_path(parent)}:/children" if parent.strip("/") else "/me/drive/root/children"
        return self.call("POST", where, json={"name": name, "folder": {},
                                              "@microsoft.graph.conflictBehavior": "fail"}, ok=(200, 201, 409)).json()

    def upload(self, folder: str, name: str, data: bytes, when: datetime) -> dict:
        """Upload data as folder/name with created/modified set to when. Returns the new item."""
        stamp = iso(when)
        session = self.call("POST", f"/me/drive/root:/{item_path(folder + '/' + name)}:/createUploadSession",
                            json={"item": {"@microsoft.graph.conflictBehavior": "rename",
                                           "fileSystemInfo": {"createdDateTime": stamp,
                                                              "lastModifiedDateTime": stamp}}}).json()
        url, total, resp = session["uploadUrl"], len(data), None
        for start in range(0, max(total, 1), CHUNK):
            chunk = data[start:start + CHUNK]
            # The upload URL is pre-authorised; sending the token there is not allowed.
            resp = self.call("PUT", url, auth=False, data=chunk, headers={
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {start}-{start + len(chunk) - 1}/{total}"})
        return resp.json() if resp is not None else {}

    def find_album(self, name: str) -> dict | None:
        url = "/me/drive/bundles?$filter=bundle/album%20ne%20null&$top=200"
        while url:
            body = self.call("GET", url).json()
            for b in body.get("value", []):
                if b.get("name", "").lower() == name.lower():
                    return b
            url = body.get("@odata.nextLink", "")
        return None

    def add_to_album(self, name: str, item_ids: list[str]) -> dict:
        """Put items into the album called name (created if it doesn't exist). Returns the album."""
        album = self.find_album(name)
        rest = list(item_ids)
        if album is None:
            first = rest.pop(0)
            album = self.call("POST", "/me/drive/bundles", json={
                "name": name, "@microsoft.graph.conflictBehavior": "rename",
                "bundle": {"album": {}}, "children": [{"id": first}]}).json()
        # Add the rest 20 at a time with Graph's $batch (one request each would take minutes).
        for start in range(0, len(rest), BATCH):
            requests_ = [{"id": str(i), "method": "POST", "url": f"/me/drive/bundles/{album['id']}/children",
                          "body": {"id": item_id}, "headers": {"Content-Type": "application/json"}}
                         for i, item_id in enumerate(rest[start:start + BATCH])]
            replies = self.call("POST", "/$batch", json={"requests": requests_}).json().get("responses", [])
            failed = [r for r in replies if r.get("status", 500) >= 400 and r.get("status") != 409]  # 409: already in
            if failed:
                first = failed[0]
                detail = (first.get("body") or {}).get("error", {}).get("message", first.get("status"))
                raise OneDriveError(f"Could not add {len(failed)} photos to the album: {detail}")
        return album
