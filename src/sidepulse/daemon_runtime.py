"""Daemon-owned Mac sleep policy, power observations and status history.

This module has no AppKit dependency and never needs a running tray.
"""
from __future__ import annotations

import sys
import time
from dataclasses import asdict

from .audit import append_status_history_record, status_history_record
from .battery import BatterySnapshot, read_battery_snapshot
from .device_writer import discover_devices, device_write_lock
from .keep_awake import (
    ExternalHoldMonitor,
    KeepAwakeController,
    evaluate_awake_request,
    session_hold_active,
)
from .lid_sleep import (ClosedLidAwakeController, MacSleepSnapshot, external_display_is_active,
    read_lid_closed, read_mac_sleep_snapshot, run_pmset_displaysleepnow,
    sleep_helper_installed)
from .models import AgentMode
from .temperature import TemperatureReader
from .settings import (load_settings, SLEEP_PREVENTION_ALWAYS, SLEEP_PREVENTION_AGENTS,
    SLEEP_PREVENTION_NEVER, LID_ANIMATION_CLOSED, LID_ANIMATION_OPEN)

HISTORY_SAMPLE_SECONDS = 15.0
MAC_SLEEP_POLL_SECONDS = 60.0
SYSTEM_POLL_ERROR_BACKOFF_SECONDS = 30.0
PRO_KEEPALIVE_SECONDS = 60.0


def log_runtime(message):
    print(f"sidepulse service: {message}", file=sys.stderr)


def display_status_for_mode(mode):
    if mode in {AgentMode.WAITING_FOR_INPUT, AgentMode.BLOCKED_ERROR}: return 'Ask'
    if mode in {AgentMode.WORKING, AgentMode.TOOL_RUNNING, AgentMode.LONG_TASK_PROGRESS}: return 'Working'
    if mode == AgentMode.COMPLETED: return 'Done'
    return 'Idle'


def awake_policy_should_hold(policy: str, *, agents_active: bool) -> bool:
    if policy == SLEEP_PREVENTION_ALWAYS:
        return True
    if policy == SLEEP_PREVENTION_AGENTS:
        return agents_active
    return False


def lid_closed_led_state_should_hold(
    *,
    lid_closed: bool | None,
    sleep_prevention_policy: str,
    agents_active: bool | None,
    battery_safeguard_active: bool = False,
) -> bool:
    """Keep the shutdown frame while the closed Mac is allowed to sleep."""
    if lid_closed is not True or agents_active is None:
        return False
    sleep_prevention_requested = awake_policy_should_hold(
        sleep_prevention_policy,
        agents_active=agents_active,
    ) and not battery_safeguard_active
    return not sleep_prevention_requested


def lid_close_animation_should_run(
    *,
    sleep_prevention_policy: str,
    agents_active: bool | None,
) -> bool:
    """Run the physical close animation only when the Mac may go to sleep."""
    if sleep_prevention_policy == SLEEP_PREVENTION_ALWAYS:
        return False
    if sleep_prevention_policy == SLEEP_PREVENTION_AGENTS:
        return agents_active is False
    return True


def closed_lid_display_sleep_should_request(
    *,
    lid_closed: bool | None,
    external_display_active: bool | None,
    system_sleep_disabled: bool,
) -> bool:
    """Only sleep displays when it cannot affect an external monitor."""
    return (
        lid_closed is True
        and external_display_active is False
        and system_sleep_disabled
    )


def sleep_prevention_battery_safeguard(
    snapshot: BatterySnapshot | None,
    threshold_percent: float,
) -> tuple[bool, str]:
    threshold = max(0.0, min(100.0, float(threshold_percent)))
    threshold_text = format_percent_value(threshold)
    if threshold <= 0:
        return False, "disabled"
    if snapshot is None:
        return False, f"battery unknown, threshold {threshold_text}"
    if not snapshot.battery_present:
        return False, f"no battery, threshold {threshold_text}"
    battery_text = format_percent_value(snapshot.percent)
    if snapshot.is_plugged:
        return False, f"battery {battery_text}, plugged in, threshold {threshold_text}"
    if snapshot.percent < threshold:
        return True, f"battery {battery_text}, threshold {threshold_text}"
    return False, f"battery {battery_text}, threshold {threshold_text}"


def format_percent_value(value: float | int) -> str:
    number = float(value)
    if number.is_integer():
        return f"{int(number)}%"
    return f"{number:.1f}%"


class DaemonRuntime:
    def __init__(self, service):
        self.service = service
        self.is_mac = sys.platform == 'darwin'
        self.keep_awake = KeepAwakeController()
        self.closed_lid_awake = ClosedLidAwakeController(
            use_system_disable=self.is_mac and sleep_helper_installed(), use_caffeinate=False)
        self.settings = None
        self.last_snapshot = None
        self.last_battery_snapshot = None
        self.last_battery_error = None
        self.last_power_connected = None
        self.last_lid_closed = None
        self.last_lid_error = None
        self.last_mac_sleep_snapshot = None
        self.last_mac_sleep_error = None
        self.last_status_history_error = None
        self.last_keep_awake_error = None
        self.last_closed_lid_awake_error = None
        self.battery_sleep_safeguard_active = False
        self.battery_sleep_safeguard_reason = ''
        self.external_holds = ExternalHoldMonitor()
        self.agent_awake_last_mode = None
        self.agent_awake_last_active_hold = False
        self.agent_awake_grace_until_monotonic = None
        self.agent_awake_requested = False
        self.external_hold_active = False
        self.external_hold_reasons: tuple[str, ...] = ()
        self.last_external_hold_errors: tuple[str, ...] = ()
        self._applied_grace_seconds: float | None = None
        self.closed_lid_display_sleep_requested = False
        self.lid_closed_led_hold_active = False
        self.next_lid_poll = self.next_sleep_poll = self.next_history_sample = 0.0
        self.next_pro_keepalive = 0.0
        self.devices = []
        self.device_events = None
        self.app_updates = None
        self.temperatures = TemperatureReader()
        self.view = {}

    def start(self):
        from .device_events import DeviceEvents
        events = None
        try:
            events = DeviceEvents()
            events.start()
            self.device_events = events
        except OSError as exc:
            if events:
                events.close()
            log_runtime(f'device notifications unavailable: {exc}')
        from .update import DailyUpdateCheck
        self.app_updates = DailyUpdateCheck()
        self.app_updates.check_if_due()

    @property
    def leds_enabled(self):
        return self.service.outputs_enabled

    @property
    def battery_preview_until(self):
        return self.service.battery_preview_until

    @battery_preview_until.setter
    def battery_preview_until(self, value):
        self.service.battery_preview_until = value
    def poll(self):
        if self.app_updates:
            self.app_updates.check_if_due()
        self.settings = load_settings()
        self.last_snapshot = self.service.monitor.snapshot()
        now = time.monotonic()
        battery = None
        if self.is_mac:
            try:
                battery = read_battery_snapshot(full_charge_watts=self.settings.battery_full_charge_watts)
                self.last_battery_error = None
            except Exception as exc:
                self.last_battery_error = str(exc)
        self.last_battery_snapshot = battery
        if battery is not None:
            self.update_battery_power_preview(battery)
        if self.device_events is None or self.device_events.changed.is_set():
            if self.device_events:
                self.device_events.changed.clear()
            try:
                self.devices = discover_devices()
                # Discovery already reads STATUS.TXT; don't read it twice.
                self.next_pro_keepalive = now + PRO_KEEPALIVE_SECONDS
                if self.device_events:
                    self.device_events.update()
            except Exception as exc:
                # A missing device must not stop Mac sleep policy or history.
                self.devices = []
                log_runtime(f'device discovery failed: {exc}')
        if self.is_mac and now >= self.next_pro_keepalive:
            self.next_pro_keepalive = now + PRO_KEEPALIVE_SECONDS
            self.read_pro_keepalive()
        try:
            self.migrate_device_settings()
        except OSError:
            log_runtime('device preferences could not be migrated')
        if self.is_mac:
            # Only the runtime loop mutates sleep controllers, never socket threads.
            self.keep_awake.set_enabled(self.service.keep_awake_enabled)
            self.sync_keep_awake(self.last_snapshot.aggregate.mode, battery)
        if self.is_mac and now >= self.next_lid_poll:
            self.next_lid_poll = now + 1
            try:
                self.accept_lid_state(read_lid_closed())
                self.last_lid_error = None
            except Exception as exc:
                self.last_lid_error = str(exc)
                self.next_lid_poll = now + SYSTEM_POLL_ERROR_BACKOFF_SECONDS
        if self.is_mac and now >= self.next_sleep_poll:
            try:
                self.last_mac_sleep_snapshot = read_mac_sleep_snapshot()
                self.last_mac_sleep_error = self.last_mac_sleep_snapshot.error or None
            except Exception as exc:
                self.last_mac_sleep_error = str(exc)
            self.next_sleep_poll = now + (SYSTEM_POLL_ERROR_BACKOFF_SECONDS
                if self.last_mac_sleep_error else MAC_SLEEP_POLL_SECONDS)
        if now >= self.next_history_sample:
            self.next_history_sample = now + HISTORY_SAMPLE_SECONDS
            mode = self.last_snapshot.aggregate.mode
            self.record_status_history(mode, battery, self.last_mac_sleep_snapshot)
        self.view = self.snapshot()

    def read_pro_keepalive(self):
        """Keep the Mac SD reader active without scanning or rewriting LEDs."""
        from .status_reader import read_status_bytes

        for device in self.devices:
            if device.model != 'SidePulse Pro' or device.connection != 'drive':
                continue
            try:
                with device_write_lock(device.root):
                    read_status_bytes(device.root / 'STATUS.TXT', max_bytes=512)
            except OSError as exc:
                log_runtime(f'Pro keepalive failed for {device.root}: {exc}')

    def migrate_device_settings(self):
        """Carry existing preferences across USB/storage views of the same serial."""
        from dataclasses import replace
        from .settings import save_settings
        settings = self.settings
        devices = list(settings.devices)
        for candidate in self.devices:
            if not candidate.device_id or candidate.serial == 'unassigned':
                continue
            aliases = {str(candidate.root), f'sidepulse-usb:{candidate.serial}'}
            current = next((item for item in devices if item.device_id == candidate.device_id), None)
            previous = next((item for item in devices if item.device_id in aliases), None)
            if previous:
                devices = [item for item in devices if item.device_id not in aliases]
                if not current:
                    devices.append(replace(previous, device_id=candidate.device_id, path=str(candidate.root)))
        if tuple(devices) != settings.devices:
            self.settings = replace(settings, devices=tuple(devices))
            save_settings(self.settings)

    def snapshot(self):
        return {
            'battery': asdict(self.last_battery_snapshot) if self.last_battery_snapshot else None,
            'battery_error': self.last_battery_error,
            'battery_preview_until': self.battery_preview_until,
            'lid_closed': self.last_lid_closed,
            'lid_error': self.last_lid_error,
            'sleep_error': self.last_mac_sleep_error,
            'history_error': self.last_status_history_error,
            'keep_awake_enabled': self.keep_awake.enabled,
            'keep_awake_active': self.keep_awake.process_running(),
            'closed_lid_awake_active': self.closed_lid_awake.active(),
            'battery_safeguard_active': self.battery_sleep_safeguard_active,
            'external_hold_active': self.external_hold_active,
            'external_hold_reasons': list(self.external_hold_reasons),
            'external_hold_errors': list(self.last_external_hold_errors),
            'app_update': dict(self.app_updates.state) if self.app_updates else {},
        }
    def close(self):
        self.temperatures.close()
        if self.device_events:
            self.device_events.close()
        try:
            self.closed_lid_awake.release()
        finally:
            self.keep_awake.release()
    def accept_lid_state(self, closed):
        if closed is None:
            return
        closed = bool(closed)
        previous = self.last_lid_closed
        self.last_lid_closed = closed
        self.sync_closed_lid_awake()
        if previous is None or previous == closed:
            return
        kind = LID_ANIMATION_CLOSED if closed else LID_ANIMATION_OPEN
        if closed:
            if not self.should_run_lid_close_animation():
                self.lid_closed_led_hold_active = False
                return
            self.lid_closed_led_hold_active = self.should_hold_lid_closed_led_state()
        else:
            self.lid_closed_led_hold_active = False
        self.play_lid_animation(kind)
    def play_lid_animation(self, kind):
        self.service.play_lid_animation(kind)
    def update_battery_power_preview(self, snapshot: BatterySnapshot) -> None:
        plugged = snapshot.is_plugged
        if self.last_power_connected is not None and self.last_power_connected != plugged:
            if self.settings.battery_show_on_power_change:
                self.battery_preview_until = (
                    time.monotonic()
                    + self.settings.battery_power_change_preview_seconds
                )
                log_runtime(
                    f"battery preview power={'plugged' if plugged else 'unplugged'}"
                )
        self.last_power_connected = plugged

    def record_status_history(
        self,
        mode: AgentMode,
        battery_snapshot: BatterySnapshot | None,
        mac_sleep_snapshot: MacSleepSnapshot | None,
    ) -> None:
        try:
            record = status_history_record(
                agent_mode=mode.value,
                display_status=display_status_for_mode(mode),
                battery=battery_snapshot,
                mac_sleep=mac_sleep_snapshot,
                lid_closed=self.last_lid_closed,
                keep_awake_requested=bool(self.keep_awake.holding_requested),
                keep_awake_active=bool(self.keep_awake.process_running()),
                sleep_prevention_policy=self.settings.sleep_prevention_policy,
                sleep_prevention_battery_safeguard_active=bool(
                    self.battery_sleep_safeguard_active
                ),
                sleep_prevention_min_battery_percent=(
                    self.settings.sleep_prevention_min_battery_percent
                ),
                closed_lid_awake_requested=bool(self.closed_lid_awake.last_requested),
                closed_lid_awake_active=bool(self.closed_lid_awake.active()),
                **(self.temperatures.read() if self.is_mac else {}),
            )
            append_status_history_record(record)
        except Exception as exc:
            error = str(exc)
            if error != self.last_status_history_error:
                self.last_status_history_error = error
                log_runtime(f"status_history error: {error}")
            return

        self.last_status_history_error = None

    def _lid_agents_active(self) -> bool | None:
        if self.last_snapshot is None:
            return None
        return bool(
            self.last_snapshot.aggregate.active_count > 0
            or self.agent_awake_requested
        )

    def should_hold_lid_closed_led_state(self) -> bool:
        return lid_closed_led_state_should_hold(
            lid_closed=self.last_lid_closed,
            sleep_prevention_policy=self.settings.sleep_prevention_policy,
            agents_active=self._lid_agents_active(),
            battery_safeguard_active=self.battery_sleep_safeguard_active,
        )

    def should_run_lid_close_animation(self) -> bool:
        return lid_close_animation_should_run(
            sleep_prevention_policy=self.settings.sleep_prevention_policy,
            agents_active=self._lid_agents_active(),
        )

    def sync_keep_awake(
        self,
        mode: AgentMode,
        battery_snapshot: BatterySnapshot | None = None,
    ) -> None:
        grace_seconds = getattr(self.settings, "sleep_prevention_grace_seconds", None)
        if grace_seconds is not None and grace_seconds != getattr(
            self, "_applied_grace_seconds", None
        ):
            self.keep_awake.grace_seconds = grace_seconds
            self._applied_grace_seconds = grace_seconds

        agents_active = self.update_agent_awake_request(mode)
        safeguard_active, safeguard_reason = sleep_prevention_battery_safeguard(
            battery_snapshot,
            self.settings.sleep_prevention_min_battery_percent,
        )
        if safeguard_active != self.battery_sleep_safeguard_active:
            log_runtime(
                "sleep_battery_safeguard="
                f"{'active' if safeguard_active else 'released'} "
                f"{safeguard_reason}"
            )
        self.battery_sleep_safeguard_active = safeguard_active
        self.battery_sleep_safeguard_reason = safeguard_reason
        policy = self.settings.sleep_prevention_policy
        should_hold = awake_policy_should_hold(
            policy,
            agents_active=agents_active,
        ) and not safeguard_active
        if policy == SLEEP_PREVENTION_AGENTS and not safeguard_active:
            self.keep_awake.grace_until_monotonic = self.agent_awake_grace_until_monotonic
        else:
            self.keep_awake.grace_until_monotonic = None
        was_running = self.keep_awake.process_running()
        self.keep_awake.update_requested(should_hold, mode=mode)
        is_running = self.keep_awake.process_running()
        if was_running != is_running:
            log_runtime(f"keep_awake={'active' if is_running else 'released'}")
        if self.keep_awake.last_error != self.last_keep_awake_error:
            self.last_keep_awake_error = self.keep_awake.last_error
            if self.last_keep_awake_error:
                log_runtime(f"keep_awake error: {self.last_keep_awake_error}")

        self.sync_closed_lid_awake(agents_active=agents_active)

    def _evaluate_external_hold(self) -> bool:
        external_holds = getattr(self, "external_holds", None)
        external_settings = getattr(
            self.settings, "sleep_prevention_external_holds", None
        )
        policy = getattr(self.settings, "sleep_prevention_policy", SLEEP_PREVENTION_AGENTS)
        if (
            external_holds is None
            or external_settings is None
            or policy != SLEEP_PREVENTION_AGENTS
        ):
            if external_holds is not None:
                external_holds.reset_process_cache()
            was_active = getattr(self, "external_hold_active", False)
            self.external_hold_active = False
            self.external_hold_reasons = ()
            self.last_external_hold_errors = ()
            if was_active:
                log_runtime("external_hold=released")
            return False

        evaluation = external_holds.evaluate(external_settings)
        was_active = getattr(self, "external_hold_active", False)
        previous_errors = getattr(self, "last_external_hold_errors", ())
        self.external_hold_active = evaluation.active
        self.external_hold_reasons = evaluation.reasons
        self.last_external_hold_errors = evaluation.errors
        if evaluation.active and not was_active:
            log_runtime(f"external_hold=active ({', '.join(evaluation.reasons)})")
        elif not evaluation.active and was_active:
            log_runtime("external_hold=released")
        if evaluation.errors != previous_errors:
            for error in evaluation.errors:
                log_runtime(f"external_hold error: {error}")
        return evaluation.active

    def update_agent_awake_request(self, mode: AgentMode) -> bool:
        current = time.monotonic()
        snapshot = getattr(self, "last_snapshot", None)
        statuses = snapshot.statuses if snapshot is not None else None
        collected_at = snapshot.collected_at if snapshot is not None else None
        external_active = DaemonRuntime._evaluate_external_hold(self)
        active_hold = (
            session_hold_active(
                mode,
                statuses,
                now=collected_at,
                stale_after_seconds=getattr(self.settings, "session_timeout_seconds", None),
            )
            or external_active
        )
        requested, self.agent_awake_grace_until_monotonic = evaluate_awake_request(
            mode,
            now=current,
            grace_seconds=self.keep_awake.grace_seconds,
            last_mode=getattr(self, "agent_awake_last_mode", None),
            last_active_hold=getattr(self, "agent_awake_last_active_hold", False),
            grace_until_monotonic=getattr(
                self, "agent_awake_grace_until_monotonic", None
            ),
            active_hold=active_hold,
        )
        self.agent_awake_last_active_hold = active_hold
        self.agent_awake_last_mode = mode
        self.agent_awake_requested = requested
        return requested

    def sync_closed_lid_awake(self, *, agents_active: bool | None = None) -> None:
        was_active = self.closed_lid_awake.active()
        external_display_active = external_display_is_active()
        battery_snapshot = getattr(self, "last_battery_snapshot", None)
        clamshell_eligible = bool(
            external_display_active is True
            and battery_snapshot is not None
            and battery_snapshot.is_plugged
        )
        self.closed_lid_awake.set_use_system_disable(
            sleep_helper_installed() and not clamshell_eligible
        )
        policy = self.settings.sleep_prevention_policy
        if self.battery_sleep_safeguard_active or clamshell_eligible:
            policy = SLEEP_PREVENTION_NEVER
        self.closed_lid_awake.update(
            policy,
            agents_active=self.agent_awake_requested if agents_active is None else agents_active,
        )
        is_active = self.closed_lid_awake.active()
        if was_active != is_active:
            log_runtime(
                f"closed_lid_awake={'active' if is_active else 'released'} "
                f"policy={self.settings.sleep_prevention_policy}"
            )
        if self.closed_lid_awake.last_error != self.last_closed_lid_awake_error:
            self.last_closed_lid_awake_error = self.closed_lid_awake.last_error
            if self.last_closed_lid_awake_error:
                log_runtime(
                    f"closed_lid_awake error: {self.last_closed_lid_awake_error}"
                )

        should_sleep_display = closed_lid_display_sleep_should_request(
            lid_closed=getattr(self, "last_lid_closed", None),
            external_display_active=external_display_active,
            system_sleep_disabled=self.closed_lid_awake.system_disable_active(),
        )
        if not should_sleep_display:
            self.closed_lid_display_sleep_requested = False
            return
        if getattr(self, "closed_lid_display_sleep_requested", False):
            return
        try:
            run_pmset_displaysleepnow()
            self.closed_lid_display_sleep_requested = True
            log_runtime("lid_display_sleep=requested")
        except Exception as exc:
            self.closed_lid_display_sleep_requested = False
            log_runtime(f"lid_display_sleep error: {exc}")
