import json
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from sidepulse import claude_desktop
from sidepulse.models import AgentMode, AgentStatus
from sidepulse.session_actions import default_session_open_target, session_deep_link


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_desktop.sys, 'platform', 'darwin')
    monkeypatch.setattr(claude_desktop.Path, 'home', lambda: tmp_path)
    claude_desktop._session_ids.cache_clear()
    root = tmp_path/'Library/Application Support/Claude/claude-code-sessions/account/org'
    root.mkdir(parents=True)
    yield root
    claude_desktop._session_ids.cache_clear()


def write_session(root, desktop_id='local_desktop-session', cli_id='hook-session'):
    (root/f'{desktop_id}.json').write_text(json.dumps({'sessionId': desktop_id, 'cliSessionId': cli_id}))


def test_app_target_resolves_hook_id_to_existing_desktop_session(desktop):
    write_session(desktop)
    status = AgentStatus(provider='claude', agent_id='claude:session:hook-session',
                         display_name='Claude', mode=AgentMode.TOOL_RUNNING,
                         updated_at=datetime.now(timezone.utc), event_name='PreToolUse',
                         session_id='hook-session', origin='Claude App')
    link = 'claude://code/continue?session=local_desktop-session'
    assert session_deep_link(status) == link
    assert default_session_open_target(status) == ('app', ('url', link))
    assert session_deep_link(replace(status, session_id='unknown')) == 'claude://claude.ai/recents'


@pytest.mark.parametrize('bad', ['{', '[]', '{"sessionId":null}',
                               '{"sessionId":"local_other","cliSessionId":"hook-session"}'])
def test_invalid_record_does_not_break_other_links(desktop, bad):
    (desktop/'local_bad.json').write_text(bad)
    write_session(desktop)
    assert claude_desktop.claude_desktop_link('hook-session').endswith('session=local_desktop-session')


def test_ambiguous_mapping_does_not_open_arbitrary_session(desktop):
    write_session(desktop)
    write_session(desktop, 'local_duplicate')
    assert claude_desktop.claude_desktop_link('hook-session') == 'claude://claude.ai/recents'


def test_new_sessions_appear_after_cache_refresh(desktop, monkeypatch):
    monkeypatch.setattr(claude_desktop.time, 'monotonic', lambda: 100)
    assert claude_desktop.claude_desktop_link('hook-session') == 'claude://claude.ai/recents'
    write_session(desktop)
    monkeypatch.setattr(claude_desktop.time, 'monotonic', lambda: 102)
    assert claude_desktop.claude_desktop_link('hook-session').endswith('session=local_desktop-session')
