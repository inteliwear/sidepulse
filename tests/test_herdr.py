import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from sidepulse import herdr
from sidepulse.program_adapter import hook_report
from sidepulse.program_status import ProgramState, session_link_identity
from sidepulse.program_transport import ProgramServer, daemon_command
from sidepulse.terminal_wrap import StatusForwarder

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='Herdr uses Unix sockets')


@pytest.fixture
def integration(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path))
    monkeypatch.setenv('HERDR_SOCKET_PATH', str(tmp_path / 'herdr.sock'))
    monkeypatch.setenv('HERDR_PANE_ID', 'w1:p1')
    monkeypatch.setenv('HERDR_PLUGIN_STATE_DIR', str(tmp_path))
    monkeypatch.delenv('HERDR_PLUGIN_EVENT_JSON', raising=False)
    state = ProgramState(publisher='test-publisher')
    server = ProgramServer(state)
    server.start()
    agent = {'terminal_id': 'term-1', 'pane_id': 'w1:p1', 'agent': 'claude',
             'agent_status': 'working', 'agent_session': {'kind': 'id', 'value': 'native'},
             'cwd': str(tmp_path), 'terminal_title_stripped': 'My agent'}
    snapshot = {'agents': [agent], 'panes': [agent]}

    def request(endpoint, method, timeout, **params):
        assert endpoint == os.environ['HERDR_SOCKET_PATH']
        if method == 'pane.get':
            assert params['pane_id'] == 'w1:p1'
            return {'pane': agent}
        assert method == 'session.snapshot'
        return {'snapshot': snapshot}

    monkeypatch.setattr(herdr, '_request', request)
    try:
        yield state, agent, snapshot
    finally:
        server.stop()
        state.close()


def _scope(row):
    return session_link_identity({'session_link': row.session_link})[1]


def _hook(session='native'):
    return hook_report('claude', {'session_id': session, 'hook_event_name': 'PermissionRequest',
                                 'tool_name': 'Bash', 'tool_input': {'command': 'pwd'}})


@pytest.mark.parametrize('direct_first', [False, True])
def test_hook_and_herdr_share_one_forwarded_scope(integration, direct_first):
    state, agent, snapshot = integration
    hook = _hook()
    if direct_first:
        state.submit(hook)
    herdr.sync()
    if not direct_first:
        state.submit(hook)
    row, = state.statuses()
    assert row.session_id == 'native'
    assert row.mode.value == 'waiting_for_input'
    assert _scope(row) == hook['scope']

    # The shell keeps its inherited pane alias after moving across workspaces.
    agent['pane_id'] = 'w2:p3'
    agent['agent_status'] = 'idle'
    herdr.sync()
    assert state.statuses() == (row,)
    (_, update), = state.pending_events('phone')
    assert update['scope'] == hook['scope']
    assert update['status']['kind'] == 'permission'

    snapshot['panes'].clear()
    snapshot['agents'].clear()
    herdr.sync()
    assert not state.statuses()
    (_, update), = state.pending_events('phone')
    assert update['status'] == {'state': 'clear'}


def test_herdr_reports_unhooked_agents_and_clears_released_pane(integration):
    state, agent, snapshot = integration
    agent.update(agent='pi', agent_session=None, agent_status='blocked')
    herdr.sync()
    row, = state.statuses()
    assert row.provider == 'pi'
    assert row.mode.value == 'waiting_for_input'
    herdr.sync()
    assert state.statuses() == (row,)

    agent['agent_status'] = 'done'
    herdr.sync()
    assert state.statuses()[0].mode.value == 'completed'
    snapshot['agents'].clear()
    herdr.sync()
    assert not state.statuses()


def test_release_event_clears_direct_status(integration, monkeypatch):
    state, _, snapshot = integration
    state.submit(_hook())
    snapshot['agents'].clear()
    # A temporarily undetected agent can still be reporting via direct hooks.
    herdr.sync()
    assert state.statuses()
    monkeypatch.setenv('HERDR_PLUGIN_EVENT_JSON',
                       '{"event":"pane_agent_detected","data":{"pane_id":"w1:p1","released":true}}')
    herdr.sync()
    assert not state.statuses()
    view = daemon_command({"type": "get_state"})["snapshot"]
    assert view["aggregate"]["mode"] == "idle_ready"
    assert [(row["session_id"], row["mode"]) for row in view["stale_statuses"]] == [("native", "completed")]
    events = state.pending_events("phone")
    assert events[-1][1]["status"] == {"state": "clear"}
    herdr.sync()
    assert state.pending_events("phone") == events

    # Reopening the pane starts a live row and replaces the retained entry.
    state.submit(_hook())
    view = daemon_command({"type": "get_state"})["snapshot"]
    assert [row["session_id"] for row in view["statuses"]] == ["native"]
    assert not view["stale_statuses"]


def test_reused_pane_does_not_keep_direct_status_for_previous_agent(integration):
    state, agent, _ = integration
    state.submit(_hook())
    agent.update(agent_session={'kind': 'id', 'value': 'next'})
    herdr.sync()
    row, = state.statuses()
    assert row.session_id == 'next'
    assert row.mode.value == 'working'


@pytest.mark.parametrize('occupant', ['worker', 'closed-worker', 'ordinary'])
def test_suppressed_codex_worker_stays_hidden_across_herdr_sync(integration, tmp_path, occupant):
    state, agent, _ = integration
    agent.update(agent='codex', agent_session={'kind': 'id', 'value': 'worker'})
    herdr.sync()
    row, = state.statuses()
    pane = _scope(row)
    assert row.session_id == 'worker'

    if occupant == 'closed-worker':
        state.submit({'v': 1, 'type': 'program_status', 'scope': pane, 'status': {'state': 'clear'},
                      'context': {'event_name': 'SessionClosed'}})
        assert state.statuses(include_closed=True)[0].session_id == 'worker'
    elif occupant == 'ordinary':
        state.submit(hook_report('codex', {'session_id': 'ordinary', 'hook_event_name': 'UserPromptSubmit',
                                           'prompt': 'Run the tests'}))
        assert state.statuses()[0].session_id == 'ordinary'

    # A second publisher can report the same native session and pane identifiers.
    state.receive_update('peer', {'v': 1, 'type': 'program_status', 'publisher': state.publisher,
                                  'scope': pane, 'seq': 1, 'updated_at': 1, 'status': {'state': 'working'},
                                  'context': {'provider': 'codex', 'session_id': 'worker'}})
    remote = next(row for row in state.statuses() if row.origin == 'peer')
    transcript = tmp_path / 'worker.jsonl'
    transcript.write_text(json.dumps({'type': 'session_meta', 'payload': {
        'id': 'worker', 'source': {'internal': 'memory_consolidation'},
    }}) + '\n')
    state.submit(hook_report('codex', {'session_id': 'worker', 'hook_event_name': 'PreToolUse',
                                       'tool_name': 'exec_command', 'transcript_path': str(transcript)}))
    state.submit(hook_report('codex', {'session_id': 'worker', 'hook_event_name': 'PostToolUse',
                                       'tool_name': 'exec_command'}))
    expected = ['ordinary', 'worker'] if occupant == 'ordinary' else ['worker']
    assert [row.session_id for row in state.statuses(include_closed=True)] == expected
    herdr.sync()
    rows = state.statuses(include_closed=True)
    assert [row.session_id for row in rows] == expected
    assert remote in rows
    pane_updates = [event for _, event in state.pending_events('phone', local_only=True) if event['scope'] == pane]
    assert [update['status']['state'] for update in pane_updates] == ['working' if occupant == 'ordinary' else 'clear']


def test_wrapped_osc_uses_pane_scope(integration):
    state, _, _ = integration
    herdr.sync()
    forwarder = StatusForwarder('wrap-test', submit=lambda value, **kwargs: state.submit(value))
    forwarder.start()
    try:
        forwarder.publish({'app': 'claude-code', 'state': 'error', 'msg': 'More detail'})
    finally:
        forwarder.close()
    row, = state.statuses()
    assert _scope(row) == herdr.current_pane_scope()
    assert row.message == 'More detail'
    state.submit(_hook())
    herdr.sync()
    row, = state.statuses()
    assert row.mode.value == 'waiting_for_input'


def test_outside_hook_and_named_servers_are_independent(integration, monkeypatch):
    state, _, _ = integration
    herdr.sync()
    local_scope = herdr.current_pane_scope()
    socket_path = os.environ['HERDR_SOCKET_PATH']
    monkeypatch.setenv('HERDR_SOCKET_PATH', socket_path + '.other')
    herdr.sync()
    assert local_scope != herdr.current_pane_scope()
    monkeypatch.delenv('HERDR_PANE_ID')
    state.submit(_hook())
    assert len(state.statuses()) == 3


def test_native_codex_idle_releases_only_its_own_pane_plan(integration, monkeypatch):
    state, agent, _ = integration
    monkeypatch.chdir(agent['cwd'])
    scope = herdr.current_pane_scope()
    other_scope = herdr.terminal_scope(herdr.server_prefix(os.environ['HERDR_SOCKET_PATH']), 'other')
    dismissed = threading.Event()

    def submit(value, **kwargs):
        reply = state.submit(value)
        if value.get('context', {}).get('event_name') == 'PlanDismissed':
            dismissed.set()
        return reply

    forwarder = StatusForwarder('wrap-test', command=['codex'], query=daemon_command, submit=submit)
    for pane in (scope, other_scope):
        state.submit({'v': 1, 'type': 'program_status', 'scope': pane,
                      'status': {'state': 'blocked', 'kind': 'question', 'app': 'codex'},
                      'context': {'provider': 'codex', 'session_id': pane,
                                  'cwd': agent['cwd'], 'event_name': 'Stop'}})
    forwarder.start()
    try:
        forwarder.publish({'app': 'codex', 'state': 'idle'})
        assert dismissed.wait(2)
    finally:
        forwarder.close()
    assert {_scope(row): row.mode.value for row in state.statuses()} == {
        scope: 'completed', other_scope: 'waiting_for_input',
    }


@pytest.fixture
def setup_service(monkeypatch):
    from sidepulse import service_launch

    calls = []

    def start_service(**kwargs):
        calls.append('service')
        return SimpleNamespace(path=Path('/test/service'), started=True, detail='')

    monkeypatch.setattr(service_launch, 'install_service', start_service)
    return calls


@pytest.mark.parametrize('selection', [['herdr'], ['--agent', 'herdr']])
@pytest.mark.parametrize('running', [False, True])
def test_setup_registers_plugin_and_syncs_only_a_running_server(selection, running, setup_service, monkeypatch, capsys):
    from sidepulse.cli import sidepulse_main

    monkeypatch.setenv('HERDR_BIN_PATH', '/path/to/herdr')

    def cli(executable, *args):
        assert executable == '/path/to/herdr'
        setup_service.append(args)
        return '{"running": true}' if running else '{"running": false}'

    checks = []

    def query(_command):
        checks.append("socket")
        if len(checks) == 1:
            raise herdr.StatusError("service still starting")
        setup_service.append("ready")
        return {"ok": True}

    monkeypatch.setattr(herdr, '_cli', cli)
    monkeypatch.setattr(herdr, 'daemon_command', query)
    assert sidepulse_main(['setup', *selection, '--no-sd-eject-guard', '--no-status-bar']) == 0
    assert setup_service[:3] == ['service', ('plugin', 'link', str(herdr.PLUGIN_DIR)), ('status', 'server', '--json')]
    assert setup_service[3:] == (["ready", ('plugin', 'action', 'invoke', 'sidepulse.status.sync')] if running else [])
    assert len(checks) == (2 if running else 0)
    assert ('Initial sync requested' if running else 'sync when Herdr starts') in capsys.readouterr().out


@pytest.mark.parametrize('selection', [[], ['--agent', 'codex', '--agent', 'herdr']])
def test_setup_returns_failure_when_herdr_registration_fails(selection, setup_service, monkeypatch, capsys):
    from sidepulse import cli

    def fail(**kwargs):
        setup_service.append('plugin')
        raise herdr.StatusError('registration rejected')

    monkeypatch.setattr(cli, 'install_hook_results', lambda args: [])
    monkeypatch.setattr(herdr, 'executable_path', lambda: '/test/herdr')
    monkeypatch.setattr(herdr, 'configure_plugin', fail)
    assert cli.sidepulse_main(['setup', *selection, '--no-sd-eject-guard', '--no-status-bar']) == 1
    assert setup_service == ['service', 'plugin']
    assert 'registration rejected' in capsys.readouterr().err


@pytest.mark.parametrize(('selection', 'exit_code'), [([], 0), (['herdr'], 1), (['--agent', 'herdr'], 1)])
def test_setup_skips_missing_herdr_only_when_it_is_not_explicitly_selected(selection, exit_code, setup_service, monkeypatch):
    from sidepulse import cli

    monkeypatch.setattr(cli, 'install_hook_results', lambda args: [])
    monkeypatch.setattr(herdr, 'executable_path', lambda: None)
    assert cli.sidepulse_main(['setup', *selection, '--no-sd-eject-guard', '--no-status-bar']) == exit_code
    assert setup_service == ['service']


def test_monitors_only_enabled_remote_machines_and_preserves_disconnect(monkeypatch):
    import json
    import subprocess

    from sidepulse import herdr_remote
    from sidepulse.session_actions import default_session_open_target

    machines = [
        {"id": "a", "label": "Machine A", "enabled": True},
        {"id": "b", "label": "Machine B", "enabled": True},
        {"id": "off", "label": "Disabled", "enabled": False},
    ]
    reports = {
        "a": {"terminal_id": "pane", "agent": "claude", "agent_status": "working",
              "agent_session": {"kind": "id", "value": "session"}},
        "b": {"terminal_id": "pane", "agent": "claude", "agent_status": "idle",
              "agent_session": {"kind": "id", "value": "session"}},
    }
    plugin = {"enabled": True}
    calls = []
    unreachable = set()
    now = [100.]

    def cli(executable, *args, timeout, stdin):
        assert stdin == subprocess.DEVNULL
        if args == ("machine", "list", "--json"):
            return json.dumps(machines)
        flag, machine, *command = args
        assert flag == "--machine" and command == ["agent", "list"] and machine != "off"
        calls.append(machine)
        if machine in unreachable:
            raise subprocess.TimeoutExpired(command, timeout)
        return json.dumps({"result": {"agents": [reports[machine]] if machine in reports else []}})

    monkeypatch.setattr(herdr_remote, "_cli", cli)
    monkeypatch.setattr(herdr_remote, "_registration", lambda _: plugin)
    monkeypatch.setattr(herdr_remote, "time", SimpleNamespace(monotonic=lambda: now[0]))
    state = ProgramState(publisher="test")
    monitor = herdr_remote.RemoteHerdrMonitor("herdr", threading.Event(), state.submit)

    monitor.poll()
    assert calls == ["a", "b"]
    active = {row.origin: row for row in state.statuses()}
    assert set(active) == {"Herdr · Machine A", "Herdr · Machine B"}
    assert active["Herdr · Machine A"].mode.value == "working"
    assert active["Herdr · Machine A"].agent_id != active["Herdr · Machine B"].agent_id
    assert default_session_open_target(active["Herdr · Machine A"]) is None

    previous = state.pending_events("phone")
    monitor.poll()
    assert state.pending_events("phone") == previous

    # Idle should still gain the disconnected label, and working must stop driving output.
    unreachable.update(("a", "b"))
    monitor.poll()
    assert {(row.origin, row.mode.value) for row in state.statuses()} == {
        ("Herdr · Machine A · Disconnected", "idle_ready"),
        ("Herdr · Machine B · Disconnected", "idle_ready"),
    }
    assert len(state.statuses(include_closed=True)) == 2
    previous_calls = list(calls)
    monitor.poll()
    assert calls == previous_calls

    unreachable.clear()
    now[0] += herdr_remote.RETRY_SECONDS
    monitor.poll()
    assert {(row.origin, row.mode.value) for row in state.statuses()} == {
        ("Herdr · Machine A", "working"),
        ("Herdr · Machine B", "idle_ready"),
    }

    del reports["a"]
    monitor.poll()
    assert [row.origin for row in state.statuses()] == ["Herdr · Machine B"]
    assert len(state.statuses(include_closed=True)) == 2

    plugin["enabled"] = False
    monitor.poll()
    assert not state.statuses()
