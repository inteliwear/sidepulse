import sqlite3

import pytest

from sidepulse.codex_approvals import CodexApprovals
from sidepulse.program_adapter import hook_report
from sidepulse.program_status import ProgramState


@pytest.fixture
def runtime(tmp_path):
    state = ProgramState(publisher='test')
    state.codex_approvals = CodexApprovals(tmp_path)
    db = sqlite3.connect(tmp_path / 'logs_2.sqlite')
    db.execute('CREATE TABLE logs (id INTEGER PRIMARY KEY, ts INTEGER, ts_nanos INTEGER, '
               'thread_id TEXT, target TEXT, feedback_log_body TEXT)')
    yield state, db
    db.close()
    state.close()


def emit(state, event, call=None, command='sleep 60', turn='turn', session='session', tool='Bash'):
    payload = {'hook_event_name': event, 'tool_name': tool, 'session_id': session,
               'turn_id': turn, 'tool_input': {'command': command}}
    if event == 'PermissionRequest':
        payload['tool_input']['description'] = 'Approval reason is not part of command identity'
    if call is not None:
        payload['tool_use_id'] = call
    state.submit(hook_report('codex', payload), observed_at=100_000)


def decision(db, call='call', turn='turn', session='session', value='approved', seconds=101):
    db.execute('INSERT INTO logs(ts,ts_nanos,thread_id,target,feedback_log_body) VALUES(?,?,?,?,?)',
               (seconds, 0, session, 'codex_core::session::handlers',
                f'op=ExecApproval {{ id: "{call}", turn_id: Some("{turn}"), decision: {value} }}'))
    db.commit()


@pytest.mark.parametrize('value,mode', [('approved', 'tool_running'),
                                     ('approved_for_session', 'tool_running'),
                                     ('denied', 'working'), ('abort', 'working')])
def test_resolved_permission_changes_before_tool_finishes_and_forwards(runtime, value, mode):
    state, db = runtime
    emit(state, 'PreToolUse', 'call')
    emit(state, 'PermissionRequest')
    state.codex_approvals.poll(state)
    assert state.statuses()[0].mode.value == 'waiting_for_input'
    decision(db, value=value)
    state.codex_approvals.poll(state)
    assert state.statuses()[0].mode.value == mode
    assert state.statuses()[0].event_name == 'PermissionResolved'
    receiver = ProgramState(publisher='receiver')
    try:
        for _, update in state.pending_events('phone'):
            assert not any(key.startswith('_codex') for key in update)
            receiver.receive_update('desktop', update)
        assert receiver.statuses()[0].mode.value == mode
    finally:
        receiver.close()
    previous = state.pending_events('phone')
    state.codex_approvals.poll(state)
    assert state.pending_events('phone') == previous
    state.submit(hook_report('codex', {'hook_event_name': 'PostToolUse', 'session_id': 'session',
                                      'tool_name': 'Bash', 'tool_use_id': 'call'}))
    assert state.statuses()[0].mode.value == 'working'


@pytest.mark.parametrize('fields', [{'call': 'other'}, {'turn': 'other'}, {'session': 'other'},
                                  {'seconds': 99}, {'value': 'unknown'}])
def test_unrelated_old_or_unknown_decisions_leave_wait(runtime, fields):
    state, db = runtime
    emit(state, 'PreToolUse', 'call')
    emit(state, 'PermissionRequest')
    decision(db, **fields)
    state.codex_approvals.poll(state)
    assert state.statuses()[0].mode.value == 'waiting_for_input'


@pytest.mark.parametrize('event,mode', [('Stop', 'completed'), ('Interrupt', 'idle_ready'),
                                     ('PostToolUse', 'working')])
def test_later_hooks_win(runtime, event, mode):
    state, db = runtime
    emit(state, 'PreToolUse', 'call')
    emit(state, 'PermissionRequest')
    emit(state, event, 'call')
    decision(db)
    state.codex_approvals.poll(state)
    assert state.statuses()[0].mode.value == mode


def test_parallel_command_matches_and_cannot_clear_newer_permission(runtime):
    state, db = runtime
    emit(state, 'PreToolUse', 'call')
    emit(state, 'PreToolUse', 'other', command='other command')
    emit(state, 'PermissionRequest')
    emit(state, 'PermissionRequest', command='other command')
    decision(db)
    state.codex_approvals.poll(state)
    assert state.statuses()[0].mode.value == 'waiting_for_input'
    decision(db, call='other')
    state.codex_approvals.poll(state)
    assert state.statuses()[0].mode.value == 'tool_running'


def test_question_is_not_cleared_by_command_approval(runtime):
    state, db = runtime
    emit(state, 'PreToolUse', 'call')
    emit(state, 'PermissionRequest')
    emit(state, 'PreToolUse', tool='request_user_input_async')
    decision(db)
    state.codex_approvals.poll(state)
    assert state.statuses()[0].mode.value == 'waiting_for_input'


@pytest.mark.parametrize('pre_calls', [[], ['one', 'two']])
def test_missing_or_ambiguous_invocation_falls_back_to_hooks(runtime, pre_calls):
    state, db = runtime
    for call in pre_calls:
        emit(state, 'PreToolUse', call)
    emit(state, 'PermissionRequest')
    decision(db, call='one')
    state.codex_approvals.poll(state)
    assert state.statuses()[0].mode.value == 'waiting_for_input'


def test_missing_or_changed_database_does_not_break_monitoring(runtime):
    state, db = runtime
    emit(state, 'PreToolUse', 'call')
    emit(state, 'PermissionRequest')
    db.execute('DROP TABLE logs')
    db.commit()
    state.codex_approvals.poll(state)
    assert state.statuses()[0].mode.value == 'waiting_for_input'


def test_question_arriving_during_database_read_wins(runtime, monkeypatch):
    from sidepulse import codex_approvals
    state, db = runtime
    emit(state, 'PreToolUse', 'call')
    emit(state, 'PermissionRequest')
    decision(db)
    pattern = codex_approvals.DECISION

    class ConcurrentQuestion:
        def search(self, body):
            emit(state, 'PreToolUse', tool='request_user_input_async')
            return pattern.search(body)

    monkeypatch.setattr(codex_approvals, 'DECISION', ConcurrentQuestion())
    state.codex_approvals.poll(state)
    row, = state.statuses()
    assert row.mode.value == 'waiting_for_input'
    assert row.tool_name == 'request_user_input_async'


def test_sibling_stop_cannot_restore_resolved_permission(runtime):
    state, db = runtime
    emit(state, 'PreToolUse', 'call')
    emit(state, 'PermissionRequest')
    decision(db)
    state.codex_approvals.poll(state)
    assert state.statuses()[0].event_name == 'PermissionResolved'
    state.submit(hook_report('codex', {'hook_event_name': 'SubagentStop',
                                      'session_id': 'session', 'agent_id': 'child'}))
    assert state.statuses()[0].mode.value == 'completed'


def test_restored_parent_keeps_original_decision_time_and_call(runtime):
    state, db = runtime
    emit(state, 'PreToolUse', 'call')
    emit(state, 'PermissionRequest')
    decision(db)
    state.submit(hook_report('codex', {'hook_event_name': 'SubagentStop',
                                      'session_id': 'session', 'agent_id': 'child'}),
                 observed_at=102_000)
    state.codex_approvals.poll(state)
    assert state.statuses()[0].event_name == 'PermissionResolved'


def test_overlapping_approvals_resolve_only_the_matched_owner(runtime):
    state, db = runtime
    emit(state, 'PreToolUse', 'call')
    emit(state, 'PermissionRequest')
    child = {'session_id': 'session', 'agent_id': 'child', 'turn_id': 'turn',
             'tool_name': 'Bash', 'tool_input': {'command': 'sleep 5'}}
    state.submit(hook_report('codex', {**child, 'hook_event_name': 'PreToolUse',
                                      'tool_use_id': 'child-call'}), observed_at=101_000)
    state.submit(hook_report('codex', {**child, 'hook_event_name': 'PermissionRequest'}),
                 observed_at=102_000)
    decision(db, call='child-call', seconds=103)
    state.codex_approvals.poll(state)
    row, = state.statuses()
    assert row.mode.value == 'waiting_for_input'
    assert 'agent_id' not in state.pending_events('observer')[-1][1]['context']
    decision(db, seconds=104)
    state.codex_approvals.poll(state)
    assert state.statuses()[0].event_name == 'PermissionResolved'
