from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable

from .models import (
    MODE_PRIORITY,
    AgentMode,
    AgentStatus,
    AggregateStatus,
    HookEvent,
    parse_datetime,
    provider_label,
)
from .junie_index import junie_session_info, junie_session_project_dir
from .origin import origin_label_from_payload
from .providers import detect_log_path, parse_log_line
from .settings import AgentMonitorSettings, load_settings
from .text_utils import read_recent_lines, truncate_text


CODEX_TRANSCRIPT_PROVIDER = "codex-transcripts"
CLAUDE_TRANSCRIPT_PROVIDER = "claude-transcripts"
CODEX_TRANSCRIPT_MAX_FILES = 12
CODEX_TRANSCRIPT_MAX_LINES = 500
CODEX_TRANSCRIPT_MAX_HEADER_BYTES = 8 * 1024 * 1024
CODEX_MEMORY_PROMPT_PREFIXES = {
    "memories": (
        "## Memory Writing Agent: Phase 2 (Consolidation)\n\n"
        "You are a Memory Writing Agent."
    ),
    "memories_v2": (
        "Consolidate the supplied rollout summaries into `memory_summary.md` so another\n"
        "agent understands the user, finds relevant prior work, and continues correctly."
    ),
}
CLAUDE_TRANSCRIPT_MAX_FILES = 24
CLAUDE_TRANSCRIPT_MAX_LINES = 500
TRANSCRIPT_FILE_LIST_CACHE_SECONDS = 5.0
CLAUDE_TRANSCRIPT_MTIME_HEARTBEAT_SKEW_SECONDS = 30.0
CODEX_SESSION_INDEX_MAX_LINES = 5000
COMPLETED_VISIBLE_SECONDS = 20 * 60.0
IDLE_VISIBLE_SECONDS = 0.0
POST_TOOL_WORKING_VISIBLE_SECONDS = 2 * 60.0


@dataclass(frozen=True)
class SourceSpec:
    provider: str
    path: Path


@dataclass
class StatusMetadata:
    cwd: str | None = None
    title: str | None = None
    origin: str | None = None


@dataclass(frozen=True)
class CachedTranscriptRecords:
    mtime: float
    size: int
    records: tuple[HookEvent, ...]


@dataclass(frozen=True)
class CachedTranscriptFileList:
    expires_at: float
    paths: tuple[Path, ...]


@dataclass(frozen=True)
class CachedCodexSessionIndex:
    path: Path
    mtime: float
    size: int
    titles: dict[str, str]


_codex_session_index_cache: CachedCodexSessionIndex | None = None
_codex_session_index_lock = threading.RLock()


@dataclass(frozen=True)
class MonitorSnapshot:
    aggregate: AggregateStatus
    statuses: tuple[AgentStatus, ...]
    stale_statuses: tuple[AgentStatus, ...]
    sources: tuple[SourceSpec, ...]
    collected_at: datetime

    def to_dict(self) -> dict:
        return {
            "collected_at": self.collected_at.isoformat(),
            "sources": [
                {"provider": source.provider, "path": str(source.path)}
                for source in self.sources
            ],
            "aggregate": self.aggregate.to_dict(self.collected_at),
            "statuses": [
                status.to_dict(self.collected_at) for status in self.statuses
            ],
            "stale_statuses": [
                status.to_dict(self.collected_at) for status in self.stale_statuses
            ],
        }


class AgentMonitor:
    def __init__(
        self,
        sources: Iterable[SourceSpec] | None = None,
        stale_after_seconds: float = 3600.0,
        tool_running_timeout_seconds: float = 0.0,
        completed_visible_seconds: float = COMPLETED_VISIBLE_SECONDS,
        idle_visible_seconds: float = IDLE_VISIBLE_SECONDS,
        post_tool_working_visible_seconds: float = POST_TOOL_WORKING_VISIBLE_SECONDS,
        max_lines_per_source: int = 5000,
    ) -> None:
        self.sources = tuple(sources) if sources is not None else default_sources()
        self.stale_after_seconds = stale_after_seconds
        self.tool_running_timeout_seconds = tool_running_timeout_seconds
        self.completed_visible_seconds = completed_visible_seconds
        self.idle_visible_seconds = idle_visible_seconds
        self.post_tool_working_visible_seconds = post_tool_working_visible_seconds
        self.max_lines_per_source = max_lines_per_source
        self._log_records_cache: dict[tuple[str, str, int], CachedTranscriptRecords] = {}
        self._transcript_records_cache: dict[tuple[str, str], CachedTranscriptRecords] = {}
        self._transcript_file_list_cache: dict[tuple[str, int], CachedTranscriptFileList] = {}
        self._latest_status_signature: tuple[Any, ...] | None = None
        self._latest_statuses_by_key: dict[str, AgentStatus] | None = None
        self._suppressed_codex_sessions: set[str] = set()

    @classmethod
    def from_default_sources(
        cls,
        stale_after_seconds: float = 3600.0,
        tool_running_timeout_seconds: float = 0.0,
        completed_visible_seconds: float = COMPLETED_VISIBLE_SECONDS,
        idle_visible_seconds: float = IDLE_VISIBLE_SECONDS,
        post_tool_working_visible_seconds: float = POST_TOOL_WORKING_VISIBLE_SECONDS,
        max_lines_per_source: int = 5000,
    ) -> "AgentMonitor":
        return cls(
            stale_after_seconds=stale_after_seconds,
            tool_running_timeout_seconds=tool_running_timeout_seconds,
            completed_visible_seconds=completed_visible_seconds,
            idle_visible_seconds=idle_visible_seconds,
            post_tool_working_visible_seconds=post_tool_working_visible_seconds,
            max_lines_per_source=max_lines_per_source,
        )

    def snapshot(self, include_stale: bool = False) -> MonitorSnapshot:
        now = datetime.now(timezone.utc)
        statuses_by_key = self._latest_statuses()

        fresh: list[AgentStatus] = []
        stale: list[AgentStatus] = []
        for status in statuses_by_key.values():
            effective = status_for_snapshot(
                status,
                now,
                post_tool_working_visible_seconds=self.post_tool_working_visible_seconds,
            )
            is_stale = self.is_stale_status(effective, now)
            current = _replace_stale(effective, is_stale)
            if is_stale:
                stale.append(current)
            else:
                fresh.append(current)

        if any(status_counts_active(status) for status in fresh):
            inactive = [status for status in fresh if not status_counts_active(status)]
            fresh = [status for status in fresh if status_counts_active(status)]
            stale.extend(_replace_stale(status, True) for status in inactive)

        fresh.sort(key=lambda status: (status.priority, -status.updated_at.timestamp()))
        stale.sort(key=lambda status: (status.priority, -status.updated_at.timestamp()))

        visible = tuple(fresh)
        stale_visible = tuple(stale if include_stale else stale)
        aggregate = aggregate_status(visible, stale_visible)

        return MonitorSnapshot(
            aggregate=aggregate,
            statuses=visible,
            stale_statuses=stale_visible,
            sources=self.sources,
            collected_at=now,
        )

    def _latest_statuses(self) -> dict[str, AgentStatus]:
        signature = self._input_signature()
        if (
            self._latest_status_signature == signature
            and self._latest_statuses_by_key is not None
        ):
            return dict(self._latest_statuses_by_key)

        statuses_by_key: dict[str, AgentStatus] = {}
        metadata_by_session: dict[str, StatusMetadata] = {}
        metadata_by_status: dict[str, StatusMetadata] = {}
        pending_permissions_by_key: dict[str, set[str]] = {}

        records = sorted(
            self._iter_records(),
            key=lambda record: record.logged_at,
        )
        self._suppressed_codex_sessions = {
            record.session_id
            for record in records
            if record.session_id and is_codex_internal_session(record)
        }

        for record in records:
            if record.provider == "codex" and record.session_id in self._suppressed_codex_sessions:
                continue
            metadata = metadata_for_record(
                record,
                metadata_by_session,
                metadata_by_status,
            )
            status = status_from_event(record, metadata)
            if status is not None:
                track_pending_permissions(record, pending_permissions_by_key)
                previous = statuses_by_key.get(status.agent_id)
                if should_ignore_status_transition(
                    previous,
                    status,
                    pending_permissions_by_key.get(status.agent_id, set()),
                    record=record,
                ):
                    continue
                statuses_by_key[status.agent_id] = status

        self._latest_status_signature = signature
        self._latest_statuses_by_key = dict(statuses_by_key)
        return statuses_by_key

    def _input_signature(self) -> tuple[Any, ...]:
        parts: list[Any] = []
        for source in self.sources:
            if source.provider == CODEX_TRANSCRIPT_PROVIDER:
                parts.append(
                    (
                        source.provider,
                        str(source.path),
                        self._transcript_source_signature(
                            source.path,
                            limit=CODEX_TRANSCRIPT_MAX_FILES,
                        ),
                    )
                )
                continue
            if source.provider == CLAUDE_TRANSCRIPT_PROVIDER:
                parts.append(
                    (
                        source.provider,
                        str(source.path),
                        self._transcript_source_signature(
                            source.path,
                            limit=CLAUDE_TRANSCRIPT_MAX_FILES,
                        ),
                    )
                )
                continue

            parts.append((source.provider, str(source.path), file_signature(source.path)))
        return tuple(parts)

    def _transcript_source_signature(
        self,
        root: Path,
        *,
        limit: int,
    ) -> tuple[tuple[str, tuple[float, int] | None], ...]:
        return tuple(
            (str(path), file_signature(path))
            for path in self._recent_transcript_files(root, limit=limit)
        )

    def _iter_records(self) -> Iterable[HookEvent]:
        for source in self.sources:
            if not source.path.exists():
                continue
            if source.provider == CODEX_TRANSCRIPT_PROVIDER:
                yield from self._iter_codex_transcript_records(source.path)
                continue
            if source.provider == CLAUDE_TRANSCRIPT_PROVIDER:
                yield from self._iter_claude_transcript_records(source.path)
                continue
            yield from self._cached_log_records(source)

    def _cached_log_records(self, source: SourceSpec) -> tuple[HookEvent, ...]:
        try:
            stat = source.path.stat()
        except OSError:
            return ()

        key = (source.provider, str(source.path), self.max_lines_per_source)
        cached = self._log_records_cache.get(key)
        if cached is not None and cached.mtime == stat.st_mtime and cached.size == stat.st_size:
            return cached.records

        records: list[HookEvent] = []
        for line in read_recent_lines(source.path, self.max_lines_per_source):
            record = parse_log_line(source.provider, line)
            if record is not None:
                records.append(record)

        cached_records = tuple(records)
        self._log_records_cache[key] = CachedTranscriptRecords(
            mtime=stat.st_mtime,
            size=stat.st_size,
            records=cached_records,
        )
        return cached_records

    def _iter_codex_transcript_records(self, root: Path) -> Iterable[HookEvent]:
        for path in self._recent_transcript_files(root, limit=CODEX_TRANSCRIPT_MAX_FILES):
            yield from self._cached_transcript_records(
                CODEX_TRANSCRIPT_PROVIDER,
                path,
                iter_codex_transcript_file,
            )

    def _iter_claude_transcript_records(self, root: Path) -> Iterable[HookEvent]:
        for path in self._recent_transcript_files(root, limit=CLAUDE_TRANSCRIPT_MAX_FILES):
            yield from self._cached_transcript_records(
                CLAUDE_TRANSCRIPT_PROVIDER,
                path,
                iter_claude_transcript_file,
            )

    def _recent_transcript_files(self, root: Path, *, limit: int) -> tuple[Path, ...]:
        key = (str(root), limit)
        now = time.monotonic()
        cached = self._transcript_file_list_cache.get(key)
        if cached is not None and now < cached.expires_at:
            return cached.paths

        paths = tuple(recent_transcript_files(root, limit=limit))
        self._transcript_file_list_cache[key] = CachedTranscriptFileList(
            expires_at=now + TRANSCRIPT_FILE_LIST_CACHE_SECONDS,
            paths=paths,
        )
        return paths

    def _cached_transcript_records(
        self,
        provider: str,
        path: Path,
        parser: Callable[[Path], Iterable[HookEvent]],
    ) -> tuple[HookEvent, ...]:
        try:
            stat = path.stat()
        except OSError:
            return ()

        key = (provider, str(path))
        cached = self._transcript_records_cache.get(key)
        if cached is not None and cached.mtime == stat.st_mtime and cached.size == stat.st_size:
            return cached.records

        records = tuple(parser(path))
        self._transcript_records_cache[key] = CachedTranscriptRecords(
            mtime=stat.st_mtime,
            size=stat.st_size,
            records=records,
        )
        return records

    def is_stale_status(self, status: AgentStatus, now: datetime) -> bool:
        age = status.age_seconds(now)
        if status.mode == AgentMode.COMPLETED and self.completed_visible_seconds >= 0:
            return age > self.completed_visible_seconds
        if status.mode == AgentMode.IDLE_READY and self.idle_visible_seconds >= 0:
            return age > self.idle_visible_seconds
        return (
            age > self.stale_after_seconds
            or self.is_expired_tool_running(status, now)
        )

    def is_expired_tool_running(self, status: AgentStatus, now: datetime) -> bool:
        return (
            status.mode == AgentMode.TOOL_RUNNING
            and self.tool_running_timeout_seconds > 0
            and status.age_seconds(now) > self.tool_running_timeout_seconds
        )


class LiveAgentMonitor:
    def __init__(
        self,
        *,
        sources: Iterable[SourceSpec] = (),
        recovery_sources: Iterable[SourceSpec] = (),
        stale_after_seconds: float = 3600.0,
        tool_running_timeout_seconds: float = 0.0,
        completed_visible_seconds: float = COMPLETED_VISIBLE_SECONDS,
        idle_visible_seconds: float = IDLE_VISIBLE_SECONDS,
        post_tool_working_visible_seconds: float = POST_TOOL_WORKING_VISIBLE_SECONDS,
        latest_state_path: Path | None = None,
    ) -> None:
        self.sources = tuple(sources)
        self.recovery_sources = tuple(recovery_sources)
        self.stale_after_seconds = stale_after_seconds
        self.tool_running_timeout_seconds = tool_running_timeout_seconds
        self.completed_visible_seconds = completed_visible_seconds
        self.idle_visible_seconds = idle_visible_seconds
        self.post_tool_working_visible_seconds = post_tool_working_visible_seconds
        self.latest_state_path = latest_state_path
        self.lock = threading.RLock()
        self.statuses_by_key: dict[str, AgentStatus] = {}
        self.metadata_by_session: dict[str, StatusMetadata] = {}
        self.metadata_by_status: dict[str, StatusMetadata] = {}
        self.pending_permissions_by_key: dict[str, set[str]] = {}
        self._suppressed_codex_sessions: set[str] = set()
        self.load_latest_state()
        self.reconcile_recovery_sources()

    def ingest_record(self, record: HookEvent) -> None:
        with self.lock:
            if record.provider == "codex" and record.session_id:
                if record.session_id in self._suppressed_codex_sessions:
                    return
                if is_codex_internal_session(record):
                    self._suppressed_codex_sessions.add(record.session_id)
                    if self._discard_suppressed_statuses():
                        self.write_latest_state()
                    return
            metadata = metadata_for_record(
                record,
                self.metadata_by_session,
                self.metadata_by_status,
            )
            status = status_from_event(record, metadata)
            if status is None:
                return

            track_pending_permissions(record, self.pending_permissions_by_key)
            previous = self.statuses_by_key.get(status.agent_id)
            if should_ignore_status_transition(
                previous,
                status,
                self.pending_permissions_by_key.get(status.agent_id, set()),
                record=record,
            ):
                return
            self.statuses_by_key[status.agent_id] = status
            self.write_latest_state()

    def snapshot(self, include_stale: bool = False) -> MonitorSnapshot:
        now = datetime.now(timezone.utc)
        with self.lock:
            statuses = tuple(self.statuses_by_key.values())
        return snapshot_from_statuses(
            statuses,
            sources=self.sources,
            collected_at=now,
            stale_after_seconds=self.stale_after_seconds,
            tool_running_timeout_seconds=self.tool_running_timeout_seconds,
            completed_visible_seconds=self.completed_visible_seconds,
            idle_visible_seconds=self.idle_visible_seconds,
            post_tool_working_visible_seconds=self.post_tool_working_visible_seconds,
            include_stale=include_stale,
        )

    def load_latest_state(self) -> None:
        if self.latest_state_path is None or not self.latest_state_path.exists():
            return
        try:
            data = json.loads(self.latest_state_path.read_text())
        except Exception:
            return
        statuses = data.get("statuses") if isinstance(data, dict) else None
        if not isinstance(statuses, list):
            return
        loaded: dict[str, AgentStatus] = {}
        for status_data in statuses:
            status = agent_status_from_dict(status_data)
            if status is not None:
                loaded[status.agent_id] = status
        self.statuses_by_key.update(loaded)

    def reconcile_recovery_sources(self) -> None:
        """Merge events missed while the live event socket was unavailable."""
        if not self.recovery_sources:
            return

        recovery_monitor = AgentMonitor(
            sources=self.recovery_sources,
            stale_after_seconds=self.stale_after_seconds,
            tool_running_timeout_seconds=self.tool_running_timeout_seconds,
            completed_visible_seconds=self.completed_visible_seconds,
            idle_visible_seconds=self.idle_visible_seconds,
            post_tool_working_visible_seconds=self.post_tool_working_visible_seconds,
        )
        recovered_statuses = recovery_monitor._latest_statuses()
        self._suppressed_codex_sessions.update(recovery_monitor._suppressed_codex_sessions)
        changed = self._discard_suppressed_statuses()
        for agent_id, recovered in recovered_statuses.items():
            previous = self.statuses_by_key.get(agent_id)
            if previous is not None and recovered.updated_at < previous.updated_at:
                continue
            if recovered != previous:
                self.statuses_by_key[agent_id] = recovered
                changed = True

        if changed:
            self.write_latest_state()

    def _discard_suppressed_statuses(self) -> bool:
        suppressed_keys = [
            key
            for key, status in self.statuses_by_key.items()
            if status.provider == "codex" and status.session_id in self._suppressed_codex_sessions
        ]
        for key in suppressed_keys:
            self.statuses_by_key.pop(key)
            self.pending_permissions_by_key.pop(key, None)
        return bool(suppressed_keys)

    def write_latest_state(self) -> None:
        if self.latest_state_path is None:
            return
        now = datetime.now(timezone.utc)
        payload = {
            "updated_at": now.isoformat(),
            "statuses": [
                status.to_dict(now) for status in self.statuses_by_key.values()
            ],
        }
        try:
            self.latest_state_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.latest_state_path.with_suffix(".json.tmp")
            temp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            temp_path.replace(self.latest_state_path)
        except OSError:
            pass


def default_sources(settings: AgentMonitorSettings | None = None) -> tuple[SourceSpec, ...]:
    active_settings = load_settings() if settings is None else settings
    sources = [
        SourceSpec("codex", detect_log_path("codex")),
    ]
    if active_settings.codex_transcripts_enabled:
        sources.append(SourceSpec(CODEX_TRANSCRIPT_PROVIDER, Path.home() / ".codex" / "sessions"))
    sources.append(SourceSpec("claude", detect_log_path("claude")))
    if active_settings.claude_transcripts_enabled:
        sources.append(SourceSpec(CLAUDE_TRANSCRIPT_PROVIDER, Path.home() / ".claude" / "projects"))
    sources.append(SourceSpec("grok", detect_log_path("grok")))
    sources.append(SourceSpec("junie", detect_log_path("junie")))
    sources.append(SourceSpec("antigravity", detect_log_path("antigravity")))
    return unique_sources(sources)


def unique_sources(sources: Iterable[SourceSpec]) -> tuple[SourceSpec, ...]:
    seen: set[tuple[str, str]] = set()
    result: list[SourceSpec] = []
    for source in sources:
        key = (source.provider, str(source.path.expanduser()))
        if key in seen:
            continue
        seen.add(key)
        result.append(SourceSpec(source.provider, source.path.expanduser()))
    return tuple(result)


def iter_codex_transcript_records(root: Path) -> Iterable[HookEvent]:
    for path in recent_transcript_files(root):
        yield from iter_codex_transcript_file(path)


def recent_transcript_files(
    root: Path,
    *,
    limit: int = CODEX_TRANSCRIPT_MAX_FILES,
) -> list[Path]:
    try:
        files = [path for path in root.rglob("*.jsonl") if path.is_file()]
    except OSError:
        return []

    files.sort(key=lambda path: safe_mtime(path), reverse=True)
    return files[:limit]


def safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def file_signature(path: Path) -> tuple[float, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime, stat.st_size)


def iter_codex_transcript_file(path: Path) -> Iterable[HookEvent]:
    session_id = codex_session_id_from_path(path)
    if session_id is None:
        return

    cwd = None
    turn_id = None
    for line in read_recent_lines(path, CODEX_TRANSCRIPT_MAX_LINES):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue

        timestamp = parse_transcript_timestamp(row)
        row_type = row.get("type")
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue

        if row_type == "turn_context":
            cwd = _string_or_none(payload.get("cwd")) or cwd
            turn_id = _string_or_none(payload.get("turn_id")) or turn_id
            continue

        event = codex_transcript_event(
            payload,
            session_id=session_id,
            turn_id=turn_id,
            cwd=cwd,
            timestamp=timestamp,
            path=path,
        )
        if event is not None:
            yield event


def codex_session_id_from_path(path: Path) -> str | None:
    match = re.search(
        r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
        path.name,
        flags=re.IGNORECASE,
    )
    return match.group(1) if match else None


def parse_transcript_timestamp(row: dict[str, Any]) -> datetime:
    from .models import parse_datetime

    return parse_datetime(row.get("timestamp"))


def codex_transcript_event(
    payload: dict[str, Any],
    *,
    session_id: str,
    turn_id: str | None,
    cwd: str | None,
    timestamp: datetime,
    path: Path,
) -> HookEvent | None:
    payload_type = payload.get("type")

    if payload_type == "message":
        role = payload.get("role")
        if role == "user":
            prompt = message_text_from_content(payload.get("content"))
            return HookEvent(
                provider="codex",
                logged_at=timestamp,
                event_name="UserPromptSubmit",
                raw={
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "cwd": cwd,
                    "prompt": prompt,
                    "transcript_path": str(path),
                    "source": CODEX_TRANSCRIPT_PROVIDER,
                },
                session_id=session_id,
                turn_id=turn_id,
                cwd=cwd,
                message=prompt,
            )
        if role == "assistant":
            message = message_text_from_content(payload.get("content"))
            return HookEvent(
                provider="codex",
                logged_at=timestamp,
                event_name="Stop",
                raw={
                    "hook_event_name": "Stop",
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "cwd": cwd,
                    "last_assistant_message": message,
                    "transcript_path": str(path),
                    "source": CODEX_TRANSCRIPT_PROVIDER,
                },
                session_id=session_id,
                turn_id=turn_id,
                cwd=cwd,
                message=message,
            )

    if payload_type == "function_call":
        tool_name = _string_or_none(payload.get("name"))
        return HookEvent(
            provider="codex",
            logged_at=timestamp,
            event_name="PreToolUse",
            raw={
                "hook_event_name": "PreToolUse",
                "session_id": session_id,
                "turn_id": turn_id,
                "cwd": cwd,
                "tool_name": tool_name,
                "tool_input": payload.get("arguments"),
                "tool_use_id": payload.get("call_id"),
                "transcript_path": str(path),
                "source": CODEX_TRANSCRIPT_PROVIDER,
            },
            session_id=session_id,
            turn_id=turn_id,
            cwd=cwd,
            tool_name=tool_name,
        )

    if payload_type == "function_call_output":
        return HookEvent(
            provider="codex",
            logged_at=timestamp,
            event_name="PostToolUse",
            raw={
                "hook_event_name": "PostToolUse",
                "session_id": session_id,
                "turn_id": turn_id,
                "cwd": cwd,
                "tool_response": payload.get("output"),
                "tool_use_id": payload.get("call_id"),
                "transcript_path": str(path),
                "source": CODEX_TRANSCRIPT_PROVIDER,
            },
            session_id=session_id,
            turn_id=turn_id,
            cwd=cwd,
        )

    if payload_type == "task_complete":
        message = _string_or_none(payload.get("last_agent_message")) or ""
        return HookEvent(
            provider="codex",
            logged_at=timestamp,
            event_name="Stop",
            raw={
                "hook_event_name": "Stop",
                "session_id": session_id,
                "turn_id": turn_id,
                "cwd": cwd,
                "last_assistant_message": message,
                "transcript_path": str(path),
                "source": CODEX_TRANSCRIPT_PROVIDER,
            },
            session_id=session_id,
            turn_id=turn_id,
            cwd=cwd,
            message=message,
        )

    return None


def iter_claude_transcript_records(root: Path) -> Iterable[HookEvent]:
    for path in recent_transcript_files(root, limit=CLAUDE_TRANSCRIPT_MAX_FILES):
        yield from iter_claude_transcript_file(path)


def iter_claude_transcript_file(path: Path) -> Iterable[HookEvent]:
    session_id = claude_session_id_from_path(path)
    if session_id is None:
        return

    last_event_at = None
    last_event_name = None
    last_cwd = None
    emitted_event = False
    for line in read_recent_lines(path, CLAUDE_TRANSCRIPT_MAX_LINES):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue

        last_cwd = _string_or_none(row.get("cwd")) or last_cwd
        event = claude_transcript_event(
            row,
            session_id=session_id,
            timestamp=parse_transcript_timestamp(row),
            path=path,
        )
        if event is not None:
            emitted_event = True
            last_event_at = event.logged_at
            last_event_name = event.event_name
            last_cwd = event.cwd or last_cwd
            yield event

    if not emitted_event or last_event_at is None:
        return
    if not claude_mtime_can_extend_event(last_event_name):
        return

    mtime = datetime.fromtimestamp(safe_mtime(path), timezone.utc)
    if (mtime - last_event_at).total_seconds() <= CLAUDE_TRANSCRIPT_MTIME_HEARTBEAT_SKEW_SECONDS:
        return

    yield HookEvent(
        provider="claude",
        logged_at=mtime,
        event_name="Notification",
        raw={
            "hook_event_name": "Notification",
            "session_id": session_id,
            "cwd": last_cwd,
            "notification_type": "transcript_mtime",
            "message": "Claude transcript file changed after the last embedded event.",
            "transcript_path": str(path),
            "source": CLAUDE_TRANSCRIPT_PROVIDER,
        },
        session_id=session_id,
        cwd=last_cwd,
        message="Claude transcript file changed after the last embedded event.",
    )


def claude_mtime_can_extend_event(event_name: str | None) -> bool:
    return event_name in {
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "SubagentStart",
    }


def claude_session_id_from_path(path: Path) -> str | None:
    match = re.search(
        r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
        path.name,
        flags=re.IGNORECASE,
    )
    return match.group(1) if match else None


def claude_transcript_event(
    row: dict[str, Any],
    *,
    session_id: str,
    timestamp: datetime,
    path: Path,
) -> HookEvent | None:
    row_type = row.get("type")
    cwd = _string_or_none(row.get("cwd"))

    if row_type == "user":
        if row.get("isMeta") is True or row.get("isCompactSummary") is True:
            return None

        message = row.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if claude_content_has_tool_result(content) or row.get("toolUseResult") is not None:
            failed = claude_tool_result_failed(content, row.get("toolUseResult"))
            event_name = "PostToolUseFailure" if failed else "PostToolUse"
            return HookEvent(
                provider="claude",
                logged_at=timestamp,
                event_name=event_name,
                raw={
                    "hook_event_name": event_name,
                    "session_id": session_id,
                    "cwd": cwd,
                    "tool_response": row.get("toolUseResult") or content,
                    "tool_use_id": row.get("sourceToolAssistantUUID"),
                    "transcript_path": str(path),
                    "source": CLAUDE_TRANSCRIPT_PROVIDER,
                },
                session_id=session_id,
                cwd=cwd,
            )

        prompt = message_text_from_content(content)
        if not prompt:
            return None
        if prompt.strip().startswith("<task-notification>"):
            return None
        return HookEvent(
            provider="claude",
            logged_at=timestamp,
            event_name="UserPromptSubmit",
            raw={
                "hook_event_name": "UserPromptSubmit",
                "session_id": session_id,
                "cwd": cwd,
                "prompt": prompt,
                "transcript_path": str(path),
                "source": CLAUDE_TRANSCRIPT_PROVIDER,
            },
            session_id=session_id,
            cwd=cwd,
            message=prompt,
        )

    if row_type == "assistant":
        message = row.get("message")
        if not isinstance(message, dict):
            return None

        content = message.get("content")
        tool_use = first_claude_tool_use(content)
        if tool_use is not None:
            tool_name = _string_or_none(tool_use.get("name"))
            return HookEvent(
                provider="claude",
                logged_at=timestamp,
                event_name="PreToolUse",
                raw={
                    "hook_event_name": "PreToolUse",
                    "session_id": session_id,
                    "cwd": cwd,
                    "tool_name": tool_name,
                    "tool_input": tool_use.get("input"),
                    "tool_use_id": tool_use.get("id"),
                    "transcript_path": str(path),
                    "source": CLAUDE_TRANSCRIPT_PROVIDER,
                },
                session_id=session_id,
                cwd=cwd,
                tool_name=tool_name,
            )

        if message.get("stop_reason") == "end_turn":
            text = message_text_from_content(content)
            return HookEvent(
                provider="claude",
                logged_at=timestamp,
                event_name="Stop",
                raw={
                    "hook_event_name": "Stop",
                    "session_id": session_id,
                    "cwd": cwd,
                    "last_assistant_message": text,
                    "transcript_path": str(path),
                    "source": CLAUDE_TRANSCRIPT_PROVIDER,
                },
                session_id=session_id,
                cwd=cwd,
                message=text,
            )

    return None


def claude_content_has_tool_result(content: object) -> bool:
    if not isinstance(content, list):
        return False
    return any(
        isinstance(item, dict) and item.get("type") == "tool_result"
        for item in content
    )


def claude_tool_result_failed(content: object, tool_use_result: object) -> bool:
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "tool_result":
                if item.get("is_error") is True:
                    return True
                if _tool_response_looks_failed(item.get("content")):
                    return True
    return _tool_response_looks_failed(tool_use_result)


def first_claude_tool_use(content: object) -> dict[str, Any] | None:
    if not isinstance(content, list):
        return None
    for item in content:
        if isinstance(item, dict) and item.get("type") == "tool_use":
            return item
    return None


def message_text_from_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""

    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


def _string_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def metadata_for_record(
    record: HookEvent,
    metadata_by_session: dict[str, StatusMetadata],
    metadata_by_status: dict[str, StatusMetadata],
) -> StatusMetadata:
    session_metadata = None
    if record.session_id:
        session_metadata = metadata_by_session.setdefault(
            f"{record.provider}:session:{record.session_id}",
            StatusMetadata(),
        )
        update_metadata(session_metadata, record)

    status_metadata = metadata_by_status.setdefault(record.status_key, StatusMetadata())
    update_metadata(status_metadata, record)

    if session_metadata is None:
        return status_metadata
    return StatusMetadata(
        cwd=status_metadata.cwd or session_metadata.cwd,
        title=status_metadata.title or session_metadata.title,
        origin=status_metadata.origin or session_metadata.origin,
    )


def update_metadata(metadata: StatusMetadata, record: HookEvent) -> None:
    cwd = project_dir_from_event(record)
    if cwd:
        metadata.cwd = cwd

    title = provider_session_title(record)
    if title or metadata.title is None:
        metadata.title = title or prompt_title_from_event(record)

    origin = record.origin or origin_label_from_payload(record.provider, record.raw)
    if origin:
        metadata.origin = origin


def project_dir_from_event(record: HookEvent) -> str | None:
    if record.provider == "junie":
        return (
            _string_or_none(record.raw.get("project_path"))
            or junie_session_project_dir(record.session_id)
            or record.cwd
        )
    return record.cwd


def provider_session_title(record: HookEvent) -> str | None:
    if record.provider == "codex":
        return codex_session_title(record.session_id)
    if record.provider == "junie":
        session = junie_session_info(record.session_id)
        return session.title if session else None
    return None


def status_from_event(record: HookEvent, metadata: StatusMetadata | None = None) -> AgentStatus | None:
    mode = mode_for_event(record)
    if mode is None:
        return None

    metadata = metadata or StatusMetadata(cwd=project_dir_from_event(record))
    if should_ignore_record(record, metadata):
        return None

    if record.agent_id:
        short_id = record.agent_id[:8]
        fallback = f"{provider_label(record.provider)} agent {short_id}"
        display_name = display_name_for_record(record, metadata, f"agent {short_id}", fallback)
    elif record.session_id:
        short_id = record.session_id[:8]
        fallback = f"{provider_label(record.provider)} session {short_id}"
        display_name = display_name_for_record(record, metadata, short_id, fallback)
    else:
        display_name = provider_label(record.provider)

    return AgentStatus(
        provider=record.provider,
        agent_id=record.status_key,
        display_name=display_name,
        mode=mode,
        updated_at=record.logged_at,
        event_name=record.event_name,
        session_id=record.session_id,
        cwd=metadata.cwd or record.cwd,
        tool_name=record.tool_name,
        message=record.message,
        origin=record.origin or metadata.origin or origin_label_from_payload(record.provider, record.raw),
        t3_link=record.t3_link,
    )


def codex_question_tool(record: HookEvent | AgentStatus) -> str | None:
    if record.provider == "codex" and record.tool_name:
        name = record.tool_name.rsplit(".", 1)[-1]
        if name in {"request_user_input", "request_user_input_async"}:
            return name
    return None


def mode_for_event(record: HookEvent) -> AgentMode | None:
    event = record.event_name
    raw = record.raw
    if event == "Interrupt":
        # An interrupted turn is inactive, but has not completed its work.
        return AgentMode.IDLE_READY
    explicit_mode = explicit_mode_for_record(record)
    if explicit_mode is not None:
        return explicit_mode

    if record.provider == 'codex' and event in {'PostToolUseFailure', 'PermissionDenied'}:
        # A failed/denied tool call is handled by Codex, not a request for input.
        return AgentMode.WORKING
    if event in {"PostToolUseFailure", "PermissionDenied", "StopFailure"}:
        return AgentMode.BLOCKED_ERROR
    if event in {"PermissionRequest"}:
        return AgentMode.WAITING_FOR_INPUT
    if event == "Notification":
        notification_type = str(raw.get("notification_type", "")).strip().lower()
        message = str(raw.get("message", "")).strip().lower()
        text = " ".join(
            str(raw.get(key, ""))
            for key in ("notification_type", "message")
        ).lower()
        if notification_text_indicates_completion(notification_type, message):
            return AgentMode.COMPLETED
        if notification_text_indicates_input_needed(text):
            return AgentMode.WAITING_FOR_INPUT
        return AgentMode.WORKING
    if event in {"PreToolUse"}:
        if record.provider == "antigravity" and record.tool_name in {"ask_question", "ask_permission"}:
            return AgentMode.WAITING_FOR_INPUT
        if codex_question_tool(record) or (
            record.provider in {"claude", "junie"} and record.tool_name == "AskUserQuestion"
        ):
            return AgentMode.WAITING_FOR_INPUT
        return AgentMode.TOOL_RUNNING
    if event in {"PostToolUse"}:
        if record.provider != 'codex' and _tool_response_looks_failed(raw.get("tool_response")):
            return AgentMode.BLOCKED_ERROR
        if codex_question_tool(record) == "request_user_input_async":
            response = raw.get("tool_response")
            if isinstance(response, str):
                try:
                    response = json.loads(response)
                except ValueError:
                    response = None
            # This acknowledges queuing the question, not receiving an answer.
            if isinstance(response, dict) and response.get("accepted") is True:
                return AgentMode.WAITING_FOR_INPUT
        return AgentMode.WORKING
    if event in {"PreCompact", "PostCompact"}:
        # Claude can compact an idle session without starting another turn.
        return None if record.provider == "claude" else AgentMode.WORKING
    if event in {"UserPromptSubmit", "PreInvocation", "SubagentStart"}:
        return AgentMode.WORKING
    if event in {"Stop", "SubagentStop"}:
        if record.provider == "codex" and event == "Stop" and not record.agent_id:
            from .codex_plan import pending_plan_review

            if pending_plan_review(raw, record.session_id, record.turn_id):
                return AgentMode.WAITING_FOR_INPUT
        if _assistant_message_asks_question(raw.get("last_assistant_message")):
            return AgentMode.WAITING_FOR_INPUT
        return AgentMode.COMPLETED
    if event in {"SessionEnd"}:
        return AgentMode.COMPLETED
    if event == "SessionStart":
        if record.provider == "codex" and is_codex_ephemeral_memory_candidate(record):
            return None
        return AgentMode.IDLE_READY
    return None


def explicit_mode_for_record(record: HookEvent) -> AgentMode | None:
    raw = record.raw
    for key in ("sidepulse_status", "sidepulse_mode", "sidepulse_status", "sidepulse_mode"):
        mode = explicit_mode_from_value(raw.get(key))
        if mode is not None:
            return mode

    return explicit_mode_from_message(
        raw.get("last_assistant_message") or raw.get("message")
    )


def notification_text_indicates_completion(notification_type: str, message: str) -> bool:
    text = f"{notification_type} {message}".strip()
    completion_phrases = (
        "turn complete",
        "turn completed",
        "task complete",
        "task completed",
        "completed successfully",
        "work complete",
        "work completed",
    )
    if any(phrase in text for phrase in completion_phrases):
        return True
    return notification_type == "idle_prompt" and message in {"done", "complete", "completed"}


def notification_text_indicates_input_needed(text: str) -> bool:
    return any(
        phrase in text
        for phrase in (
            "waiting for your input",
            "waiting for input",
            "needs your input",
            "needs input",
            "permission",
            "approval",
            "confirm",
        )
    )


def explicit_mode_from_value(value: object) -> AgentMode | None:
    if not isinstance(value, str):
        return None

    normalized = re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")
    return {
        "ask": AgentMode.WAITING_FOR_INPUT,
        "question": AgentMode.WAITING_FOR_INPUT,
        "waiting": AgentMode.WAITING_FOR_INPUT,
        "waiting_for_input": AgentMode.WAITING_FOR_INPUT,
        "input": AgentMode.WAITING_FOR_INPUT,
        "blocked": AgentMode.BLOCKED_ERROR,
        "error": AgentMode.BLOCKED_ERROR,
        "blocked_error": AgentMode.BLOCKED_ERROR,
        "working": AgentMode.WORKING,
        "tool_running": AgentMode.TOOL_RUNNING,
        "progress": AgentMode.LONG_TASK_PROGRESS,
        "long_task_progress": AgentMode.LONG_TASK_PROGRESS,
        "done": AgentMode.COMPLETED,
        "complete": AgentMode.COMPLETED,
        "completed": AgentMode.COMPLETED,
        "idle": AgentMode.IDLE_READY,
        "ready": AgentMode.IDLE_READY,
        "idle_ready": AgentMode.IDLE_READY,
    }.get(normalized)


def explicit_mode_from_message(message: object) -> AgentMode | None:
    if not isinstance(message, str):
        return None

    text = strip_markdown_code_blocks(message)
    patterns = (
        r"(?im)^\s*<!--\s*(?:sidepulse|agent[-_ ]monitor)\s*:\s*([a-z0-9_ -]+)\s*-->\s*$",
        r"(?im)^\s*<!--\s*(?:sidepulse|agent[-_ ]monitor)\s+(?:status|mode)\s*:\s*([a-z0-9_ -]+)\s*-->\s*$",
        r"(?im)^\s*\[(?:sidepulse|agent[-_ ]monitor)\s+(?:status|mode)\s*:\s*([a-z0-9_ -]+)\]\s*$",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            mode = explicit_mode_from_value(match.group(1))
            if mode is not None:
                return mode

    return None


def strip_markdown_code_blocks(text: str) -> str:
    return re.sub(r"```.*?```", "", text, flags=re.DOTALL)


def strip_markdown_inline_code(text: str) -> str:
    return re.sub(r"`[^`\n]*`", "", text)


def aggregate_status(
    statuses: tuple[AgentStatus, ...],
    stale_statuses: tuple[AgentStatus, ...] = (),
) -> AggregateStatus:
    if not statuses:
        return AggregateStatus(
            mode=AgentMode.IDLE_READY,
            active_count=0,
            stale_count=len(stale_statuses),
            representative=None,
        )

    representative = min(
        statuses,
        key=lambda status: (
            MODE_PRIORITY.get(status.mode, MODE_PRIORITY[AgentMode.UNKNOWN]),
            -status.updated_at.timestamp(),
        ),
    )

    return AggregateStatus(
        mode=representative.mode,
        active_count=sum(1 for status in statuses if status_counts_active(status)),
        stale_count=len(stale_statuses),
        representative=representative,
    )


def snapshot_from_statuses(
    statuses: tuple[AgentStatus, ...],
    *,
    sources: tuple[SourceSpec, ...],
    collected_at: datetime,
    stale_after_seconds: float,
    tool_running_timeout_seconds: float,
    completed_visible_seconds: float,
    idle_visible_seconds: float,
    post_tool_working_visible_seconds: float = POST_TOOL_WORKING_VISIBLE_SECONDS,
    include_stale: bool = False,
) -> MonitorSnapshot:
    fresh: list[AgentStatus] = []
    stale: list[AgentStatus] = []
    for status in statuses:
        status = status_for_snapshot(
            status,
            collected_at,
            post_tool_working_visible_seconds=post_tool_working_visible_seconds,
        )
        is_stale = status_is_stale(
            status,
            collected_at,
            stale_after_seconds=stale_after_seconds,
            tool_running_timeout_seconds=tool_running_timeout_seconds,
            completed_visible_seconds=completed_visible_seconds,
            idle_visible_seconds=idle_visible_seconds,
        )
        current = _replace_stale(status, is_stale)
        if is_stale:
            stale.append(current)
        else:
            fresh.append(current)

    if any(status_counts_active(status) for status in fresh):
        inactive = [status for status in fresh if not status_counts_active(status)]
        fresh = [status for status in fresh if status_counts_active(status)]
        stale.extend(_replace_stale(status, True) for status in inactive)

    fresh.sort(key=lambda status: (status.priority, -status.updated_at.timestamp()))
    stale.sort(key=lambda status: (status.priority, -status.updated_at.timestamp()))

    visible = tuple(fresh)
    stale_visible = tuple(stale if include_stale else stale)
    return MonitorSnapshot(
        aggregate=aggregate_status(visible, stale_visible),
        statuses=visible,
        stale_statuses=stale_visible,
        sources=sources,
        collected_at=collected_at,
    )


def status_is_stale(
    status: AgentStatus,
    now: datetime,
    *,
    stale_after_seconds: float,
    tool_running_timeout_seconds: float,
    completed_visible_seconds: float,
    idle_visible_seconds: float,
) -> bool:
    age = status.age_seconds(now)
    if status.mode == AgentMode.COMPLETED and completed_visible_seconds >= 0:
        return age > completed_visible_seconds
    if status.mode == AgentMode.IDLE_READY and idle_visible_seconds >= 0:
        return age > idle_visible_seconds
    return (
        age > stale_after_seconds
        or (
            status.mode == AgentMode.TOOL_RUNNING
            and tool_running_timeout_seconds > 0
            and age > tool_running_timeout_seconds
        )
    )


def status_for_snapshot(
    status: AgentStatus,
    now: datetime,
    *,
    post_tool_working_visible_seconds: float,
) -> AgentStatus:
    if (
        status.mode == AgentMode.WORKING
        and status.event_name == "PostToolUse"
        and post_tool_working_visible_seconds >= 0
        and status.age_seconds(now) > post_tool_working_visible_seconds
    ):
        return _replace_mode(status, AgentMode.COMPLETED)
    return status


def agent_status_from_dict(data: object) -> AgentStatus | None:
    if not isinstance(data, dict):
        return None
    try:
        provider = str(data["provider"])
        agent_id = str(data["agent_id"])
        session_id = _string_or_none(data.get("session_id"))
        cwd = _string_or_none(data.get("cwd"))
        display_name = str(data["display_name"])
        if provider == "codex" and session_id:
            title = codex_session_title(session_id)
            if title:
                display_name = display_name_from_parts(
                    project_name(cwd),
                    title,
                    session_id[:8],
                    display_name,
                )
        elif provider == "junie" and session_id:
            session = junie_session_info(session_id)
            if session:
                cwd = session.project_dir or cwd
            if session and session.title:
                display_name = display_name_from_parts(
                    project_name(cwd),
                    session.title,
                    session_id[:8],
                    display_name,
                )

        mode = AgentMode(str(data["mode"]))
        updated_at = parse_datetime(data["updated_at"])
        return AgentStatus(
            provider=provider,
            agent_id=agent_id,
            display_name=display_name,
            mode=mode,
            updated_at=updated_at,
            event_name=str(data["event_name"]),
            session_id=session_id,
            cwd=cwd,
            tool_name=_string_or_none(data.get("tool_name")),
            message=_string_or_none(data.get("message")),
            origin=_string_or_none(data.get("origin")),
            stale=bool(data.get("stale", False)),
            t3_link=_string_or_none(data.get("t3_link")),
        )
    except Exception:
        return None


def status_counts_active(status: AgentStatus) -> bool:
    return status.mode not in {AgentMode.COMPLETED, AgentMode.IDLE_READY}


def track_pending_permissions(
    record: HookEvent,
    pending_permissions_by_key: dict[str, set[str]],
) -> None:
    signature = permission_signature(record)
    if record.event_name == "PermissionRequest" and signature:
        pending_permissions_by_key.setdefault(record.status_key, set()).add(signature)
        return

    if record.event_name == "PostToolUse" and signature:
        pending = pending_permissions_by_key.get(record.status_key)
        if pending is not None:
            pending.discard(signature)
            if not pending:
                pending_permissions_by_key.pop(record.status_key, None)
        return

    if record.event_name in {"Stop", "Interrupt", "SessionEnd", "UserPromptSubmit"}:
        pending_permissions_by_key.pop(record.status_key, None)


def permission_signature(record: HookEvent) -> str | None:
    raw = record.raw
    tool_name = _string_or_none(raw.get("tool_name")) or record.tool_name
    tool_input = raw.get("tool_input")
    if not isinstance(tool_input, dict):
        return None

    command = _string_or_none(tool_input.get("command"))
    if command:
        return f"{tool_name or ''}\0{command}"

    return None


def should_ignore_status_transition(
    previous: AgentStatus | None,
    current: AgentStatus,
    pending_permission_signatures: set[str],
    *,
    record: HookEvent | None = None,
) -> bool:
    if (
        previous is not None
        and previous.mode == AgentMode.WAITING_FOR_INPUT
        and previous.provider == "codex"
        and (codex_question_tool(previous) or previous.event_name == "Stop")
        and not codex_question_tool(current)
        and current.event_name not in {"UserPromptSubmit", "Stop", "SubagentStop", "Interrupt", "SessionEnd", "SessionStart"}
        and current.mode != AgentMode.BLOCKED_ERROR
        and (record is None or explicit_mode_for_record(record) is None)
    ):
        return True
    if (
        previous is not None
        and previous.mode == AgentMode.COMPLETED
        and current.event_name == "Notification"
    ):
        return True

    return (
        previous is not None
        and previous.mode == AgentMode.WAITING_FOR_INPUT
        and previous.event_name == "PermissionRequest"
        and current.event_name != "PermissionRequest"
        and bool(pending_permission_signatures)
    )


def is_codex_composer_prediction(record: HookEvent) -> bool:
    prompt = record.raw.get("prompt")
    return (
        record.provider == "codex"
        and record.event_name == "UserPromptSubmit"
        and record.raw.get("transcript_path") is None
        and isinstance(prompt, str)
        and prompt.partition("\n")[0] == (
            "This is an app-generated request for a suggested next user message. "
            "The user did not write this message."
        )
    )


@lru_cache(maxsize=128)
def _codex_memory_session_id(path: Path, signature: tuple[float, int]) -> str | None:
    # Session metadata is the first rollout row, outside the bounded activity tail.
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            header = stream.readline(CODEX_TRANSCRIPT_MAX_HEADER_BYTES + 1)
            if len(header) > CODEX_TRANSCRIPT_MAX_HEADER_BYTES:
                return None
            row = json.loads(header)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or row.get("type") != "session_meta":
        return None
    payload = row.get("payload")
    if not isinstance(payload, dict):
        return None
    source = payload.get("source")
    if isinstance(source, dict) and (
        source.get("internal") == "memory_consolidation"
        or source.get("subagent") == "memory_consolidation"
    ):
        return _string_or_none(payload.get("id"))
    return None


def is_codex_memory_consolidation(record: HookEvent) -> bool:
    if record.provider != "codex" or not record.session_id:
        return False
    if "transcript_path" in record.raw and record.raw.get("transcript_path") is None:
        if record.event_name != "UserPromptSubmit":
            return False
        directory = _codex_ephemeral_memory_directory(record)
        prompt = record.raw.get("prompt")
        if directory is None or not isinstance(prompt, str):
            return False
        return _codex_ephemeral_memory_prompt_matches(prompt, directory)

    transcript_path = _string_or_none(record.raw.get("transcript_path"))
    if not transcript_path:
        return False
    path = Path(transcript_path)
    try:
        signature = file_signature(path)
    except ValueError:
        return False
    return signature is not None and _codex_memory_session_id(path, signature) == record.session_id


def _codex_ephemeral_memory_directory(record: HookEvent) -> str | None:
    if (
        record.provider != "codex"
        or not record.session_id
        or "transcript_path" not in record.raw
        or record.raw.get("transcript_path") is not None
        or not isinstance(record.cwd, str)
        or not record.cwd
    ):
        return None

    codex_home = os.environ.get("CODEX_HOME")
    home = Path(codex_home).expanduser() if codex_home else Path.home() / ".codex"
    try:
        working_directory = Path(record.cwd).expanduser().resolve()
        memory_directories = {
            directory: (home / directory).resolve()
            for directory in ("memories", "memories_v2")
        }
    except (OSError, RuntimeError, ValueError):
        return None
    return next(
        (directory for directory, path in memory_directories.items() if working_directory == path),
        None,
    )


def _codex_ephemeral_memory_prompt_matches(prompt: str, directory: str) -> bool:
    normalized_prompt = " ".join(prompt.split())
    expected_opening = " ".join(CODEX_MEMORY_PROMPT_PREFIXES[directory].split())
    if not normalized_prompt.startswith(expected_opening):
        return False

    codex_home = os.environ.get("CODEX_HOME")
    memory_root = (Path(codex_home).expanduser() if codex_home else Path.home() / ".codex") / directory
    if directory == "memories":
        instruction = (
            r"Folder\s+structure\s+\(under\s+"
            + re.escape(str(memory_root))
            + r"/\s*\):"
        )
    else:
        instruction = (
            r"Create\s+or\s+update\s+`"
            + re.escape(str(memory_root))
            + r"/memory_summary\.md`\s+in\s+the\s+required\s+format\."
        )
    return re.search(instruction, prompt) is not None


def is_codex_ephemeral_memory_candidate(record: HookEvent) -> bool:
    return _codex_ephemeral_memory_directory(record) is not None


def is_codex_internal_session(record: HookEvent) -> bool:
    return is_codex_composer_prediction(record) or is_codex_memory_consolidation(record)


def should_ignore_record(record: HookEvent, metadata: StatusMetadata) -> bool:
    if record.provider != "codex":
        return False
    if is_codex_internal_session(record):
        return True

    raw = record.raw
    text = " ".join(
        part
        for part in (
            metadata.title,
            _string_or_none(raw.get("prompt")),
            _string_or_none(raw.get("message")),
            _string_or_none(raw.get("last_assistant_message")),
        )
        if part
    ).lower()
    if not text:
        return False

    internal_prompts = (
        "generate 0 to 3 hyperpersonalized suggestions",
        "you are an expert at upholding safety and compliance standards",
    )
    return any(prompt in text for prompt in internal_prompts)


def _replace_stale(status: AgentStatus, stale: bool) -> AgentStatus:
    if status.stale == stale:
        return status
    return AgentStatus(
        provider=status.provider,
        agent_id=status.agent_id,
        display_name=status.display_name,
        mode=status.mode,
        updated_at=status.updated_at,
        event_name=status.event_name,
        session_id=status.session_id,
        cwd=status.cwd,
        tool_name=status.tool_name,
        message=status.message,
        origin=status.origin,
        stale=stale,
        t3_link=status.t3_link,
    )


def _replace_mode(status: AgentStatus, mode: AgentMode) -> AgentStatus:
    if status.mode == mode:
        return status
    return AgentStatus(
        provider=status.provider,
        agent_id=status.agent_id,
        display_name=status.display_name,
        mode=mode,
        updated_at=status.updated_at,
        event_name=status.event_name,
        session_id=status.session_id,
        cwd=status.cwd,
        tool_name=status.tool_name,
        message=status.message,
        origin=status.origin,
        stale=status.stale,
        t3_link=status.t3_link,
    )


def title_from_event(record: HookEvent) -> str | None:
    return provider_session_title(record) or prompt_title_from_event(record)


def prompt_title_from_event(record: HookEvent) -> str | None:
    if record.event_name not in {"UserPromptSubmit", "PreInvocation"}:
        return None
    return summarize_prompt(record.raw.get("prompt"))


def codex_session_title(session_id: str | None) -> str | None:
    if not session_id:
        return None
    return codex_session_titles().get(session_id)


def codex_session_titles(path: Path | None = None) -> dict[str, str]:
    index_path = path or codex_session_index_path()
    try:
        stat = index_path.stat()
    except OSError:
        return {}

    with _codex_session_index_lock:
        global _codex_session_index_cache
        cached = _codex_session_index_cache
        if (
            cached is not None
            and cached.path == index_path
            and cached.mtime == stat.st_mtime
            and cached.size == stat.st_size
        ):
            return cached.titles

        titles: dict[str, str] = {}
        for line in read_recent_lines(index_path, CODEX_SESSION_INDEX_MAX_LINES):
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue

            session_id = _string_or_none(row.get("id"))
            title = _string_or_none(row.get("thread_name"))
            if session_id and title:
                titles[session_id] = truncate_text(title.strip(), 72)

        _codex_session_index_cache = CachedCodexSessionIndex(
            path=index_path,
            mtime=stat.st_mtime,
            size=stat.st_size,
            titles=titles,
        )
        return titles


def codex_session_index_path() -> Path:
    return Path.home() / ".codex" / "session_index.jsonl"


def summarize_prompt(value: object, max_len: int = 72) -> str | None:
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text or text.startswith("<task-notification>"):
        return None

    marker = re.search(
        r"##\s+My request for [^:\n]+:\s*(.*)",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if marker:
        text = marker.group(1)

    text = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(
        r"(['\"])(?:~|/Users|/var|/private|/tmp)[^'\"]+\1",
        r"\1...\1",
        text,
    )
    text = re.sub(r"(?:~|/Users|/var|/private|/tmp)/[^\s,;)'\"`]+", "...", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"#+\s*", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -:\n\t")

    if not text:
        return None
    return truncate_text(text, max_len)


def display_name_for_record(
    record: HookEvent,
    metadata: StatusMetadata,
    short_id: str,
    fallback: str,
) -> str:
    project = project_name(metadata.cwd or record.cwd)
    title = metadata.title

    return display_name_from_parts(project, title, short_id, fallback)


def display_name_from_parts(
    project: str | None,
    title: str | None,
    short_id: str,
    fallback: str,
) -> str:
    suffix = f" ({short_id})" if short_id else ""
    if project and title:
        if normalized_name_part(project) == normalized_name_part(title):
            return truncate_text(f"{title}{suffix}", 96)
        return truncate_text(f"{project}: {title}{suffix}", 96)
    if title:
        return truncate_text(f"{title}{suffix}", 96)
    if project:
        return truncate_text(f"{project}{suffix}", 96)
    return fallback


def normalized_name_part(text: str) -> str:
    return " ".join(text.replace("_", " ").replace("-", " ").split()).casefold()


def project_name(cwd: str | None) -> str | None:
    if not cwd:
        return None
    path = Path(cwd)
    for candidate in (path, *path.parents):
        try:
            if (candidate / ".git").exists():
                return candidate.name or str(candidate)
        except OSError:
            # Remote paths can exceed this machine's filesystem limits.
            # Their display metadata must not prevent status accounting.
            continue
    return path.name or cwd


def _tool_response_looks_failed(response: object) -> bool:
    if isinstance(response, dict):
        if response.get("interrupted") is True:
            return True
        if response.get("success") is False:
            return True
        if response.get("exit_code") not in (None, 0):
            return True
        return False

    if isinstance(response, str):
        text = response.lower()
        return "exit code: 1" in text or "traceback" in text

    return False


def _assistant_message_asks_question(message: object) -> bool:
    if not isinstance(message, str):
        return False

    text = strip_markdown_inline_code(strip_markdown_code_blocks(message))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return False

    for line in reversed(lines[-8:]):
        if _assistant_status_line(line):
            continue
        if _assistant_line_asks_question(line):
            return True

    return False


def _assistant_status_line(line: str) -> bool:
    text = line.strip().lower()
    return text.startswith(
        (
            "* cogitated ",
            "* recap:",
            "※ recap:",
            "recap:",
        )
    )


def _assistant_line_asks_question(line: str) -> bool:
    text = line.strip()
    if not text:
        return False

    lowered = text.lower()
    if text.endswith(":"):
        return False
    if _assistant_line_is_casual_closing_question(lowered):
        return False
    if re.search(
        r"(?:^|[.!?]\s+)(?:want me to|need me to|should i|should we|do you want me to)\b",
        lowered,
    ):
        return True

    required_question_prefixes = (
        "which ",
        "what ",
        "where ",
        "when ",
        "who ",
        "why ",
        "how ",
        "can you ",
        "could you ",
        "please confirm",
        "please choose",
        "choose ",
        "need me to ",
        "want me to ",
        "should i ",
        "should we ",
        "do you want me to ",
    )
    if text.endswith("?"):
        return lowered.startswith(required_question_prefixes)

    return lowered.startswith(
        (
            "please confirm",
            "please choose",
            "choose ",
            "need me to ",
            "want me to ",
            "should i ",
            "should we ",
            "do you want me to ",
        )
    )


def _assistant_line_is_casual_closing_question(lowered: str) -> bool:
    return lowered.startswith(
        (
            "anything else",
            "any other",
            "all good",
            "need anything else",
            "want anything else",
            "anything you want",
            "anything you'd like",
            "anything else you want",
            "anything else you'd like",
        )
    )
