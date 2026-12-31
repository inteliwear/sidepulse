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


def _write_summary_db(path, rows):
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id TEXT, title TEXT)")
        db.executemany("INSERT INTO conversation_summaries VALUES (?, ?)", rows)
        db.commit()


def test_session_title_resolves_from_summaries_db_and_supersedes_prompt(tmp_path, monkeypatch, daemon):
    from pathlib import Path
    from sidepulse.collector import provider_session_title
    from sidepulse.program_adapter import hook_report
    from sidepulse.providers import parse_log_line

    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    base = {
        "conversationId": "session-42",
        "workspacePaths": ["/work/example"],
        "transcriptPath": "/home/u/.gemini/antigravity/brain/session-42/log",
    }

    # Missing DB: provider_session_title returns None and hook_report falls back to prompt title.
    first_line = normalize_payload("PreInvocation", {**base, "lastUserInput": "Initial prompt"})
    first_record = parse_log_line("antigravity", json.dumps(first_line))
    assert provider_session_title(first_record) is None
    first_report = hook_report("antigravity", first_line)
    assert first_report["context"]["title"] == "Initial prompt"
    assert first_report["context"]["title_source"] == "prompt"
    daemon.submit(first_report)
    (status,) = daemon.statuses()
    assert status.display_name == "example: Initial prompt (session-)"

    # Unknown session_id in an existing DB still returns None and falls back to prompt title.
    db_path = tmp_path / ".gemini/antigravity/conversation_summaries.db"
    _write_summary_db(db_path, [("other-session", "Unrelated title")])
    assert provider_session_title(first_record) is None
    unknown_report = hook_report("antigravity", first_line)
    assert unknown_report["context"]["title"] == "Initial prompt"
    assert unknown_report["context"]["title_source"] == "prompt"

    # Once Antigravity records a conversation title, it supersedes the prompt title.
    _write_summary_db(db_path, [("session-42", "Refactor auth flow")])
    tool_line = normalize_payload("PreToolUse", {**base, "toolCall": {"name": "view_file"}})
    tool_record = parse_log_line("antigravity", json.dumps(tool_line))
    assert provider_session_title(tool_record) == "Refactor auth flow"
    tool_report = hook_report("antigravity", tool_line)
    assert tool_report["context"]["title"] == "Refactor auth flow"
    assert tool_report["context"]["title_source"] == "session"
    assert tool_report["status"]["title"] == "Refactor auth flow"
    daemon.submit(tool_report)
    (status,) = daemon.statuses()
    assert status.display_name == "example: Refactor auth flow (session-)"
    _, forwarded = daemon.pending_events("test-device")[-1]
    assert forwarded["context"]["title"] == "Refactor auth flow"
    assert forwarded["context"]["title_source"] == "session"

    # Subsequent user prompts keep using the conversation title rather than lastUserInput.
    followup_line = normalize_payload("PreInvocation", {**base, "lastUserInput": "Follow-up message"})
    followup_report = hook_report("antigravity", followup_line)
    assert followup_report["context"]["title"] == "Refactor auth flow"
    assert followup_report["context"]["title_source"] == "session"
    daemon.submit(followup_report)
    (status,) = daemon.statuses()
    assert status.display_name == "example: Refactor auth flow (session-)"


@pytest.mark.parametrize(("directory", "expected_origin"), [
    ("antigravity-cli", "Antigravity CLI"),
    ("antigravity-ide", "Antigravity IDE"),
])
def test_session_title_handles_non_default_origins_and_os_errors(tmp_path, monkeypatch, directory, expected_origin):
    from pathlib import Path
    from sidepulse import antigravity_opener as opener
    from sidepulse.collector import provider_session_title
    from sidepulse.providers import parse_log_line

    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    raw = {
        "conversationId": "session-origin",
        "workspacePaths": ["/work/example"],
        "transcriptPath": f"/home/u/.gemini/{directory}/brain/session-origin/log",
    }
    line = normalize_payload("PreInvocation", {**raw, "lastUserInput": "Prompt fallback"})
    assert line["agent_origin"] == expected_origin
    record = parse_log_line("antigravity", json.dumps(line))

    # Falls back to default ~/.gemini/antigravity DB when origin-specific DB is absent.
    default_db = tmp_path / ".gemini/antigravity/conversation_summaries.db"
    _write_summary_db(default_db, [("session-origin", "Unified summary title")])
    assert provider_session_title(record) == "Unified summary title"

    # Prefers the origin-specific DB when present.
    origin_db = tmp_path / f".gemini/{directory}/conversation_summaries.db"
    _write_summary_db(origin_db, [("session-origin", f"{expected_origin} title")])
    assert provider_session_title(record) == f"{expected_origin} title"

    # OSError during DB lookup is handled without raising.
    def fail_connect(*args, **kwargs):
        raise OSError("unreadable path")

    monkeypatch.setattr(opener.sqlite3, "connect", fail_connect)
    assert opener.conversation_search_title("session-origin", origin_db) == ("", "")
    assert provider_session_title(record) is None
