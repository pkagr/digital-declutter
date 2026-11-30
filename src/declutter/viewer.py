"""Turn a Gmail API `format=full` message into something safe to show: headers, body, attachments.

Nothing here is stored; the UI fetches a message when the user opens it and keeps at most a few in
memory. HTML bodies are only ever shown inside a sandboxed iframe with a strict CSP.
"""
from __future__ import annotations

import base64
import re
import struct
from datetime import datetime
from email.header import decode_header, make_header

INLINE_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp"}
INLINE_TYPES = INLINE_IMAGE_TYPES | {"application/pdf"}


def b64url(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _decode_header(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001 - keep malformed headers as-is
        return value


def _charset(part: dict) -> str:
    for h in part.get("headers", []) or []:
        if h["name"].lower() == "content-type":
            m = re.search(r'charset="?([\w.-]+)"?', h["value"], re.I)
            if m:
                return m.group(1)
    return "utf-8"


def _header(part: dict, name: str) -> str:
    for h in part.get("headers", []) or []:
        if h["name"].lower() == name:
            return h["value"]
    return ""


def parse_message(msg: dict) -> dict:
    payload = msg.get("payload", {})
    headers = {h["name"].lower(): _decode_header(h["value"]) for h in payload.get("headers", [])}
    text = html = None
    parts: list[dict] = []

    def walk(part: dict) -> None:
        nonlocal text, html
        mime = (part.get("mimeType") or "").lower()
        body = part.get("body", {}) or {}
        filename = part.get("filename") or ""
        disposition = _header(part, "content-disposition").lower()
        content_id = _header(part, "content-id").strip("<> ")
        if filename or body.get("attachmentId") or (content_id and mime.startswith("image/")):
            parts.append({
                "part_id": part.get("partId", ""), "filename": filename or f"inline-{part.get('partId', '')}",
                "mime": mime, "size": body.get("size", 0), "content_id": content_id,
                "inline": "inline" in disposition or (bool(content_id) and not filename),
            })
        elif mime == "text/plain" and text is None and body.get("data"):
            text = b64url(body["data"]).decode(_charset(part), "replace")
        elif mime == "text/html" and html is None and body.get("data"):
            html = b64url(body["data"]).decode(_charset(part), "replace")
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(payload)
    return {
        "id": msg.get("id"), "thread_id": msg.get("threadId"), "labels": msg.get("labelIds", []),
        "size": msg.get("sizeEstimate", 0), "snippet": msg.get("snippet", ""),
        "from": headers.get("from", ""), "to": headers.get("to", ""), "cc": headers.get("cc", ""),
        "date": headers.get("date", ""), "subject": headers.get("subject", ""),
        "text": text, "html": html, "parts": parts,
    }


def find_part(msg: dict, part_id: str) -> dict | None:
    def walk(part: dict):
        if part.get("partId") == part_id:
            return part
        for sub in part.get("parts", []) or []:
            found = walk(sub)
            if found:
                return found
        return None

    return walk(msg.get("payload", {}))


def rewrite_cid_images(html: str, message_id: str, parts: list[dict]) -> str:
    """Point <img src="cid:..."> at this app's own attachment endpoint."""
    by_cid = {p["content_id"]: p["part_id"] for p in parts if p["content_id"]}

    def repl(m: re.Match) -> str:
        pid = by_cid.get(m.group(2))
        return f'{m.group(1)}/message/{message_id}/part/{pid}' if pid else m.group(0)

    return re.sub(r'(src=["\']?)cid:([^"\'\s>]+)', repl, html, flags=re.I)


MEDIA_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".dng",
                    ".mp4", ".mov", ".m4v", ".avi", ".3gp", ".3g2", ".mkv", ".wmv", ".mpg", ".mpeg", ".webm"}
MIN_MEDIA_BYTES = 10_000  # smaller pictures are almost always logos, icons or tracking pixels


def is_media(part: dict) -> bool:
    """A photo or video worth saving (not a signature logo or spacer image)."""
    mime, name = part.get("mime", ""), (part.get("filename") or "").lower()
    looks_media = mime.startswith(("image/", "video/")) or any(name.endswith(e) for e in MEDIA_EXTENSIONS)
    return looks_media and (part.get("size") or 0) >= MIN_MEDIA_BYTES


def is_attachment(part: dict) -> bool:
    """A real attached file (documents, archives, media…), not an image embedded in the mail's layout."""
    if is_media(part):
        return True
    return not part.get("inline") and bool(part.get("filename")) and (part.get("size") or 0) > 0


def zip_name(name: str, taken: set[str]) -> str:
    """A unique, safe file name inside a zip (adds " (2)", " (3)"… on clashes)."""
    name = safe_filename(name)
    stem, dot, ext = name.rpartition(".") if "." in name else (name, "", "")
    candidate, n = name, 1
    while candidate.lower() in taken:
        n += 1
        candidate = f"{stem} ({n}){dot}{ext}"
    taken.add(candidate.lower())
    return candidate


def safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\x00-\x1f"\\/]+', "_", name).strip() or "attachment"
    return cleaned[:150]


class _TextExtractor:
    """Readable plain text from an HTML email (scripts and styles dropped)."""

    BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section", "blockquote"}

    def __init__(self):
        from html.parser import HTMLParser

        outer = self
        self.parts: list[str] = []

        class P(HTMLParser):
            skip = 0

            def handle_starttag(self, tag, attrs):
                if tag in ("script", "style", "head", "title"):
                    self.skip += 1
                elif tag in outer.BLOCK:
                    outer.parts.append("\n")
                if tag == "img" and not self.skip:
                    alt = dict(attrs).get("alt")
                    if alt:
                        outer.parts.append(f"[{alt}]")

            def handle_endtag(self, tag):
                if tag in ("script", "style", "head", "title") and self.skip:
                    self.skip -= 1
                elif tag in outer.BLOCK:
                    outer.parts.append("\n")

            def handle_data(self, data):
                if not self.skip:
                    outer.parts.append(data)

        self.parser = P(convert_charrefs=True)


def html_to_text(html: str) -> str:
    ex = _TextExtractor()
    ex.parser.feed(html)
    ex.parser.close()
    text = "".join(ex.parts)
    text = re.sub(r"[ \t\u00a0\u200c\u200b]+", " ", text)
    text = re.sub(r"\n\s*\n\s*(\n\s*)+", "\n\n", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def readable_text(msg: dict) -> str:
    if msg.get("text") and msg["text"].strip():
        return msg["text"].strip()
    if msg.get("html"):
        return html_to_text(msg["html"])
    return ""


def photo_taken(data: bytes) -> datetime | None:
    """The camera's "date taken" from a JPEG's EXIF (DateTimeOriginal, else DateTime), or None.

    Cameras whose clock was never set write 0000:00:00, which counts as no date.
    """
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 4 <= len(data) and data[i] == 0xFF:
        marker, length = data[i + 1], struct.unpack(">H", data[i + 2:i + 4])[0]
        if marker == 0xE1 and data[i + 4:i + 10] == b"Exif\x00\x00":
            return _exif_date(data[i + 10:i + 2 + length])
        if marker in (0xDA, 0xD9):  # image data starts: no EXIF before it
            return None
        i += 2 + length
    return None


def _exif_date(tiff: bytes) -> datetime | None:
    try:
        end = "<" if tiff[:2] == b"II" else ">"

        def entries(offset: int) -> dict[int, tuple[int, int, bytes]]:
            count = struct.unpack(end + "H", tiff[offset:offset + 2])[0]
            out = {}
            for k in range(count):
                e = offset + 2 + 12 * k
                tag, typ, n = struct.unpack(end + "HHI", tiff[e:e + 8])
                out[tag] = (typ, n, tiff[e + 8:e + 12])
            return out

        def text(entry: tuple[int, int, bytes]) -> str:
            typ, n, raw = entry
            if n <= 4:
                return raw[:n].decode("ascii", "replace")
            offset = struct.unpack(end + "I", raw)[0]
            return tiff[offset:offset + n].decode("ascii", "replace")

        ifd0 = entries(struct.unpack(end + "I", tiff[4:8])[0])
        candidates = []
        if 0x8769 in ifd0:
            exif = entries(struct.unpack(end + "I", ifd0[0x8769][2])[0])
            if 0x9003 in exif:
                candidates.append(text(exif[0x9003]))
        if 0x0132 in ifd0:
            candidates.append(text(ifd0[0x0132]))
        for value in candidates:
            try:
                return datetime.strptime(value.strip("\x00 ")[:19], "%Y:%m:%d %H:%M:%S")
            except ValueError:
                continue
    except (struct.error, IndexError):
        return None
    return None
