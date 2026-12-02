"""Claude idle reminders preserve an idle session without masking real requests."""
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sidepulse.collector import AgentMonitor, LiveAgentMonitor, SourceSpec
from sidepulse.models import AgentMode
from sidepulse.program_adapter import hook_report
from sidepulse.program_presentation import ProgramMonitor
from sidepulse.program_status import ProgramState
from sidepulse.program_transport import ProgramServer, daemon_command, submit_report
from sidepulse.providers import parse_log_line


def hook(event, **fields):
    return {'hook_event_name': event, 'session_id': 'claude-session', **fields}


def reminder(notification_type='idle_prompt', **fields):
    return hook('Notification', notification_type=notification_type, message='Waiting for your input', **fields)


@pytest.mark.parametrize('prior,notification,expected', [
    ('SessionStart', reminder(), AgentMode.IDLE_READY),
    ('Interrupt', reminder(), AgentMode.IDLE_READY),
    ('UserPromptSubmit', reminder(), AgentMode.WAITING_FOR_INPUT),
    ('PermissionRequest', reminder(), AgentMode.WAITING_FOR_INPUT),
    ('Stop', reminder(), AgentMode.COMPLETED),
    (None, reminder(), AgentMode.WAITING_FOR_INPUT),
    ('SessionStart', reminder(sidepulse_status='waiting_for_input'), AgentMode.WAITING_FOR_INPUT),
    ('SessionStart', reminder(notification_type='permission_prompt'), AgentMode.WAITING_FOR_INPUT),
])
def test_daemon_idle_reminder(prior, notification, expected):
    store = ProgramState()
    try:
        if prior is not None:
            store.submit(hook_report('claude', hook(prior)))
        store.submit(hook_report('claude', notification))
        assert ProgramMonitor(store).snapshot().aggregate.mode == expected
        assert store.pending_events('observer')[-1][1]['status']['state'] == {
            AgentMode.IDLE_READY: 'idle', AgentMode.WAITING_FOR_INPUT: 'blocked', AgentMode.COMPLETED: 'done',
        }[expected]
    finally:
        store.close()


def test_live_replay_and_recovery_of_repeated_idle_reminders(tmp_path):
    start = datetime.now(timezone.utc) - timedelta(seconds=5)
    events = [hook('SessionStart'), reminder(), reminder()]
    lines = [json.dumps({**event, 'logged_at': (start + timedelta(seconds=i)).isoformat()})
             for i, event in enumerate(events)]
    log = tmp_path / 'claude.jsonl'
    log.write_text('\n'.join(lines) + '\n')
    sources = (SourceSpec('claude', log),)
    latest = tmp_path / 'latest.json'
    live = LiveAgentMonitor(latest_state_path=latest)
    for line in lines:
        live.ingest_record(parse_log_line('claude', line))
    for snapshot in (live.snapshot(), AgentMonitor(sources=sources).snapshot()):
        assert snapshot.aggregate.mode == AgentMode.IDLE_READY
        assert snapshot.aggregate.active_count == 0
        row, = snapshot.statuses + snapshot.stale_statuses
        assert row.mode == AgentMode.IDLE_READY
        assert row.updated_at == start + timedelta(seconds=2)

    # An older daemon may have persisted Ask at the same time as the last reminder.
    cached = json.loads(latest.read_text())
    cached['statuses'][0]['mode'] = AgentMode.WAITING_FOR_INPUT.value
    latest.write_text(json.dumps(cached))
    recovered = LiveAgentMonitor(recovery_sources=sources, latest_state_path=latest)
    assert recovered.snapshot().aggregate.mode == AgentMode.IDLE_READY
    assert json.loads(latest.read_text())['statuses'][0]['mode'] == AgentMode.IDLE_READY.value


def test_idle_reminder_over_daemon_socket():
    store = ProgramState()
    try:
        with tempfile.TemporaryDirectory(prefix='sp-idle-', dir=None if os.name == 'nt' else '/tmp') as directory:
            path = Path(directory) / 'status.sock'
            server = ProgramServer(store, path)
            server.start()
            try:
                for payload in (hook('SessionStart'), reminder()):
                    submit_report(hook_report('claude', payload), path=path)
                snapshot = daemon_command({'type': 'get_state'}, path=path)['snapshot']
                assert snapshot['aggregate']['mode'] == AgentMode.IDLE_READY.value
            finally:
                server.stop()
    finally:
        store.close()
