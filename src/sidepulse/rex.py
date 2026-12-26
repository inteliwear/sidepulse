"""Forward native OSC 7501 status from the connected Rex server."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

from .program_status import KINDS, SEGMENT, StatusError, identifier, session_link_identity
from .program_transport import daemon_command, submit_status
from .settings import default_config_dir

REX_BIN_ENV = 'SIDEPULSE_REX_BIN'
RETRY_SECONDS = 5
TERMINAL = 'com.superlogical.terminal'
SCOPE_PREFIX = 'rex-block:'
PRIORITY = ('error', 'blocked', 'working', 'done', 'idle')


def rex_command(*args):
    return [os.environ.get(REX_BIN_ENV, 'rex'), '--autostart=false', '--timeout=2s', *args]


def rex_json(*args):
    output = subprocess.check_output(rex_command(*args), text=True, timeout=5)
    return json.loads(output)


def pane_status(records: list[dict]) -> dict:
    """Collapse multiple OSC records in a pane to the state that needs most attention."""
    candidates = (record for record in records if record.get('state') in PRIORITY)
    record = min(candidates, key=lambda row: PRIORITY.index(row['state']), default=None)
    if record is None:
        return {'state': 'clear'}
    status = {'state': record['state']}
    app = record.get('effective_app') or record.get('app')
    if isinstance(app, str) and SEGMENT.fullmatch(app):
        status['app'] = app
    kind = record.get('kind')
    if status['state'] == 'blocked' and isinstance(kind, str) and kind in KINDS:
        status['kind'] = kind
    return status


class RexWatcher:
    def __init__(self, view):
        self.sent: dict[str, dict] = {}
        for row in view['snapshot']['statuses'] + view['snapshot']['stale_statuses']:
            identity = session_link_identity(row)
            if identity and identity[0] == view['publisher'] and identity[1].startswith(SCOPE_PREFIX):
                # Reconcile records left behind if a previous watcher exited abruptly.
                self.sent[identity[1].removeprefix('rex-')] = {}

    def publish(self, block_id: str, status: dict):
        previous = self.sent.get(block_id, {'state': 'clear'})
        if previous == status:
            return
        submit_status({'v': 1, 'type': 'program_status',
                       'scope': identifier(f'rex-{block_id}'), 'status': status,
                       'context': {'origin': 'Rex'}})
        if status['state'] == 'clear':
            self.sent.pop(block_id, None)
        else:
            self.sent[block_id] = status

    def sync_block(self, session_id: str, block_id: str):
        try:
            reply = rex_json('block', 'call', '-s', session_id, '-b', block_id, 'program_status')
        except subprocess.CalledProcessError:
            # A terminal can close or move between listing it and reading its status.
            # Do not replace a known status with clear unless we confirm removal.
            return
        self.publish(block_id, pane_status(reply['records']))

    def sync(self):
        blocks = {}
        for session in rex_json('ls', '--json')['sessions']:
            session_id = session['session_id']
            for block in rex_json('block', 'ls', '-s', session_id, '--json')['blocks']:
                if block['creator_name'] == TERMINAL:
                    blocks[block['block_id']] = session_id
        for block_id in self.sent.keys() - blocks.keys():
            self.publish(block_id, {'state': 'clear'})
        for block_id, session_id in blocks.items():
            self.sync_block(session_id, block_id)

    def event(self, event: dict):
        if event['type'] == 'session_destroyed':
            self.sync()
        if event['type'] != 'session_event':
            return
        session = event['payload']
        inner = session['event']
        if inner['type'] == 'block_closed':
            self.publish(inner['payload']['block_id'], {'state': 'clear'})
        elif inner['type'] == 'block_event':
            payload = inner['payload']
            if (payload['creator_name'] == TERMINAL
                    and payload['name'] in ('program_status_changed', 'program_status_removed')):
                self.sync_block(session['session_id'], payload['block_id'])


def watch():
    watcher = RexWatcher(daemon_command({'type': 'get_state'}))
    with subprocess.Popen(rex_command('events', '--all', '--json'), stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, encoding='utf-8') as events:
        try:
            watcher.sync()
            for line in events.stdout:
                watcher.event(json.loads(line))
            raise StatusError('Rex event stream ended; check `rex events --all` and restart the watcher')
        finally:
            if events.poll() is None:
                events.terminate()
            for block_id in tuple(watcher.sent):
                with contextlib.suppress(OSError, StatusError):
                    watcher.publish(block_id, {'state': 'clear'})


def setup_path() -> Path:
    # Login services need the same path even when launched outside the user's shell.
    return default_config_dir(Path.home()) / 'rex-watch'


def configure(*, uninstall: bool, dry_run: bool) -> None:
    if os.name != 'posix':
        raise StatusError('Automatic Rex watching requires macOS or Linux')
    path = setup_path()
    if uninstall:
        if not dry_run:
            path.unlink(missing_ok=True)
        return
    binary = shutil.which('rex')
    if not binary:
        raise StatusError('Rex not found on PATH')
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(Path(binary).absolute()) + '\n', encoding='utf-8')


class RexSupervisor:
    def __init__(self):
        self.process: subprocess.Popen | None = None
        self.next_start = 0.0
        self.binary = None
        if os.name == 'posix':
            try:
                self.binary = setup_path().read_text(encoding='utf-8').rstrip('\n')
            except FileNotFoundError:
                pass
            except (OSError, UnicodeError) as exc:
                print(f'SidePulse Rex configuration: {exc}', file=sys.stderr)

    def sync(self):
        if not self.binary or (self.process is not None and self.process.poll() is None):
            return
        now = time.monotonic()
        if now < self.next_start:
            return
        self.next_start = now + RETRY_SECONDS
        command = [sys.executable]
        if not getattr(sys, 'frozen', False):
            command += ['-m', 'sidepulse']
        env = {**os.environ, REX_BIN_ENV: self.binary}
        # An automatic watcher follows the local default server, not an inherited pane.
        for name in ('REX_SERVER', 'REX_BLOCK'):
            env.pop(name, None)
        self.process = subprocess.Popen([*command, 'rex', 'watch'], env=env)

    def close(self):
        if self.process is None or self.process.poll() is not None:
            return
        self.process.send_signal(signal.SIGINT)
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
