"""Observe Codex approval decisions without participating in approval policy.

PermissionRequest has no invocation ID or corresponding resolution hook. Match
it to an unambiguous PreToolUse command, then read that invocation's decision
from the local runtime log. Unknown log formats leave the ordinary hooks in
charge; they must never clear a different permission or question.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import sqlite3


DECISION = re.compile(
    r'op=ExecApproval \{ id: "([^"\n]+)", turn_id: Some\("([^"\n]+)"\), '
    r'decision: (approved|approved_for_session|denied|abort) \}'
)


def command_identity(line: dict) -> dict | None:
    if line.get('tool_name') != 'Bash':
        return None
    command = line.get('tool_input', {}).get('command') if isinstance(line.get('tool_input'), dict) else None
    turn = line.get('turn_id')
    if not isinstance(command, str) or not isinstance(turn, str) or not turn:
        return None
    return {'turn': turn, 'command': hashlib.sha256(command.encode()).hexdigest(),
            'call': line.get('tool_use_id')}


class CodexApprovals:
    def __init__(self, home: Path | None = None):
        self.home = home or Path(os.getenv('CODEX_SQLITE_HOME') or os.getenv('CODEX_HOME') or Path.home() / '.codex')
        self.calls = OrderedDict()

    def observe(self, report: dict, update: dict) -> None:
        context = update.get('context', {})
        identity = report.get('_codex_command')
        session = context.get('session_id')
        if context.get('provider') != 'codex' or not session or not isinstance(identity, dict):
            return
        turn, command, call = (identity.get(key) for key in ('turn', 'command', 'call'))
        if not all(isinstance(value, str) and value for value in (turn, command)):
            return
        key = (session, turn, command)
        event = context.get('event_name')
        if event == 'PreToolUse' and isinstance(call, str) and call:
            self.calls[(key, call)] = None
            while len(self.calls) > 4096:
                self.calls.popitem(last=False)
        elif event == 'PostToolUse' and isinstance(call, str):
            self.calls.pop((key, call), None)
        elif event == 'PermissionRequest' and update['status'].get('kind') == 'permission':
            candidates = [invocation for (signature, invocation) in self.calls if signature == key]
            if len(candidates) == 1:
                # A sibling may temporarily take over the displayed session.
                # Its later hook timestamp must not hide an earlier decision.
                update['_codex_approval'] = (session, turn, candidates[0], update['updated_at'])

    def poll(self, state) -> None:
        with state.lock:
            pending = [dict(row) for row in state._sessions.values() if '_codex_approval' in row]
        if not pending:
            return
        try:
            databases = list(self.home.glob('logs_*.sqlite'))
            if not databases:
                return
            path = max(databases, key=lambda path: path.stat().st_mtime_ns)
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.05)) as db:
                db.execute('PRAGMA query_only=ON')
                for row in pending:
                    session, turn, call, requested_at = row['_codex_approval']
                    records = db.execute(
                        'SELECT ts, ts_nanos, feedback_log_body FROM logs '
                        'WHERE thread_id = ? AND ts >= ? AND target = ? '
                        'AND feedback_log_body LIKE ? ORDER BY ts DESC, ts_nanos DESC, id DESC LIMIT 256',
                        (session, requested_at // 1000, 'codex_core::session::handlers',
                         '%op=ExecApproval {%'),
                    )
                    for seconds, nanos, body in records:
                        match = DECISION.search(body or '')
                        if (not match or match.group(1, 2) != (call, turn)
                                or seconds * 1000 + nanos // 1_000_000 < requested_at):
                            continue
                        # Compare under the submit lock: a new wait, question,
                        # completion, or interruption always wins over this read.
                        with state.lock:
                            key = ('local', state.publisher, row['scope'])
                            current = state._sessions.get(key)
                            if current is None or current['seq'] != row['seq']:
                                break
                            approved = match.group(3).startswith('approved')
                            status = {key: value for key, value in row['status'].items()
                                      if key not in {'kind', 'msg', 'id'}}
                            status['state'] = 'working'
                            state.submit({'v': 1, 'type': 'program_status', 'scope': row['scope'],
                                          'status': status, '_hook_permission_action': 'release',
                                          'context': {**row['context'],
                                                      'mode': 'tool_running' if approved else 'working',
                                                      'event_name': 'PermissionResolved'}})
                        break
        except (OSError, sqlite3.Error):
            # Runtime logs are optional and not a stable Codex API.
            return
