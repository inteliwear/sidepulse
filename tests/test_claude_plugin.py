"""The Claude Code plugin reports without SidePulse installed, so it is a standalone script."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from sidepulse.program_status import ProgramState, hook_scope, validate_update
from sidepulse.relay import clean_channel, new_relay_channel

PLUGIN = Path(__file__).resolve().parents[1] / 'plugins' / 'sidepulse'
CODE = 'AbCdEfGhIjKlMnOpQrStUv'


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('sidepulse_plugin_report', PLUGIN / 'scripts' / 'report.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv('CLAUDE_PLUGIN_DATA', str(tmp_path / 'data'))
    monkeypatch.setenv('CLAUDE_PLUGIN_OPTION_LINK_CODE', CODE)
    monkeypatch.delenv('SIDEPULSE_SERVER', raising=False)
    monkeypatch.setattr(module, 'local_daemon_running', lambda: False)
    module.sent = []

    def post(server, channel, body, timeout=4):
        module.sent.append((server, channel, json.loads(body), timeout))
        return 'OK'
    monkeypatch.setattr(module, 'post', post)
    return module


def run(plugin, capsys, **event):
    event.setdefault('session_id', 'session-1')
    with patch('sys.stdin', io.StringIO(json.dumps(event))):
        assert plugin.main() == 0
    assert capsys.readouterr().out == ''  # Claude Code reads hook stdout.


def states(plugin):
    return [update['status']['state'] for _, _, update, _ in plugin.sent]


def test_a_session_is_accounted_by_the_receiving_daemon(plugin, capsys):
    run(plugin, capsys, hook_event_name='SessionStart', source='startup')
    run(plugin, capsys, hook_event_name='UserPromptSubmit', prompt='Fix the flaky relay test')
    run(plugin, capsys, hook_event_name='PreToolUse', tool_name='Bash')
    run(plugin, capsys, hook_event_name='PostToolUse', tool_name='Bash')
    run(plugin, capsys, hook_event_name='PermissionRequest', tool_name='Bash')
    run(plugin, capsys, hook_event_name='Notification', notification_type='permission_prompt',
        message='Claude needs your permission to use Bash')
    run(plugin, capsys, hook_event_name='PostToolUse', tool_name='Bash')
    run(plugin, capsys, hook_event_name='Stop', last_assistant_message='Fixed.\nAll tests pass.')
    run(plugin, capsys, hook_event_name='Notification', notification_type='idle_prompt',
        message='Claude is waiting for your input')
    # Repeated tool events and reminders about a known state are not sent again.
    assert states(plugin) == ['idle', 'working', 'blocked', 'working', 'done']

    state = ProgramState(publisher='receiver')
    for server, channel, update, _ in plugin.sent:
        assert (server, channel) == ('https://bridge.sidepulse.io', CODE)
        assert len(json.dumps(update).encode()) <= 2048
        assert validate_update(update)['scope'] == hook_scope('claude', 'session-1')
        assert state.receive_update('relay-test', update)
    (status,) = state.statuses()
    assert (status.provider, status.session_id, status.mode.value) == ('claude', 'session-1', 'completed')
    assert status.display_name == 'Fix the flaky relay test'
    assert status.message == 'Fixed. All tests pass.'

    run(plugin, capsys, hook_event_name='SessionEnd', reason='other')
    _, _, update, timeout = plugin.sent[-1]
    assert update['status'] == {'state': 'clear'} and timeout < 1.5
    assert state.receive_update('relay-test', update)
    assert state.statuses() == ()


def test_question_and_long_message_fit_the_bridge_limit(plugin, capsys):
    run(plugin, capsys, hook_event_name='PreToolUse', tool_name='AskUserQuestion',
        tool_input={'questions': [{'question': 'Which region?'}]})
    run(plugin, capsys, hook_event_name='PermissionRequest', tool_name='AskUserQuestion')
    run(plugin, capsys, hook_event_name='Stop', last_assistant_message='é' * 5000)
    question, done = (update for _, _, update, _ in plugin.sent)
    assert question['status']['kind'] == 'question' and question['status']['msg'] == 'Which region?'
    assert len(json.dumps(done, ensure_ascii=False, separators=(',', ':')).encode()) <= 2048
    validate_update(done)


@pytest.mark.parametrize('pasted, expected', [
    (CODE, ('https://bridge.sidepulse.io', CODE)),
    (f'  sidepulse link {CODE}\n', ('https://bridge.sidepulse.io', CODE)),
    (f'SIDEPULSE_SERVER=https://example.test/ sidepulse link {CODE}', ('https://example.test', CODE)),
    ('sidepulse link', None),
    ('', None),
])
def test_the_pasted_link_command_is_accepted(plugin, pasted, expected):
    assert plugin.parse_link(pasted) == expected


def test_generated_codes_are_accepted(plugin):
    code = new_relay_channel()
    assert plugin.parse_link(code) == ('https://bridge.sidepulse.io', clean_channel(code))


def test_nothing_is_sent_without_a_code_or_beside_a_local_daemon(plugin, capsys, monkeypatch):
    monkeypatch.setattr(plugin, 'local_daemon_running', lambda: True)
    run(plugin, capsys, hook_event_name='UserPromptSubmit', prompt='hello')
    monkeypatch.setattr(plugin, 'local_daemon_running', lambda: False)
    monkeypatch.delenv('CLAUDE_PLUGIN_OPTION_LINK_CODE')
    run(plugin, capsys, hook_event_name='UserPromptSubmit', prompt='hello')
    run(plugin, capsys, hook_event_name='UserPromptSubmit', prompt='hello', agent_id='sub')
    assert plugin.sent == []
    monkeypatch.setenv('CLAUDE_PLUGIN_OPTION_LINK_CODE', CODE)
    monkeypatch.setattr(plugin, 'local_daemon_running', lambda: True)
    monkeypatch.setenv('SIDEPULSE_PLUGIN_FORCE', '1')
    run(plugin, capsys, hook_event_name='UserPromptSubmit', prompt='hello')
    assert states(plugin) == ['working']


def test_a_failing_bridge_never_fails_the_hook_or_logs_the_code(plugin, capsys, monkeypatch, tmp_path):
    def post(server, channel, body, timeout=4):
        raise OSError(f'cannot reach {server}/api/leds/{channel}')
    monkeypatch.setattr(plugin, 'post', post)
    run(plugin, capsys, hook_event_name='Stop')
    log = (tmp_path / 'data' / 'report.log').read_text()
    assert 'failed: OSError' in log and CODE not in log


def test_every_hook_runs_the_bundled_script():
    manifest = json.loads((PLUGIN / '.claude-plugin' / 'plugin.json').read_text())
    assert manifest['userConfig']['link_code']['sensitive'] is True
    hooks = json.loads((PLUGIN / 'hooks' / 'hooks.json').read_text())['hooks']
    assert {'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PermissionRequest', 'Stop', 'SessionEnd'} <= set(hooks)
    for event, entries in hooks.items():
        (hook,) = entries[0]['hooks']
        assert hook['command'] == 'python3 "${CLAUDE_PLUGIN_ROOT}"/scripts/report.py'
        # A turn or session that ends must be reported before the process can exit.
        assert hook.get('async', False) == (event not in {'Stop', 'SessionEnd'})


REPO = PLUGIN.parents[1]


def install(home, *args):
    env = {**os.environ, 'HOME': str(home), 'SIDEPULSE_RAW_BASE': REPO.as_uri()}
    for name in ('CLAUDE_CONFIG_DIR', 'SIDEPULSE_LINK_CODE', 'SIDEPULSE_HOOK_DIR'):
        env.pop(name, None)
    script = (REPO / 'scripts' / 'claude-hooks.sh').read_text()
    return subprocess.run(['bash', '-s', '--', *args], input=script, text=True, env=env, capture_output=True)


@pytest.mark.skipif(os.name == 'nt' or not shutil.which('curl'), reason='needs bash and curl')
def test_the_setup_script_installs_hooks_once_and_keeps_other_settings(tmp_path):
    settings = tmp_path / '.claude' / 'settings.json'
    settings.parent.mkdir()
    settings.write_text(json.dumps({'env': {'A': '1'}, 'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'true'}]}]}}))
    for _ in range(2):
        result = install(tmp_path, f'sidepulse link {CODE}')
        assert result.returncode == 0, result.stderr
    data = json.loads(settings.read_text())
    assert data['env'] == {'A': '1'}
    assert [len(data['hooks'][event]) for event in ('Stop', 'SessionStart', 'PreToolUse')] == [2, 1, 1]
    installed = tmp_path / '.claude' / 'sidepulse'
    assert (installed / 'report.py').read_text() == (PLUGIN / 'scripts' / 'report.py').read_text()
    assert (installed / 'link-code').stat().st_mode & 0o077 == 0

    # The installed copy finds the saved code and keeps its log beside itself.
    command = data['hooks']['Stop'][-1]['hooks'][0]['command']
    probe = ('import importlib.util as u, sys; s = u.spec_from_file_location("r", sys.argv[1]); '
             'm = u.module_from_spec(s); s.loader.exec_module(m); print(m.configured_link(), m.data_dir())')
    env = {k: v for k, v in os.environ.items() if not k.startswith(('CLAUDE_PLUGIN', 'SIDEPULSE'))}
    out = subprocess.run(['python3', '-c', probe, command.split(' ', 1)[1]], env=env, text=True, capture_output=True).stdout
    assert out.strip() == f"('https://bridge.sidepulse.io', '{CODE}') {installed.resolve() / 'data'}"


@pytest.mark.skipif(os.name == 'nt' or not shutil.which('curl'), reason='needs bash and curl')
def test_a_failed_setup_never_fails_the_session_start(tmp_path):
    env_home = tmp_path / 'home'
    env_home.mkdir()
    env = {**os.environ, 'HOME': str(env_home), 'SIDEPULSE_RAW_BASE': (tmp_path / 'missing').as_uri()}
    script = (REPO / 'scripts' / 'claude-hooks.sh').read_text()
    result = subprocess.run(['bash', '-s', '--', CODE], input=script, text=True, env=env, capture_output=True)
    assert result.returncode == 0 and 'will not be reported' in result.stderr
    assert not (env_home / '.claude' / 'settings.json').exists()
