"""Rebuild a mail with some attachments replaced by links to where they are now (e.g. OneDrive).

Gmail can't edit a stored mail, so the app adds this rebuilt copy (same headers: sender, recipients,
date, subject, Message-ID, so it stays in the same conversation) and then moves the original to Trash.
Only the attachment parts change; every other part is copied byte for byte.
"""
from __future__ import annotations

import email
import html
from dataclasses import dataclass
from email import encoders, policy
from email.message import Message

from .util import human_size

MARK_HEADER = "X-Digital-Declutter"


@dataclass
class Moved:
    name: str
    size: int
    url: str
    where: str  # e.g. "OneDrive › Documents/From Gmail"


def _walk(part: Message, prefix: str = ""):
    """Yield (Gmail partId, part). Gmail numbers children 0, 1, … and nested ones 1.0, 1.1, …"""
    yield prefix, part
    if part.is_multipart():
        for i, sub in enumerate(part.get_payload()):
            yield from _walk(sub, f"{prefix}.{i}" if prefix else str(i))


def replace_attachments(raw: bytes, moved: dict[str, Moved]) -> bytes:
    """raw with each part whose Gmail partId is in moved replaced by a short note with a link."""
    msg = email.message_from_bytes(raw, policy=policy.compat32)
    found = 0
    for part_id, part in list(_walk(msg)):
        info = moved.get(part_id)
        if info is None or part.is_multipart() or not part_id:
            continue
        note_html = (f'<p style="font-family:sans-serif;font-size:13px;border:1px solid #ddd;border-radius:6px;'
                     f'padding:8px 10px">📎 <strong>{html.escape(info.name)}</strong> ({human_size(info.size)}) '
                     f'was moved to {html.escape(info.where)}: <a href="{html.escape(info.url)}">open</a></p>')
        for header in ("Content-Type", "Content-Disposition", "Content-Transfer-Encoding", "Content-ID",
                       "Content-Description", "Content-Location", "X-Attachment-Id"):
            del part[header]
        part["Content-Type"] = 'text/html; charset="utf-8"'
        part["Content-Disposition"] = "inline"
        part.set_payload(note_html.encode("utf-8"))
        encoders.encode_base64(part)  # safe for any name or language
        found += 1
    if not found:
        raise ValueError("None of the attachments were found in the mail.")
    del msg[MARK_HEADER]
    msg[MARK_HEADER] = f"{found} attachment(s) replaced by links"
    return msg.as_bytes(policy=policy.compat32.clone(linesep="\r\n"))
