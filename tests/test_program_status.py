import io
import os
import json
import socket
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

import pytest
from sidepulse.program_status import ProgramState, StatusError
from sidepulse.settings import AgentMonitorSettings
from sidepulse.program_transport import ProgramServer, submit_report, submit_status, ProgramRelay, daemon_command
from sidepulse.program_adapter import hook_report
from sidepulse.program_presentation import ProgramMonitor, DaemonMonitor

FIXTURE = json.loads((Path(__file__).parent / 'fixtures/program-updates.json').read_text())

@pytest.fixture
def store():
    return ProgramState()

def report(state, **fields):
    return {'v':1,'type':'program_status','scope':'session','status':{'state':state,**fields}}

def test_one_state_per_session_and_clear(store):
    store.submit(report('working',app='deploy',msg='hello',progress=30))
    store.submit(report('blocked',kind='permission'))
    assert store.pending_events('phone')[-1][1]['status'] == {'state':'blocked','kind':'permission'}
    for key in ('a','a/b','ab','c'): store.submit(report('working',id=key))
    store.submit(report('clear',id='a'))
    assert not store.statuses()
    store.submit(report('done',id='finished'))
    assert [s.mode.value for s in store.statuses()] == ['completed']
    store.submit(report('clear'))
    assert not store.statuses()


def test_session_timeout_applies_to_quiet_hooks_and_finished_menu_history(store):
    working = hook_report('claude', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'quiet'})
    done = hook_report('claude', {'hook_event_name': 'SessionEnd', 'session_id': 'finished'})
    old = int((datetime.now(timezone.utc) - timedelta(minutes=25)).timestamp() * 1000)
    store.submit(working, observed_at=old)
    store.submit(done, observed_at=old)
    store.submit({**report('working'), 'scope': 'third-party'}, observed_at=old)
    # Receiving a new update must leave older finished rows available for the menu.
    store.submit({**report('idle'), 'scope': 'new'})
    monitor = ProgramMonitor(store)

    with patch('sidepulse.settings.load_settings', return_value=AgentMonitorSettings(session_timeout_seconds=1800)):
        snapshot = monitor.snapshot()
        assert snapshot.aggregate.active_count == 2
        assert snapshot.aggregate.mode.value == 'working'
        assert [row.session_id for row in snapshot.stale_statuses] == ['finished']

    with patch('sidepulse.settings.load_settings', return_value=AgentMonitorSettings(session_timeout_seconds=600)):
        snapshot = monitor.snapshot()
        assert snapshot.aggregate.active_count == 1
        assert all(row.session_id != 'quiet' for row in snapshot.statuses)
        assert not snapshot.stale_statuses
        store.submit(hook_report('claude', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'quiet'}))
        assert monitor.snapshot().aggregate.active_count == 2


def test_finished_menu_history_does_not_drive_aggregate_after_twenty_minutes(store):
    now = datetime.now(timezone.utc)
    monitor = ProgramMonitor(store)
    with patch('sidepulse.settings.load_settings', return_value=AgentMonitorSettings()):
        store.submit(report('done'), observed_at=int((now - timedelta(minutes=19)).timestamp() * 1000))
        assert monitor.snapshot().aggregate.mode.value == 'completed'
        store.submit(report('clear'))
        store.submit(report('done'), observed_at=int((now - timedelta(minutes=21)).timestamp() * 1000))
        snapshot = monitor.snapshot()
        assert snapshot.aggregate.mode.value == 'idle_ready'
        assert len(snapshot.stale_statuses) == 1


def test_cleared_sessions_do_not_exhaust_live_scope_limit(store):
    for i in range(100):
        store.submit({**report('working'),'scope':f's-{i}'})
        store.submit({**report('clear'),'scope':f's-{i}'})
    assert not store.statuses()


def test_socket_ack_and_rejection(store,tmp_path):
    import tempfile
    directory=tempfile.TemporaryDirectory(prefix='ps-', dir=None if os.name == 'nt' else '/tmp')
    path=Path(directory.name)/'s';server=ProgramServer(store,path);server.start()
    try:
        if os.name != 'nt':
            assert path.stat().st_mode & 0o777 == 0o600
        assert submit_report(report('working'),path=path)['seq']==1
        with pytest.raises(StatusError):submit_report(report('unknown'),path=path)
        assert submit_report(report('done'),path=path)['seq']==2
    finally:
        server.stop()
        directory.cleanup()


def test_hooks_scope_children_and_explicit_end():
    root=hook_report('claude',{'hook_event_name':'UserPromptSubmit','session_id':'abc'})
    child=hook_report('claude',{'hook_event_name':'PreToolUse','session_id':'abc','agent_id':'child','tool_name':'Bash'})
    assert root['status']['state']=='working'
    assert child['scope']==root['scope']
    assert child['status']['id'].startswith('agents/')
    ended = hook_report('claude',{'hook_event_name':'SessionEnd','session_id':'abc'})
    assert ended['status']['state'] == 'done'
    assert ended['type'] == 'program_status'


def test_latest_hook_replaces_permission_state(store):
    from sidepulse.collector import aggregate_status
    from sidepulse.models import AgentMode
    def emit(event, command=None):
        line={'hook_event_name':event,'session_id':'session','tool_name':'Bash','tool_input':{'command':command}}
        store.submit(hook_report('claude',line))
    emit('UserPromptSubmit')
    emit('PermissionRequest','first')
    emit('PermissionRequest','second')
    emit('PreToolUse','unrelated')
    emit('PostToolUse','unrelated')
    assert aggregate_status(store.statuses()).mode == AgentMode.WORKING
    emit('PostToolUse','first')
    assert aggregate_status(store.statuses()).mode == AgentMode.WORKING
    emit('PostToolUseFailure','second')
    assert aggregate_status(store.statuses()).mode == AgentMode.BLOCKED_ERROR
    emit('Stop')
    assert aggregate_status(store.statuses()).mode == AgentMode.COMPLETED
    before = store.statuses(), store.pending_events('phone')
    store.submit(hook_report('claude',{'hook_event_name':'Notification','session_id':'session','message':'still running'}))
    assert (store.statuses(), store.pending_events('phone')) == before


def test_socket_rejects_bad_and_slow_clients_without_losing_valid_reports(store, program_client):
    import tempfile
    with tempfile.TemporaryDirectory(prefix='ps-', dir=None if os.name == 'nt' else '/tmp') as directory:
        path=Path(directory)/'s';server=ProgramServer(store,path);server.start()
        try:
            for body in [b'[]',b'{"v":1,"type":"program_status","scope":"s","status":{"state":[]}}',
                         *[json.dumps({**report('working'), 'type':kind, 'reports':[report('working')]}).encode()
                           for kind in ('program_status_batch', 'scope_end', 'scope_reset')], b'{']:
                with program_client(path) as client:
                    client.sendall(body)
                    if body!=b'{':client.shutdown(socket.SHUT_WR)
                    assert json.loads(client.recv(4096))['ok'] is False
            assert submit_report(report('working'),path=path)['seq']==1
        finally:server.stop()


def test_shared_update_validation_and_field_normalization():
    from sidepulse.program_status import validate_status
    for case in FIXTURE['normalization']:
        assert validate_status(case['input'])==case['expected']
    store = ProgramState()
    store.submit(report('working'))
    before = store.statuses(), store.pending_events('phone')
    for case in FIXTURE['invalid']:
        with pytest.raises(StatusError):
            store.receive_update('sender', case['update'])
        assert (store.statuses(), store.pending_events('phone')) == before


def test_stream_accepts_only_individual_osc_json_updates(store):
    import io, threading
    from sidepulse.relay import RelayConfig, listen_for_status_updates
    from unittest.mock import MagicMock
    stop = threading.Event()
    update = dict(v=1, type='program_status', publisher='remote', scope='session', seq=1,
                  updated_at=2000000, status={'state':'working'})
    messages = [{'type': 'agent_event', 'provider':'claude', 'line':{}},
                {'v':1,'type':'program_status_snapshot','publisher':'old','revision':1,'scopes':{}}, update]
    response = MagicMock()
    response.__enter__.return_value = io.BytesIO(b''.join(b'data: ' + json.dumps(m).encode() + b'\n\n' for m in messages))
    seen = []
    def receive(value):
        seen.append(value); store.receive_update('remote', value); stop.set()
    with patch('urllib.request.urlopen', return_value=response):
        listen_for_status_updates(RelayConfig(server='https://example.com', receiver_channel='receiver-channel'), stop, receive)
    assert seen == [update] and len(store.statuses()) == 1


@pytest.mark.parametrize('ack', [b'', b'{}', b'OK OTHER'])
def test_bridge_bad_ack_is_not_success(ack):
    from unittest.mock import MagicMock
    from sidepulse.program_transport import publish_update
    response = MagicMock(); response.__enter__.return_value.read.return_value = ack
    with patch('urllib.request.urlopen', return_value=response), pytest.raises(StatusError):
        publish_update('https://example.com', 'test-channel', FIXTURE['cases'][0]['updates'][0][0])


def test_phone_delivery_is_independent_of_ledger_size(store):
    from sidepulse.settings import AgentMonitorSettings
    from sidepulse.program_status import fits_phone_push, phone_update
    config = SimpleNamespace(server='https://example.com', outbound_channel=None, receiver_channel=None)
    phone = SimpleNamespace(status_protocol=2, link_id='phone', platform='ios', server=config.server, token='test')
    relay = ProgramRelay(store)
    with patch('sidepulse.relay.load_relay_config', return_value=config), patch('sidepulse.links.load_phone_links', return_value=[phone]), patch('sidepulse.settings.load_settings', return_value=AgentMonitorSettings()), patch('sidepulse.program_transport.publish_update') as send:
        relay.sync() # Register before updates arrive; no old state is forwarded.
        for i in range(100):
            store.submit({**report('working', msg='🟢' * 500), 'scope': f'session-{i}'})
        relay.sync()
        assert send.call_count == 64
        assert all(fits_phone_push(phone_update(c.args[2])) and 'scopes' not in c.args[2] for c in send.call_args_list)
        assert len(store.statuses()) == 64
        store.submit(report('clear'))
        relay.sync()
        assert send.call_args.args[2]['status']['state'] == 'clear'


@pytest.mark.parametrize('unavailable', [False, True])
def test_cursor_entrypoint_only_submits_individual_osc_json(store, tmp_path, unavailable):
    import io
    from contextlib import redirect_stdout
    from sidepulse.cursor_hook import main
    payload = {'conversation_id': 'cursor-session', 'tool_name': 'shell', 'error_message': 'tool failed'}
    output = io.StringIO()
    with patch('sys.stdin', io.StringIO(json.dumps(payload))), redirect_stdout(output), patch('sidepulse.program_transport.submit_status', side_effect=OSError('offline') if unavailable else lambda report, **kw: store.submit(report)) as submit, patch('sidepulse.cursor_hook.write_hook_status_audit'):
        assert main(['--event', 'postToolUseFailure', '--log', str(tmp_path / 'cursor.jsonl')]) == 0
    assert output.getvalue() == '{}\n'
    assert submit.call_args.args[0]['type'] == 'program_status'
    import sidepulse.cursor_hook as cursor
    assert not hasattr(cursor, "send_hook_event")
    if not unavailable:
        assert len(store.statuses()) == 1
        assert store.statuses()[0].provider == 'cursor'
        assert store.statuses()[0].mode.value == 'blocked_error'


def test_permission_invocations_replace_one_session_state(store):
    from sidepulse.collector import aggregate_status
    def emit(event, invocation=None):
        payload = {'hook_event_name': event, 'session_id': 'same-args', 'tool_name': 'Bash', 'tool_input': {'command': 'echo hello'}}
        if invocation: payload['tool_use_id'] = invocation
        store.submit(hook_report('claude', payload))
    emit('PermissionRequest', 'call-1'); emit('PermissionRequest', 'call-2')
    emit('PostToolUse', 'call-1')
    assert aggregate_status(store.statuses()).mode.value == 'working'
    emit('PostToolUse', 'call-2')
    assert aggregate_status(store.statuses()).mode.value == 'working'
    emit('PermissionRequest')
    emit('PostToolUse', 'call-3')  # Request omitted the ID, completion supplied it.
    assert aggregate_status(store.statuses()).mode.value == 'working'


def test_session_timeout_expires_anonymous_hooks_but_keeps_third_party(store):
    old = int((datetime.now(timezone.utc) - timedelta(minutes=25)).timestamp() * 1000)
    missing_id = hook_report('claude', {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'cwd': '/work/repo'})
    blank_id = hook_report('cursor', {'hook_event_name': 'UserPromptSubmit', 'session_id': '', 'cwd': '/work/repo'})
    agent_only = hook_report('claude', {'hook_event_name': 'PreToolUse', 'agent_id': 'sub-1', 'tool_name': 'Bash', 'cwd': '/work/repo'})
    for item in (missing_id, blank_id, agent_only):
        store.submit(item, observed_at=old)
    store.submit({**report('working'), 'scope': 'third-party'}, observed_at=old)
    monitor = ProgramMonitor(store)

    with patch('sidepulse.settings.load_settings', return_value=AgentMonitorSettings(session_timeout_seconds=1800)):
        snapshot = monitor.snapshot()
        assert snapshot.aggregate.active_count == 4
        anon_rows = [row for row in snapshot.statuses if row.provider in {'claude', 'cursor'}]
        assert len(anon_rows) == 3
        assert all(row.session_id and row.session_id.startswith('program:') for row in anon_rows)

    with patch('sidepulse.settings.load_settings', return_value=AgentMonitorSettings(session_timeout_seconds=600)):
        snapshot = monitor.snapshot()
        assert snapshot.aggregate.active_count == 1
        assert [row.display_name for row in snapshot.statuses] == ['third-party']
        assert not snapshot.stale_statuses


@pytest.mark.parametrize('provider', ['cursor', 'claude'])
@pytest.mark.parametrize('end_kind', ['SessionEnd', 'Stop', 'SessionClosed', 'Interrupt'])
def test_named_conversation_end_closes_matching_anonymous_leftovers(store, provider, end_kind):
    from sidepulse.program_status import SESSION_CLOSED_EVENT

    t0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 5000
    named = hook_report(provider, {'hook_event_name': 'UserPromptSubmit', 'session_id': 'named-1', 'cwd': '/work/repo'})
    anon_unknown = hook_report(provider, {'hook_event_name': 'PreToolUse', 'session_id': '', 'tool_name': 'Bash', 'cwd': '/work/repo'})
    anon_agent = hook_report(provider, {'hook_event_name': 'PreToolUse', 'agent_id': 'sub-1', 'tool_name': 'Bash', 'cwd': '/work/repo'})
    store.submit(named, observed_at=t0)
    store.submit(anon_unknown, observed_at=t0 + 100)
    store.submit(anon_agent, observed_at=t0 + 200)
    assert len(store.statuses()) == 3

    if end_kind == 'SessionClosed':
        ending = {
            'v': 1,
            'type': 'program_status',
            'scope': named['scope'],
            'status': {'state': 'clear'},
            'context': {
                'provider': provider,
                'session_id': 'named-1',
                'cwd': '/work/repo',
                'event_name': SESSION_CLOSED_EVENT,
            },
        }
    else:
        ending = hook_report(provider, {'hook_event_name': end_kind, 'session_id': 'named-1', 'cwd': '/work/repo'})
    store.submit(ending, observed_at=t0 + 500)

    if end_kind == 'SessionClosed':
        assert not store.statuses()
        closed = store.statuses(include_closed=True)
        assert [row.session_id for row in closed] == ['named-1']
    else:
        assert [row.session_id for row in store.statuses()] == ['named-1']
        assert [row.session_id for row in store.statuses(include_closed=True)] == ['named-1']

    with patch('sidepulse.settings.load_settings', return_value=AgentMonitorSettings()):
        snapshot = ProgramMonitor(store).snapshot()
    assert all(not (row.session_id or '').startswith('program:') for row in snapshot.statuses + snapshot.stale_statuses)

    for target in ('phone', 'desktop'):
        events_by_scope = {}
        for _, event in store.pending_events(target):
            events_by_scope[event['scope']] = event
        assert events_by_scope[anon_unknown['scope']]['status']['state'] == 'clear'
        assert events_by_scope[anon_agent['scope']]['status']['state'] == 'clear'


@pytest.mark.parametrize('end_kind', ['Stop', 'SessionEnd', 'SessionClosed'])
def test_cursor_triggered_claude_hooks_and_inherited_cwd_close_anonymous_leftover(store, end_kind):
    from sidepulse.program_status import SESSION_CLOSED_EVENT
    from sidepulse.providers import parse_log_line

    t0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 5000
    anon_payload = {
        'hook_event_name': 'PreToolUse',
        'tool_name': 'Bash',
        'cursor_version': '0.50.0',
        'workspace_roots': ['/work/repo'],
    }
    named_payload = {
        'hook_event_name': 'UserPromptSubmit',
        'session_id': 'cursor-claude-1',
        'cursor_version': '0.50.0',
        'cwd': '/work/repo/subdir',
        'workspace_roots': ['/work/repo'],
    }
    assert parse_log_line('claude', json.dumps(anon_payload)).cwd == '/work/repo'
    assert parse_log_line('claude', json.dumps(named_payload)).cwd == '/work/repo'

    named = hook_report('claude', named_payload)
    anon = hook_report('claude', anon_payload)
    assert named['context']['cwd'] == '/work/repo'
    assert anon['context']['cwd'] == '/work/repo'

    store.submit(named, observed_at=t0)
    store.submit(anon, observed_at=t0 + 100)
    assert len(store.statuses()) == 2

    if end_kind == 'SessionClosed':
        # Ending clear omits cwd and relies on the previous row's context.
        ending = {
            'v': 1,
            'type': 'program_status',
            'scope': named['scope'],
            'status': {'state': 'clear'},
            'context': {
                'provider': 'claude',
                'session_id': 'cursor-claude-1',
                'event_name': SESSION_CLOSED_EVENT,
            },
        }
    else:
        # Ending Stop/SessionEnd omits cwd and workspace_roots, relying on inherited cwd.
        ending = hook_report('claude', {'hook_event_name': end_kind, 'session_id': 'cursor-claude-1'})
        assert 'cwd' not in ending['context']
    store.submit(ending, observed_at=t0 + 300)

    if end_kind == 'SessionClosed':
        assert not store.statuses()
        assert [row.session_id for row in store.statuses(include_closed=True)] == ['cursor-claude-1']
    else:
        assert [row.session_id for row in store.statuses()] == ['cursor-claude-1']
        assert [row.session_id for row in store.statuses(include_closed=True)] == ['cursor-claude-1']
    cleared = [event for _, event in store.pending_events('phone') if event['scope'] == anon['scope']]
    assert cleared[-1]['status']['state'] == 'clear'


def test_named_conversation_end_closes_anonymous_leftover_by_t3_link(store):
    t0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 5000
    link = 't3code://threads/env-1/thread-1'

    # Register both scopes before attaching t3_link so they remain distinct entries.
    named = hook_report('claude', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'named-t3', 'cwd': '/work/named'})
    anon = hook_report('claude', {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'cwd': '/work/other'})
    store.submit(named, observed_at=t0)
    store.submit(anon, observed_at=t0 + 100)

    named_linked = hook_report('claude', {
        'hook_event_name': 'PreToolUse', 'session_id': 'named-t3', 'tool_name': 'Bash',
        'cwd': '/work/named', 't3_link': link,
    })
    anon_linked = hook_report('claude', {
        'hook_event_name': 'PreToolUse', 'tool_name': 'Bash',
        'cwd': '/work/other', 't3_link': link,
    })
    store.submit(named_linked, observed_at=t0 + 200)
    store.submit(anon_linked, observed_at=t0 + 300)
    assert len(store.statuses()) == 2

    ending = hook_report('claude', {'hook_event_name': 'Stop', 'session_id': 'named-t3', 't3_link': link})
    store.submit(ending, observed_at=t0 + 400)

    assert [row.session_id for row in store.statuses()] == ['named-t3']
    assert [row.session_id for row in store.statuses(include_closed=True)] == ['named-t3']
    cleared = [event for _, event in store.pending_events('phone') if event['scope'] == anon['scope']]
    assert cleared[-1]['status']['state'] == 'clear'


def test_unrelated_anonymous_sessions_survive_conversation_end(store):
    t0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 10000
    t_end = t0 + 500

    named = hook_report('claude', {
        'hook_event_name': 'UserPromptSubmit', 'session_id': 'named-main',
        'cwd': '/work/repo', 'agent_origin': 'Terminal',
    })
    diff_cwd = hook_report('claude', {
        'hook_event_name': 'PreToolUse', 'agent_id': 'diff-cwd', 'tool_name': 'Bash',
        'cwd': '/work/other', 'agent_origin': 'Terminal',
    })
    diff_provider = hook_report('cursor', {
        'hook_event_name': 'PreToolUse', 'agent_id': 'diff-provider', 'tool_name': 'shell',
        'cwd': '/work/repo', 'agent_origin': 'Terminal',
    })
    diff_origin = hook_report('claude', {
        'hook_event_name': 'PreToolUse', 'agent_id': 'diff-origin', 'tool_name': 'Bash',
        'cwd': '/work/repo', 'agent_origin': 'VS Code',
    })
    newer_burst = hook_report('claude', {
        'hook_event_name': 'PreToolUse', 'agent_id': 'newer-burst', 'tool_name': 'Bash',
        'cwd': '/work/repo', 'agent_origin': 'Terminal',
    })
    t3_anon = hook_report('claude', {
        'hook_event_name': 'PreToolUse', 'agent_id': 't3-anon', 'tool_name': 'Bash',
        'cwd': '/work/repo', 'agent_origin': 'Terminal', 't3_link': 't3code://threads/env-1/thread-a',
    })

    store.submit(named, observed_at=t0)
    store.submit(diff_cwd, observed_at=t0 + 100)
    store.submit(diff_provider, observed_at=t0 + 100)
    store.submit(diff_origin, observed_at=t0 + 100)
    store.submit(t3_anon, observed_at=t0 + 100)
    store.submit(newer_burst, observed_at=t_end + 1000)

    store.submit(
        hook_report('claude', {'hook_event_name': 'Stop', 'session_id': 'named-main', 'cwd': '/work/repo', 'agent_origin': 'Terminal'}),
        observed_at=t_end,
    )
    assert len(store.statuses()) == 6
    cleared_scopes = {event['scope'] for _, event in store.pending_events('phone') if event['status']['state'] == 'clear'}
    assert not cleared_scopes

    # Ending a T3-linked named session must not close a different t3_link or a non-T3 anonymous session.
    t3_named = hook_report('claude', {
        'hook_event_name': 'UserPromptSubmit', 'session_id': 'named-t3-b',
        'cwd': '/work/repo', 't3_link': 't3code://threads/env-1/thread-b',
    })
    non_t3_anon = hook_report('claude', {
        'hook_event_name': 'PreToolUse', 'agent_id': 'non-t3', 'tool_name': 'Bash',
        'cwd': '/work/repo',
    })
    store.submit(t3_named, observed_at=t0 + 100)
    store.submit(non_t3_anon, observed_at=t0 + 200)
    store.submit(
        hook_report('claude', {
            'hook_event_name': 'SessionEnd', 'session_id': 'named-t3-b',
            'cwd': '/work/repo', 't3_link': 't3code://threads/env-1/thread-b',
        }),
        observed_at=t_end + 2000,
    )
    cleared_scopes = {event['scope'] for _, event in store.pending_events('phone') if event['status']['state'] == 'clear'}
    assert t3_anon['scope'] not in cleared_scopes
    assert non_t3_anon['scope'] not in cleared_scopes
    assert len(store.statuses()) == 8


def test_non_ending_and_subagent_events_do_not_close_anonymous_sessions(store):
    t0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 5000
    anon = hook_report('claude', {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'cwd': '/work/repo'})
    store.submit(anon, observed_at=t0)

    for offset, payload in enumerate([
        {'hook_event_name': 'SessionStart', 'session_id': 'named-1', 'cwd': '/work/repo'},
        {'hook_event_name': 'SubagentStop', 'session_id': 'named-1', 'cwd': '/work/repo'},
        {'hook_event_name': 'Stop', 'session_id': 'named-1', 'agent_id': 'sub-1', 'cwd': '/work/repo'},
        {'hook_event_name': 'SessionEnd', 'session_id': 'named-1', 'agent_id': 'sub-1', 'cwd': '/work/repo'},
    ], start=1):
        store.submit(hook_report('claude', payload), observed_at=t0 + offset * 100)
        assert len(store.statuses()) == 2
        assert all(
            not (event['scope'] == anon['scope'] and event['status']['state'] == 'clear')
            for _, event in store.pending_events('phone')
        )


def test_concurrent_active_named_session_protects_anonymous_leftover_until_last_ends(store):
    t0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 5000
    session_a = hook_report('claude', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'session-a', 'cwd': '/work/repo'})
    session_b = hook_report('claude', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'session-b', 'cwd': '/work/repo'})
    anon = hook_report('claude', {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'cwd': '/work/repo'})
    store.submit(session_a, observed_at=t0)
    store.submit(session_b, observed_at=t0 + 100)
    store.submit(anon, observed_at=t0 + 200)
    assert len(store.statuses()) == 3

    # Ending only session-a leaves session-b active, so the anonymous leftover stays live.
    store.submit(hook_report('claude', {'hook_event_name': 'Stop', 'session_id': 'session-a', 'cwd': '/work/repo'}), observed_at=t0 + 300)
    assert len(store.statuses()) == 3
    assert all(
        not (event['scope'] == anon['scope'] and event['status']['state'] == 'clear')
        for _, event in store.pending_events('phone')
    )

    # Once session-b ends as well, the anonymous leftover is cleared.
    store.submit(hook_report('claude', {'hook_event_name': 'SessionEnd', 'session_id': 'session-b', 'cwd': '/work/repo'}), observed_at=t0 + 400)
    assert {row.session_id for row in store.statuses()} == {'session-a', 'session-b'}
    assert {row.session_id for row in store.statuses(include_closed=True)} == {'session-a', 'session-b'}
    cleared = [event for _, event in store.pending_events('phone') if event['scope'] == anon['scope']]
    assert cleared[-1]['status']['state'] == 'clear'


def test_stale_named_session_does_not_block_anonymous_leftover_cleanup(store):
    from sidepulse.program_status import ACTIVE_NAMED_SESSION_WINDOW_MS

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    stale_ts = now_ms - ACTIVE_NAMED_SESSION_WINDOW_MS - 60000
    stale_named = hook_report('claude', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'stale-named', 'cwd': '/work/repo'})
    current_named = hook_report('claude', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'current-named', 'cwd': '/work/repo'})
    anon = hook_report('claude', {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'cwd': '/work/repo'})

    store.submit(stale_named, observed_at=stale_ts)
    store.submit(current_named, observed_at=now_ms - 5000)
    store.submit(anon, observed_at=now_ms - 4000)
    assert len(store.statuses()) == 3

    store.submit(hook_report('claude', {'hook_event_name': 'SessionEnd', 'session_id': 'current-named', 'cwd': '/work/repo'}), observed_at=now_ms - 1000)
    assert {row.session_id for row in store.statuses()} == {'stale-named', 'current-named'}
    cleared = [event for _, event in store.pending_events('phone') if event['scope'] == anon['scope']]
    assert cleared[-1]['status']['state'] == 'clear'


def test_plain_clear_after_subagent_stop_still_closes_anonymous_leftover(store):
    t0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 5000
    named = hook_report('claude', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'parent-1', 'cwd': '/work/repo'})
    anon = hook_report('claude', {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'cwd': '/work/repo'})

    store.submit(named, observed_at=t0)
    store.submit(anon, observed_at=t0 + 100)
    store.submit(hook_report('claude', {'hook_event_name': 'SubagentStop', 'session_id': 'parent-1', 'cwd': '/work/repo'}), observed_at=t0 + 200)
    assert len(store.statuses()) == 2

    store.submit({'v': 1, 'type': 'program_status', 'scope': named['scope'], 'status': {'state': 'clear'}}, observed_at=t0 + 300)
    assert not store.statuses()
    cleared = [event for _, event in store.pending_events('phone') if event['scope'] == anon['scope']]
    assert cleared[-1]['status']['state'] == 'clear'


def test_t3_thread_placeholder_cleared_on_hook_link_and_delayed_submit(store):
    from sidepulse.program_status import _anonymous_hook_scope, hook_scope

    t0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 5000
    link_1 = 't3code://threads/env-1/thread-1'
    placeholder_1 = {
        'v': 1,
        'type': 'program_status',
        'scope': hook_scope('antigravity', 'thread-1'),
        'status': {'state': 'working'},
        'context': {'provider': 'antigravity', 'origin': 'Antigravity in T3 Code', 't3_link': link_1},
    }
    anon_t3_initial = hook_report('antigravity', {
        'hook_event_name': 'PreToolUse', 'tool_name': 'view_file', 'cwd': '/work/repo',
    })
    anon_t3 = hook_report('antigravity', {
        'hook_event_name': 'PreToolUse', 'tool_name': 'view_file', 'cwd': '/work/repo', 't3_link': link_1,
    })
    assert anon_t3['scope'] == _anonymous_hook_scope(anon_t3['context'])
    native_1 = hook_report('antigravity', {
        'hook_event_name': 'PreToolUse', 'session_id': 'conv-1', 'tool_name': 'view_file', 'cwd': '/work/repo',
    })

    store.submit(placeholder_1, observed_at=t0)
    store.submit(anon_t3_initial, observed_at=t0 + 50)
    store.submit(anon_t3, observed_at=t0 + 100)
    store.submit(native_1, observed_at=t0 + 200)
    assert len(store.statuses()) == 3

    # Delayed T3 report learns session_id='conv-1' and merges t3_link into native_1's session:
    # clears placeholder_1 without clearing anon_t3 while conv-1 is still active.
    delayed_t3 = {
        'v': 1,
        'type': 'program_status',
        'scope': hook_scope('antigravity', 'conv-1'),
        'status': {'state': 'working'},
        'context': {
            'provider': 'antigravity',
            'session_id': 'conv-1',
            'origin': 'Antigravity in T3 Code',
            't3_link': link_1,
        },
    }
    store.submit(delayed_t3, observed_at=t0 + 150)
    assert len(store.statuses()) == 2
    assert {row.agent_id for row in store.statuses()} == {
        store._session_identity(('local', store.publisher, native_1['scope'])),
        store._session_identity(('local', store.publisher, anon_t3['scope'])),
    }
    assert any(row.session_id == 'conv-1' and row.t3_link == link_1 for row in store.statuses())
    cleared_1 = [event for _, event in store.pending_events('phone') if event['scope'] == placeholder_1['scope']]
    assert cleared_1[-1]['status']['state'] == 'clear'
    assert all(
        not (event['scope'] == anon_t3['scope'] and event['status']['state'] == 'clear')
        for _, event in store.pending_events('phone')
    )

    # Normal (non-delayed) update linking a native session also clears an unmerged placeholder.
    link_2 = 't3code://threads/env-1/thread-2'
    placeholder_2 = {
        'v': 1,
        'type': 'program_status',
        'scope': hook_scope('antigravity', 'thread-2'),
        'status': {'state': 'working'},
        'context': {'provider': 'antigravity', 'origin': 'Antigravity in T3 Code', 't3_link': link_2},
    }
    native_2 = hook_report('antigravity', {'hook_event_name': 'PreInvocation', 'session_id': 'conv-2', 'cwd': '/work/repo'})
    native_2_linked = hook_report('antigravity', {'hook_event_name': 'PostToolUse', 'session_id': 'conv-2', 'cwd': '/work/repo', 't3_link': link_2})
    store.submit(placeholder_2, observed_at=t0 + 300)
    store.submit(native_2, observed_at=t0 + 400)
    store.submit(native_2_linked, observed_at=t0 + 500)
    assert len([row for row in store.statuses() if row.t3_link == link_2]) == 1
    assert any(row.session_id == 'conv-2' and row.t3_link == link_2 for row in store.statuses())
    cleared_2 = [event for _, event in store.pending_events('phone') if event['scope'] == placeholder_2['scope']]
    assert cleared_2[-1]['status']['state'] == 'clear'


def test_whitespace_only_cwd_does_not_match_anonymous_leftovers(store):
    t0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 5000
    named = hook_report('claude', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'ws-named', 'cwd': '   '})
    anon = hook_report('claude', {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'cwd': '   '})
    store.submit(named, observed_at=t0)
    store.submit(anon, observed_at=t0 + 100)
    store.submit(hook_report('claude', {'hook_event_name': 'SessionEnd', 'session_id': 'ws-named', 'cwd': '   '}), observed_at=t0 + 200)
    assert len(store.statuses()) == 2
    assert all(
        not (event['scope'] == anon['scope'] and event['status']['state'] == 'clear')
        for _, event in store.pending_events('phone')
    )


def test_blocked_anonymous_leftover_survives_conversation_end(store):
    t0 = int(datetime.now(timezone.utc).timestamp() * 1000) - 5000
    named = hook_report('claude', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'named-block', 'cwd': '/work/repo'})
    blocked_cwd = hook_report('claude', {'hook_event_name': 'PermissionRequest', 'tool_name': 'Bash', 'cwd': '/work/repo'})
    store.submit(named, observed_at=t0)
    store.submit(blocked_cwd, observed_at=t0 + 100)
    store.submit(hook_report('claude', {'hook_event_name': 'Stop', 'session_id': 'named-block', 'cwd': '/work/repo'}), observed_at=t0 + 200)
    assert len(store.statuses()) == 2

    link = 't3code://threads/env-1/thread-blocked'
    named_t3 = hook_report('claude', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'named-t3-block', 'cwd': '/work/t3'})
    blocked_t3 = hook_report('claude', {'hook_event_name': 'PermissionRequest', 'agent_id': 'anon-t3', 'tool_name': 'Bash', 'cwd': '/work/other'})
    store.submit(named_t3, observed_at=t0 + 300)
    store.submit(blocked_t3, observed_at=t0 + 350)
    store.submit(hook_report('claude', {'hook_event_name': 'PreToolUse', 'session_id': 'named-t3-block', 'tool_name': 'Read', 'cwd': '/work/t3', 't3_link': link}), observed_at=t0 + 400)
    store.submit(hook_report('claude', {'hook_event_name': 'PermissionRequest', 'agent_id': 'anon-t3', 'tool_name': 'Bash', 'cwd': '/work/other', 't3_link': link}), observed_at=t0 + 450)
    store.submit(hook_report('claude', {'hook_event_name': 'SessionEnd', 'session_id': 'named-t3-block', 'cwd': '/work/t3', 't3_link': link}), observed_at=t0 + 500)

    assert len(store.statuses()) == 4
    blocked_scopes = {blocked_cwd['scope'], blocked_t3['scope']}
    assert all(
        not (event['scope'] in blocked_scopes and event['status']['state'] == 'clear')
        for _, event in store.pending_events('phone')
    )
