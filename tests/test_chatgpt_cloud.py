import sqlite3
import time

from sidepulse.chatgpt_cloud import ChatGptCloudMonitor
from sidepulse.program_status import ProgramState
from sidepulse.session_actions import default_session_open_target


def catalog(path):
    db = sqlite3.connect(path)
    db.execute(
        """CREATE TABLE local_thread_catalog (
               thread_id TEXT PRIMARY KEY, display_title TEXT NOT NULL, source_kind TEXT NOT NULL,
               source_updated_at REAL NOT NULL, missing_candidate INTEGER NOT NULL DEFAULT 0,
               chatgpt_async_status INTEGER)"""
    )
    return db


def put(db, thread_id, status, *, kind="chatgpt", title="Build it", updated_at=None):
    db.execute(
        "INSERT OR REPLACE INTO local_thread_catalog VALUES (?, ?, ?, ?, 0, ?)",
        (thread_id, title, kind, time.time() if updated_at is None else updated_at, status),
    )
    db.commit()


def modes(state):
    return {row.session_id: row.mode.value for row in state.statuses()}


def test_reports_streaming_then_unread_then_read(tmp_path):
    path = tmp_path / "codex.db"
    db = catalog(path)
    state = ProgramState(publisher="test")
    monitor = ChatGptCloudMonitor(state.submit, path)

    put(db, "old-unread", 4, updated_at=time.time() - 3600)
    put(db, "local", 3, kind="vscode")
    put(db, "abandoned", 3, updated_at=time.time() - 24 * 3600)
    monitor.poll()
    assert modes(state) == {}

    put(db, "cloud", 3)
    monitor.poll()
    row, = state.statuses()
    assert (row.provider, row.session_id, row.mode.value, row.display_name, row.origin) == (
        "codex", "cloud", "working", "Build it (cloud)", "ChatGPT Cloud",
    )
    assert default_session_open_target(row) == ("app", ("url", "codex://threads/cloud"))

    sent = state.pending_events("phone")
    monitor.poll()
    assert state.pending_events("phone") == sent

    put(db, "cloud", 4)
    monitor.poll()
    assert modes(state) == {"cloud": "completed"}

    put(db, "cloud", None)
    monitor.poll()
    assert modes(state) == {}


def test_turn_read_while_open_completes(tmp_path):
    path = tmp_path / "codex.db"
    db = catalog(path)
    state = ProgramState(publisher="test")
    monitor = ChatGptCloudMonitor(state.submit, path)
    put(db, "cloud", 3)
    monitor.poll()
    put(db, "cloud", None)
    monitor.poll()
    assert modes(state) == {"cloud": "completed"}
    assert not monitor.reported


def test_unreadable_catalog_clears_working_sessions(tmp_path):
    path = tmp_path / "codex.db"
    db = catalog(path)
    state = ProgramState(publisher="test")
    monitor = ChatGptCloudMonitor(state.submit, path)
    put(db, "cloud", 3)
    monitor.poll()
    db.close()
    path.unlink()
    monitor.poll()
    assert modes(state) == {}

    # A catalog from an app version without the status column is ignored.
    sqlite3.connect(path).execute("CREATE TABLE local_thread_catalog (thread_id TEXT)").connection.close()
    monitor.poll()
    assert modes(state) == {}


def test_disabling_clears_sessions_and_setting_round_trips(tmp_path, monkeypatch):
    from sidepulse import settings
    from sidepulse.chatgpt_cloud import monitoring_status_label
    from sidepulse.install import configure_chatgpt_cloud_monitoring

    path = tmp_path / "codex.db"
    db = catalog(path)
    state = ProgramState(publisher="test")
    monitor = ChatGptCloudMonitor(state.submit, path)
    put(db, "cloud", 3)
    monitor.poll(True)
    assert modes(state) == {"cloud": "working"}
    monitor.poll(False)
    assert modes(state) == {}

    monkeypatch.setattr(settings, "default_settings_path", lambda: tmp_path / "settings.json")
    assert settings.load_settings(tmp_path / "settings.json").chatgpt_cloud_enabled
    assert configure_chatgpt_cloud_monitoring(False)
    assert not settings.load_settings(tmp_path / "settings.json").chatgpt_cloud_enabled
    assert not configure_chatgpt_cloud_monitoring(False)

    assert monitoring_status_label(False, path) == "Disabled"
    assert monitoring_status_label(True, path) == "Enabled · Watching cloud conversations"
    assert monitoring_status_label(True, tmp_path / "missing.db") == "Enabled · Waiting for the ChatGPT app"
