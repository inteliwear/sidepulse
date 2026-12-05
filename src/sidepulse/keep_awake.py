from __future__ import annotations

import math
import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Sequence

from .models import AgentMode, AgentStatus
from .settings import (
    EXTERNAL_HOLD_MATCH_COMMAND,
    EXTERNAL_HOLD_MATCH_NAME,
    EXTERNAL_HOLD_MATCH_PID,
    EXTERNAL_HOLD_MATCH_REGEX,
    ExternalHoldSettings,
    FileHoldSource,
    ProcessHoldSource,
)


AWAKE_GRACE_SECONDS = 300.0
CAFFEINATE_COMMAND = ("/usr/bin/caffeinate", "-ims")
WORKING_AWAKE_MODES = frozenset(
    {
        AgentMode.WORKING,
        AgentMode.TOOL_RUNNING,
        AgentMode.LONG_TASK_PROGRESS,
    }
)
RELAY_ACTIVE_AWAKE_MODES = frozenset(
    {
        AgentMode.WORKING,
        AgentMode.TOOL_RUNNING,
        AgentMode.LONG_TASK_PROGRESS,
        AgentMode.WAITING_FOR_INPUT,
        AgentMode.BLOCKED_ERROR,
    }
)
GRACE_TRIGGER_MODES = frozenset(
    {
        AgentMode.COMPLETED,
        AgentMode.WAITING_FOR_INPUT,
        AgentMode.BLOCKED_ERROR,
    }
)
MAX_EXTERNAL_HOLD_FILE_BYTES = 8192
EXTERNAL_HOLD_PROCESS_TIMEOUT_SECONDS = 2.0


def _status_is_stale(
    status: AgentStatus,
    *,
    now: datetime | None = None,
    stale_after_seconds: float | None = None,
) -> bool:
    if status.stale:
        return True
    if stale_after_seconds is not None and stale_after_seconds > 0:
        return status.age_seconds(now) > stale_after_seconds
    return False


def any_session_working(
    statuses: Iterable[AgentStatus],
    *,
    now: datetime | None = None,
    stale_after_seconds: float | None = None,
) -> bool:
    """Return whether any non-stale session is actively working."""
    return any(
        status.mode in WORKING_AWAKE_MODES
        and not _status_is_stale(status, now=now, stale_after_seconds=stale_after_seconds)
        for status in statuses
    )


def any_relay_session_active(
    statuses: Iterable[AgentStatus],
    *,
    now: datetime | None = None,
    stale_after_seconds: float | None = None,
) -> bool:
    """Return whether any non-stale, non-timed-out relayed session is unfinished."""
    return any(
        status.is_relay
        and status.mode in RELAY_ACTIVE_AWAKE_MODES
        and not _status_is_stale(status, now=now, stale_after_seconds=stale_after_seconds)
        for status in statuses
    )


def session_hold_active(
    mode: AgentMode,
    statuses: Iterable[AgentStatus] | None = None,
    *,
    now: datetime | None = None,
    stale_after_seconds: float | None = None,
) -> bool:
    """Return whether any session signal currently requires an active awake hold."""
    if statuses is None:
        return mode in WORKING_AWAKE_MODES
    status_tuple = tuple(statuses)
    if not status_tuple:
        return mode in WORKING_AWAKE_MODES
    return any_session_working(
        status_tuple,
        now=now,
        stale_after_seconds=stale_after_seconds,
    ) or any_relay_session_active(
        status_tuple,
        now=now,
        stale_after_seconds=stale_after_seconds,
    )


def evaluate_awake_request(
    mode: AgentMode,
    *,
    now: float,
    grace_seconds: float,
    last_mode: AgentMode | None,
    last_active_hold: bool,
    grace_until_monotonic: float | None,
    active_hold: bool,
) -> tuple[bool, float | None]:
    """Compute whether awake should be requested and the updated grace deadline."""
    if active_hold:
        return True, None
    grace = max(0.0, float(grace_seconds))
    if last_active_hold:
        deadline = now + grace
        return now < deadline, deadline
    if mode in GRACE_TRIGGER_MODES:
        if last_mode != mode or grace_until_monotonic is None:
            grace_until_monotonic = now + grace
        return now < grace_until_monotonic, grace_until_monotonic
    return (
        grace_until_monotonic is not None and now < grace_until_monotonic,
        grace_until_monotonic,
    )


def parse_expiry_epoch(raw: str) -> float:
    """Parse a keepalive ``expires=`` timestamp or epoch into a Unix epoch."""
    text = raw.strip()
    if not text:
        raise ValueError("empty expiry value")

    try:
        epoch = float(text)
    except ValueError:
        epoch = None
    if epoch is not None:
        if not math.isfinite(epoch) or epoch < 0:
            raise ValueError(f"invalid expiry epoch: {raw!r}")
        return epoch

    # Python 3.10's fromisoformat rejects 'Z', [+-]HHMM offsets, and non-3/6-digit fractions.
    iso_text = f"{text[:-1]}+00:00" if text[-1:] in {"Z", "z"} else text
    iso_text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", iso_text)
    iso_text = re.sub(
        r"\.(\d+)(?=(?:[+-]\d{2}:\d{2})?$)",
        lambda match: "." + match.group(1)[:6].ljust(6, "0"),
        iso_text,
    )
    try:
        parsed = datetime.fromisoformat(iso_text)
    except ValueError:
        parsed = None
        for fmt in (
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M:%S%z",
            "%Y-%m-%dT%H:%M",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M:%S%z",
        ):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            raise ValueError(f"invalid expiry timestamp: {raw!r}") from None
    try:
        return parsed.timestamp()
    except (OverflowError, OSError):
        raise ValueError(f"out-of-range expiry timestamp: {raw!r}") from None


def _read_regular_hold_file(
    resolved: Path,
    source_path: str,
    *,
    max_age_seconds: float | None,
    now: float,
) -> tuple[bytes | None, bool, str | None]:
    """Read up to MAX_EXTERNAL_HOLD_FILE_BYTES + 1 from a regular file.

    Returns ``(data, timed_out_by_mtime, error_message)``.
    """
    if hasattr(os, "O_NONBLOCK"):
        fd = -1
        try:
            fd = os.open(resolved, os.O_RDONLY | os.O_NONBLOCK)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return None, False, f"file hold {source_path}: not a regular file"
            if max_age_seconds is not None and (now - st.st_mtime) > max_age_seconds:
                return None, True, None
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                return handle.read(MAX_EXTERNAL_HOLD_FILE_BYTES + 1), False, None
        except FileNotFoundError:
            return None, False, None
        except IsADirectoryError:
            return None, False, f"file hold {source_path}: not a regular file"
        except OSError as exc:
            return None, False, f"file hold {source_path}: {exc}"
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    try:
        st = os.stat(resolved)
    except FileNotFoundError:
        return None, False, None
    except OSError as exc:
        return None, False, f"file hold {source_path}: {exc}"
    if not stat.S_ISREG(st.st_mode):
        return None, False, f"file hold {source_path}: not a regular file"
    if max_age_seconds is not None and (now - st.st_mtime) > max_age_seconds:
        return None, True, None
    try:
        with open(resolved, "rb") as handle:
            return handle.read(MAX_EXTERNAL_HOLD_FILE_BYTES + 1), False, None
    except FileNotFoundError:
        return None, False, None
    except OSError as exc:
        return None, False, f"file hold {source_path}: {exc}"


def evaluate_file_hold(
    source: FileHoldSource,
    *,
    now_epoch: float | None = None,
) -> tuple[bool, str | None]:
    """Check one configured file watch source without blocking on special files."""
    if not source.enabled or not source.path.strip():
        return False, None
    if source.max_age_seconds is not None and (
        not math.isfinite(source.max_age_seconds) or source.max_age_seconds <= 0
    ):
        return False, None
    now = time.time() if now_epoch is None else now_epoch
    resolved = Path(source.path).expanduser()
    raw_bytes, stale_mtime, read_error = _read_regular_hold_file(
        resolved,
        source.path,
        max_age_seconds=source.max_age_seconds,
        now=now,
    )
    if read_error:
        return False, read_error
    if stale_mtime or raw_bytes is None:
        return False, None
    if len(raw_bytes) > MAX_EXTERNAL_HOLD_FILE_BYTES:
        return False, f"file hold {source.path}: exceeds {MAX_EXTERNAL_HOLD_FILE_BYTES} bytes"

    expires_raw: str | None = None
    for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition("=")
        if sep == "=" and key.strip().lower() == "expires":
            expires_raw = value.strip()

    if expires_raw is not None:
        try:
            expiry = parse_expiry_epoch(expires_raw)
        except ValueError as exc:
            return False, f"file hold {source.path}: {exc}"
        return expiry > now, None
    return True, None


def read_process_table(
    column: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout: float = EXTERNAL_HOLD_PROCESS_TIMEOUT_SECONDS,
) -> list[tuple[int, str]]:
    """Read running ``(pid, value)`` rows using a single trailing ps column."""
    if column not in {"args", "comm"}:
        raise ValueError(f"Unsupported process column: {column!r}")
    ps_bin = shutil.which("ps") or "/bin/ps"
    result = runner(
        [ps_bin, "-axww", "-o", f"pid=,{column}="],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    current_pid = os.getpid()
    entries: list[tuple[int, str]] = []
    for line in (result.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid <= 0 or pid == current_pid:
            continue
        entries.append((pid, parts[1].strip()))
    return entries


def pid_is_running(pid: int) -> bool:
    """Return whether a non-self positive PID exists without signaling it."""
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def match_process_hold(
    source: ProcessHoldSource,
    *,
    args_table: Sequence[tuple[int, str]] | None = None,
    comm_table: Sequence[tuple[int, str]] | None = None,
    pid_checker: Callable[[int], bool] = pid_is_running,
) -> tuple[bool, str | None]:
    """Evaluate a single configured process watch rule."""
    if not source.enabled:
        return False, None
    pattern = source.pattern.strip()
    if not pattern:
        return False, None
    if source.match == EXTERNAL_HOLD_MATCH_PID:
        try:
            pid = int(pattern)
        except ValueError:
            return False, f"process hold pid {pattern!r}: invalid pid"
        if pid <= 0:
            return False, f"process hold pid {pattern!r}: pid must be positive"
        try:
            return bool(pid_checker(pid)), None
        except Exception as exc:
            return False, f"process hold pid {pid}: {exc}"
    if source.match == EXTERNAL_HOLD_MATCH_NAME:
        return any(os.path.basename(comm) == pattern for _, comm in (comm_table or ())), None
    if source.match == EXTERNAL_HOLD_MATCH_COMMAND:
        return any(pattern in args for _, args in (args_table or ())), None
    if source.match == EXTERNAL_HOLD_MATCH_REGEX:
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            return False, f"process hold regex {pattern!r}: {exc}"
        return any(compiled.search(args) is not None for _, args in (args_table or ())), None
    return False, f"process hold {pattern!r}: unsupported match mode {source.match!r}"


@dataclass(frozen=True)
class ExternalHoldEvaluation:
    active: bool = False
    reasons: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


class ExternalHoldMonitor:
    """Evaluate user-configured external process and file holds safely."""

    def __init__(
        self,
        *,
        process_table_reader: Callable[[str], Sequence[tuple[int, str]]] = read_process_table,
        pid_checker: Callable[[int], bool] = pid_is_running,
        time_fn: Callable[[], float] = time.time,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.process_table_reader = process_table_reader
        self.pid_checker = pid_checker
        self.time_fn = time_fn
        self.monotonic_fn = monotonic_fn
        self._process_cache_key: tuple[tuple[ProcessHoldSource, ...], float] | None = None
        self._process_next_poll_monotonic = 0.0
        self._cached_process_reasons: tuple[str, ...] = ()
        self._cached_process_errors: tuple[str, ...] = ()

    def reset_process_cache(self) -> None:
        self._process_cache_key = None
        self._process_next_poll_monotonic = 0.0
        self._cached_process_reasons = ()
        self._cached_process_errors = ()

    def evaluate(self, settings: ExternalHoldSettings | None) -> ExternalHoldEvaluation:
        if settings is None or not settings.has_enabled_sources:
            self.reset_process_cache()
            return ExternalHoldEvaluation()

        reasons: list[str] = []
        errors: list[str] = []

        enabled_processes = settings.enabled_processes
        if enabled_processes:
            proc_reasons, proc_errors = self._evaluate_processes(
                enabled_processes,
                settings.poll_interval_seconds,
            )
            reasons.extend(proc_reasons)
            errors.extend(proc_errors)
        else:
            self.reset_process_cache()

        enabled_files = settings.enabled_files
        if enabled_files:
            now_epoch = self.time_fn()
            for source in enabled_files:
                try:
                    held, error = evaluate_file_hold(source, now_epoch=now_epoch)
                except Exception as exc:
                    held, error = False, f"file hold {source.path}: {exc}"
                if error:
                    errors.append(error)
                elif held:
                    reasons.append(f"file:{source.path}")

        return ExternalHoldEvaluation(
            active=bool(reasons),
            reasons=tuple(reasons),
            errors=tuple(errors),
        )

    def _evaluate_processes(
        self,
        sources: tuple[ProcessHoldSource, ...],
        poll_interval_seconds: float,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        cache_key = (sources, poll_interval_seconds)
        now_mono = self.monotonic_fn()
        if (
            self._process_cache_key == cache_key
            and now_mono < self._process_next_poll_monotonic
        ):
            return self._cached_process_reasons, self._cached_process_errors

        need_args = any(
            source.match in {EXTERNAL_HOLD_MATCH_COMMAND, EXTERNAL_HOLD_MATCH_REGEX}
            for source in sources
        )
        need_comm = any(
            source.match == EXTERNAL_HOLD_MATCH_NAME
            for source in sources
        )

        args_table: Sequence[tuple[int, str]] | None = None
        comm_table: Sequence[tuple[int, str]] | None = None
        args_error: str | None = None
        comm_error: str | None = None

        if need_args:
            try:
                args_table = self.process_table_reader("args")
            except Exception as exc:
                args_error = f"process hold table (args): {exc}"

        if need_comm:
            try:
                comm_table = self.process_table_reader("comm")
            except Exception as exc:
                comm_error = f"process hold table (comm): {exc}"

        reasons: list[str] = []
        errors: list[str] = []
        if args_error:
            errors.append(args_error)
        if comm_error:
            errors.append(comm_error)

        for source in sources:
            if (
                source.match in {EXTERNAL_HOLD_MATCH_COMMAND, EXTERNAL_HOLD_MATCH_REGEX}
                and args_error
            ):
                continue
            if source.match == EXTERNAL_HOLD_MATCH_NAME and comm_error:
                continue
            try:
                held, error = match_process_hold(
                    source,
                    args_table=args_table,
                    comm_table=comm_table,
                    pid_checker=self.pid_checker,
                )
            except Exception as exc:
                held, error = False, f"process hold {source.pattern!r}: {exc}"
            if error:
                errors.append(error)
            elif held:
                reasons.append(f"process:{source.match}:{source.pattern}")

        self._process_cache_key = cache_key
        self._process_next_poll_monotonic = now_mono + max(1.0, float(poll_interval_seconds))
        self._cached_process_reasons = tuple(reasons)
        self._cached_process_errors = tuple(errors)
        return self._cached_process_reasons, self._cached_process_errors


class KeepAwakeController:
    def __init__(
        self,
        *,
        enabled: bool = True,
        grace_seconds: float = AWAKE_GRACE_SECONDS,
        command: Sequence[str] = CAFFEINATE_COMMAND,
        process_factory: Callable[..., object] | None = None,
        watch_current_process: bool = True,
    ) -> None:
        self.enabled = enabled
        self.grace_seconds = grace_seconds
        self.command = tuple(command)
        self.process_factory = process_factory or subprocess.Popen
        self.watch_current_process = watch_current_process
        self.process = None
        self.last_mode: AgentMode | None = None
        self.last_active_hold = False
        self.holding_requested = False
        self.grace_until_monotonic: float | None = None
        self.last_error: str | None = None

    def set_enabled(self, enabled: bool) -> None:
        if self.enabled == enabled:
            return
        self.enabled = enabled
        if not enabled:
            self.release()
            self.holding_requested = False
            self.last_active_hold = False
            self.grace_until_monotonic = None

    def update(
        self,
        mode: AgentMode,
        *,
        now: float | None = None,
        statuses: Iterable[AgentStatus] | None = None,
        external_hold_active: bool = False,
        now_utc: datetime | None = None,
        stale_after_seconds: float | None = None,
    ) -> bool:
        current = time.monotonic() if now is None else now
        should_hold = self.should_hold_for_mode(
            mode,
            current,
            statuses=statuses,
            external_hold_active=external_hold_active,
            now_utc=now_utc,
            stale_after_seconds=stale_after_seconds,
        )
        return self.update_requested(should_hold, mode=mode)

    def update_requested(self, should_hold: bool, *, mode: AgentMode | None = None) -> bool:
        self.holding_requested = should_hold
        if mode is not None:
            self.last_mode = mode

        if not self.enabled or not should_hold:
            self.release()
            return False

        self.ensure_awake()
        return self.process_running()

    def should_hold_for_mode(
        self,
        mode: AgentMode,
        now: float,
        *,
        statuses: Iterable[AgentStatus] | None = None,
        external_hold_active: bool = False,
        now_utc: datetime | None = None,
        stale_after_seconds: float | None = None,
    ) -> bool:
        active_hold = session_hold_active(
            mode,
            statuses,
            now=now_utc,
            stale_after_seconds=stale_after_seconds,
        ) or bool(external_hold_active)
        requested, self.grace_until_monotonic = evaluate_awake_request(
            mode,
            now=now,
            grace_seconds=self.grace_seconds,
            last_mode=self.last_mode,
            last_active_hold=self.last_active_hold,
            grace_until_monotonic=self.grace_until_monotonic,
            active_hold=active_hold,
        )
        self.last_active_hold = active_hold
        return requested

    def ensure_awake(self) -> None:
        if self.process_running():
            return

        try:
            self.process = self.process_factory(
                self.caffeinate_command(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.last_error = None
        except Exception as exc:
            self.process = None
            self.last_error = str(exc)

    def release(self) -> None:
        process = self.process
        self.process = None
        if process is None:
            return

        try:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=1)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    def process_running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def caffeinate_command(self) -> list[str]:
        command = list(self.command)
        if self.watch_current_process:
            command.extend(["-w", str(os.getpid())])
        return command

    def detail(self, *, now: float | None = None) -> str:
        if not self.enabled:
            return "Keep awake disabled"
        if self.last_error:
            return f"Keep awake error: {self.last_error}"
        current = time.monotonic() if now is None else now
        if self.grace_until_monotonic is not None and current < self.grace_until_monotonic:
            remaining = int(self.grace_until_monotonic - current)
            return f"Keep awake grace: {format_duration(remaining)}"
        if self.process_running():
            return "Keep awake active"
        return "Keep awake standby"


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    minutes, rest = divmod(seconds, 60)
    if minutes:
        return f"{minutes}m{rest:02d}s"
    return f"{rest}s"
