"""Run the web UI in the background: `declutter start | stop | status | restart`.

The server's process id and port are kept in <home>/ui.pid and its output in <home>/ui.log, so a later
`declutter stop` (from any terminal) finds it. Stopping waits for nothing: if a background job (a scan,
a move, an upload) is running, `stop` says so and asks for --force, because stopping cancels it.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from .config import Settings

PID_FILE = "ui.pid"
LOG_FILE = "ui.log"


def _url(port: int, path: str = "") -> str:
    return f"http://127.0.0.1:{port}{path}"


def _get(port: int, path: str, timeout: float = 2.0) -> str | None:
    request = urllib.request.Request(_url(port, path), headers={"Host": f"127.0.0.1:{port}",
                                                                 "X-FROM": "declutter-cli"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310 - fixed local URL
            return resp.read().decode("utf-8", "replace")
    except OSError:
        return None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_state(settings: Settings) -> dict | None:
    """{"pid", "port"} of a running background UI, or None (a stale pid file is removed)."""
    path = settings.home / PID_FILE
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or not _alive(int(state.get("pid", 0))):
        path.unlink(missing_ok=True)
        return None
    return state


def running_job(port: int) -> str:
    """The name of the background job the UI is running right now, or ""."""
    html = _get(port, "/job") or ""
    if "Stop this job" not in html and "Next up" not in html:
        return ""
    import re
    m = re.search(r"<strong>([^<:]+)", html)
    return m.group(1).strip() if m else "a job"


def start(settings: Settings, port: int = 8765, wait: float = 20.0) -> tuple[bool, str]:
    """Start the UI in the background. Returns (started now, message)."""
    state = read_state(settings)
    if state:
        return False, f"Already running at {_url(state['port'])} (pid {state['pid']})."
    if _get(port, "/healthz"):
        return False, f"Something is already answering on port {port}; stop it or use --port."
    settings.home.mkdir(parents=True, exist_ok=True)
    log_path = settings.home / LOG_FILE
    log = open(log_path, "ab")  # noqa: SIM115 - handed to the child process
    os.chmod(log_path, 0o600)
    kwargs: dict = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL}
    if os.name == "nt":  # pragma: no cover
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True  # keeps running after the terminal closes
    proc = subprocess.Popen([sys.executable, "-m", "declutter.cli", "--home", str(settings.home), "ui",  # noqa: S603
                             "--no-browser", "--port", str(port)], **kwargs)
    log.close()
    (settings.home / PID_FILE).write_text(json.dumps({"pid": proc.pid, "port": port}))
    os.chmod(settings.home / PID_FILE, 0o600)
    deadline = time.time() + wait
    while time.time() < deadline:
        if proc.poll() is not None:
            (settings.home / PID_FILE).unlink(missing_ok=True)
            return False, f"The UI exited right away; see {log_path}."
        if _get(port, "/healthz"):
            return True, f"Started at {_url(port)} (pid {proc.pid}). Log: {log_path}"
        time.sleep(0.25)
    return True, f"Starting at {_url(port)} (pid {proc.pid}); it is taking a while — see {log_path}."


def stop(settings: Settings, force: bool = False, wait: float = 10.0) -> tuple[bool, str]:
    """Stop the background UI. Refuses while a job runs unless force. Returns (stopped, message)."""
    state = read_state(settings)
    if not state:
        return False, "Not running."
    job = running_job(state["port"])
    if job and not force:
        return False, (f"A job is running ({job}). Stopping now cancels it (finished work is kept). "
                       "Wait for it, or run stop --force.")
    pid = int(state["pid"])
    os.kill(pid, signal.SIGTERM)
    deadline = time.time() + wait
    while time.time() < deadline and _alive(pid):
        time.sleep(0.2)
    if _alive(pid):
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    (settings.home / PID_FILE).unlink(missing_ok=True)
    return True, f"Stopped (pid {pid})" + (f"; cancelled: {job}" if job else "") + "."


def status(settings: Settings) -> str:
    state = read_state(settings)
    if not state:
        return "Not running. Start it with: declutter start"
    healthy = _get(state["port"], "/healthz") is not None
    job = running_job(state["port"]) if healthy else ""
    return (f"Running at {_url(state['port'])} (pid {state['pid']})" + ("" if healthy else ", not answering yet")
            + (f"; job: {job}" if job else "") + ".")


def log_path(settings: Settings) -> Path:
    return settings.home / LOG_FILE
