import os

import pytest

from sidepulse import rex
from sidepulse.cli import build_sidepulse_parser


def event(name, block_id='block:one'):
    return {'type': 'session_event', 'payload': {'session_id': 'session:one', 'event': {
        'type': 'block_event', 'payload': {
            'name': name, 'creator_name': rex.TERMINAL, 'block_id': block_id,
        },
    }}}


def view(*rows):
    return {'publisher': 'local', 'snapshot': {'statuses': list(rows), 'stale_statuses': []}}


def test_rex_watch_command():
    assert build_sidepulse_parser().parse_args(['rex', 'watch']).func.__name__ == 'cmd_rex'


def test_pane_status_keeps_attention_and_drops_text():
    assert rex.pane_status([
        {'state': 'working', 'app': 'pi'},
        {'state': 'blocked', 'effective_app': 'pi', 'kind': 'permission',
         'title': 'Private', 'msg': 'Private'},
    ]) == {'state': 'blocked', 'app': 'pi', 'kind': 'permission'}
    assert rex.pane_status([]) == {'state': 'clear'}


def test_event_updates_and_clears_one_pane(monkeypatch):
    reports = []
    records = [{'state': 'working', 'app': 'pi'}]

    def query(*args):
        assert args == ('block', 'call', '-s', 'session:one', '-b', 'block:one', 'program_status')
        return {'records': records}

    monkeypatch.setattr(rex, 'submit_status', reports.append)
    monkeypatch.setattr(rex, 'rex_json', query)
    watcher = rex.RexWatcher(view())
    watcher.event(event('program_status_changed'))
    watcher.event(event('program_status_changed'))  # Unchanged status isn't sent again.
    records.clear()
    watcher.event(event('program_status_removed'))
    assert [(r['scope'], r['status']) for r in reports] == [
        ('rex-block:one', {'state': 'working', 'app': 'pi'}),
        ('rex-block:one', {'state': 'clear'}),
    ]


def test_initial_sync_preserves_other_sources_and_clears_closed_panes(monkeypatch):
    reports = []
    replies = {
        ('ls', '--json'): {'sessions': [{'session_id': 'session:one'}]},
        ('block', 'ls', '-s', 'session:one', '--json'): {'blocks': [
            {'block_id': 'block:one', 'creator_name': rex.TERMINAL},
            {'block_id': 'block:two', 'creator_name': 'other'},
        ]},
        ('block', 'call', '-s', 'session:one', '-b', 'block:one', 'program_status'):
            {'records': [{'state': 'done', 'app': 'pi'}]},
    }
    monkeypatch.setattr(rex, 'submit_status', reports.append)
    monkeypatch.setattr(rex, 'rex_json', lambda *args: replies[args])
    watcher = rex.RexWatcher(view(
        {'session_link': 'sidepulse://sessions?publisher=local&scope=rex-block:gone'},
        {'session_link': 'sidepulse://sessions?publisher=remote&scope=rex-block:remote'},
        {'session_link': 'sidepulse://sessions?publisher=local&scope=pi-other'},
    ))
    watcher.sync()
    watcher.event({'type': 'session_event', 'payload': {'event': {
        'type': 'block_closed', 'payload': {'block_id': 'block:one'},
    }}})
    assert [(r['scope'], r['status']['state']) for r in reports] == [
        ('rex-block:gone', 'clear'), ('rex-block:one', 'done'), ('rex-block:one', 'clear'),
    ]


@pytest.mark.skipif(os.name != 'posix', reason='Automatic Rex watching requires POSIX')
def test_setup_rex_only_configures_watcher_and_service(tmp_path, monkeypatch):
    from sidepulse import cli, service_launch

    config = tmp_path / 'rex-watch'
    monkeypatch.setattr(rex, 'setup_path', lambda: config)
    monkeypatch.setattr(rex.shutil, 'which', lambda name: '/opt/bin/rex')
    commands = []
    monkeypatch.setattr(cli, 'cmd_sidepulse_service', lambda args: commands.append(args.service_command) or 0)
    monkeypatch.setattr(service_launch, 'service_is_running', lambda: True)

    assert cli.sidepulse_main(['setup', 'rex', '--dry-run']) == 0
    assert not config.exists()
    assert commands == []
    assert cli.sidepulse_main(['setup', 'rex']) == 0
    assert config.read_text().strip() == '/opt/bin/rex'
    assert cli.sidepulse_main(['setup', 'rex', '--uninstall']) == 0
    assert not config.exists()
    assert commands == ['start', 'start']


@pytest.mark.skipif(os.name != 'posix', reason='Automatic Rex watching requires POSIX')
def test_supervisor_opt_in_retry_and_stop(tmp_path, monkeypatch):
    config = tmp_path / 'rex-watch'
    monkeypatch.setattr(rex, 'setup_path', lambda: config)
    monkeypatch.setenv('REX_SERVER', 'inherited')
    monkeypatch.setenv('REX_BLOCK', 'inherited')
    clock = [100.0]
    monkeypatch.setattr(rex.time, 'monotonic', lambda: clock[0])
    started = []

    class Process:
        code = None

        def __init__(self, args, env):
            assert args[-2:] == ['rex', 'watch']
            assert env[rex.REX_BIN_ENV] == '/opt/bin/rex'
            assert 'REX_SERVER' not in env and 'REX_BLOCK' not in env
            started.append(self)

        def poll(self):
            return self.code

        def send_signal(self, signum):
            assert signum == rex.signal.SIGINT
            self.code = 0

        def wait(self, timeout):
            assert self.code == 0

    monkeypatch.setattr(rex.subprocess, 'Popen', Process)
    rex.RexSupervisor().sync()
    assert not started
    config.write_text('/opt/bin/rex\n')
    supervisor = rex.RexSupervisor()
    supervisor.sync()
    supervisor.sync()
    started[0].code = 1
    supervisor.sync()
    assert len(started) == 1
    clock[0] += rex.RETRY_SECONDS
    supervisor.sync()
    assert len(started) == 2
    supervisor.close()
    assert started[1].code == 0
