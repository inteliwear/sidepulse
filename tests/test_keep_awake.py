from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from sidepulse.battery import BatterySnapshot
from sidepulse.device_writer import DeviceCandidate
from sidepulse.keep_awake import (
    ExternalHoldMonitor,
    KeepAwakeController,
    MAX_EXTERNAL_HOLD_FILE_BYTES,
    any_relay_session_active,
    any_session_working,
    evaluate_file_hold,
    parse_expiry_epoch,
    pid_is_running,
    read_process_table,
    session_hold_active,
)
from sidepulse.lid_sleep import ClosedLidAwakeController, MacSleepSnapshot
from sidepulse.models import AgentMode, AgentStatus
from sidepulse.program_presentation import DaemonMonitor
from sidepulse.program_status import bridge_update
from sidepulse.program_transport import sender_identity, submit_report
from sidepulse.relay import RelayConfig
from sidepulse.service import SidePulseService
from sidepulse.settings import (
    AgentMonitorSettings,
    DEFAULT_EXTERNAL_HOLD_POLL_SECONDS,
    DEFAULT_SLEEP_PREVENTION_GRACE_SECONDS,
    EXTERNAL_HOLD_MATCH_COMMAND,
    EXTERNAL_HOLD_MATCH_NAME,
    EXTERNAL_HOLD_MATCH_PID,
    EXTERNAL_HOLD_MATCH_REGEX,
    ExternalHoldSettings,
    FileHoldSource,
    ProcessHoldSource,
    SLEEP_PREVENTION_AGENTS,
    SLEEP_PREVENTION_ALWAYS,
    SLEEP_PREVENTION_NEVER,
    load_settings,
    save_settings,
)


class FakeProcess:
    def __init__(self) -> None:
        self.terminated = False

    def poll(self) -> int | None:
        return 0 if self.terminated else None

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        self.terminated = True


def make_status(
    mode: AgentMode,
    *,
    agent_id: str = "a1",
    origin: str | None = None,
    stale: bool = False,
) -> AgentStatus:
    return AgentStatus(
        provider="codex",
        agent_id=agent_id,
        display_name=f"Session {agent_id}",
        mode=mode,
        updated_at=datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc),
        event_name="ProgramStatus",
        origin=origin,
        stale=stale,
    )


def report(scope: str, state: str, *, seq: int | None = None) -> dict:
    payload: dict[str, object] = {
        "v": 1,
        "type": "program_status",
        "scope": scope,
        "status": {"state": state},
    }
    if seq is not None:
        payload["seq"] = seq
    return payload


@pytest.fixture
def isolated_daemon(tmp_path):
    clock = SimpleNamespace(now=100.0, epoch=1_800_000_000.0)
    history = tmp_path / "history.jsonl"
    candidate = DeviceCandidate(tmp_path, tmp_path / "LEDS.LED", "dot")
    disabled_calls: list[bool] = []
    processes: list[FakeProcess] = []

    def make_caffeinate(*_args, **_kwargs):
        proc = FakeProcess()
        processes.append(proc)
        return proc

    with ExitStack() as stack:
        def patched(name, **kwargs):
            return stack.enter_context(patch(name, **kwargs))

        sleep_helper = patched(
            "sidepulse.daemon_runtime.sleep_helper_installed", return_value=False
        )
        ext_display = patched(
            "sidepulse.daemon_runtime.external_display_is_active", return_value=False
        )
        display_sleep = patched("sidepulse.daemon_runtime.run_pmset_displaysleepnow")
        disablesleep = patched(
            "sidepulse.lid_sleep.run_sudo_pmset_disablesleep",
            side_effect=lambda enabled, **_kw: disabled_calls.append(enabled),
        )
        patched("sidepulse.daemon_runtime.time.monotonic", side_effect=lambda: clock.now)
        settings = patched(
            "sidepulse.daemon_runtime.load_settings",
            return_value=AgentMonitorSettings(sleep_prevention_policy=SLEEP_PREVENTION_AGENTS),
        )
        patched("sidepulse.service.load_settings", side_effect=lambda: settings.return_value)
        battery = patched(
            "sidepulse.daemon_runtime.read_battery_snapshot",
            return_value=BatterySnapshot(percent=80, is_plugged=True),
        )
        lid = patched("sidepulse.daemon_runtime.read_lid_closed", return_value=False)
        patched(
            "sidepulse.daemon_runtime.read_mac_sleep_snapshot",
            return_value=MacSleepSnapshot(),
        )
        temperatures = patched("sidepulse.daemon_runtime.TemperatureReader").return_value
        temperatures.read.return_value = {}
        patched("sidepulse.daemon_runtime.discover_devices", return_value=[candidate])
        writes = patched("sidepulse.service.write_led_program", return_value=candidate.target)
        patched(
            "sidepulse.daemon_runtime.append_status_history_record",
            side_effect=lambda record: None,
        )

        service = SidePulseService()
        service.runtime.is_mac = True
        service.runtime.keep_awake = KeepAwakeController(process_factory=make_caffeinate)
        service.runtime.closed_lid_awake = ClosedLidAwakeController(
            sleep_disabled_setter=lambda enabled: disabled_calls.append(enabled),
            use_system_disable=False,
            use_caffeinate=False,
        )
        service.runtime.external_holds = ExternalHoldMonitor(
            process_table_reader=lambda _col: (),
            pid_checker=lambda _pid: False,
            time_fn=lambda: clock.epoch,
            monotonic_fn=lambda: clock.now,
        )
        with tempfile.TemporaryDirectory(
            prefix="sp-ka-", dir=None if os.name == "nt" else "/tmp"
        ) as sock_dir:
            service.program_server.path = Path(sock_dir) / "status.sock"
            service.program_server.start()

            def tick(at: float, *, epoch: float | None = None) -> None:
                clock.now = at
                if epoch is not None:
                    clock.epoch = epoch
                service.runtime.poll()
                service.sync_outputs()

            try:
                yield SimpleNamespace(
                    service=service,
                    runtime=service.runtime,
                    clock=clock,
                    settings=settings,
                    battery=battery,
                    lid=lid,
                    sleep_helper=sleep_helper,
                    ext_display=ext_display,
                    display_sleep=display_sleep,
                    disablesleep=disablesleep,
                    disabled_calls=disabled_calls,
                    processes=processes,
                    writes=writes,
                    tick=tick,
                    history=history,
                    path=service.program_server.path,
                )
            finally:
                service.program_server.stop()
                service.runtime.close()


# --- 1. Aggregate-mode fix & per-session helpers ---


def test_session_hold_helpers_detect_any_working_and_ignore_stale() -> None:
    blocked = make_status(AgentMode.BLOCKED_ERROR, agent_id="b1")
    waiting = make_status(AgentMode.WAITING_FOR_INPUT, agent_id="w1")
    working = make_status(AgentMode.WORKING, agent_id="work1")
    tool = make_status(AgentMode.TOOL_RUNNING, agent_id="tool1")
    progress = make_status(AgentMode.LONG_TASK_PROGRESS, agent_id="prog1")
    stale_working = make_status(AgentMode.WORKING, agent_id="stale1", stale=True)

    assert any_session_working((blocked, working))
    assert any_session_working((waiting, tool))
    assert any_session_working((waiting, progress))
    assert not any_session_working((blocked, waiting, stale_working))

    assert session_hold_active(AgentMode.BLOCKED_ERROR, (blocked, working))
    assert session_hold_active(AgentMode.WAITING_FOR_INPUT, (waiting, tool))
    assert session_hold_active(AgentMode.WAITING_FOR_INPUT, (waiting, progress))
    assert not session_hold_active(AgentMode.BLOCKED_ERROR, (blocked, stale_working))
    assert not session_hold_active(AgentMode.WORKING, (stale_working,))


def test_controller_holds_while_blocked_plus_working_then_releases_after_grace() -> None:
    processes: list[FakeProcess] = []
    controller = KeepAwakeController(
        grace_seconds=300,
        process_factory=lambda *_a, **_kw: processes.append(FakeProcess()) or processes[-1],
    )
    blocked = make_status(AgentMode.BLOCKED_ERROR, agent_id="blocked")
    working = make_status(AgentMode.WORKING, agent_id="working")

    # Aggregate mode is BLOCKED_ERROR, yet Working session keeps hold past 300s.
    assert controller.update(AgentMode.BLOCKED_ERROR, now=100, statuses=(blocked, working))
    assert controller.update(AgentMode.BLOCKED_ERROR, now=450, statuses=(blocked, working))
    assert controller.process_running()

    # Working ends while Blocked stays: grace begins at 500 and expires at 800 without extending.
    assert controller.update(AgentMode.BLOCKED_ERROR, now=500, statuses=(blocked,))
    assert controller.update(AgentMode.BLOCKED_ERROR, now=799, statuses=(blocked,))
    assert controller.process_running()
    assert not controller.update(AgentMode.BLOCKED_ERROR, now=800, statuses=(blocked,))
    assert not controller.process_running()
    assert processes[0].terminated


def test_daemon_holds_when_one_session_blocked_and_another_working(isolated_daemon) -> None:
    d = isolated_daemon
    submit_report(report("blocked-session", "error"), path=d.path)
    submit_report(report("working-session", "working"), path=d.path)

    d.tick(100.0)
    view = DaemonMonitor(d.path)
    snap = view.snapshot()
    assert snap.aggregate.mode == AgentMode.BLOCKED_ERROR
    assert d.runtime.keep_awake.process_running()

    # Still held well past the 300s grace period because working-session is active.
    d.tick(600.0)
    assert d.runtime.keep_awake.process_running()
    assert DaemonMonitor(d.path).snapshot().aggregate.mode == AgentMode.BLOCKED_ERROR

    # Working session stops/clears while blocked session remains: holds during grace, then releases.
    submit_report(report("working-session", "clear"), path=d.path)
    d.tick(610.0)
    assert d.runtime.keep_awake.process_running()
    d.tick(909.0)
    assert d.runtime.keep_awake.process_running()
    d.tick(910.0)
    assert not d.runtime.keep_awake.process_running()


# --- 2. Settings defaults, round-trip, and malformed data ---


def test_external_hold_settings_defaults_off_and_round_trip(tmp_path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{}")
    defaulted = load_settings(path)
    assert defaulted.sleep_prevention_grace_seconds == DEFAULT_SLEEP_PREVENTION_GRACE_SECONDS
    assert defaulted.sleep_prevention_external_holds == ExternalHoldSettings()
    assert not defaulted.sleep_prevention_external_holds.has_enabled_sources

    fresh = AgentMonitorSettings()
    assert not fresh.sleep_prevention_external_holds.has_enabled_sources

    external = ExternalHoldSettings(
        poll_interval_seconds=2.5,
        processes=(
            ProcessHoldSource(pattern="worker-runner", match=EXTERNAL_HOLD_MATCH_COMMAND),
            ProcessHoldSource(pattern="custom-proc", match=EXTERNAL_HOLD_MATCH_NAME, enabled=False),
            ProcessHoldSource(pattern="worker-[0-9]+", match=EXTERNAL_HOLD_MATCH_REGEX),
            ProcessHoldSource(pattern="4242", match=EXTERNAL_HOLD_MATCH_PID),
        ),
        files=(
            FileHoldSource(path="~/run/worker.keepalive", max_age_seconds=120.0),
            FileHoldSource(path="/tmp/other.hold", enabled=False),
        ),
    )
    configured = (
        AgentMonitorSettings()
        .with_sleep_prevention_grace_seconds(45.0)
        .with_sleep_prevention_external_holds(external)
    )
    save_settings(configured, path)
    loaded = load_settings(path)
    assert loaded.sleep_prevention_grace_seconds == 45.0
    assert loaded.sleep_prevention_external_holds == external


def test_external_hold_settings_resilient_to_malformed_values(tmp_path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "sleep_prevention": {
                    "grace_seconds": True,
                    "external_holds": {
                        "poll_interval_seconds": -5,
                        "processes": [
                            "not-a-dict",
                            {"pattern": "   "},
                            {"pattern": True, "match": "pid"},
                            {"pattern": 4242, "match": "command"},
                            {"pattern": 4242, "match": "pid"},
                            {"pattern": "vm", "match": "invalid_mode", "enabled": "yes"},
                            {"pattern": "pid-rule", "match": "pid", "enabled": False},
                        ],
                        "files": [
                            123,
                            {"path": ""},
                            {"path": "/tmp/a.keepalive", "max_age_seconds": True},
                            {"path": "/tmp/b.keepalive", "max_age_seconds": -10},
                            {"path": "/tmp/z.keepalive", "max_age_seconds": 0},
                            {"path": "/tmp/s.keepalive", "max_age_seconds": "60"},
                            {"path": "/tmp/n.keepalive", "max_age_seconds": None},
                            {"path": "/tmp/c.keepalive", "max_age_seconds": 60},
                        ],
                    },
                }
            }
        )
    )
    loaded = load_settings(path)
    assert loaded.sleep_prevention_grace_seconds == DEFAULT_SLEEP_PREVENTION_GRACE_SECONDS
    holds = loaded.sleep_prevention_external_holds
    assert holds.poll_interval_seconds == 1.0
    assert holds.processes == (
        ProcessHoldSource(pattern="4242", match=EXTERNAL_HOLD_MATCH_PID, enabled=True),
        ProcessHoldSource(pattern="vm", match=EXTERNAL_HOLD_MATCH_COMMAND, enabled=True),
        ProcessHoldSource(pattern="pid-rule", match=EXTERNAL_HOLD_MATCH_PID, enabled=False),
    )
    assert holds.files == (
        FileHoldSource(path="/tmp/n.keepalive", max_age_seconds=None, enabled=True),
        FileHoldSource(path="/tmp/c.keepalive", max_age_seconds=60.0, enabled=True),
    )

    path.write_text(json.dumps({"sleep_prevention": {"external_holds": {"poll_interval_seconds": "bad"}}}))
    assert load_settings(path).sleep_prevention_external_holds == ExternalHoldSettings()

    path.write_text(json.dumps({"sleep_prevention": {"external_holds": "bad"}}))
    assert load_settings(path).sleep_prevention_external_holds == ExternalHoldSettings()


# --- 3. External hold process sources ---


def test_read_process_table_parses_rows_and_excludes_self() -> None:
    self_pid = os.getpid()
    stdout = f"  {self_pid} /usr/bin/python3 -m sidepulse\n  1234 /usr/local/bin/worker --flag\nbadline\n0 zero\n"

    def fake_runner(cmd, **kwargs):
        assert cmd[1:] == ["-axww", "-o", "pid=,args="]
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    rows = read_process_table("args", runner=fake_runner)
    assert rows == [(1234, "/usr/local/bin/worker --flag")]


def test_pid_is_running_handles_self_invalid_and_permissions() -> None:
    assert not pid_is_running(0)
    assert not pid_is_running(-10)
    assert not pid_is_running(os.getpid())
    with patch("sidepulse.keep_awake.os.kill", side_effect=PermissionError):
        assert pid_is_running(99999)
    with patch("sidepulse.keep_awake.os.kill", side_effect=ProcessLookupError):
        assert not pid_is_running(99999)


def test_external_hold_monitor_process_matching_caching_and_errors() -> None:
    clock = SimpleNamespace(mono=10.0)
    calls: list[str] = []
    args_rows = [(200, "/opt/bin/vm-runner run worker-vm --no-graphics")]
    comm_rows = [(200, "/opt/bin/My Worker")]

    def reader(column: str):
        calls.append(column)
        return args_rows if column == "args" else comm_rows

    monitor = ExternalHoldMonitor(
        process_table_reader=reader,
        pid_checker=lambda pid: pid == 200,
        monotonic_fn=lambda: clock.mono,
    )

    # Empty/disabled makes zero ps calls.
    assert monitor.evaluate(ExternalHoldSettings()) == monitor.evaluate(
        ExternalHoldSettings(processes=(ProcessHoldSource(pattern="vm-runner", enabled=False),))
    )
    assert calls == []

    # PID-only skips ps calls too.
    pid_eval = monitor.evaluate(
        ExternalHoldSettings(processes=(ProcessHoldSource(pattern="200", match=EXTERNAL_HOLD_MATCH_PID),))
    )
    assert pid_eval.active
    assert calls == []

    # Command, name, regex all match; cache holds across poll interval and invalidates on config change.
    settings = ExternalHoldSettings(
        poll_interval_seconds=5.0,
        processes=(
            ProcessHoldSource(pattern="vm-runner run worker-vm", match=EXTERNAL_HOLD_MATCH_COMMAND),
            ProcessHoldSource(pattern="My Worker", match=EXTERNAL_HOLD_MATCH_NAME),
            ProcessHoldSource(pattern=r"worker-(?:vm|node)", match=EXTERNAL_HOLD_MATCH_REGEX),
        ),
    )
    result1 = monitor.evaluate(settings)
    assert result1.active
    assert len(result1.reasons) == 3
    assert calls == ["args", "comm"]

    # Within poll interval, cached without new ps calls.
    clock.mono = 12.0
    result2 = monitor.evaluate(settings)
    assert result2.active
    assert calls == ["args", "comm"]

    # Config change invalidates cache immediately even before poll interval expires.
    new_settings = ExternalHoldSettings(
        poll_interval_seconds=5.0,
        processes=(ProcessHoldSource(pattern="other-vm", match=EXTERNAL_HOLD_MATCH_COMMAND),),
    )
    result3 = monitor.evaluate(new_settings)
    assert not result3.active
    assert calls == ["args", "comm", "args"]

    # Process table error + invalid regex + invalid PID fail closed with errors and never raise.
    def failing_reader(_column: str):
        raise subprocess.TimeoutExpired("ps", 2.0)

    err_monitor = ExternalHoldMonitor(
        process_table_reader=failing_reader,
        pid_checker=lambda _pid: False,
        monotonic_fn=lambda: clock.mono,
    )
    clock.mono = 20.0
    err_eval = err_monitor.evaluate(
        ExternalHoldSettings(
            processes=(
                ProcessHoldSource(pattern="vm", match=EXTERNAL_HOLD_MATCH_COMMAND),
                ProcessHoldSource(pattern="not-a-pid", match=EXTERNAL_HOLD_MATCH_PID),
            )
        )
    )
    assert not err_eval.active
    assert len(err_eval.errors) == 2

    # Invalid regex reports error while valid sibling source still holds.
    clock.mono = 30.0
    mixed_eval = monitor.evaluate(
        ExternalHoldSettings(
            processes=(
                ProcessHoldSource(pattern="[unclosed", match=EXTERNAL_HOLD_MATCH_REGEX),
                ProcessHoldSource(pattern="vm-runner run worker-vm", match=EXTERNAL_HOLD_MATCH_COMMAND),
            )
        )
    )
    assert mixed_eval.active
    assert len(mixed_eval.errors) == 1


# --- 4. External hold file sources ---


def test_parse_expiry_epoch_supports_epoch_and_timestamps() -> None:
    assert parse_expiry_epoch("1800000100") == 1800000100.0
    assert parse_expiry_epoch("1800000100.5") == 1800000100.5
    assert parse_expiry_epoch("2026-12-05T10:00:00Z") == datetime(
        2026, 12, 5, 10, 0, tzinfo=timezone.utc
    ).timestamp()
    assert parse_expiry_epoch("2026-12-05T10:00:00.5Z") == datetime(
        2026, 12, 5, 10, 0, 0, 500000, tzinfo=timezone.utc
    ).timestamp()
    assert parse_expiry_epoch("2026-12-05T10:00:00.123456789-0700") == datetime(
        2026, 12, 5, 10, 0, 0, 123456, tzinfo=timezone(timedelta(hours=-7))
    ).timestamp()
    expected_local = datetime(2026, 12, 5, 10, 30).timestamp()
    assert parse_expiry_epoch("2026-12-05 10:30") == expected_local

    for bad in ("", "nan", "inf", "-5", "not-a-timestamp"):
        with pytest.raises(ValueError):
            parse_expiry_epoch(bad)

    with patch("sidepulse.keep_awake.datetime") as dt_cls:
        fake_dt = Mock()
        fake_dt.timestamp.side_effect = OverflowError("out of range")
        dt_cls.fromisoformat.return_value = fake_dt
        with pytest.raises(ValueError):
            parse_expiry_epoch("2026-12-05T10:00:00Z")


def test_evaluate_file_hold_cases(tmp_path) -> None:
    now = 1_800_000_000.0
    missing = tmp_path / "missing.keepalive"
    assert evaluate_file_hold(FileHoldSource(str(missing)), now_epoch=now) == (False, None)

    keepalive = tmp_path / "vm.keepalive"
    keepalive.write_text("owner=ci\nexpires=1800000060\n")
    assert evaluate_file_hold(FileHoldSource(str(keepalive)), now_epoch=now) == (True, None)

    keepalive.write_text("expires=1799999999\n")
    assert evaluate_file_hold(FileHoldSource(str(keepalive)), now_epoch=now) == (False, None)

    # ISO Z and local timestamp lines (now=1_800_000_000 is 2027-01-15 UTC)
    keepalive.write_text("expires=2028-01-01T00:00:00Z\n")
    assert evaluate_file_hold(FileHoldSource(str(keepalive)), now_epoch=now) == (True, None)

    # Malformed expires -> error, not held
    keepalive.write_text("expires=garbage\n")
    held, err = evaluate_file_hold(FileHoldSource(str(keepalive)), now_epoch=now)
    assert not held
    assert err is not None

    # Presence-only file without expires= holds unless max_age_seconds exceeded
    presence = tmp_path / "presence.hold"
    presence.write_text("# comment only\nrunning=1\n")
    os.utime(presence, (now - 10, now - 10))
    assert evaluate_file_hold(
        FileHoldSource(str(presence), max_age_seconds=60.0), now_epoch=now
    ) == (True, None)
    assert evaluate_file_hold(
        FileHoldSource(str(presence), max_age_seconds=5.0), now_epoch=now
    ) == (False, None)

    # Combined max_age_seconds + future expires= respects max_age_seconds
    keepalive.write_text("expires=1800000600\n")
    os.utime(keepalive, (now - 120, now - 120))
    assert evaluate_file_hold(
        FileHoldSource(str(keepalive), max_age_seconds=60.0), now_epoch=now
    ) == (False, None)

    # Non-regular files (directory, or real/simulated FIFO) fail closed with error without blocking
    held_dir, err_dir = evaluate_file_hold(FileHoldSource(str(tmp_path)), now_epoch=now)
    assert not held_dir and "not a regular file" in (err_dir or "")
    if hasattr(os, "mkfifo"):
        fifo_path = tmp_path / "hold.fifo"
        os.mkfifo(fifo_path)
        held_fifo, err_fifo = evaluate_file_hold(FileHoldSource(str(fifo_path)), now_epoch=now)
        assert not held_fifo and "not a regular file" in (err_fifo or "")
    else:
        fake_stat = SimpleNamespace(st_mode=stat.S_IFIFO | 0o600, st_mtime=now)
        with patch("sidepulse.keep_awake.os.stat", return_value=fake_stat):
            held_fifo, err_fifo = evaluate_file_hold(FileHoldSource(str(presence)), now_epoch=now)
        assert not held_fifo and "not a regular file" in (err_fifo or "")

    # Oversized file fails closed with error rather than truncating past expires=
    oversized = tmp_path / "oversized.hold"
    oversized.write_text("# " + ("x" * MAX_EXTERNAL_HOLD_FILE_BYTES) + "\nexpires=1800000500\n")
    held_big, err_big = evaluate_file_hold(FileHoldSource(str(oversized)), now_epoch=now)
    assert not held_big and "exceeds" in (err_big or "")

    # Read error does not crash and does not block a healthy sibling file
    bad_file = tmp_path / "unreadable.hold"
    bad_file.write_text("ok\n")
    good_file = tmp_path / "healthy.hold"
    good_file.write_text("expires=1800000500\n")
    real_os_open = os.open

    def selective_os_open(path_arg, flags, *args, **kwargs):
        if Path(path_arg) == bad_file:
            raise PermissionError("permission denied")
        return real_os_open(path_arg, flags, *args, **kwargs)

    monitor = ExternalHoldMonitor(time_fn=lambda: now)
    with patch("sidepulse.keep_awake.os.open", side_effect=selective_os_open):
        ev = monitor.evaluate(
            ExternalHoldSettings(
                files=(FileHoldSource(str(bad_file)), FileHoldSource(str(good_file)))
            )
        )
    assert ev.active
    assert ev.reasons == (f"file:{good_file}",)
    assert len(ev.errors) == 1


# --- 5. Guest relay signal ---


def test_any_relay_session_active_helper() -> None:
    relay_prefix = sender_identity("https://bridge.example.test", "chan-1234567890")
    for active_mode in (
        AgentMode.WORKING,
        AgentMode.TOOL_RUNNING,
        AgentMode.LONG_TASK_PROGRESS,
        AgentMode.WAITING_FOR_INPUT,
        AgentMode.BLOCKED_ERROR,
    ):
        status = make_status(active_mode, origin=relay_prefix)
        assert status.is_relay
        assert any_relay_session_active((status,))

    for quiet_mode in (AgentMode.COMPLETED, AgentMode.IDLE_READY, AgentMode.UNKNOWN):
        assert not any_relay_session_active((make_status(quiet_mode, origin=relay_prefix),))

    assert not any_relay_session_active(
        (make_status(AgentMode.WORKING, origin=relay_prefix, stale=True),)
    )
    assert not any_relay_session_active(
        (make_status(AgentMode.BLOCKED_ERROR, origin="Terminal"),)
    )
    stale_by_age = make_status(AgentMode.WORKING, origin=relay_prefix)
    assert not any_relay_session_active(
        (stale_by_age,),
        now=datetime(2026, 12, 5, 4, 0, tzinfo=timezone.utc),
        stale_after_seconds=3600.0,
    )


def test_daemon_holds_for_unfinished_guest_relay_session_and_releases_after_grace(
    isolated_daemon,
) -> None:
    d = isolated_daemon
    config = RelayConfig(server="https://bridge.example.test", receiver_channel="receiver-chan-12345")
    d.service.receiver_signature = (config.server, config.receiver_channel)
    d.settings.return_value = AgentMonitorSettings(
        sleep_prevention_policy=SLEEP_PREVENTION_AGENTS,
        sleep_prevention_grace_seconds=30.0,
    )

    now_ms = int(time.time() * 1000)

    def send_relay(seq: int, state: str, *, updated_at_ms: int | None = None) -> None:
        wire_payload = bridge_update(
            {
                "v": 1,
                "type": "program_status",
                "publisher": "vm-publisher",
                "scope": "guest-session-1",
                "seq": seq,
                "updated_at": (now_ms + seq) if updated_at_ms is None else updated_at_ms,
                "status": {"state": state, "app": "codex", "msg": state},
                "context": {"provider": "codex", "source_name": "worker-host"},
            }
        )
        d.service.handle_remote_status(config, wire_payload)

    # Relay working holds past grace.
    send_relay(1, "working")
    d.tick(100.0)
    assert d.runtime.keep_awake.process_running()
    d.tick(200.0)
    assert d.runtime.keep_awake.process_running()

    # Relay blocked / waiting_for_input is unfinished and must continue holding indefinitely.
    send_relay(2, "blocked")
    d.tick(210.0)
    d.tick(300.0)
    assert d.runtime.keep_awake.process_running()

    # Relay error (blocked_error) is unfinished and keeps holding.
    send_relay(3, "error")
    d.tick(350.0)
    assert d.runtime.keep_awake.process_running()

    # Relay completes (done) -> starts 30s idle grace, then releases.
    send_relay(4, "done")
    d.tick(400.0)
    assert d.runtime.keep_awake.process_running()
    d.tick(429.0)
    assert d.runtime.keep_awake.process_running()
    d.tick(430.0)
    assert not d.runtime.keep_awake.process_running()

    # Relay starts again, then clears -> holds for 30s grace, then releases.
    send_relay(5, "working")
    d.tick(500.0)
    assert d.runtime.keep_awake.process_running()
    send_relay(6, "clear")
    d.tick(510.0)
    assert d.runtime.keep_awake.process_running()
    d.tick(539.0)
    assert d.runtime.keep_awake.process_running()
    d.tick(540.0)
    assert not d.runtime.keep_awake.process_running()

    # Abandoned relay session older than session_timeout_seconds does not keep awake past grace.
    old_ms = int((time.time() - 7200) * 1000)
    send_relay(7, "working", updated_at_ms=old_ms)
    d.tick(600.0)
    assert not d.runtime.agent_awake_requested
    assert not d.runtime.keep_awake.process_running()


# --- 6. End-to-end release after idle grace for external process & file holds ---


def test_daemon_external_process_and_file_holds_and_grace_release(
    isolated_daemon, tmp_path
) -> None:
    d = isolated_daemon
    keepalive = tmp_path / "vm.keepalive"
    proc_running = SimpleNamespace(active=True)

    d.runtime.external_holds = ExternalHoldMonitor(
        process_table_reader=lambda _col: [(777, "/usr/bin/worker-vm run")]
        if proc_running.active
        else (),
        time_fn=lambda: d.clock.epoch,
        monotonic_fn=lambda: d.clock.now,
    )
    d.settings.return_value = AgentMonitorSettings(
        sleep_prevention_policy=SLEEP_PREVENTION_AGENTS,
        sleep_prevention_grace_seconds=20.0,
        sleep_prevention_external_holds=ExternalHoldSettings(
            poll_interval_seconds=1.0,
            processes=(ProcessHoldSource(pattern="worker-vm run", match=EXTERNAL_HOLD_MATCH_COMMAND),),
            files=(FileHoldSource(path=str(keepalive)),),
        ),
    )

    # Held by process with no sessions (IDLE_READY).
    d.tick(100.0, epoch=1_800_000_000.0)
    assert d.runtime.keep_awake.process_running()
    assert d.runtime.view["external_hold_active"] is True
    assert d.runtime.view["external_hold_reasons"] == ["process:command:worker-vm run"]

    # Process stops -> enters 20s idle grace -> releases after grace.
    proc_running.active = False
    d.tick(105.0, epoch=1_800_000_005.0)
    assert d.runtime.view["external_hold_active"] is False
    assert d.runtime.keep_awake.process_running()
    d.tick(124.0, epoch=1_800_000_024.0)
    assert d.runtime.keep_awake.process_running()
    d.tick(125.0, epoch=1_800_000_025.0)
    assert not d.runtime.keep_awake.process_running()

    # Keepalive file unexpired -> activates hold; expires -> grace -> releases.
    keepalive.write_text("expires=1800000100\n")
    d.tick(130.0, epoch=1_800_000_030.0)
    assert d.runtime.view["external_hold_active"] is True
    assert d.runtime.keep_awake.process_running()

    d.tick(200.0, epoch=1_800_000_100.0)
    assert d.runtime.view["external_hold_active"] is False
    assert d.runtime.keep_awake.process_running()
    d.tick(219.0, epoch=1_800_000_119.0)
    assert d.runtime.keep_awake.process_running()
    d.tick(220.0, epoch=1_800_000_120.0)
    assert not d.runtime.keep_awake.process_running()


# --- 7. Preserved behaviors & simulated closed-lid / clamshell paths ---


def test_battery_safeguard_and_policies_preserved_with_new_signals(
    isolated_daemon, tmp_path
) -> None:
    d = isolated_daemon
    keepalive = tmp_path / "hold.keepalive"
    keepalive.write_text("expires=1800005000\n")
    d.settings.return_value = AgentMonitorSettings(
        sleep_prevention_policy=SLEEP_PREVENTION_AGENTS,
        sleep_prevention_min_battery_percent=20.0,
        sleep_prevention_external_holds=ExternalHoldSettings(
            files=(FileHoldSource(path=str(keepalive)),),
        ),
    )

    submit_report(report("b", "error"), path=d.path)
    submit_report(report("w", "working"), path=d.path)
    d.tick(100.0, epoch=1_800_000_000.0)
    assert d.runtime.keep_awake.process_running()

    # On battery below threshold -> safeguard releases hold even with Blocked+Working + external hold.
    d.battery.return_value = BatterySnapshot(percent=15, is_plugged=False)
    d.tick(101.0, epoch=1_800_000_001.0)
    assert d.runtime.battery_sleep_safeguard_active
    assert not d.runtime.keep_awake.process_running()

    # Plugged in -> safeguard releases and hold resumes.
    d.battery.return_value = BatterySnapshot(percent=15, is_plugged=True)
    d.tick(102.0, epoch=1_800_000_002.0)
    assert not d.runtime.battery_sleep_safeguard_active
    assert d.runtime.keep_awake.process_running()

    # Policy 'never' releases immediately and skips external hold evaluation.
    with patch.object(
        d.runtime.external_holds, "evaluate", wraps=d.runtime.external_holds.evaluate
    ) as eval_spy:
        d.settings.return_value = AgentMonitorSettings(
            sleep_prevention_policy=SLEEP_PREVENTION_NEVER,
            sleep_prevention_external_holds=ExternalHoldSettings(
                files=(FileHoldSource(path=str(keepalive)),),
            ),
        )
        d.tick(103.0, epoch=1_800_000_003.0)
        eval_spy.assert_not_called()
        assert not d.runtime.keep_awake.process_running()

    # Policy 'always' holds even with no sessions and no external hold.
    keepalive.unlink()
    submit_report(report("b", "clear"), path=d.path)
    submit_report(report("w", "clear"), path=d.path)
    d.settings.return_value = AgentMonitorSettings(sleep_prevention_policy=SLEEP_PREVENTION_ALWAYS)
    d.tick(104.0, epoch=1_800_000_004.0)
    assert d.runtime.keep_awake.process_running()


def test_simulated_lid_closed_disablesleep_and_clamshell_paths(
    isolated_daemon, tmp_path
) -> None:
    d = isolated_daemon
    keepalive = tmp_path / "lid.keepalive"
    d.sleep_helper.return_value = True
    d.settings.return_value = AgentMonitorSettings(
        sleep_prevention_policy=SLEEP_PREVENTION_AGENTS,
        sleep_prevention_grace_seconds=25.0,
        sleep_prevention_external_holds=ExternalHoldSettings(
            files=(FileHoldSource(path=str(keepalive)),),
        ),
    )

    # 1) External hold + closed lid without external display -> disablesleep=1 + displaysleepnow,
    #    and lid-closed shutdown animation is suppressed.
    keepalive.write_text("expires=1800000500\n")
    d.lid.return_value = True
    d.ext_display.return_value = False
    d.tick(100.0, epoch=1_800_000_000.0)
    assert d.runtime.keep_awake.process_running()
    assert d.runtime.closed_lid_awake.system_disable_active()
    assert d.disabled_calls == [True]
    d.display_sleep.assert_called_once()
    assert not d.runtime.should_run_lid_close_animation()
    assert not d.runtime.should_hold_lid_closed_led_state()

    # 2) External display plugged in -> clamshell mode: caffeinate stays active,
    #    disablesleep is released (False), displaysleepnow is NOT re-requested.
    d.ext_display.return_value = True
    d.battery.return_value = BatterySnapshot(percent=80, is_plugged=True)
    d.tick(105.0, epoch=1_800_000_005.0)
    assert d.runtime.keep_awake.process_running()
    assert not d.runtime.closed_lid_awake.system_disable_active()
    assert d.disabled_calls == [True, False]
    assert d.display_sleep.call_count == 1

    # 3) Back to built-in only while Blocked+Working -> disablesleep=1 re-armed.
    d.ext_display.return_value = False
    keepalive.unlink()
    submit_report(report("b", "error"), path=d.path)
    submit_report(report("w", "working"), path=d.path)
    d.tick(110.0, epoch=1_800_000_010.0)
    assert d.disabled_calls == [True, False, True]
    assert d.display_sleep.call_count == 2

    # 4) Working clears while Blocked remains -> stays armed during 25s grace, then disablesleep=0.
    submit_report(report("w", "clear"), path=d.path)
    d.tick(120.0, epoch=1_800_000_020.0)
    assert d.runtime.closed_lid_awake.system_disable_active()
    d.tick(144.0, epoch=1_800_000_044.0)
    assert d.runtime.closed_lid_awake.system_disable_active()
    d.tick(145.0, epoch=1_800_000_045.0)
    assert not d.runtime.closed_lid_awake.system_disable_active()
    assert not d.runtime.keep_awake.process_running()
    assert d.disabled_calls == [True, False, True, False]
