"""Append to SidePulse's logs, and keep them from growing forever.

Hooks, the daemon, and the settings window are separate processes that share these
files. Each takes a short lock, so a cleanup can't drop a line another is adding.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Iterator

from .providers import LOG_HOOK_PROVIDERS, candidate_state_dirs, detect_log_path
from .settings import read_log_retention_days


# The only files cleanup may touch, with the field that dates each line.
LOG_TIME_FIELDS = {
    "event-status.jsonl": "audited_at",
    "status-history.jsonl": "recorded_at",
    **{f"{provider}.jsonl": "logged_at" for provider in LOG_HOOK_PROVIDERS},
}
LOG_MAX_BYTES = 50 * 1024 * 1024
# Cut below the limit, so a busy log isn't rewritten every hour.
LOG_TRIMMED_BYTES = 40 * 1024 * 1024
LOG_CLEANUP_SECONDS = 60 * 60
LOG_LOCK_WAIT_SECONDS = 2.0
COPY_BYTES = 1024 * 1024
# Windows locks are mandatory, so lock one byte far past the data.
WINDOWS_LOCK_OFFSET = 0x7FFFFFFE


def append_log_line(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab", buffering=0) as handle:
        try:
            with _lock(handle.fileno()):
                _write_all(handle, text)
        except _LockUnavailable:
            # Logging must never hold up an agent, so write without the lock.
            _write_all(handle, text)


def _write_all(handle, text: str) -> None:
    data = memoryview((text + "\n").encode("utf-8"))
    while data:
        data = data[handle.write(data):]


class _LockUnavailable(OSError):
    pass


@contextmanager
def _lock(descriptor: int) -> Iterator[None]:
    deadline = time.monotonic() + LOG_LOCK_WAIT_SECONDS
    while True:
        try:
            _try_lock(descriptor)
            break
        except OSError as exc:
            busy = exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
            if not busy or time.monotonic() >= deadline:
                raise _LockUnavailable(exc.errno, "log is locked") from exc
            time.sleep(0.01)
    try:
        yield
    finally:
        _unlock(descriptor)


if os.name == "nt":  # pragma: no cover
    import msvcrt

    def _try_lock(descriptor: int) -> None:
        os.lseek(descriptor, WINDOWS_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)

    def _unlock(descriptor: int) -> None:
        os.lseek(descriptor, WINDOWS_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_UN)


@contextmanager
def _open_log(path: Path) -> Iterator[BinaryIO | None]:
    """Open and lock a log for editing. Yields None for a link or anything unusual."""
    if not _is_plain_file(path.lstat()):
        yield None
        return
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags)
    try:
        if not _is_plain_file(os.fstat(descriptor)):
            yield None
            return
        with _lock(descriptor):
            os.lseek(descriptor, 0, os.SEEK_SET)
            with os.fdopen(descriptor, "r+b", closefd=False) as handle:
                yield handle
    finally:
        os.close(descriptor)


def _is_plain_file(info: os.stat_result) -> bool:
    # Editing a hard link would change the other file too.
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def trim_log(
    path: Path,
    *,
    cutoff: datetime,
    max_bytes: int = LOG_MAX_BYTES,
    trimmed_bytes: int = LOG_TRIMMED_BYTES,
) -> int:
    """Drop lines from before ``cutoff``, then the oldest over the limit. Returns bytes removed."""
    with _open_log(path) as handle:
        if handle is None:
            return 0
        info = os.fstat(handle.fileno())
        if not info.st_size:
            return 0
        if info.st_mtime < cutoff.timestamp():
            cut = info.st_size  # Nothing has been added since the cutoff.
        else:
            start = _size_cut(handle, info.st_size, max_bytes, trimmed_bytes)
            cut = _age_cut(handle, start, LOG_TIME_FIELDS[path.name], cutoff)
        if cut:
            _drop_beginning(handle, cut)
        return cut


def _size_cut(handle: BinaryIO, size: int, max_bytes: int, trimmed_bytes: int) -> int:
    if size <= max_bytes:
        return 0
    handle.seek(size - trimmed_bytes - 1)
    handle.readline()
    return handle.tell()


def _age_cut(handle: BinaryIO, start: int, field: str, cutoff: datetime) -> int:
    """Find the end of the last old line before the first current one.

    Lines without a usable time don't count either way, so a damaged line, or one from
    when the clock was wrong, can't hide the old lines after it.
    """
    tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
    cut = start
    handle.seek(start)
    while line := handle.readline():
        logged_at = _line_time(line, field)
        if logged_at is None or logged_at > tomorrow:
            continue
        if logged_at >= cutoff:
            break
        cut = handle.tell()
    return cut


def _line_time(line: bytes, field: str) -> datetime | None:
    try:
        value = json.loads(line)[field]
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _drop_beginning(handle: BinaryIO, cut: int) -> None:
    """Move the rest to the front. Keeping the same file means open writers stay valid."""
    target = 0
    while True:
        handle.seek(cut + target)
        chunk = handle.read(COPY_BYTES)
        if not chunk:
            break
        handle.seek(target)
        handle.write(chunk)
        target += len(chunk)
    handle.flush()
    handle.truncate(target)


def log_directories() -> tuple[Path, ...]:
    """SidePulse's own log folders, including one only the hooks know about.

    An app started at login doesn't see a shell's ``XDG_STATE_HOME``, but the installed
    hook commands name the folder. Custom log folders are left alone.
    """
    directories = list(candidate_state_dirs())
    for provider in LOG_HOOK_PROVIDERS:
        try:
            path = detect_log_path(provider)
        except Exception:
            continue
        if path.is_absolute() and path.parent.parts[-2:] == ("sidepulse", "agent-monitor"):
            directories.append(path.parent)
    return tuple(dict.fromkeys(directories))


def saved_logs(directories: tuple[Path, ...] | None = None) -> list[Path]:
    folders = log_directories() if directories is None else directories
    return [
        folder / name
        for folder in folders
        for name in LOG_TIME_FIELDS
        if os.path.lexists(folder / name)
    ]


def clean_logs(
    retention_days: float,
    directories: tuple[Path, ...] | None = None,
) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    removed = 0
    for path in saved_logs(directories):
        try:
            removed += trim_log(path, cutoff=cutoff)
        except OSError as exc:
            print(f"sidepulse service: could not clean {path.name}: {exc}", file=sys.stderr)
    return removed


def delete_logs(directories: tuple[Path, ...] | None = None) -> tuple[int, list[Path]]:
    """Empty every log. Returns the bytes removed and the files that were left alone."""
    removed = 0
    skipped = []
    for path in saved_logs(directories):
        try:
            with _open_log(path) as handle:
                if handle is None:
                    skipped.append(path)
                    continue
                size = os.fstat(handle.fileno()).st_size
                handle.truncate(0)
                removed += size
        except FileNotFoundError:
            continue
        except OSError:
            skipped.append(path)
    return removed, skipped


class LogCleanup:
    """Clean up at startup and then hourly, off the daemon's main loop."""

    def __init__(self) -> None:
        self.next_run = 0.0
        self.thread: threading.Thread | None = None

    def run_if_due(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if now < self.next_run or (self.thread is not None and self.thread.is_alive()):
            return
        self.next_run = now + LOG_CLEANUP_SECONDS
        self.thread = threading.Thread(target=self._run, name="sidepulse-log-cleanup", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            days = read_log_retention_days()
            if days is not None:
                clean_logs(days)
        except Exception as exc:
            print(f"sidepulse service: log cleanup failed: {exc}", file=sys.stderr)
