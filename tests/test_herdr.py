import json
import os
import shlex
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from sidepulse import herdr
from sidepulse.program_adapter import hook_report
from sidepulse.program_presentation import ProgramMonitor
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


def test_codex_update_picker_is_inactive_but_questions_still_show(integration, monkeypatch):
    state, agent, _ = integration
    agent.update(agent='codex', agent_status='blocked')
    request = herdr._request
    rule = 'startup_update'

    def explain(endpoint, method, timeout, **params):
        if method != 'agent.explain':
            return request(endpoint, method, timeout, **params)
        assert params == {'target': agent['pane_id']}
        if rule is None:
            raise herdr.StatusError('Unavailable')
        return {'explain': {'agent': 'codex', 'matched_rule': {'id': rule}}}

    monkeypatch.setattr(herdr, '_request', explain)
    monitor = ProgramMonitor(state)
    herdr.sync()
    snapshot = monitor.snapshot()
    assert not snapshot.statuses
    assert snapshot.aggregate.mode.value == 'idle_ready'
    assert snapshot.stale_statuses[0].mode.value == 'idle_ready'
    assert state.pending_events('phone')[-1][1]['status']['state'] == 'idle'

    # A missing explanation must never suppress a potential approval.
    for rule in (None, 'startup_update', 'live_strong_blocker'):
        herdr.sync()
        assert monitor.snapshot().aggregate.mode.value == (
            'idle_ready' if rule == 'startup_update' else 'waiting_for_input'
        )
    state.submit(hook_report('codex', {'session_id': 'native', 'hook_event_name': 'PermissionRequest'}))
    rule = 'startup_update'
    herdr.sync()
    assert monitor.snapshot().aggregate.representative.event_name == 'PermissionRequest'


def test_focus_uses_stable_terminal_across_moves_and_refuses_reused_pane(integration, monkeypatch):
    state, agent, snapshot = integration
    state.submit(_hook())
    row, = state.statuses()
    identity = herdr.live_pane_identity(row)
    endpoint = os.environ['HERDR_SOCKET_PATH']
    sessions = [{'running': True, 'socket_path': endpoint + '.other', 'name': 'other'},
                {'running': True, 'socket_path': endpoint, 'name': 'work'}]
    monkeypatch.setattr(herdr, 'executable_path', lambda: '/test/bin/herdr')
    monkeypatch.setattr(herdr, '_cli', lambda *args, **kwargs: json.dumps({'sessions': sessions}))
    snapshot['agents'].insert(0, {**agent, 'terminal_id': 'lookalike'})
    snapshot['workspaces'] = [{'workspace_id': 'w2', 'label': 'project'}]
    agent.update(workspace_id='w2', pane_id='w2:p7')
    focused = []

    def request(path, method, timeout, **params):
        assert path == endpoint
        if method == 'session.snapshot':
            return {'snapshot': snapshot}
        assert params == {'pane_id': 'w2:p7'}
        if method == 'pane.focus':
            focused.append(params['pane_id'])
            return {'pane': agent}
        assert method == 'pane.process_info'
        return {'process_info': {'shell_pid': 123}}

    monkeypatch.setattr(herdr, '_request', request)
    pid, title, attach = herdr.focus_pane(row, identity)
    assert pid == 123 and title.endswith(': project')
    assert shlex.split(attach) == ['/test/bin/herdr', '--session', 'work', 'terminal', 'attach', 'term-1']
    agent['agent_session'] = {'kind': 'id', 'value': 'different'}
    with pytest.raises(herdr.StatusError):
        herdr.focus_pane(row, identity)
    snapshot['agents'].remove(agent)
    with pytest.raises(herdr.StatusError):
        herdr.focus_pane(row, identity)
    assert focused == ['w2:p7']


@pytest.mark.parametrize('direct_first', [False, True])
@pytest.mark.parametrize('activity', ['hook', 'herdr'])
def test_idle_restore_waits_for_activity_from_either_source(integration, direct_first, activity):
    state, agent, _ = integration
    agent['agent_status'] = 'idle'
    resume = hook_report('claude', {'session_id': 'native', 'hook_event_name': 'SessionStart',
                                    'source': 'resume'})
    if direct_first:
        state.submit(resume)
    herdr.sync()
    if not direct_first:
        state.submit(resume)
    herdr.sync()
    view = daemon_command({'type': 'get_state'})['snapshot']
    assert not view['statuses']
    assert view['aggregate']['active_count'] == 0
    assert [row['session_id'] for row in view['stale_statuses']] == ['native']

    if activity == 'hook':
        state.submit(_hook())
        herdr.sync()
    else:
        agent['agent_status'] = 'blocked'
        herdr.sync()
    view = daemon_command({'type': 'get_state'})['snapshot']
    assert [(row['session_id'], row['mode']) for row in view['statuses']] == [('native', 'waiting_for_input')]
    assert not view['stale_statuses']


def test_late_resume_does_not_hide_an_active_pane(integration):
    state, _, _ = integration
    herdr.sync()
    state.submit(hook_report('claude', {'session_id': 'native', 'hook_event_name': 'SessionStart',
                                        'source': 'resume'}))
    row, = ProgramMonitor(state).snapshot().statuses
    assert row.mode.value == 'working'


def test_fresh_start_after_herdr_discovery_is_visible(integration):
    state, agent, _ = integration
    agent['agent_status'] = 'idle'
    herdr.sync()
    state.submit(hook_report('claude', {'session_id': 'native', 'hook_event_name': 'SessionStart',
                                        'source': 'startup'}))
    row, = ProgramMonitor(state).snapshot().statuses
    assert row.session_id == 'native'


def test_idle_herdr_pane_stays_hidden_through_rename_and_close(integration):
    state, agent, snapshot = integration
    agent['agent_status'] = 'idle'
    herdr.sync()
    agent['terminal_title_stripped'] = 'Restored title'
    herdr.sync()
    assert not ProgramMonitor(state).snapshot().statuses
    snapshot['panes'].clear()
    snapshot['agents'].clear()
    herdr.sync()
    assert not state.statuses(include_closed=True)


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


def test_remote_codex_update_does_not_mask_a_later_approval(monkeypatch):
    from sidepulse import herdr_remote

    rule = 'startup_update'

    def cli(executable, *args, **kwargs):
        if args == ('machine', 'list', '--json'):
            return json.dumps([{'id': 'machine', 'label': 'Remote', 'enabled': True}])
        if args == ('--machine', 'machine', 'agent', 'list'):
            return json.dumps({'result': {'agents': [
                {'terminal_id': 'term', 'pane_id': 'w1:p2', 'agent': 'codex', 'agent_status': 'blocked'},
            ]}})
        assert args == ('--machine', 'machine', 'agent', 'explain', 'w1:p2', '--json')
        return json.dumps({'matched_rule': {'id': rule}})

    monkeypatch.setattr(herdr_remote, '_cli', cli)
    monkeypatch.setattr(herdr_remote, '_registration', lambda _: {'enabled': True})
    state = ProgramState(publisher='test')
    remote = herdr_remote.RemoteHerdrMonitor('herdr', threading.Event(), state.submit)
    remote.poll()
    assert not ProgramMonitor(state).snapshot().statuses
    rule = 'trust_directory'
    remote.poll()
    assert ProgramMonitor(state).snapshot().aggregate.mode.value == 'waiting_for_input'


def test_monitors_only_enabled_remote_machines_and_preserves_disconnect(monkeypatch):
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
    snapshot = ProgramMonitor(state).snapshot()
    assert [row.origin for row in snapshot.statuses] == ["Herdr · Machine A"]
    assert [row.origin for row in snapshot.stale_statuses] == ["Herdr · Machine B"]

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
    assert [row.origin for row in ProgramMonitor(state).snapshot().statuses] == [
        "Herdr · Machine A · Disconnected",
    ]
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

    reports["b"]["agent_status"] = "working"
    monitor.poll()
    reports["b"]["agent_status"] = "idle"
    monitor.poll()
    assert len(ProgramMonitor(state).snapshot().statuses) == 2

    del reports["a"]
    monitor.poll()
    assert [row.origin for row in state.statuses()] == ["Herdr · Machine B"]
    assert len(state.statuses(include_closed=True)) == 2

    plugin["enabled"] = False
    monitor.poll()
    assert not state.statuses()
