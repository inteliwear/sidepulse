import sqlite3
import time

from sidepulse.program_status import ProgramState
from sidepulse.session_actions import default_session_open_target


def modes(state):
    return {row.session_id: row.mode.value for row in state.statuses()}


def test_setting_round_trips_and_status_label(tmp_path, monkeypatch):
    from sidepulse import settings
    from sidepulse.chatgpt_cloud import monitoring_status_label
    from sidepulse.install import configure_chatgpt_cloud_monitoring

    monkeypatch.setattr(settings, "default_settings_path", lambda: tmp_path / "settings.json")
    assert settings.load_settings(tmp_path / "settings.json").chatgpt_cloud_enabled
    assert configure_chatgpt_cloud_monitoring(False)
    assert not settings.load_settings(tmp_path / "settings.json").chatgpt_cloud_enabled
    assert not configure_chatgpt_cloud_monitoring(False)

    assert monitoring_status_label(False, tmp_path) == "Disabled"
    assert monitoring_status_label(True, tmp_path) == "Enabled · Watching cloud threads"
    assert monitoring_status_label(True, tmp_path / "missing") == "Enabled · Waiting for the ChatGPT app"


def test_hosted_codex_thread_turns_come_from_the_desktop_log(tmp_path):
    import json

    from sidepulse.chatgpt_cloud import HostedThreadMonitor

    hosted, local, mapped = (f"6b3150a{n}-3684-83e8-913d-3093ff8ec1a8" for n in "abc")
    state_db = tmp_path / "state.sqlite"
    db = sqlite3.connect(state_db)
    db.execute("CREATE TABLE settings (scope TEXT, key TEXT, value TEXT)")
    db.execute("INSERT INTO settings VALUES ('global', 'thread-project-membership-host-ids', ?)",
               (json.dumps({local: "local", mapped: "durable"}),))
    db.execute("INSERT INTO settings VALUES ('atoms', 'thread-descriptions-v1', ?)",
               (json.dumps({hosted: "Fix the build"}),))
    db.commit()
    day = tmp_path / "logs" / time.strftime("%Y/%m/%d", time.gmtime())
    day.mkdir(parents=True)
    log = day / "codex-desktop.log"
    stamp = iter(f"2026-12-27T17:53:{second:02d}.000Z info " for second in range(60))

    def write(*lines):
        with log.open("a") as stream:
            stream.writelines(next(stamp) + line + "\n" for line in lines)

    start = "[host-app-server-manager] Reasoning summary turn-start config resolved conversationId="
    complete = "[electron-message-handler] [desktop-notifications] received turn-complete conversationId="
    write(start + hosted + " earlier=turn")
    state = ProgramState(publisher="test")
    monitor = HostedThreadMonitor(state.submit, tmp_path / "logs", state_db)
    monitor.poll()
    assert modes(state) == {}  # A turn already running at startup has no known end.

    write(
        f"[AppServerConnection] mcp_server_startup_status_updated hostId=durable server=codex_apps threadId={hosted}",
        f"[electron-message-handler] websocket_reconnect_recovery_start currentConversationId={local} hostId=durable",
        start + hosted + " reasoningSummaryOverride=detailed",
        start + local + " reasoningSummaryOverride=detailed",
        start + mapped + " reasoningSummaryOverride=detailed",
    )
    monitor.poll()
    assert modes(state) == {hosted: "working", mapped: "working"}
    row = next(row for row in state.statuses() if row.session_id == hosted)
    assert (row.provider, row.origin, row.display_name) == ("codex", "ChatGPT Cloud", "Fix the build (6b3150aa)")
    assert default_session_open_target(row) == ("app", ("url", f"codex://threads/{hosted}"))

    write(complete + hosted + " turnId=1", complete + hosted + " turnId=1", complete + local + " turnId=2")
    monitor.poll()
    assert modes(state) == {hosted: "completed", mapped: "working"}

    # A turn that starts and ends between polls still reports its completion.
    write(start + hosted, complete + hosted + " turnId=3")
    seq = next(row.seq for row in state.statuses() if row.session_id == hosted)
    monitor.poll()
    assert modes(state)[hosted] == "completed"
    assert next(row.seq for row in state.statuses() if row.session_id == hosted) > seq

    # An async question outlives its turn and waits until the next turn starts.
    forward = ('[notifications-service] [desktop-notifications] forward show kind=question '
               'notificationId=async-question-["account","user","durable","%s","turn","[]"]' % hosted)
    write(start + hosted, forward, complete + hosted + " turnId=4")
    monitor.poll()
    assert modes(state)[hosted] == "waiting_for_input"
    write(start + hosted)
    monitor.poll()
    assert modes(state)[hosted] == "working"

    # A blocking question or approval pauses the turn until activity resumes.
    activity = "[host-app-server-manager] Reasoning summary item completed itemId=rs_1 summary=[] threadId="
    for request in ("question", "approval"):
        write(f"[electron-message-handler] [desktop-notifications] received {request} conversationId={hosted} requestId=1")
        monitor.poll()
        assert modes(state)[hosted] == "waiting_for_input"
        write(activity + hosted + " turnId=5")
        monitor.poll()
        assert modes(state)[hosted] == "working"

    monitor.poll(False)
    assert modes(state) == {}
