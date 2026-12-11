"""Check how explicit Claude session state reaches the daemon and its observers."""
import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from sidepulse.models import AgentMode
from sidepulse.program_adapter import hook_report
from sidepulse.program_presentation import ProgramMonitor
from sidepulse.program_status import ProgramState


@pytest.fixture
def runtime():
    store = ProgramState()
    yield store, ProgramMonitor(store)
    store.close()


def report(event, provider='claude', **fields):
    return hook_report(provider, {'hook_event_name': event, 'session_id': 'local-parent', **fields})


def prepare_idle_metadata(runtime, tmp_path, monkeypatch, **overrides):
    store, _ = runtime
    now = datetime.now(timezone.utc)
    prompt_at, idle_at = now - timedelta(seconds=8), now - timedelta(seconds=1)
    with patch('sidepulse.program_status.datetime') as clock:
        clock.now.return_value = prompt_at
        store.submit(report('UserPromptSubmit'))
    directory = tmp_path / '.claude' / 'sessions'
    directory.mkdir(parents=True)
    value = {'sessionId': 'local-parent', 'pid': os.getpid(), 'procStart': 'valid-start',
             'kind': 'interactive', 'status': 'idle', 'statusUpdatedAt': int(idle_at.timestamp() * 1000)}
    value.update(overrides)
    path = directory / f'{os.getpid()}.json'
    path.write_text(json.dumps(value))
    monkeypatch.setattr('sidepulse.claude_session_state.session_directories', lambda: (directory,))
    monkeypatch.setattr('sidepulse.claude_session_state.process_matches', lambda pid, start: start == 'valid-start')
    return path, idle_at


def test_explicit_idle_metadata_reaches_daemon_snapshot_and_delivery(runtime, tmp_path, monkeypatch):
    store, monitor = runtime
    _, idle_at = prepare_idle_metadata(runtime, tmp_path, monkeypatch)
    before = store.statuses()[0].seq
    status, = monitor.snapshot().statuses
    assert (status.mode, status.event_name) == (AgentMode.IDLE_READY, 'SessionIdle')
    assert int(status.updated_at.timestamp() * 1000) == int(idle_at.timestamp() * 1000)
    assert status.seq == before + 1
    events = store.pending_events('observer')
    assert events[-1][1]['status']['state'] == 'idle'
    monitor.snapshot()
    assert store.pending_events('observer') == events


@pytest.mark.parametrize('overrides', [
    {'status': 'working'}, {'kind': 'background'}, {'procStart': 'reused-pid'},
    {'statusUpdatedAt': 0}, {'statusUpdatedAt': 9999999999999}, {'statusUpdatedAt': 'invalid'},
])
def test_invalid_idle_evidence_cannot_clear_daemon_work(runtime, tmp_path, monkeypatch, overrides):
    _, monitor = runtime
    prepare_idle_metadata(runtime, tmp_path, monkeypatch, **overrides)
    assert monitor.snapshot().aggregate.mode == AgentMode.WORKING


@pytest.mark.parametrize('fields', [{'agent_id': 'child'}, {'hook_event_name': 'PreToolUse'}, {'provider': 'codex'}])
def test_idle_reconciliation_only_targets_parent_claude_prompts(runtime, fields):
    store, monitor = runtime
    payload = {'hook_event_name': 'UserPromptSubmit', 'session_id': 'local-parent', **fields}
    provider = payload.pop('provider', 'claude')
    with patch('sidepulse.program_status.datetime') as clock:
        clock.now.return_value = datetime.now(timezone.utc) - timedelta(seconds=8)
        store.submit(hook_report(provider, payload))
    with patch('sidepulse.claude_session_state.confirmed_idle_at') as read:
        monitor.snapshot()
    read.assert_not_called()


def test_remote_claude_status_never_reads_local_metadata(runtime):
    store, monitor = runtime
    source = ProgramState()
    try:
        with patch('sidepulse.program_status.datetime') as clock:
            clock.now.return_value = datetime.now(timezone.utc) - timedelta(seconds=8)
            source.submit(report('UserPromptSubmit'))
        for _, update in source.pending_events('receiver'):
            store.receive_update('remote', update)
        with patch('sidepulse.claude_session_state.confirmed_idle_at') as read:
            assert monitor.snapshot().aggregate.mode == AgentMode.WORKING
        read.assert_not_called()
    finally:
        source.close()


def test_new_hook_wins_race_with_idle_metadata_read(runtime, tmp_path, monkeypatch):
    store, monitor = runtime
    _, idle_at = prepare_idle_metadata(runtime, tmp_path, monkeypatch)
    def concurrent_tool(*args, **kwargs):
        store.submit(report('PreToolUse', tool_name='Bash'))
        return idle_at
    monkeypatch.setattr('sidepulse.claude_session_state.confirmed_idle_at', concurrent_tool)
    status, = monitor.snapshot().statuses
    assert status.event_name == 'PreToolUse'
    assert status.mode == AgentMode.TOOL_RUNNING
