"""Translate Herdr agent state into local OSC-style status reports."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from .models import AgentStatus
from .program_adapter import clean_text
from .program_status import (
    CONTEXT_LIMITS, HERDR_EVENT, HERDR_SCOPE, SEGMENT, SESSION_CLOSED_EVENT, StatusError,
    session_link_identity, text,
)
from .program_transport import daemon_command, submit_status
from .providers import ProviderConfig

PLUGIN_ID = 'sidepulse.status'
PLUGIN_DIR = Path(__file__).with_name('resources') / 'herdr'
STATES = {'working': 'working', 'blocked': 'blocked', 'idle': 'idle', 'done': 'done'}


def _digest(value: str) -> str:
    return hashlib.sha256(os.fsencode(value)).hexdigest()[:32]


def server_prefix(endpoint: str) -> str:
    return 'herdr-' + _digest(os.path.realpath(endpoint)) + '-'


def terminal_scope(prefix: str, terminal_id: str) -> str:
    return prefix + _digest(terminal_id)


def _request(endpoint: str, method: str, timeout: float, **params) -> dict:
    limit = 8 * 1024 * 1024
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(endpoint)
        connection.sendall(json.dumps({'id': 'sidepulse', 'method': method, 'params': params}).encode() + b'\n')
        with connection.makefile('rb') as stream:
            line = stream.readline(limit + 1)
    if not line or len(line) > limit:
        raise StatusError('Invalid Herdr socket response size')
    reply = json.loads(line)
    if not isinstance(reply, dict) or not isinstance(reply.get('result'), dict):
        raise StatusError(f'Herdr {method} did not return a result')
    return reply['result']


def current_pane_scope() -> str | None:
    """Resolve inherited pane IDs, including aliases after a cross-workspace move."""
    endpoint, pane_id = os.getenv('HERDR_SOCKET_PATH'), os.getenv('HERDR_PANE_ID')
    if not endpoint or not pane_id or os.name != 'posix':
        return None
    pane = _request(endpoint, 'pane.get', .2, pane_id=pane_id).get('pane')
    terminal_id = pane.get('terminal_id') if isinstance(pane, dict) else None
    if not isinstance(terminal_id, str) or not terminal_id:
        raise StatusError('Herdr pane has no terminal ID')
    return terminal_scope(server_prefix(endpoint), terminal_id)


def _native_id(agent: dict) -> str | None:
    native = agent.get('agent_session')
    if isinstance(native, dict) and native.get('kind') == 'id':
        return native.get('value')
    return None


def live_pane_identity(status: AgentStatus) -> tuple[str, str] | None:
    if status.is_remote_herdr or status.event_name in {'SessionEnd', SESSION_CLOSED_EVENT}:
        return None
    identity = session_link_identity({'session_link': status.session_link})
    return identity if identity and HERDR_SCOPE.fullmatch(identity[1]) else None


def focus_pane(status: AgentStatus, identity: tuple[str, str]) -> tuple[int | None, str, str]:
    """Resolve the server and stable terminal again at click time. Pane IDs can move."""
    publisher, scope = identity
    executable = executable_path()
    view = daemon_command({'type': 'get_state'})
    if not executable or view['publisher'] != publisher:
        raise StatusError('This session is not available in local Herdr.')
    rows = view['snapshot']['statuses'] + view['snapshot']['stale_statuses']
    if not any(session_link_identity(row) == identity and row.get('session_id') == status.session_id
               and row.get('event_name') not in {'SessionEnd', SESSION_CLOSED_EVENT} for row in rows):
        raise StatusError('That Herdr session has ended or changed.')
    sessions = json.loads(_cli(executable, 'session', 'list', '--json', timeout=1))['sessions']
    for session in sessions:
        endpoint = session['socket_path']
        prefix = server_prefix(endpoint)
        if not session.get('running') or not scope.startswith(prefix):
            continue
        snapshot = _request(endpoint, 'session.snapshot', .5)['snapshot']
        for agent in snapshot['agents']:
            terminal_id = agent['terminal_id']
            if terminal_scope(prefix, terminal_id) != scope:
                continue
            native_id = _native_id(agent)
            # Some agents expose their native ID only to the direct hook.
            if agent.get('agent') != status.provider or (native_id and native_id != status.session_id):
                raise StatusError('That Herdr pane is no longer running the selected session.')
            pane_id = agent['pane_id']
            pane = _request(endpoint, 'pane.focus', .5, pane_id=pane_id)['pane']
            if pane['terminal_id'] != terminal_id or pane.get('agent') != status.provider or _native_id(pane) != native_id:
                raise StatusError('The Herdr session changed while opening it.')
            # The outer client may be detached. A direct attach still targets
            # this exact terminal, without launching a second agent.
            args = [executable]
            if not session.get('default'):
                args.extend(['--session', session['name']])
            command = shlex.join([*args, 'terminal', 'attach', terminal_id])
            label = next((w.get('label') for w in snapshot['workspaces']
                          if w['workspace_id'] == pane['workspace_id']), None)
            title = f'{socket.gethostname()}: {label}' if label else ''
            try:
                pid = _request(endpoint, 'pane.process_info', .5, pane_id=pane_id)['process_info']['shell_pid']
            except (KeyError, OSError, TypeError, ValueError):
                pid = None
            return pid, title, command
    raise StatusError('That Herdr pane is no longer available.')


def _codex_update_prompt(agent: dict, explain: Callable[[str], dict]) -> bool:
    """Herdr classifies the CLI upgrade picker as blocked before Codex resumes."""
    pane_id = agent.get('pane_id')
    if (agent['agent'] != 'codex' or agent['agent_status'] != 'blocked'
            or not isinstance(pane_id, str) or not pane_id):
        return False
    try:
        info = explain(pane_id)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        # Without a positive match, keep real questions and approvals visible.
        return False
    rule = info.get('matched_rule') if isinstance(info, dict) else None
    return isinstance(rule, dict) and rule.get('id') == 'startup_update'


def _agent_report(scope: str, agent: dict, *, explain: Callable[[str], dict]) -> dict:
    provider = clean_text(agent['agent'], CONTEXT_LIMITS['provider'])
    status = {'state': STATES[agent['agent_status']]}
    app = 'claude-code' if provider == 'claude' else provider
    if SEGMENT.fullmatch(app):
        status['app'] = app
    context = {'provider': provider, 'event_name': HERDR_EVENT, 'origin': 'Herdr'}
    title = agent.get('title') or agent.get('terminal_title_stripped')
    if isinstance(title, str) and title:
        status['title'] = clean_text(title, 192)
        context.update(title=clean_text(title, CONTEXT_LIMITS['title']), title_source='session')
    for field, value in (('session_id', _native_id(agent)), ('cwd', agent.get('foreground_cwd') or agent.get('cwd'))):
        if isinstance(value, str) and value:
            try:
                context[field] = text(value, CONTEXT_LIMITS[field], field)
            except StatusError:
                pass
    report = {'v': 1, 'type': 'program_status', 'scope': scope, 'status': status, 'context': context}
    if _codex_update_prompt(agent, explain):
        status['state'] = 'idle'
        report['_idle_resume'] = True
    return report


def _reconcile(endpoint: str) -> None:
    prefix = server_prefix(endpoint)
    view = daemon_command({'type': 'get_state'})
    rows = view['snapshot']['statuses'] + view['snapshot']['stale_statuses']
    existing = {}
    for row in rows:
        if row.get('event_name') == SESSION_CLOSED_EVENT:
            continue
        identity = session_link_identity(row)
        if identity and identity[0] == view['publisher'] and identity[1].startswith(prefix):
            existing[identity[1]] = row

    snapshot = _request(endpoint, 'session.snapshot', 1).get('snapshot')
    if not isinstance(snapshot, dict) or not all(isinstance(snapshot.get(key), list) for key in ('panes', 'agents')):
        raise StatusError('Invalid Herdr session snapshot')
    panes = {terminal_scope(prefix, pane['terminal_id']): pane for pane in snapshot['panes']}
    agents = {terminal_scope(prefix, agent['terminal_id']): agent for agent in snapshot['agents']
              if agent.get('agent')}

    event = json.loads(os.environ.get('HERDR_PLUGIN_EVENT_JSON', '{}')).get('data', {})
    ended = event.get('released') is True or event.get('type') == 'pane_exited'
    pane_ended = event.get('pane_id') if ended else None
    for scope, row in existing.items():
        pane = panes.get(scope)
        if scope in agents or (pane and pane['pane_id'] != pane_ended and row['event_name'] != HERDR_EVENT):
            continue
        # If a direct report arrived after get_state, leave it for the next sync.
        submit_status({'v': 1, 'type': 'program_status', 'scope': scope,
                       'seq': row['seq'] + 1, 'status': {'state': 'clear'},
                       'context': {'event_name': SESSION_CLOSED_EVENT}})

    def explain(pane_id: str) -> dict:
        return _request(endpoint, 'agent.explain', .3, target=pane_id)['explain']

    for scope, agent in agents.items():
        if agent.get('agent_status') in STATES:
            submit_status(_agent_report(scope, agent, explain=explain))


def sync() -> None:
    import fcntl

    endpoint, state_dir = os.getenv('HERDR_SOCKET_PATH'), os.getenv('HERDR_PLUGIN_STATE_DIR')
    if not endpoint or not state_dir:
        raise StatusError('Run sync via the SidePulse Herdr plugin action')
    # Hook commands run concurrently. Read fresh snapshots in lock order.
    with (Path(state_dir) / (server_prefix(endpoint) + 'sync.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _reconcile(endpoint)


def _cli(
    executable: str, *args: str, env: dict | None = None, timeout: float = 10, stdin: int | None = None,
) -> str:
    result = subprocess.run(
        [executable, *args], stdin=stdin, capture_output=True, text=True, timeout=timeout, env=env,
    )
    if result.returncode:
        raise StatusError(result.stderr.strip() or result.stdout.strip() or f'Herdr exited with {result.returncode}')
    return result.stdout


def executable_path(home: Path | None = None) -> str | None:
    if os.name != 'posix':
        return None
    bin_dirs = [str((home or Path.home()) / '.local' / 'bin'), '/opt/homebrew/bin', '/usr/local/bin']
    path = os.pathsep.join([os.environ.get('PATH', os.defpath), *bin_dirs])
    return os.getenv('HERDR_BIN_PATH') or shutil.which('herdr', path=path)


def _registration(executable: str, *, home: Path | None = None) -> dict | None:
    env = None if home is None else {
        **os.environ, 'HOME': str(home), 'XDG_CONFIG_HOME': str(home / '.config'),
    }
    if env is not None:
        env.pop('HERDR_SOCKET_PATH', None)
        env.pop('HERDR_SESSION', None)
    result = json.loads(_cli(executable, 'plugin', 'list', '--plugin', PLUGIN_ID, '--json', env=env, timeout=2))
    return next((plugin for plugin in result['result']['plugins'] if plugin['plugin_id'] == PLUGIN_ID), None)


def detect_config(home: Path | None = None) -> ProviderConfig:
    executable = executable_path(home)
    if not executable:
        return ProviderConfig('herdr', PLUGIN_DIR / 'herdr-plugin.toml', False, False, (), ())
    try:
        plugin = _registration(executable, home=home)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        plugin = None
    manifest = plugin.get('manifest_path') if plugin else None
    return ProviderConfig('herdr', Path(manifest) if manifest else PLUGIN_DIR / 'herdr-plugin.toml',
                          plugin is not None, bool(plugin and plugin.get('enabled')), (), ())


def configure_plugin(*, uninstall: bool = False, dry_run: bool = False) -> str:
    if os.name != 'posix':
        raise StatusError('The SidePulse Herdr plugin requires macOS or Linux')
    if dry_run:
        action = 'unlink' if uninstall else 'link and sync'
        return f'Would {action} the SidePulse Herdr plugin.'

    executable = executable_path()
    if not executable:
        raise StatusError('Herdr is unavailable. Install Herdr 0.9.3 or newer first.')
    if uninstall:
        if not _registration(executable):
            return 'SidePulse Herdr plugin already removed.'
        _cli(executable, 'plugin', 'unlink', PLUGIN_ID)
        return 'SidePulse Herdr plugin removed.'

    _cli(executable, 'plugin', 'link', str(PLUGIN_DIR))
    status = json.loads(_cli(executable, 'status', 'server', '--json'))
    if status.get('running'):
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    daemon_command({'type': 'get_state'})
                    break
                except StatusError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
            _cli(executable, 'plugin', 'action', 'invoke', PLUGIN_ID + '.sync')
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise StatusError(f'Plugin installed. Could not sync the current Herdr session. {exc}') from exc
        return 'SidePulse Herdr plugin installed. Initial sync requested for the current Herdr session.'
    return 'SidePulse Herdr plugin installed. SidePulse will sync when Herdr starts.'
