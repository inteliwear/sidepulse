"""Background behavior continues with no tray, and clients only observe it."""
import os
import os
import json
import tempfile
from pathlib import Path
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from sidepulse.audit import append_status_history_record
from sidepulse.battery import BatterySnapshot
from sidepulse.device_writer import DeviceCandidate
from sidepulse.lid_sleep import MacSleepSnapshot
from sidepulse.program_presentation import DaemonMonitor
from sidepulse.program_transport import daemon_command, submit_report
from sidepulse.service import SidePulseService
from sidepulse.settings import (AgentMonitorSettings, DarkHours, LED_DISPLAY_BATTERY,
    SLEEP_PREVENTION_AGENTS, SLEEP_PREVENTION_NEVER, LID_ANIMATION_CLOSED)


@pytest.fixture
def background(tmp_path):
    from contextlib import ExitStack
    clock = SimpleNamespace(now=100.0)
    history = tmp_path / 'history.jsonl'
    candidate = DeviceCandidate(tmp_path, tmp_path/'LEDS.LED', 'dot')
    with ExitStack() as stack:
        def patched(name, **kwargs):
            return stack.enter_context(patch(name, **kwargs))
        patched('sidepulse.daemon_runtime.sleep_helper_installed', return_value=False)
        patched('sidepulse.daemon_runtime.external_display_is_active', return_value=False)
        patched('sidepulse.daemon_runtime.run_pmset_displaysleepnow')
        patched('sidepulse.daemon_runtime.time.monotonic', side_effect=lambda: clock.now)
        settings = patched('sidepulse.daemon_runtime.load_settings', return_value=AgentMonitorSettings(
            sleep_prevention_policy=SLEEP_PREVENTION_NEVER))
        patched('sidepulse.service.load_settings', side_effect=lambda: settings.return_value)
        battery = patched('sidepulse.daemon_runtime.read_battery_snapshot', return_value=BatterySnapshot(percent=80))
        lid = patched('sidepulse.daemon_runtime.read_lid_closed', return_value=False)
        sleep = patched('sidepulse.daemon_runtime.read_mac_sleep_snapshot', return_value=MacSleepSnapshot())
        temperatures = patched('sidepulse.daemon_runtime.TemperatureReader').return_value
        temperatures.read.return_value = {'cpu_temperature_c': 65.5, 'case_temperature_c': 32.0}
        devices = patched('sidepulse.daemon_runtime.discover_devices', return_value=[candidate])
        writes = patched('sidepulse.service.write_led_program', return_value=candidate.target)
        patched('sidepulse.daemon_runtime.append_status_history_record',
            side_effect=lambda record: append_status_history_record(record, path=history))
        service = SidePulseService()
        service.runtime.is_mac = True
        process = Mock()
        process.poll.return_value = None
        service.runtime.keep_awake.process_factory = Mock(return_value=process)
        with tempfile.TemporaryDirectory(prefix='sp-runtime-', dir=None if os.name == 'nt' else '/tmp') as directory:
            service.program_server.path = Path(directory)/'status.sock'
            service.program_server.start()
            def tick(at):
                clock.now = at
                service.runtime.poll()
                service.sync_outputs()
            try:
                yield SimpleNamespace(service=service, runtime=service.runtime, clock=clock,
                    settings=settings, battery=battery, lid=lid, sleep=sleep, devices=devices,
                    temperatures=temperatures,
                    writes=writes, tick=tick, history=history, path=service.program_server.path)
            finally:
                service.program_server.stop()
                service.runtime.close()


def report(state):
    return {'v':1, 'type':'program_status', 'scope':'session', 'status':{'state':state}}


def test_dark_hours_on_start_wake_and_alert_changes(background):
    b = background
    device = b.devices.return_value[0]
    device_id = str(device.root)
    b.settings.return_value = AgentMonitorSettings(
        dark_hours=DarkHours(enabled=True, allow_waiting=True),
        sleep_prevention_policy=SLEEP_PREVENTION_AGENTS,
    ).with_device_display(device_id, LED_DISPLAY_BATTERY).with_device_brightness(device_id, 77)
    b.service.battery_preview_until = 1000
    submit_report(report("working"), path=b.path)
    with patch("sidepulse.settings.datetime") as clock:
        clock.now.return_value = datetime(2026, 11, 22, 2)
        b.tick(100)
        b.writes.assert_called_once_with("off", device_path=device.target)
        assert b.runtime.keep_awake.process_running()
        assert DaemonMonitor(b.path).snapshot().aggregate.mode.value == "working"
        b.service.play_lid_animation(LID_ANIMATION_CLOSED)
        b.tick(101)
        assert b.writes.call_count == 1
        submit_report(report("blocked"), path=b.path)
        b.tick(115)
        alert = b.writes.call_args.args[0]
        assert alert.startswith("brightness 77\n")
        assert json.loads(b.history.read_text().splitlines()[-1])["agent_status"] == "waiting_for_input"
        submit_report(report("error"), path=b.path)
        b.tick(116)
        assert b.writes.call_args.args[0] == "off"
        clock.now.return_value = datetime(2026, 11, 22, 8)
        b.tick(117)
        battery = b.writes.call_args.args[0]
        assert battery.startswith("brightness 77\n") and battery != alert

        # Wake in the next window with a held lid frame and an unexpired preview.
        b.service.animation_until = 1000
        b.runtime.lid_closed_led_hold_active = True
        clock.now.return_value = datetime(2026, 11, 23, 3)
        b.tick(118)
        assert b.writes.call_args.args[0] == "off"
        assert not b.runtime.lid_closed_led_hold_active
        b.settings.return_value = replace(b.settings.return_value, dark_hours=DarkHours())
        b.tick(119)
        assert b.writes.call_args.args[0] == battery


@pytest.mark.parametrize('platform', ['linux', 'win32'])
def test_non_mac_daemon_does_not_probe_mac_privileged_helper(monkeypatch, platform):
    monkeypatch.setattr('sidepulse.daemon_runtime.sys.platform', platform)
    with patch('sidepulse.daemon_runtime.sleep_helper_installed',
               side_effect=AssertionError('Mac helper probed')) as helper:
        service = SidePulseService()
    helper.assert_not_called()
    assert not service.runtime.closed_lid_awake.use_system_disable


def test_unreadable_sleep_helper_is_unavailable_instead_of_failing_startup():
    from sidepulse.lid_sleep import sleep_helper_installed
    path = Mock()
    path.exists.side_effect = PermissionError('sudoers directory is private')
    assert sleep_helper_installed(path) is False


def test_device_discovery_only_runs_at_start_and_connection_changes(background):
    import threading
    b = background
    events = SimpleNamespace(changed=threading.Event(), close=Mock(), update=Mock())
    events.changed.set()
    b.runtime.device_events = events
    submit_report(report('working'), path=b.path)
    b.tick(100)
    original = b.runtime.devices[0]
    # Status, history, sleep policy and UI reads must not scan volumes or read
    # device metadata again while the attachments remain unchanged.
    with patch('sidepulse.status_reader.read_status_bytes') as status_read:
        for at in range(101, 171):
            if at == 120:
                submit_report(report('blocked'), path=b.path)
            if at == 130:
                submit_report(report('working'), path=b.path)
            b.tick(at)
            DaemonMonitor(b.path).snapshot()
        status_read.assert_not_called()
    b.devices.assert_called_once()
    assert b.writes.call_count == 3
    events.changed.set()
    b.devices.return_value = []
    b.tick(171)
    assert not b.runtime.devices
    assert not b.service.last_program_by_target
    events.changed.set()
    b.devices.return_value = [original]
    b.tick(172)
    assert b.devices.call_count == 3
    assert b.writes.call_count == 4  # Reattached device receives current state.


def test_pro_keepalive_uses_cached_devices_without_replaying_leds(background):
    import threading
    b = background
    root = b.devices.return_value[0].root
    pro = DeviceCandidate(root / 'Pro', root / 'Pro/LEDS.LED', 'pro', model='SidePulse Pro')
    dot = DeviceCandidate(root / 'Dot', root / 'Dot/LEDS.LED', 'dot', model='SidePulse Dot')
    b.devices.return_value = [pro, dot]
    events = SimpleNamespace(changed=threading.Event(), close=Mock(), update=Mock())
    events.changed.set()
    b.runtime.device_events = events
    submit_report(report('working'), path=b.path)
    with patch('sidepulse.status_reader.read_status_bytes') as read:
        b.tick(100)  # Discovery's metadata read starts the 60-second interval.
        for at in range(101, 160):
            b.tick(at)
        read.assert_not_called()
        writes = b.writes.call_count
        b.tick(160)
        read.assert_called_once_with(pro.root / 'STATUS.TXT', max_bytes=512)
        DaemonMonitor(b.path).snapshot()
        b.tick(219)
        assert read.call_count == 1
        assert b.writes.call_count == writes
        b.tick(220)
        assert read.call_count == 2
        b.devices.assert_called_once()

        events.changed.set()
        b.devices.return_value = [dot]
        b.tick(221)
        b.tick(281)
        assert read.call_count == 2  # No stale Pro path after disconnection.
        events.changed.set()
        b.devices.return_value = [pro, dot]
        b.tick(282)
        b.tick(341)
        assert read.call_count == 2
        b.tick(342)
        assert read.call_count == 3


def test_pro_keepalive_failure_does_not_stop_other_devices_or_outputs(background, capsys):
    import threading
    b = background
    root = b.devices.return_value[0].root
    pros = [DeviceCandidate(root / name, root / name / 'LEDS.LED', 'pro', model='SidePulse Pro')
            for name in ('Pro1', 'Pro2')]
    b.devices.return_value = pros
    events = SimpleNamespace(changed=threading.Event(), close=Mock(), update=Mock())
    events.changed.set()
    b.runtime.device_events = events
    b.tick(100)
    with patch('sidepulse.status_reader.read_status_bytes', side_effect=[OSError('disconnected'), b'ok']) as read:
        submit_report(report('blocked'), path=b.path)
        b.tick(160)
        assert read.call_count == 2
        assert read.call_args_list[1].args[0] == pros[1].root / 'STATUS.TXT'
        assert b.writes.call_count == 4  # Ask still reaches both output targets.
        assert 'Pro keepalive failed' in capsys.readouterr().err
        b.tick(161)
        assert read.call_count == 2  # Failures do not turn into per-tick retries.


def test_headless_daemon_records_history_and_drives_outputs_through_ui_reconnect(background):
    b=background
    submit_report(report('working'), path=b.path)
    b.tick(100)
    first=DaemonMonitor(b.path)
    first.snapshot()
    assert first.runtime['battery']['percent'] == 80
    assert b.writes.call_count == 1
    # Tray refresh and reconnect do not run policy, write LEDs, or record samples.
    for _ in range(3): DaemonMonitor(b.path).snapshot()
    assert b.writes.call_count == 1
    assert len(b.history.read_text().splitlines()) == 1
    del first
    submit_report(report('blocked'), path=b.path)
    b.tick(115)
    rows=[json.loads(line) for line in b.history.read_text().splitlines()]
    assert [r['agent_status'] for r in rows] == ['working','waiting_for_input']
    assert [r['display_status'] for r in rows] == ['Working','Ask']
    assert b.writes.call_count == 2


def test_daemon_owns_sleep_grace_and_low_battery_safeguard(background):
    b=background
    b.settings.return_value=AgentMonitorSettings(sleep_prevention_policy=SLEEP_PREVENTION_AGENTS)
    submit_report(report('working'), path=b.path)
    b.tick(100)
    assert b.runtime.keep_awake.process_running()
    b.battery.return_value=BatterySnapshot(percent=10)
    b.tick(101)
    assert not b.runtime.keep_awake.process_running()
    assert b.runtime.battery_sleep_safeguard_active
    b.battery.return_value=BatterySnapshot(percent=10,is_plugged=True)
    b.tick(102)
    assert b.runtime.keep_awake.process_running()
    submit_report(report('done'), path=b.path)
    b.tick(103)
    assert b.runtime.keep_awake.process_running()
    b.tick(402)
    assert b.runtime.keep_awake.process_running()
    b.tick(403)
    assert not b.runtime.keep_awake.process_running()


def test_daemon_lid_animation_hold_and_restore_require_no_tray(background):
    b=background
    submit_report(report('working'),path=b.path)
    b.tick(100)
    b.lid.return_value=True
    b.tick(101)
    assert b.runtime.lid_closed_led_hold_active
    assert b.writes.call_count == 2  # Normal status, then close animation.
    b.tick(120)
    assert b.writes.call_count == 2  # Final closed frame remains held.
    b.lid.return_value=False
    b.tick(121)
    assert not b.runtime.lid_closed_led_hold_active
    assert b.writes.call_count == 3
    b.tick(140)
    assert b.writes.call_count == 4  # Daemon restores normal status after open animation.


def test_manual_preview_expiry_and_firmware_pause_survive_tray_disconnect(background):
    b=background
    submit_report(report('working'),path=b.path)
    b.tick(100)
    daemon_command({'type':'write_led','target':str(b.writes.return_value),
        'program':'#FF0000','hold_seconds':10},path=b.path)
    b.tick(105)
    assert b.writes.call_count == 2
    daemon_command({'type':'output_control','pause_seconds':20},path=b.path)
    # An unrelated command must not reset a firmware pause or manual hold.
    daemon_command({'type':'output_control','enabled':True},path=b.path)
    b.tick(115)
    assert b.writes.call_count == 2
    assert len(b.history.read_text().splitlines()) == 2
    b.tick(126)
    assert b.writes.call_count == 3


def test_ui_disconnect_and_connect_are_executed_by_daemon(background):
    b=background
    submit_report(report('working'),path=b.path)
    b.tick(100)
    daemon_command({'type':'output_control','enabled':False},path=b.path)
    assert b.writes.call_count == 2
    b.tick(115)
    assert b.writes.call_count == 2
    assert len(b.history.read_text().splitlines()) == 2
    daemon_command({'type':'output_control','enabled':True},path=b.path)
    b.tick(116)
    assert b.writes.call_count == 3
    assert len(b.service.program_state.statuses()) == 1


def test_lid_preview_command_supports_unsaved_program_and_daemon_timing(background):
    b=background
    b.tick(100)
    daemon_command({'type':'play_lid_animation','kind':LID_ANIMATION_CLOSED,
        'program':'#FF0000','duration_seconds':5},path=b.path)
    assert '#FF0000' in b.writes.call_args.args[0]
    assert b.service.animation_until == 105.15
    b.tick(104)
    assert b.writes.call_count == 2
    b.tick(106)
    assert b.writes.call_count == 3


def test_poll_errors_back_off_without_stopping_history_or_leds(background):
    b=background
    b.lid.side_effect=OSError('lid unavailable')
    b.sleep.return_value=MacSleepSnapshot(error='sleep unavailable')
    b.tick(100)
    b.tick(115)
    assert b.lid.call_count == b.sleep.call_count == 1
    assert b.runtime.view['lid_error'] == 'lid unavailable'
    assert len(b.history.read_text().splitlines()) == 2
    b.tick(131)
    assert b.lid.call_count == b.sleep.call_count == 2


def test_daemon_shutdown_releases_sleep_controls_even_after_failure(background):
    b=background
    with patch.object(b.runtime.closed_lid_awake,'release',side_effect=RuntimeError('helper failed')) as closed, patch.object(b.runtime.keep_awake,'release') as awake:
        with pytest.raises(RuntimeError,match='helper failed'):
            b.runtime.close()
    closed.assert_called_once()
    awake.assert_called_once()


def test_slow_power_observation_does_not_block_hooks_or_state_queries(background):
    import threading
    b=background
    entered=threading.Event()
    release=threading.Event()
    def slow_read(**kwargs):
        entered.set()
        assert release.wait(3)
        return BatterySnapshot(percent=75)
    b.battery.side_effect=slow_read
    worker=threading.Thread(target=b.runtime.poll)
    worker.start()
    try:
        assert entered.wait(1)
        assert submit_report(report('working'),path=b.path,timeout=.2)['ok']
        assert DaemonMonitor(b.path).snapshot().aggregate.active_count == 1
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive()


def test_history_failure_is_reported_and_sampling_recovers(background):
    b=background
    with patch('sidepulse.daemon_runtime.append_status_history_record',side_effect=OSError('disk full')):
        b.tick(100)
    view=DaemonMonitor(b.path)
    view.snapshot()
    assert view.runtime['history_error'] == 'disk full'
    b.tick(115)
    assert b.runtime.view['history_error'] is None
    assert len(b.history.read_text().splitlines()) == 1


def test_temperature_readings_follow_existing_history_interval_without_tray(background):
    b = background
    for at in (100, 101, 114, 115):
        b.tick(at)
    assert b.temperatures.read.call_count == 2
    records = [json.loads(line) for line in b.history.read_text().splitlines()]
    assert len(records) == 2
    assert all(record['cpu_temperature_c'] == 65.5 and record['case_temperature_c'] == 32 for record in records)


def test_non_mac_daemon_skips_mac_power_controls(background):
    b=background
    b.runtime.is_mac=False
    b.tick(100)
    b.battery.assert_not_called()
    b.lid.assert_not_called()
    b.sleep.assert_not_called()
    b.temperatures.read.assert_not_called()
    assert len(b.history.read_text().splitlines()) == 1
    assert b.writes.call_count == 1


def test_sleep_switch_is_applied_by_runtime_not_socket_threads(background):
    b=background
    b.settings.return_value=AgentMonitorSettings(sleep_prevention_policy=SLEEP_PREVENTION_AGENTS)
    submit_report(report('working'),path=b.path)
    b.tick(100)
    assert b.runtime.keep_awake.process_running()
    with patch.object(b.runtime.keep_awake,'set_enabled',wraps=b.runtime.keep_awake.set_enabled) as enabled:
        daemon_command({'type':'output_control','keep_awake_enabled':False},path=b.path)
        enabled.assert_not_called()
        view=DaemonMonitor(b.path)
        view.snapshot()
        assert view.runtime['keep_awake_enabled'] is False
        b.tick(101)
        enabled.assert_called_once_with(False)
    assert not b.runtime.keep_awake.process_running()
    assert not b.runtime.closed_lid_awake.active()
    daemon_command({'type':'output_control','keep_awake_enabled':True},path=b.path)
    b.tick(102)
    assert b.runtime.keep_awake.process_running()


def closed_lid_after_agents(b, *, external_display=False, lid_closed=True):
    """Agents work with the lid closed, then wait for the user past the grace period."""
    b.settings.return_value = AgentMonitorSettings(sleep_prevention_policy=SLEEP_PREVENTION_AGENTS)
    b.lid.return_value = lid_closed
    display = patch('sidepulse.daemon_runtime.external_display_is_active', return_value=external_display)
    with display:
        submit_report(report('working'), path=b.path)
        b.tick(100)
        b.tick(101)
        yield 'working'
        submit_report(report('blocked'), path=b.path)
        b.tick(102)
        b.tick(103)
        yield 'grace'
        b.tick(102 + b.runtime.keep_awake.grace_seconds + 1)
        yield 'released'
        b.tick(102 + b.runtime.keep_awake.grace_seconds + 2)
        b.tick(102 + b.runtime.keep_awake.grace_seconds + 60)
        yield 'later'


def test_closed_lid_mac_is_put_to_sleep_once_agents_stop_needing_it(background, never_sleep_the_test_machine):
    b, sleepnow = background, never_sleep_the_test_machine
    calls = {phase: sleepnow.call_count for phase in closed_lid_after_agents(b)}
    # macOS only sleeps on the lid-close event; that event passed while agents
    # worked, so the daemon must ask for the sleep it postponed, exactly once.
    assert calls == {'working': 0, 'grace': 0, 'released': 1, 'later': 1}
    assert not b.runtime.keep_awake.process_running()


def test_open_lid_mac_is_never_put_to_sleep_when_agents_stop(background, never_sleep_the_test_machine):
    b, sleepnow = background, never_sleep_the_test_machine
    for _phase in closed_lid_after_agents(b, lid_closed=False):
        pass
    sleepnow.assert_not_called()


@pytest.mark.parametrize('external_display', [True, None])
def test_closed_lid_mac_with_external_or_unknown_display_is_not_put_to_sleep(
        background, never_sleep_the_test_machine, external_display):
    b, sleepnow = background, never_sleep_the_test_machine
    for _phase in closed_lid_after_agents(b, external_display=external_display):
        pass
    sleepnow.assert_not_called()


def test_closed_lid_mac_is_put_to_sleep_when_low_battery_ends_sleep_prevention(
        background, never_sleep_the_test_machine):
    b, sleepnow = background, never_sleep_the_test_machine
    b.settings.return_value = AgentMonitorSettings(sleep_prevention_policy=SLEEP_PREVENTION_AGENTS)
    b.lid.return_value = True
    submit_report(report('working'), path=b.path)
    b.tick(100)
    b.tick(101)
    sleepnow.assert_not_called()
    b.battery.return_value = BatterySnapshot(percent=5)
    b.tick(102)
    sleepnow.assert_called_once()


def test_failed_sleep_request_is_logged_and_does_not_stop_the_daemon(
        background, never_sleep_the_test_machine, capsys):
    b, sleepnow = background, never_sleep_the_test_machine
    sleepnow.side_effect = RuntimeError('pmset sleepnow failed (denied)')
    for _phase in closed_lid_after_agents(b):
        pass
    assert 'closed_lid_sleep error: pmset sleepnow failed (denied)' in capsys.readouterr().err


def test_system_sleep_request_uses_the_supported_pmset_command():
    import subprocess
    from sidepulse.lid_sleep import SystemSleepRequestError, run_pmset_sleepnow
    calls = []
    def runner(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, '', '')
    run_pmset_sleepnow(runner=runner)
    assert calls[0][0] == ['/usr/bin/pmset', 'sleepnow']
    assert calls[0][1]['check'] is False
    def failing(command, **_kwargs):
        return subprocess.CompletedProcess(command, 1, '', 'not allowed')
    with pytest.raises(SystemSleepRequestError, match='not allowed'):
        run_pmset_sleepnow(runner=failing)
