"""Forward native OSC 7501 status from the connected Rex server."""
from __future__ import annotations

import contextlib
import json
import subprocess

from .program_status import KINDS, SEGMENT, StatusError, identifier, session_link_identity
from .program_transport import daemon_command, submit_status

REX = ('rex', '--autostart=false', '--timeout=2s')
TERMINAL = 'com.superlogical.terminal'
SCOPE_PREFIX = 'rex-block:'
PRIORITY = ('error', 'blocked', 'working', 'done', 'idle')


def rex_json(*args):
    output = subprocess.check_output([*REX, *args], text=True, timeout=5)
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
    with subprocess.Popen([*REX, 'events', '--all', '--json'], stdout=subprocess.PIPE,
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
