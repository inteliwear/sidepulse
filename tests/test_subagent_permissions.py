"""Keep sibling and parent permission waits independent in the daemon."""
import pytest

from sidepulse.models import AgentMode
from sidepulse.program_adapter import hook_report
from sidepulse.program_presentation import ProgramMonitor
from sidepulse.program_status import ProgramState, StatusError


@pytest.fixture
def runtime():
    store = ProgramState()
    yield store, ProgramMonitor(store)
    store.close()


def report(event, provider='claude', **fields):
    return hook_report(provider, {'hook_event_name': event, 'session_id': 'local-parent', **fields})


@pytest.mark.parametrize('agent_fields', [{}, {'agent_id': 'child-agent'}])
def test_subagent_stop_clears_approval_in_new_accounting(runtime, agent_fields):
    store, monitor = runtime
    store.submit(report('PermissionRequest', tool_name='Bash', tool_use_id='pending', **agent_fields))
    assert monitor.snapshot().aggregate.mode == AgentMode.WAITING_FOR_INPUT
    store.submit(report('SubagentStop', **agent_fields))
    assert monitor.snapshot().aggregate.mode == AgentMode.COMPLETED
    assert store.pending_events('observer')[-1][1]['status']['state'] == 'done'


@pytest.mark.parametrize('provider', ['claude', 'codex'])
def test_subagent_completion_preserves_parent_and_other_child_approvals(runtime, provider):
    store, monitor = runtime
    store.submit(report('PermissionRequest', provider, tool_name='Bash', tool_use_id='parent'))
    store.submit(report('PermissionRequest', provider, agent_id='first-child', tool_name='Bash', tool_use_id='first'))
    store.submit(report('PermissionRequest', provider, agent_id='second-child', tool_name='Bash', tool_use_id='second'))
    store.submit(report('SubagentStop', provider, agent_id='second-child'))
    assert monitor.snapshot().aggregate.mode == AgentMode.WAITING_FOR_INPUT
    assert store.pending_events('observer')[-1][1]['context']['agent_id'] == 'first-child'
    store.submit(report('SubagentStop', provider, agent_id='first-child'))
    assert monitor.snapshot().aggregate.mode == AgentMode.WAITING_FOR_INPUT
    assert 'agent_id' not in store.pending_events('observer')[-1][1]['context']
    store.submit(report('PostToolUse', provider, tool_name='Bash', tool_use_id='parent'))
    assert monitor.snapshot().aggregate.mode == AgentMode.WORKING
    store.submit(report('SubagentStop', provider, agent_id='first-child'))
    assert monitor.snapshot().aggregate.mode == AgentMode.COMPLETED


def test_cleared_session_cannot_resurrect_old_parent_approval(runtime):
    store, monitor = runtime
    pending = report('PermissionRequest', tool_name='Bash')
    store.submit(pending)
    store.submit({'v': 1, 'type': 'program_status', 'scope': pending['scope'], 'status': {'state': 'clear'}})
    store.submit(report('SubagentStop', agent_id='child'))
    assert monitor.snapshot().aggregate.mode == AgentMode.COMPLETED


def test_reused_herdr_pane_does_not_inherit_previous_child_approval(runtime, monkeypatch):
    from sidepulse import herdr

    store, monitor = runtime
    pane = herdr.terminal_scope(herdr.server_prefix('/tmp/herdr.sock'), 'terminal-1')
    monkeypatch.setattr(herdr, 'current_pane_scope', lambda: pane)
    store.submit(report('PermissionRequest', agent_id='old-child', tool_name='Bash'))
    assert monitor.snapshot().aggregate.mode == AgentMode.WAITING_FOR_INPUT

    store.submit(report('UserPromptSubmit', session_id='next-session'))
    row, = monitor.snapshot().statuses
    assert (row.session_id, row.mode) == ('next-session', AgentMode.WORKING)
    store.submit(report('PermissionRequest', session_id='next-session', agent_id='new-child', tool_name='Bash'))
    assert monitor.snapshot().aggregate.mode == AgentMode.WAITING_FOR_INPUT
    store.submit(report('SubagentStop', session_id='next-session', agent_id='new-child'))
    row, = monitor.snapshot().statuses
    assert (row.session_id, row.mode) == ('next-session', AgentMode.COMPLETED)


@pytest.mark.parametrize('provider', ['claude', 'codex'])
def test_subagent_stop_question_still_waits(runtime, provider):
    store, monitor = runtime
    store.submit(report('PermissionRequest', provider, agent_id='child', tool_name='Bash'))
    store.submit(report('SubagentStop', provider, agent_id='child', last_assistant_message='Which option should I use?'))
    assert monitor.snapshot().aggregate.mode == AgentMode.WAITING_FOR_INPUT
    assert store.pending_events('observer')[-1][1]['status']['kind'] == 'question'


def test_session_end_releases_all_owned_approvals(runtime):
    store, monitor = runtime
    store.submit(report('PermissionRequest', agent_id='child', tool_name='Bash'))
    store.submit(report('SessionEnd'))
    assert monitor.snapshot().aggregate.mode == AgentMode.COMPLETED
    store.submit(report('UserPromptSubmit'))
    assert monitor.snapshot().aggregate.mode == AgentMode.WORKING


def test_child_error_keeps_priority_over_other_owner_permission(runtime):
    store, monitor = runtime
    store.submit(report('PermissionRequest', tool_name='Bash'))
    store.submit(report('PostToolUseFailure', agent_id='child', message='Tool failed'))
    assert monitor.snapshot().aggregate.mode == AgentMode.BLOCKED_ERROR
    store.submit(report('SubagentStop', agent_id='child'))
    assert monitor.snapshot().aggregate.mode == AgentMode.WAITING_FOR_INPUT


@pytest.mark.parametrize('action', [[], {}, False, 'invalid'])
def test_invalid_permission_marker_does_not_mutate_state(runtime, action):
    store, _ = runtime
    store.submit(report('PermissionRequest', tool_name='Bash'))
    before = store.statuses(), store.pending_events('observer')
    with pytest.raises(StatusError, match='Unknown hook permission action'):
        store.submit({**report('SubagentStop'), '_hook_permission_action': action})
    assert (store.statuses(), store.pending_events('observer')) == before


def test_size_limit_applies_to_each_forwarded_approval(runtime, monkeypatch):
    from sidepulse import program_status

    store, _ = runtime
    first = report('PermissionRequest', agent_id='child-a', tool_name='Bash')
    second = report('PermissionRequest', agent_id='child-b', tool_name='Bash')
    store.submit(first)
    _, event = store.pending_events('observer')[-1]

    # Fit one ordinary report and one forwarded event, with room for the
    # sequence and timestamp. Additional owners must use a separate budget.
    envelope = {key: event[key] for key in ('publisher', 'seq', 'updated_at')}
    sizes = (len(program_status.encoded(value).encode('utf-8')) for value in ({**second, **envelope}, event))
    limit = max(sizes) + 32
    monkeypatch.setattr(program_status, 'MAX_BYTES', limit)
    store.submit(second)
    _, event = store.pending_events('observer')[-1]
    assert event['context']['agent_id'] == 'child-b'
    assert '_hook_permissions' not in event
    assert len(program_status.encoded(event).encode('utf-8')) <= limit

    store.submit(report('SubagentStop', agent_id='child-b'))
    _, event = store.pending_events('observer')[-1]
    assert event['context']['agent_id'] == 'child-a'
    assert event['status']['kind'] == 'permission'


def test_oversize_forwarded_status_can_be_retried_without_losing_approval(runtime, monkeypatch):
    from sidepulse import program_status

    store, _ = runtime
    store.submit(report('PermissionRequest', agent_id='child-a', tool_name='Bash', cwd='/work/' + 'project/' * 32))
    before = store.pending_events('observer')
    _, event = before[-1]
    stop = report('SubagentStop', agent_id='child-a')
    envelope = {key: event[key] for key in ('publisher', 'seq', 'updated_at')}
    # The incoming stop fits; the forwarded event also inherits the project path.
    with monkeypatch.context() as limited:
        request_size = len(program_status.encoded({**stop, **envelope}).encode('utf-8'))
        limited.setattr(program_status, 'MAX_BYTES', request_size + 16)
        with pytest.raises(StatusError, match='Status message exceeds'):
            store.submit(stop)
    assert store.pending_events('observer') == before
    store.submit(report('SubagentStop', agent_id='child-b'))
    assert store.pending_events('observer')[-1][1]['context']['agent_id'] == 'child-a'
    ack = store.submit(stop)
    assert store.pending_events('observer')[-1][1]['status']['state'] == 'done'
    assert store.submit(stop) == ack


@pytest.mark.parametrize('provider,tool', [('claude', 'AskUserQuestion'), ('codex', 'request_user_input_async')])
@pytest.mark.parametrize('stop_child', [True, False])
def test_parent_question_preserves_only_live_child_permissions(runtime, provider, tool, stop_child):
    store, _ = runtime
    child = dict(agent_id='child', tool_name='Bash')
    if stop_child:
        store.submit(report('PermissionRequest', provider, **child))
    store.submit(report('PreToolUse', provider, tool_name=tool))
    before = store.pending_events('observer')
    if stop_child:
        store.submit(report('SubagentStop', provider, agent_id='child'))
    else:
        store.submit(report('PermissionRequest', provider, **child))
    assert store.pending_events('observer') == before
    store.submit(report('UserPromptSubmit', provider))
    row, = store.statuses()
    if stop_child:
        assert row.mode == AgentMode.WORKING
    else:
        assert row.mode == AgentMode.WAITING_FOR_INPUT
        assert store.pending_events('observer')[-1][1]['context']['agent_id'] == 'child'
