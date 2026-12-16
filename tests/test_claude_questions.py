"""Claude's question remains visible while a background task keeps running."""
import pytest

from sidepulse.models import AgentMode
from sidepulse.program_adapter import hook_report
from sidepulse.program_presentation import ProgramMonitor
from sidepulse.program_status import ProgramState


def payload(event, tool=None, **fields):
    return {'session_id': 'question-session', 'hook_event_name': event,
            'tool_name': tool, **fields}


def question(event='PreToolUse', **fields):
    return payload(event, 'AskUserQuestion', tool_use_id='question-call', tool_input={
        'questions': [{'question': 'Which angle sensor should go on the bottom side?'}],
    }, **fields)


def test_recorded_question_with_parallel_subagent_and_forwarding():
    sender, receiver = ProgramState(), ProgramState()
    try:
        for row in [
            question(), question('PermissionRequest'),
            payload('Notification', notification_type='permission_prompt',
                    message='Claude needs your permission to use AskUserQuestion'),
            payload('PostToolUse', 'Bash', agent_id='background'),
            payload('PreToolUse', 'Bash', agent_id='background'),
            payload('PostToolUseFailure', 'Bash', agent_id='background'),
            payload('SubagentStop', agent_id='background'),
            question('PostToolUse', agent_id='background'),
            payload('PreToolUse', 'Bash'), payload('PostToolUse', 'Bash'),
        ]:
            sender.submit(hook_report('claude', row))
            for serial, update in sender.pending_events('phone'):
                assert not any(key.startswith('_') for key in update)
                receiver.receive_update('desktop', update)
                sender.acknowledge_event('phone', serial)
            for state in (sender, receiver):
                status = state.statuses()[0]
                assert status.mode == AgentMode.WAITING_FOR_INPUT, row
                assert status.message == 'Which angle sensor should go on the bottom side?'
                assert ProgramMonitor(state).snapshot().aggregate.mode == AgentMode.WAITING_FOR_INPUT
        sender.submit(hook_report('claude', question('PostToolUse')))
        assert sender.statuses()[0].mode == AgentMode.WORKING
    finally:
        sender.close()
        receiver.close()


@pytest.mark.parametrize('event,expected', [
    ('PostToolUse', AgentMode.WORKING),
    ('PostToolUseFailure', AgentMode.BLOCKED_ERROR),
    ('UserPromptSubmit', AgentMode.WORKING),
    ('Stop', AgentMode.COMPLETED),
    ('Interrupt', AgentMode.IDLE_READY),
    ('SessionEnd', AgentMode.COMPLETED),
])
def test_question_release(event, expected):
    state = ProgramState()
    try:
        state.submit(hook_report('claude', question()))
        state.submit(hook_report('claude', question(event)))
        assert state.statuses()[0].mode == expected
    finally:
        state.close()


def test_question_pretool_classification_in_transcript_fallback(tmp_path):
    from datetime import datetime, timezone
    from sidepulse.collector import claude_transcript_event, mode_for_event
    record = claude_transcript_event({
        'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'name': 'AskUserQuestion', 'id': 'question-call',
             'input': question()['tool_input']}]},
    }, session_id='question-session', timestamp=datetime.now(timezone.utc), path=tmp_path/'session.jsonl')
    assert mode_for_event(record) == AgentMode.WAITING_FOR_INPUT
