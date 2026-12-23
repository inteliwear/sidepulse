import json
import os
import subprocess
from unittest.mock import patch

import pytest

from sidepulse.collector import LiveAgentMonitor
from sidepulse.install import configure_devin_hooks, install_claude_hooks
from sidepulse.models import AgentMode
from sidepulse.program_adapter import hook_report
from sidepulse.program_presentation import ProgramMonitor
from sidepulse.program_status import ProgramState
from sidepulse.providers import DEVIN_EVENTS, detect_devin_config, parse_log_line
from sidepulse.session_actions import session_resume_command


@pytest.fixture
def home(tmp_path):
    env = {
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "APPDATA": str(tmp_path / "xdg"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"), "XDG_STATE_HOME": str(tmp_path / "state"),
        "SIDEPULSE_DISABLE_EVENT_SOCKET": "1",
    }
    with patch.dict(os.environ, env):
        yield tmp_path


def config_path(home):
    return home / "xdg" / "devin" / "config.json"


def log_lines(home, provider):
    path = home / "state" / "sidepulse" / "agent-monitor" / f"{provider}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def run_installed_hook(config, event, payload, **env):
    """Run every command registered for an event, as the agent would."""
    for entry in json.loads(config.read_text(encoding="utf-8"))["hooks"][event]:
        for hook in entry["hooks"]:
            completed = subprocess.run(
                hook["command"], shell=True, text=True, capture_output=True, timeout=20,
                input=json.dumps({"hook_event_name": event, **payload}), env={**os.environ, **env},
            )
            # Devin reads stdout as a decision, so an observer must stay silent.
            assert (completed.returncode, completed.stdout) == (0, "")


def test_install_preserves_user_config_and_uninstall_restores_it(home):
    config = config_path(home)
    config.parent.mkdir(parents=True)
    original = {
        "agent": {"model": "swe"}, "theme_mode": "dark",
        "hooks": {"PreToolUse": [{"matcher": "exec", "hooks": [{"type": "command", "command": "./check.sh"}]}]},
    }
    config.write_text(json.dumps(original), encoding="utf-8")

    assert configure_devin_hooks(dry_run=True).changed
    assert json.loads(config.read_text(encoding="utf-8")) == original
    result = configure_devin_hooks()
    assert result.changed and result.backup_path.exists()
    assert not configure_devin_hooks().changed

    data = json.loads(config.read_text(encoding="utf-8"))
    assert data["agent"] == original["agent"]
    assert data["hooks"]["PreToolUse"][0] == original["hooks"]["PreToolUse"][0]
    # Devin matchers are regular expressions, so "*" would be invalid.
    assert all("matcher" not in entries[-1] for entries in data["hooks"].values())
    detected = detect_devin_config()
    assert detected.hooks_enabled and set(detected.hook_events) == set(DEVIN_EVENTS)
    assert detected.log_paths == (result.log_path,)

    assert configure_devin_hooks(uninstall=True).changed
    assert json.loads(config.read_text(encoding="utf-8")) == original
    assert not detect_devin_config().hooks_enabled


@pytest.mark.parametrize("text", [
    '{\n  // my model\n  "agent": {"model": "swe"}\n}\n', '{"hooks": ', '[]', '{"hooks": []}',
])
def test_setup_leaves_configs_it_cannot_rewrite_safely(home, text):
    config = config_path(home)
    config.parent.mkdir(parents=True)
    config.write_text(text, encoding="utf-8")
    for uninstall in (False, True):
        result = configure_devin_hooks(uninstall=uninstall)
        assert not result.changed and result.note.startswith("skipped")
    assert config.read_text(encoding="utf-8") == text
    assert not detect_devin_config().hooks_enabled


def test_detection_reads_a_config_with_comments(home):
    configure_devin_hooks()
    config = config_path(home)
    commented = '// docs: https://example.com\n{ /* mine */ "url": "https://example.com/*x*/",'
    config.write_text(commented + config.read_text(encoding="utf-8").lstrip("{"), encoding="utf-8")
    assert set(detect_devin_config().hook_events) == set(DEVIN_EVENTS)


@pytest.mark.parametrize("native", [False, True])
def test_claude_hooks_imported_by_devin_are_reported_once_as_devin(home, native):
    install_claude_hooks()
    claude_config = home / ".claude" / "settings.json"
    payload = {"session_id": "s", "prompt": "Fix it"}
    if native:
        configure_devin_hooks()
        run_installed_hook(config_path(home), "UserPromptSubmit", payload, DEVIN_PROJECT_DIR="/work/app")
    run_installed_hook(claude_config, "UserPromptSubmit", payload, DEVIN_PROJECT_DIR="/work/app")
    assert log_lines(home, "claude") == []
    (line,) = log_lines(home, "devin")
    assert line["cwd"] == "/work/app"


def test_claude_hooks_run_by_claude_stay_claude(home):
    install_claude_hooks()
    configure_devin_hooks()
    run_installed_hook(
        home / ".claude" / "settings.json", "UserPromptSubmit", {"session_id": "s", "cwd": "/work/other"},
    )
    (line,) = log_lines(home, "claude")
    assert line["cwd"] == "/work/other"
    assert log_lines(home, "devin") == []


def test_devin_turn_drives_status_in_both_monitors():
    store = ProgramState()
    legacy = LiveAgentMonitor(sources=(), recovery_sources=(), latest_state_path=None)
    monitor = ProgramMonitor(store)
    command = {"tool_name": "exec", "tool_input": {"command": "make"}}
    question = {"tool_name": "ask_user_question", "tool_input": {"questions": [{"question": "Which one?"}]}}
    done = {"tool_response": {"success": True, "output": "", "error": None}}
    steps = [
        ("SessionStart", {"source": "startup"}, AgentMode.IDLE_READY),
        ("UserPromptSubmit", {"prompt": "Build it"}, AgentMode.WORKING),
        ("PreToolUse", command, AgentMode.TOOL_RUNNING),
        ("PermissionRequest", command, AgentMode.WAITING_FOR_INPUT),
        ("PostToolUse", {**command, **done}, AgentMode.WORKING),
        ("PreToolUse", question, AgentMode.WAITING_FOR_INPUT),
        ("PostToolUse", {**question, **done}, AgentMode.WORKING),
        ("Stop", {"last_assistant_message": "Built."}, AgentMode.COMPLETED),
        ("PreCompact", {"trigger": "manual"}, AgentMode.WORKING),
        ("PostCompact", {"trigger": "manual"}, AgentMode.COMPLETED),
        ("UserPromptSubmit", {"prompt": "Next"}, AgentMode.WORKING),
        ("PreCompact", {"trigger": "auto"}, AgentMode.WORKING),
        ("PostCompact", {"trigger": "auto"}, AgentMode.WORKING),
        ("Stop", {"last_assistant_message": "Should I deploy it?"}, AgentMode.WAITING_FOR_INPUT),
    ]
    try:
        for event, fields, expected in steps:
            line = {"hook_event_name": event, "session_id": "s", "cwd": "/work/app", **fields}
            if report := hook_report("devin", line):
                store.submit(report)
            legacy.ingest_record(parse_log_line("devin", json.dumps(line)))
            for snapshot in (monitor.snapshot(), legacy.snapshot()):
                assert snapshot.aggregate.mode == expected, event
                assert len(snapshot.statuses) <= 1
    finally:
        store.close()


def test_devin_session_resumes_in_terminal():
    record = parse_log_line("devin", json.dumps({
        "hook_event_name": "Stop", "session_id": "session-1", "cwd": "/work/my app",
    }))
    monitor = LiveAgentMonitor(sources=(), recovery_sources=(), latest_state_path=None)
    monitor.ingest_record(record)
    command = session_resume_command(monitor.statuses_by_key[record.status_key])
    assert command == "cd '/work/my app' && devin --resume session-1"
