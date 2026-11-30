from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from email.utils import parseaddr
from pathlib import Path


def human_size(num_bytes: float | None) -> str:
    num_bytes = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num_bytes) < 1024 or unit == "GB":
            return f"{num_bytes:.0f} {unit}" if unit == "B" else f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f} GB"


def parse_sender(from_header: str) -> tuple[str, str, str]:
    """Return (email, display_name, domain), all normalised; empty strings when absent."""
    name, addr = parseaddr(from_header or "")
    addr = addr.strip().lower()
    domain = addr.rsplit("@", 1)[1] if "@" in addr else ""
    return addr, name.strip(), domain


def load_sender_patterns(path: Path) -> tuple[list[str], list[str]]:
    """Read a senders file: one 'user@example.com' or '@example.com' per line; '#' comments."""
    emails, domains = [], []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip().lower()
        if not line:
            continue
        if line.startswith("@"):
            if len(line) > 1:
                domains.append(line[1:])
        elif "@" in line:
            emails.append(line)
        else:
            raise ValueError(f"Invalid sender pattern (expected email or @domain): {raw!r}")
    return emails, domains


def chunked(items: Sequence, size: int) -> Iterable[Sequence]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


_REPLY_PREFIX = re.compile(r"^((re|fw|fwd|aw|wg)\s*(\[\d+\])?\s*:\s*)+", re.I)
_LIST_TAG = re.compile(r"^\[[^\]]{1,40}\]\s*")


def subject_topic(subject: str | None) -> str:
    """Group key for a conversation: drop Re:/Fwd: and a leading [list] tag, mask numbers."""
    s = _REPLY_PREFIX.sub("", (subject or "").strip())
    s = _LIST_TAG.sub("", s)
    s = _REPLY_PREFIX.sub("", s)
    s = re.sub(r"\d+", "#", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:100] or "(no subject)"


def load_env(path: Path) -> dict[str, str]:
    """Minimal KEY=VALUE reader; real environment variables take precedence."""
    values: dict[str, str] = {}
    if path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                key, val = line.split("=", 1)
                values[key.strip()] = val.strip().strip("'\"")
    for key in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "OUTLOOK_ADDRESS", "OUTLOOK_CLIENT_ID"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


ENV_KEYS = ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "OUTLOOK_ADDRESS", "OUTLOOK_CLIENT_ID",
            "DEST_KIND", "DEST_ADDRESS", "DEST_HOST", "DEST_APP_PASSWORD")


def save_env(path: Path, updates: dict[str, str]) -> None:
    """Update KEY=VALUE pairs in a private .env file (mode 600), keeping other lines intact."""
    for key, value in updates.items():
        if key not in ENV_KEYS:
            raise ValueError(f"Unknown setting {key}")
        if "\n" in value or "\r" in value:
            raise ValueError("Values must be a single line")
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    remaining = dict(updates)
    out = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else ""
        if key in remaining:
            out.append(f"{key}={remaining.pop(key)}")
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in remaining.items()]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    os.chmod(path, 0o600)
