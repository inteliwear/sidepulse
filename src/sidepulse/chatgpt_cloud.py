"""Report Codex cloud threads from the ChatGPT desktop app's local log.

Cloud turns run on OpenAI's servers, so no local Codex hook fires for them.
While the ChatGPT desktop app is running, threads on its hosted ("durable")
host leave log lines when a turn starts, when its completion notification
arrives, and when the thread asks a question or needs an approval.
"""

from __future__ import annotations

import calendar
import json
import os
import re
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
# A turn or request this old was left behind by an app that stopped logging.
STALE_SECONDS = 12 * 60 * 60
CLOUD_EVENT = "ChatGPTCloud"
CLOUD_ORIGIN = "ChatGPT Cloud"
HOSTED = "durable"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_STAMP = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(\.\d+)?Z ")
_TURN_START = re.compile(rf"Reasoning summary turn-start config resolved conversationId=({_UUID})")
_TURN_COMPLETE = re.compile(rf"\[desktop-notifications\] received turn-complete conversationId=({_UUID})")
# A blocking request pauses its turn; an async question outlives the turn.
_REQUEST = re.compile(rf"\[desktop-notifications\] received (question|approval) conversationId=({_UUID})")
_ASYNC_QUESTION = re.compile(rf'notificationId=async-question-\["[^"]*","[^"]*","[^"]*","({_UUID})"')
_TURN_ACTIVITY = re.compile(rf"Reasoning summary item completed .*threadId=({_UUID})")
_HOSTED_THREAD = re.compile(rf'hostId={HOSTED} (?:.* )?threadId=({_UUID})|"{HOSTED}","({_UUID})"')
MAX_LOG_READ = 8 * 1024 * 1024


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()


def desktop_log_root() -> Path:
    return Path.home() / "Library" / "Logs" / "com.openai.codex"


class HostedThreadMonitor:
    """Follow the desktop app's log for turns of threads on its hosted host."""

    def __init__(
        self, submit: Callable[[dict], dict], log_root: Path | None = None, state_path: Path | None = None,
    ):
        self.submit = submit
        self.log_root = log_root or desktop_log_root()
        self.state_path = state_path or codex_home() / ".codex-global-state.sqlite"
        self.offsets: dict[Path, int] | None = None
        self.hosted: set[str] = set()
        # Threads with an unfinished turn or open request: state, kind, sticky, since, report.
        self.threads: dict[str, dict] = {}

    def log_files(self) -> list[Path]:
        now = time.time()
        files: list[Path] = []
        for day in (now - 86400, now):
            files += sorted((self.log_root / time.strftime("%Y/%m/%d", time.gmtime(day))).glob("*.log"))
        return files

    def new_lines(self) -> list[tuple[float, str]]:
        files = self.log_files()
        if self.offsets is None:
            # Only turns that begin after startup have a known end.
            self.offsets = {path: path.stat().st_size for path in files}
            return []
        lines = []
        for path in files:
            offset = self.offsets.get(path, 0)
            size = path.stat().st_size
            if size < offset:
                offset = 0
            if size == offset:
                continue
            with path.open("rb") as stream:
                stream.seek(offset)
                chunk = stream.read(min(size - offset, MAX_LOG_READ))
            end = chunk.rfind(b"\n") + 1
            self.offsets[path] = offset + end
            for line in chunk[:end].decode("utf-8", errors="replace").splitlines():
                stamp = _STAMP.match(line)
                if stamp:
                    seconds = calendar.timegm(tuple(int(part) for part in stamp.groups()[:6]))
                    lines.append((seconds + float(stamp.group(7) or 0), line))
        self.offsets = {path: offset for path, offset in self.offsets.items() if path in files}
        lines.sort(key=lambda item: item[0])
        return lines

    def app_state(self) -> tuple[dict, dict]:
        """Return the app's thread-to-host map and its thread descriptions."""
        hosts, titles = {}, {}
        try:
            with closing(sqlite3.connect(self.state_path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                rows = db.execute(
                    "SELECT key, value FROM settings"
                    " WHERE key IN ('thread-project-membership-host-ids', 'thread-descriptions-v1')"
                ).fetchall()
            for key, value in rows:
                value = json.loads(value)
                if isinstance(value, dict):
                    (hosts if key.startswith("thread-project") else titles).update(value)
        except (OSError, ValueError, sqlite3.Error):
            pass
        return hosts, titles

    def poll(self, enabled: bool = True) -> None:
        lines = self.new_lines() if enabled and self.log_root.exists() else []
        if not enabled:
            self.offsets = None
        now = time.time()
        changed: dict[str, dict] = {}
        for _, line in lines:
            hosted = _HOSTED_THREAD.search(line)
            if hosted:
                self.hosted.add(hosted.group(1) or hosted.group(2))
            for pattern in (_TURN_START, _TURN_COMPLETE, _REQUEST, _ASYNC_QUESTION, _TURN_ACTIVITY):
                match = pattern.search(line)
                if not match:
                    continue
                thread_id = match.group(match.lastindex)
                thread = changed.get(thread_id) or dict(self.threads.get(thread_id) or {"state": None})
                waiting = thread["state"] == "blocked"
                if pattern is _TURN_START:
                    thread.update(state="working", kind=None, sticky=False)
                elif pattern is _TURN_COMPLETE:
                    if not (waiting and thread["sticky"]):
                        thread.update(state="done", kind=None, sticky=False)
                elif pattern is _REQUEST:
                    kind = "question" if match.group(1) == "question" else "permission"
                    thread.update(state="blocked", kind=kind, sticky=False)
                elif pattern is _ASYNC_QUESTION:
                    thread.update(state="blocked", kind="question", sticky=True)
                elif waiting and not thread["sticky"]:
                    thread.update(state="working", kind=None)  # The request was answered.
                else:
                    continue
                changed[thread_id] = thread

        hosts = titles = None
        for thread_id, thread in changed.items():
            if hosts is None:
                hosts, titles = self.app_state()
            if thread_id not in self.hosted and hosts.get(thread_id) != HOSTED:
                continue  # Local threads report through their own hooks.
            title = titles.get(thread_id)
            report = status_report(thread_id, thread["state"], title if isinstance(title, str) else "")
            if thread["kind"]:
                report["status"]["kind"] = thread["kind"]
            previous = self.threads.pop(thread_id, None)
            if thread["state"] != "done":
                self.threads[thread_id] = {**thread, "since": now, "report": report}
            if previous is None or previous["report"] != report:
                self.submit(report)

        for thread_id, thread in list(self.threads.items()):
            if not enabled or now - thread["since"] > STALE_SECONDS:
                del self.threads[thread_id]
                self.submit({
                    "v": 1, "type": "program_status", "scope": thread["report"]["scope"],
                    "status": {"state": "clear"}, "context": {"event_name": SESSION_CLOSED_EVENT},
                })


def status_report(thread_id: str, state: str, title: str) -> dict:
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


def monitoring_status_label(enabled: bool, log_root: Path | None = None) -> str:
    if not enabled:
        return "Disabled"
    if not (log_root or desktop_log_root()).exists():
        return "Enabled · Waiting for the ChatGPT app"
    return "Enabled · Watching cloud threads"


def monitor_chatgpt_cloud(stop: threading.Event, submit: Callable[[dict], dict]) -> None:
    from .settings import load_settings

    monitor = HostedThreadMonitor(submit)
    last_error = None
    while not stop.is_set():
        try:
            enabled = load_settings().chatgpt_cloud_enabled
            monitor.poll(enabled)
            last_error = None
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            if str(exc) != last_error:
                print(f"sidepulse ChatGPT cloud monitor: {exc}", file=sys.stderr)
                last_error = str(exc)
        stop.wait(POLL_SECONDS)
