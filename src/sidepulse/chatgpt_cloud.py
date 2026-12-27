"""Report ChatGPT cloud conversations from the desktop app's local thread catalog.

Cloud turns run on OpenAI's servers, so no local Codex hook fires for them. The
ChatGPT desktop app mirrors each conversation's server-side ``async_status`` in
its catalog database while it is running; that column is the only local signal.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from .program_adapter import clean_text
from .program_status import CONTEXT_LIMITS, SESSION_CLOSED_EVENT, hook_scope


POLL_SECONDS = 3
# The app's async_status values: 3 is a streaming turn, 4 a finished unread one.
STREAMING, UNREAD = 3, 4
# A streaming row this old was left behind by an app that stopped syncing.
STALE_SECONDS = 12 * 60 * 60
CLOUD_EVENT = "ChatGPTCloud"
CLOUD_ORIGIN = "ChatGPT Cloud"
QUERY = """SELECT thread_id, display_title, chatgpt_async_status, source_updated_at
           FROM local_thread_catalog
           WHERE source_kind = 'chatgpt' AND missing_candidate = 0
             AND chatgpt_async_status IN (3, 4)"""


def catalog_path() -> Path:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return home.expanduser().absolute() / "sqlite" / "codex.db"


class ChatGptCloudMonitor:
    def __init__(self, submit: Callable[[dict], dict], path: Path | None = None):
        self.submit = submit
        self.path = path or catalog_path()
        self.started = time.time()
        self.reported: dict[str, dict] = {}

    def read(self) -> dict[str, tuple[int, str, float]] | None:
        """Return active rows, or None when the catalog cannot say anything."""
        if not self.path.exists():
            return None
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                return {row[0]: (row[2], row[1] or "", row[3]) for row in db.execute(QUERY)}
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                raise
            # A closed app leaves a database that read-only connections cannot
            # open, and older app versions lack the status column.
            return None

    def poll(self, enabled: bool = True) -> None:
        rows = self.read() if enabled else None
        now = time.time()
        reports = {}
        for thread_id, (status, title, updated_at) in (rows or {}).items():
            if status == STREAMING:
                if now - updated_at > STALE_SECONDS:
                    continue
                state = "working"
            elif thread_id in self.reported or updated_at >= self.started - 60:
                state = "done"
            else:
                continue  # Unread before this monitor started.
            reports[thread_id] = self.report(thread_id, state, title)

        for thread_id in self.reported.keys() - reports.keys():
            previous = self.reported.pop(thread_id)
            if rows is not None and previous["status"]["state"] == "working":
                # The turn ended and the conversation was already open and read.
                self.submit({**previous, "status": {**previous["status"], "state": "done"}})
            else:
                # Read by the user, or the app stopped reporting on it.
                self.submit({
                    "v": 1, "type": "program_status", "scope": previous["scope"],
                    "status": {"state": "clear"}, "context": {"event_name": SESSION_CLOSED_EVENT},
                })
        for thread_id, report in reports.items():
            if self.reported.get(thread_id) != report:
                self.submit(report)
                self.reported[thread_id] = report

    @staticmethod
    def report(thread_id: str, state: str, title: str) -> dict:
        status = {"state": state, "app": "codex"}
        context = {
            "provider": "codex", "session_id": clean_text(thread_id, CONTEXT_LIMITS["session_id"]),
            "event_name": CLOUD_EVENT, "origin": CLOUD_ORIGIN,
        }
        if title:
            status["title"] = clean_text(title, 192)
            context.update(title=clean_text(title, CONTEXT_LIMITS["title"]), title_source="session")
        return {
            "v": 1, "type": "program_status", "scope": hook_scope("codex", thread_id),
            "status": status, "context": context,
        }


def monitoring_status_label(enabled: bool, path: Path | None = None) -> str:
    if not enabled:
        return "Disabled"
    if not (path or catalog_path()).exists():
        return "Enabled · Waiting for the ChatGPT app"
    return "Enabled · Watching cloud conversations"


def monitor_chatgpt_cloud(stop: threading.Event, submit: Callable[[dict], dict]) -> None:
    from .settings import load_settings

    monitor = ChatGptCloudMonitor(submit)
    last_error = None
    while not stop.is_set():
        try:
            monitor.poll(load_settings().chatgpt_cloud_enabled)
            last_error = None
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            if str(exc) != last_error:
                print(f"sidepulse ChatGPT cloud monitor: {exc}", file=sys.stderr)
                last_error = str(exc)
        stop.wait(POLL_SECONDS)
