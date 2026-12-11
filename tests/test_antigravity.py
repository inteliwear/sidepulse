import io
import json
import sys
import subprocess

import pytest

from sidepulse.antigravity_hook import normalize_payload
from sidepulse.hook import hook_log_main
from sidepulse.install import configure_antigravity_hooks
from sidepulse.program_status import ProgramState
from sidepulse.program_transport import ProgramServer
from sidepulse.session_actions import session_resume_command
from sidepulse.providers import antigravity_config_path, detect_antigravity_config, detect_log_path


def test_refresh_and_uninstall_preserve_custom_hooks(tmp_path):
    config = antigravity_config_path(tmp_path)
    log = tmp_path / "log path" / "events"
    assert configure_antigravity_hooks(log, config, dry_run=True).changed
    assert not config.exists()
    assert not log.exists()
    config.parent.mkdir(parents=True)
    custom = {"type": "command", "command": "./format"}
    original = {
        "formatter": {"Stop": [custom]},
        "sidepulse": {"Stop": [custom], "enabled": False,
                      "PreToolUse": [{"matcher": "view_file", "hooks": [custom]}]},
    }
    config.write_text(json.dumps(original))
    assert configure_antigravity_hooks(log, config).changed
    assert not configure_antigravity_hooks(log, config).changed
    assert detect_log_path("antigravity", tmp_path) == log
    detected = detect_antigravity_config(tmp_path)
    assert not detected.hooks_enabled
    assert set(detected.hook_events) == {"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"}
    assert configure_antigravity_hooks(log, config, uninstall=True).changed
    assert json.loads(config.read_text()) == original
    assert not configure_antigravity_hooks(log, config, uninstall=True).changed


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("SIDEPULSE_DISABLE_EVENT_SOCKET", raising=False)
    state = ProgramState(publisher="test-sidepulse")
    server = ProgramServer(state)
    server.start()
    try:
        yield state
    finally:
        server.stop()
        state.close()


def test_installed_commands_report_native_lifecycle(tmp_path, daemon):
    config = antigravity_config_path(tmp_path)
    log = tmp_path / "events with spaces"
    configure_antigravity_hooks(log, config)
    assert detect_antigravity_config(tmp_path).hooks_enabled
    group = json.loads(config.read_text())["sidepulse"]
    base = {"conversationId": "session-1", "workspacePaths": ["/work/example"],
            "transcriptPath": r"C:\Users\a\.gemini\antigravity-cli\brain\session-1\log"}
    for event, extra, state in [
        ("SessionStart", {}, "idle"),
        ("PreInvocation", {"lastUserInput": "Update documentation"}, "working"),
        ("PreToolUse", {"toolCall": {"name": "view_file"}}, "working"),
        ("PostToolUse", {"toolCall": {"name": "view_file"}, "error": "File missing"}, "error"),
        ("PreToolUse", {"toolCall": {"name": "ask_question", "args": {
            "questions": [{"question": "Which project?"}]}}}, "blocked"),
        ("PostToolUse", {"toolCall": {"name": "ask_question"}}, "working"),
        ("PreToolUse", {"toolCall": {"name": "ask_permission"}}, "blocked"),
        ("Stop", {"terminationReason": "model_stop", "fullyIdle": False}, "working"),
        ("Stop", {"terminationReason": "error", "error": "Connection lost"}, "error"),
        ("Stop", {"terminationReason": "USER_CANCELED"}, "idle"),
        ("Stop", {"terminationReason": "ERROR"}, "error"),
        ("Stop", {"terminationReason": "model_stop", "fullyIdle": True}, "done"),
    ]:
        entry = group[event][0]
        handler = entry["hooks"][0] if event.endswith("ToolUse") else entry
        result = subprocess.run(handler["command"], shell=True, capture_output=True,
                                text=True, input=json.dumps({**base, **extra}), timeout=10, check=True)
        assert json.loads(result.stdout) == ({"decision": "allow"} if event == "PreToolUse" else {})
        (status,) = daemon.statuses()
        assert status.provider == "antigravity"
        assert session_resume_command(status) == "cd /work/example && agy --conversation session-1"
        _, report = daemon.pending_events("test-device")[-1]
        assert report["status"]["state"] == state
        assert report["context"]["session_id"] == "session-1"
        assert report["context"]["origin"] == "Antigravity CLI"
        assert report["context"]["cwd"] == "/work/example"
        if event == "PreInvocation":
            assert report["context"]["title"] == "Update documentation"
        if state == "blocked":
            if extra["toolCall"]["name"] == "ask_question":
                assert report["status"]["msg"] == "Which project?"
                assert report["status"]["kind"] == "question"
            else:
                assert report["status"]["kind"] == "permission"


@pytest.mark.parametrize(("directory", "label"), [("antigravity", "Antigravity App"),
                                                  ("antigravity-ide", "Antigravity IDE")])
def test_desktop_origins(directory, label):
    raw = {"conversationId": "session", "transcriptPath": f"/a/{directory}/brain/session/log"}
    assert normalize_payload("Stop", raw)["agent_origin"] == label
    assert normalize_payload("Stop", {}) is None


def test_invalid_input_leaves_the_permission_decision_with_antigravity(tmp_path, monkeypatch, capsys):
    log = tmp_path / "events"
    monkeypatch.setattr(sys, "stdin", io.StringIO("invalid json"))
    assert hook_log_main("antigravity", log, event="PreToolUse") == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "allow"}
    assert not log.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS application bundle")
def test_chat_opener_has_a_named_stable_bundle_and_private_launch(tmp_path, monkeypatch):
    import plistlib
    from sidepulse import antigravity_opener as opener

    app = opener.install_opener(tmp_path)
    signature = app / "Contents/_CodeSignature/CodeResources"
    stamp = signature.stat().st_mtime_ns
    assert opener.install_opener(tmp_path) == app
    assert signature.stat().st_mtime_ns == stamp
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    assert (app / "Contents/Resources" / info["CFBundleIconFile"]).read_bytes() == opener.ICON.read_bytes()
    assert "CFBundleIconName" not in info
    assert info["CFBundleDisplayName"] == "SidePulse Chat Opener"
    assert info["CFBundleIdentifier"] == "io.sidepulse.chat-opener"
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(app)], check=True)
    monkeypatch.setattr(opener, "install_opener", lambda: app)
    assert opener.run_antigravity_helper("check") in {"missing", "granted"}


def test_keyboard_search_uses_current_title_and_detects_duplicates(tmp_path):
    import sqlite3
    from sidepulse.antigravity_opener import conversation_search_title

    path = tmp_path / "summaries.db"
    assert conversation_search_title("one", path) == ("", "")
    assert not path.exists()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE conversation_summaries (conversation_id, title)")
        db.execute("INSERT INTO conversation_summaries VALUES ('one', 'Café 🪴')")
        db.commit()
        assert conversation_search_title("one", path) == ("Café 🪴", "")
        db.execute("INSERT INTO conversation_summaries VALUES ('two', 'Café 🪴')")
        db.commit()
        assert conversation_search_title("one", path) == ("Café 🪴", "duplicate")
        db.execute("UPDATE conversation_summaries SET title = 'Renamed' WHERE conversation_id = 'one'")
        db.commit()
        assert conversation_search_title("one", path) == ("Renamed", "")
        assert conversation_search_title("absent", path) == ("", "")


def test_stop_termination_reason_normalization():
    base = {
        "conversationId": "session-1",
        "workspacePaths": ["/work/example"],
        "transcriptPath": "/a/antigravity-cli/brain/session-1/log",
    }
    canceled = normalize_payload("Stop", {**base, "terminationReason": "USER_CANCELED"})
    assert canceled == {
        "hook_event_name": "Interrupt",
        "session_id": "session-1",
        "agent_origin": "Antigravity CLI",
        "cwd": "/work/example",
    }
    canceled_lower = normalize_payload("Stop", {**base, "terminationReason": "user_canceled"})
    assert canceled_lower["hook_event_name"] == "Interrupt"
    cancelled_double_l = normalize_payload("Stop", {**base, "terminationReason": "  USER_CANCELLED  "})
    assert cancelled_double_l["hook_event_name"] == "Interrupt"

    upper_error = normalize_payload("Stop", {**base, "terminationReason": "ERROR"})
    assert upper_error == {
        "hook_event_name": "StopFailure",
        "session_id": "session-1",
        "agent_origin": "Antigravity CLI",
        "cwd": "/work/example",
        "error_details": "ERROR",
    }
    max_steps = normalize_payload("Stop", {**base, "terminationReason": "MAX_STEPS_EXCEEDED"})
    assert max_steps["hook_event_name"] == "StopFailure"
    assert max_steps["error_details"] == "MAX_STEPS_EXCEEDED"


def test_antigravity_hook_lifecycle_for_user_canceled_and_uppercase_error(tmp_path, monkeypatch, capsys):
    from sidepulse.models import AgentMode
    from sidepulse.program_presentation import ProgramMonitor

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("SIDEPULSE_DISABLE_EVENT_SOCKET", raising=False)

    state = ProgramState(publisher="test-sidepulse")
    monitor = ProgramMonitor(state)
    log = tmp_path / "antigravity.jsonl"
    base = {
        "conversationId": "session-cancel",
        "workspacePaths": ["/work/example"],
        "transcriptPath": "/a/antigravity-cli/brain/session-cancel/log",
    }

    monkeypatch.setattr("sidepulse.program_transport.submit_status", lambda report, **kw: state.submit(report))
    monkeypatch.setattr("sidepulse.hook.write_hook_status_audit", lambda *args, **kwargs: None)

    def run_hook(event, extra):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({**base, **extra})))
        assert hook_log_main("antigravity", log, event=event) == 0
        return json.loads(capsys.readouterr().out)

    try:
        assert run_hook("PreInvocation", {"lastUserInput": "Run checks"}) == {}
        assert run_hook("PreToolUse", {"toolCall": {"name": "view_file"}}) == {"decision": "allow"}
        assert monitor.snapshot().aggregate.mode == AgentMode.TOOL_RUNNING
        assert monitor.snapshot().aggregate.active_count == 1

        assert run_hook("Stop", {"terminationReason": "USER_CANCELED"}) == {}
        (status,) = state.statuses()
        assert status.provider == "antigravity"
        assert status.session_id == "session-cancel"
        assert status.mode == AgentMode.IDLE_READY
        assert status.event_name == "Interrupt"
        assert state.pending_events("test-device")[-1][1]["status"]["state"] == "idle"
        snapshot = monitor.snapshot()
        assert snapshot.aggregate.mode == AgentMode.IDLE_READY
        assert snapshot.aggregate.active_count == 0

        assert run_hook("PreInvocation", {"lastUserInput": "Retry task"}) == {}
        assert monitor.snapshot().aggregate.mode == AgentMode.WORKING

        assert run_hook("Stop", {"terminationReason": "ERROR"}) == {}
        (status,) = state.statuses()
        assert status.mode == AgentMode.BLOCKED_ERROR
        assert status.event_name == "StopFailure"
        assert status.message == "ERROR"
        assert state.pending_events("test-device")[-1][1]["status"]["state"] == "error"
        snapshot = monitor.snapshot()
        assert snapshot.aggregate.mode == AgentMode.BLOCKED_ERROR
        assert snapshot.aggregate.active_count == 1
    finally:
        state.close()
