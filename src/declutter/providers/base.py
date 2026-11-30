"""Provider interface. Gmail is the first provider; IMAP mailboxes and photo libraries can follow."""
from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from typing import Protocol

# progress(message, done, total)
Progress = Callable[[str, int, int], None]


def no_progress(_message: str, _done: int, _total: int) -> None:
    return None


class Stopped(Exception):
    """Raised when a long-running job is cancelled by the user."""


def check_stop(stop: threading.Event | None) -> None:
    if stop is not None and stop.is_set():
        raise Stopped()


class MailProvider(Protocol):
    name: str

    def list_ids(self, query: str, progress: Progress = no_progress) -> list[str]: ...

    def trash(self, conn, ids: Sequence[str], progress: Progress = no_progress,
              stop: threading.Event | None = None) -> tuple[int, int]: ...

    def add_label(self, ids: Sequence[str], name: str, progress: Progress = no_progress) -> int: ...
