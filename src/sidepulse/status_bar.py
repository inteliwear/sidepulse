from __future__ import annotations

import json
import math
import re
import shlex
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

try:
    import objc
    from AppKit import (
        NSApp,
        NSApplication,
        NSApplicationActivationPolicyAccessory,
        NSAppearanceNameAqua,
        NSAppearanceNameDarkAqua,
        NSAlert,
        NSAlertFirstButtonReturn,
        NSAlertSecondButtonReturn,
        NSAffineTransform,
        NSBackingStoreBuffered,
        NSBezierPath,
        NSBezelStyleRounded,
        NSButton,
        NSButtonTypeSwitch,
        NSColor,
        NSDatePicker,
        NSHourMinuteDatePickerElementFlag,
        NSTextFieldAndStepperDatePickerStyle,
        NSCompositingOperationSourceOver,
        NSCompositingOperationSourceIn,
        NSEventTrackingRunLoopMode,
        NSFont,
        NSFontAttributeName,
        NSFontWeightBold,
        NSForegroundColorAttributeName,
        NSGraphicsContext,
        NSImage,
        NSMenu,
        NSMenuItem,
        NSEventModifierFlagCommand,
        NSOffState,
        NSOnState,
        NSOpenPanel,
        NSPopUpButton,
        NSPasteboard,
        NSPasteboardTypeString,
        NSRectFillUsingOperation,
        NSScrollView,
        NSSavePanel,
        NSSlider,
        NSStatusBar,
        NSTabView,
        NSTabViewItem,
        NSTextField,
        NSTextView,
        NSView,
        NSViewHeightSizable,
        NSViewWidthSizable,
        NSWorkspace,
        NSWorkspaceAccessibilityDisplayOptionsDidChangeNotification,
        NSWindow,
        NSWindowStyleMaskClosable,
        NSWindowStyleMaskMiniaturizable,
        NSWindowStyleMaskTitled,
        NSSquareStatusItemLength,
    )
    from Foundation import NSDate, NSMutableAttributedString, NSRunLoop, NSRunLoopCommonModes, NSObject, NSString, NSTimer, NSTimeZone, NSURL
except ImportError as exc:  # pragma: no cover - only exercised on non-macOS setups.
    raise SystemExit(
        f"The status-bar app requires PyObjC/AppKit ({exc}):\n"
        "  python3 -m pip install pyobjc-framework-Cocoa"
    ) from exc

try:
    from ScriptingBridge import SBApplication
except ImportError:  # pragma: no cover - only the Ghostty integration needs this.
    SBApplication = None

from .battery import (
    BatterySnapshot,
    format_watts,
    program_for_battery,
)
from .audit import (
    default_status_audit_log_path,
    default_status_history_log_path,
    export_status_audit_csv,
    export_status_audit_html,
    read_status_history_records,
)
from .device_writer import (
    DEFAULT_FILE_NAME,
    MOUNT_ROOT,
    DeviceCandidate,
    DeviceWriteError,
    control_target_exists,
    normalize_led_text,
    path_exists,
    target_from_device_path,
    validate_led_text,
)
from .firmware_status import FirmwareStatus, FirmwareStatusReader, install_update
from .update import BuildInfo, GITHUB_MAIN_URL
from .ipc import UICommandServer
from .program_transport import daemon_command, write_daemon_program as write_led_program
from .herdr import (
    configure_plugin as configure_herdr_plugin,
    detect_config as detect_herdr_config,
    executable_path as herdr_executable_path,
    focus_pane as focus_herdr_pane,
    live_pane_identity,
)
from .install import (
    configure_chatgpt_cloud_monitoring,
    configure_t3code_monitoring,
    configure_antigravity_hooks,
    install_claude_hooks,
    install_codex_hooks,
    install_cursor_hooks,
    install_grok_hooks,
    install_junie_hooks,
    install_opencode_plugin,
    uninstall_claude_hooks,
    uninstall_codex_hooks,
    uninstall_cursor_hooks,
    uninstall_grok_hooks,
    uninstall_junie_hooks,
    uninstall_opencode_plugin,
)
from .led_status import (
    led_count_for_target,
    apply_brightness,
    brightness_percent,
    normalize_brightness,
    normalized_device_name,
    program_for_agent_mode,
)
from .links import IOSLink, load_ios_links, remove_ios_link, send_ios_program
from .virtual_device import (
    FRAME_INTERVAL,
    VIRTUAL_DEVICE_ID,
    VIRTUAL_DEVICE_NAME,
    VirtualLedView,
    VirtualStatusDevice,
)
from .lid_sleep import (
    sleep_helper_install_command,
    sleep_helper_installed,
)
from .antigravity_opener import run_antigravity_helper
from .agent_terminal import AgentTerminal, claude_session_terminal, herdr_client_terminal, junie_session_terminal
from .junie_index import junie_session_info
from .log_files import delete_logs
from .models import AgentMode, AgentStatus, MODE_LABELS, REMOTE_HERDR_ORIGIN, provider_label
from .providers import (
    ProviderConfig,
    detect_antigravity_config,
    detect_claude_config,
    detect_codex_config,
    detect_cursor_config,
    detect_grok_config,
    detect_junie_config,
    detect_opencode_config,
    default_state_dir,
)
from .sd_eject_guard_launch import (
    SD_EJECT_GUARD_DISPLAY_NAME,
    install_sd_eject_guard,
    sd_eject_guard_installed,
    uninstall_sd_eject_guard,
)
from .service_launch import service_is_running, stop_service
from .session_actions import (
    SESSION_OPEN_APP,
    SESSION_OPEN_JETBRAINS,
    SESSION_OPEN_T3,
    SESSION_OPEN_TERMINAL,
    SESSION_OPEN_VSCODE,
    SessionOpenTarget,
    available_session_open_targets,
    default_session_open_action,
    default_session_open_target,
    is_t3_origin,
    jetbrains_terminal_ide,
    preferred_session_open_actions,
    session_open_action_label,
    session_open_origin,
    session_open_target,
)
from .text_utils import truncate_text
from .settings import (
    ANIMATION_STATE_LID_CLOSED,
    ANIMATION_STATE_LID_OPEN,
    ANIMATION_STATES,
    AGENT_ANIMATION_ADD_CUSTOM,
    AGENT_ANIMATION_AMBER_PULSE,
    AGENT_ANIMATION_CYAN_COMPLETE,
    AGENT_ANIMATION_CYAN_ROLL,
    AGENT_ANIMATION_EMBER_ATTENTION,
    AGENT_ANIMATION_EMBER_COMPLETE,
    AGENT_ANIMATION_EMBER_IDLE,
    AGENT_ANIMATION_EMBER_LID_OPEN,
    AGENT_ANIMATION_EMBER_TIDE,
    AGENT_ANIMATION_IDLE_PULSE,
    AGENT_ANIMATION_KITT,
    AGENT_ANIMATION_KITT_RED,
    AGENT_ANIMATION_LID_CLOSED,
    AGENT_ANIMATION_LID_OPEN,
    AGENT_ANIMATION_MODES,
    AGENT_ANIMATION_NEON_ATTENTION,
    AGENT_ANIMATION_NEON_COMPLETE,
    AGENT_ANIMATION_NEON_IDLE,
    AGENT_ANIMATION_NEON_LID_OPEN,
    AGENT_ANIMATION_NEON_ROLL,
    AGENT_ANIMATION_NIGHT_RIDER,
    AGENT_ANIMATION_IMMEDIATE_OFF,
    AGENT_ANIMATION_SLOW_OFF,
    AGENT_ANIMATION_PURPLE_ATTENTION,
    AGENT_ANIMATION_PURPLE_COMPLETE,
    AGENT_ANIMATION_PURPLE_IDLE,
    AGENT_ANIMATION_PURPLE_LID_OPEN,
    AGENT_ANIMATION_PURPLE_TIDE,
    AGENT_ANIMATION_SOLID_GREEN,
    AGENT_ANIMATION_BUILT_IN_PROFILE_IDS,
    DEFAULT_HISTORY_TIMEFRAME_SECONDS,
    DEFAULT_LOG_RETENTION_DAYS,
    DEFAULT_SESSION_TIMEOUT_SECONDS,
    DEFAULT_SLEEP_PREVENTION_MIN_BATTERY_PERCENT,
    HISTORY_TIMEFRAME_1H_SECONDS,
    HISTORY_TIMEFRAME_6H_SECONDS,
    HISTORY_TIMEFRAME_12H_SECONDS,
    HISTORY_TIMEFRAME_24H_SECONDS,
    HISTORY_TIMEFRAME_48H_SECONDS,
    HISTORY_TIMEFRAME_CHOICES,
    LED_DISPLAY_AGENT,
    LED_DISPLAY_BATTERY,
    LED_DISPLAY_CUSTOM,
    LID_ANIMATION_CLOSED,
    LID_ANIMATION_OPEN,
    SLEEP_PREVENTION_AGENTS,
    SLEEP_PREVENTION_ALWAYS,
    SLEEP_PREVENTION_CHOICES,
    SLEEP_PREVENTION_NEVER,
    TERMINAL_APP_ALACRITTY,
    TERMINAL_APP_CUSTOM,
    TERMINAL_APP_GHOSTTY,
    TERMINAL_APP_ITERM,
    TERMINAL_APP_KITTY,
    TERMINAL_APP_TERMINAL,
    TERMINAL_APP_CHOICES,
    TERMINAL_APP_WARP,
    TERMINAL_APP_WEZTERM,
    AgentMonitorSettings,
    DarkHours,
    LedAnimationSetting,
    agent_animation_profile_document,
    agent_animation_profile_id,
    custom_agent_animation_id,
    default_settings_path,
    default_lid_animation,
    load_settings,
    read_log_retention_days,
    normalize_terminal_app,
    normalize_animation_duration,
    save_settings,
    with_imported_agent_animation_profile,
)
from .program_status import PROGRAM_ID_PREFIX, RECENT_SESSION_LIMIT, SESSION_CLOSED_EVENT
from .status_bar_launch import install_launch_agent, launch_agent_installed
from .status_icon import NativeStatusIconRenderer


@dataclass(frozen=True)
class StatusBarState:
    label: str
    symbol: str
    priority: int


LINKED_PHONE_DEVICE_PREFIX = "ios/"


@dataclass(frozen=True)
class StatusBarDevice:
    device_id: str
    name: str
    root: Path
    target: Path
    connected: bool
    display: str
    brightness: int = 255
    reason: str = ""
    remote_link: IOSLink | None = None


class AnimationProgramTextView(NSTextView):
    """NSTextView with reliable edit shortcuts in an accessory application."""

    def performKeyEquivalent_(self, event):
        if int(event.modifierFlags()) & int(NSEventModifierFlagCommand):
            key = str(event.charactersIgnoringModifiers() or "").casefold()
            action = {
                "x": self.cut_,
                "c": self.copy_,
                "v": self.paste_,
                "a": self.selectAll_,
            }.get(key)
            if action is not None:
                action(None)
                return True
        return objc.super(AnimationProgramTextView, self).performKeyEquivalent_(event)


class AgentAnimationMenuItemView(NSView):
    """Interactive menu row with a SidePulse Notch-rendered animation preview."""

    def initWithFrame_(self, frame):
        self = objc.super(AgentAnimationMenuItemView, self).initWithFrame_(frame)
        if self is not None:
            self.popup = None
            self.mode = None
            self.animation_id = None
            self.preview_program = None
            self.label = add_label(self, "", 10, 7, 106, 20)
            self.animation_preview = VirtualLedView.alloc().initWithFrame_(
                ((122, 2), (72, 28))
            )
            self.animation_preview.setCompactPreview_(True)
            self.addSubview_(self.animation_preview)
        return self

    def configurePopup_mode_animation_label_program_(
        self,
        popup,
        mode,
        animation_id,
        label,
        program,
    ):
        self.popup = popup
        self.mode = str(mode)
        self.animation_id = str(animation_id)
        self.label.setStringValue_(str(label))
        self.preview_program = str(program)

    def viewWillDraw(self):
        # Menu rows need a WASM player only when their popup is actually drawn.
        if self.preview_program is not None:
            self.animation_preview.setProgram_(self.preview_program)
            self.preview_program = None
        objc.super(AgentAnimationMenuItemView, self).viewWillDraw()

    def mouseDown_(self, _event):
        popup = self.popup
        if popup is None:
            return
        for index in range(popup.numberOfItems()):
            item = popup.itemAtIndex_(index)
            payload = item.representedObject()
            if (
                isinstance(payload, dict)
                and payload.get("mode") == self.mode
                and payload.get("animation_id") == self.animation_id
            ):
                popup.selectItemAtIndex_(index)
                break
        target = popup.target()
        if target is not None:
            target.setAgentAnimationStyle_(popup)
        popup.menu().cancelTracking()


@dataclass(frozen=True)
class TerminalAppSpec:
    key: str
    label: str
    app_names: tuple[str, ...]
    system_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class TerminalSessionHints:
    provider: str
    session_id: str
    cwd: str
    title: str
    match_title: str = ""


STATE_IDLE = StatusBarState("Idle", "circle", 4)
STATE_WORKING = StatusBarState("Working", "arrow.triangle.2.circlepath", 2)
STATE_DONE = StatusBarState("Done", "checkmark.circle", 3)
STATE_ASK = StatusBarState("Ask", "questionmark.circle", 1)
STATUS_ICON_FRAME_SECONDS = 1.0 / 30.0
STATUS_ICON_FRAME_COUNT = 48
STATUS_BAR_DEVICE_PRIORITY = ("sidepulsepro", "sidepulsedot", "pulsedot")
STATUS_BAR_KEEPALIVE_VOLUME_NAMES = (
    "SidePulsePro",
    "SidePulseDot",
    "PulseDot",
)
STATUS_BAR_REFRESH_SECONDS = 2.0
STATUS_HISTORY_SAMPLE_SECONDS = 15.0
STATUS_BAR_DEVICE_POLL_SECONDS = 2.0
SIDEPULSE_NOTCH_FEATURE_ENABLED = True
STATUS_BAR_MAX_LINES_PER_SOURCE = 500
SETTINGS_WINDOW_WIDTH = 680
SETTINGS_WINDOW_HEIGHT = 560
SETTINGS_AGENTS_WINDOW_HEIGHT = SETTINGS_WINDOW_HEIGHT + 152
SETTINGS_ANIMATIONS_WINDOW_WIDTH = 720
SETTINGS_ANIMATIONS_WINDOW_HEIGHT = 500
SETTINGS_TAB_Y = 44
SETTINGS_TAB_TOP_MARGIN = 20
STATUS_BAR_HISTORY_CHART_RECORD_LIMIT = 2400
STATUS_BAR_HISTORY_CHART_RECORD_LIMIT_PADDING = 300
STATUS_BAR_HISTORY_CHART_RECORD_LIMIT_MULTIPLIER = 3.0
AGENT_ANIMATION_DEVICE_PREVIEW_SECONDS = 3.0
AGENT_ANIMATION_EDITOR_DEVICE_PREVIEW_SECONDS = 10.0
AGENT_ANIMATION_PROFILE_CUSTOM = ""
LID_ANIMATION_LABELS = {
    LID_ANIMATION_CLOSED: "Lid Closed",
    LID_ANIMATION_OPEN: "Lid Open",
}
ANIMATION_STATE_LABELS = {
    **{mode.value: MODE_LABELS[mode] for mode in AgentMode},
    ANIMATION_STATE_LID_OPEN: "Lid Open",
    ANIMATION_STATE_LID_CLOSED: "Lid Closed",
}
ANIMATION_UI_STATES = tuple(
    state
    for state in ANIMATION_STATES
    if state
    not in {
        AgentMode.TOOL_RUNNING.value,
        AgentMode.LONG_TASK_PROGRESS.value,
    }
)
ANIMATION_STATE_LABELS[AgentMode.WORKING.value] = "Working / Tool / Long Task"
LID_KIND_BY_ANIMATION_STATE = {
    ANIMATION_STATE_LID_OPEN: LID_ANIMATION_OPEN,
    ANIMATION_STATE_LID_CLOSED: LID_ANIMATION_CLOSED,
}
SLEEP_PREVENTION_LABELS = {
    SLEEP_PREVENTION_NEVER: "Never",
    SLEEP_PREVENTION_AGENTS: "When Agents Work",
    SLEEP_PREVENTION_ALWAYS: "Always",
}
HISTORY_TIMEFRAME_LABELS = {
    HISTORY_TIMEFRAME_1H_SECONDS: "Last 1h",
    HISTORY_TIMEFRAME_6H_SECONDS: "Last 6h",
    HISTORY_TIMEFRAME_12H_SECONDS: "Last 12h",
    HISTORY_TIMEFRAME_24H_SECONDS: "Last 24h",
    HISTORY_TIMEFRAME_48H_SECONDS: "Last 48h",
}
TERMINAL_APP_LABELS = {
    TERMINAL_APP_TERMINAL: "Terminal",
    TERMINAL_APP_ITERM: "iTerm",
    TERMINAL_APP_GHOSTTY: "Ghostty",
    TERMINAL_APP_WARP: "Warp",
    TERMINAL_APP_KITTY: "Kitty",
    TERMINAL_APP_WEZTERM: "WezTerm",
    TERMINAL_APP_ALACRITTY: "Alacritty",
    TERMINAL_APP_CUSTOM: "Custom",
}
TERMINAL_APP_SPECS = (
    TerminalAppSpec(
        TERMINAL_APP_TERMINAL,
        "Terminal",
        ("Terminal.app",),
        (
            "/System/Applications/Utilities/Terminal.app",
            "/Applications/Utilities/Terminal.app",
            "/Applications/Terminal.app",
        ),
    ),
    TerminalAppSpec(TERMINAL_APP_ITERM, "iTerm", ("iTerm.app", "iTerm2.app")),
    TerminalAppSpec(
        TERMINAL_APP_GHOSTTY,
        "Ghostty",
        ("Ghostty.app", "Ghostly.app"),
    ),
    TerminalAppSpec(TERMINAL_APP_WARP, "Warp", ("Warp.app",)),
    TerminalAppSpec(TERMINAL_APP_KITTY, "Kitty", ("kitty.app", "Kitty.app")),
    TerminalAppSpec(TERMINAL_APP_WEZTERM, "WezTerm", ("WezTerm.app",)),
    TerminalAppSpec(TERMINAL_APP_ALACRITTY, "Alacritty", ("Alacritty.app",)),
)


def state_for_mode(mode: AgentMode) -> StatusBarState:
    if mode in {AgentMode.WAITING_FOR_INPUT, AgentMode.BLOCKED_ERROR}:
        return STATE_ASK
    if mode in {
        AgentMode.WORKING,
        AgentMode.TOOL_RUNNING,
        AgentMode.LONG_TASK_PROGRESS,
    }:
        return STATE_WORKING
    if mode == AgentMode.COMPLETED:
        return STATE_DONE
    return STATE_IDLE


def format_percent_value(value: float | int) -> str:
    number = float(value)
    if number.is_integer():
        return f"{int(number)}%"
    return f"{number:.1f}%"


def schedule_status_bar_timer(interval: float, target, selector: str):
    """Schedule periodic work while menus and other tracking UI are active."""
    timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        interval, target, selector, None, True,
    )
    run_loop = NSRunLoop.mainRunLoop()
    for mode in (NSRunLoopCommonModes, NSEventTrackingRunLoopMode):
        run_loop.addTimer_forMode_(timer, mode)
    return timer


class StatusBarController(NSObject):
    def init(self):
        self = objc.super(StatusBarController, self).init()
        if self is None:
            return None

        self.settings = load_settings()
        self.antigravity_open_queue = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chat-opener")
        self.app_build = BuildInfo.current()
        self.open_settings_on_launch = False
        self.open_menu_on_launch = False
        self.monitor = self.build_monitor()
        self.event_server = None
        self.daemon_recovery_thread = None
        self.status_item = None
        self.status_icon_timer = None
        self.status_icon_renderer = None
        self.status_icon_native_failed = False
        self.tracking_status_menu = None
        self.timer = None
        self.device_timer = None
        self.agent_animation_preview_timer = None
        self.settings_window = None
        self.agent_animation_editor_window = None
        self.agent_animation_editor_mode = None
        self.agent_animation_editor_existing_id = None
        self.agent_animation_editor_name = None
        self.agent_animation_editor_program = None
        self.agent_animation_editor_preview = None
        self.agent_animation_editor_preview_status = None
        self.agent_animation_profile_editor_window = None
        self.agent_animation_profile_editor_name = None
        self.selected_agent_animation_profile_id = (
            self.settings.matching_agent_animation_profile_id()
            or AGENT_ANIMATION_PROFILE_CUSTOM
        )
        self.setup_window = None
        self.settings_fields = {}
        self.settings_buttons = {}
        self.setup_fields = {}
        self.setup_buttons = {}
        self.last_snapshot = None
        self.last_battery_snapshot = None
        self.last_battery_error = None
        self.battery_preview_until = 0.0
        self.current_state = STATE_IDLE
        self.device_errors = {}
        self.firmware_reader = FirmwareStatusReader()
        self.firmware_status = {}
        self.firmware_check_in_flight = False
        self.firmware_roots = ()
        self.firmware_upgrade_root = None
        self.firmware_led_hold_until = 0.0
        self.firmware_messages = {}
        self.leds_enabled = True
        self.last_led_error = None
        self.last_led_display_kind = LED_DISPLAY_AGENT
        self.last_connected_device_signature = None
        self.event_refresh_pending = False
        self.virtual_status_device = VirtualStatusDevice.alloc().init()
        return self

    def applicationDidFinishLaunching_(self, _notification):
        NSApp.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        install_standard_edit_menu()
        log_status_bar("launching status item")
        self.start_event_server()

        self.status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(
            NSSquareStatusItemLength
        )
        button = self.status_item.button()
        button.setTitle_("")
        self.status_item.setVisible_(self.settings.show_menu_bar_icon)
        self.set_status(STATE_IDLE)
        NSWorkspace.sharedWorkspace().notificationCenter().addObserver_selector_name_object_(
            self, "statusIconAccessibilityChanged:",
            NSWorkspaceAccessibilityDisplayOptionsDidChangeNotification, None,
        )
        log_status_bar("status item created")

        self.refresh_(None)
        self.timer = schedule_status_bar_timer(
            STATUS_BAR_REFRESH_SECONDS,
            self,
            "refresh:",
        )
        self.device_timer = schedule_status_bar_timer(
            STATUS_BAR_DEVICE_POLL_SECONDS,
            self,
            "pollDevices:",
        )
        self.show_setup_window_if_needed()
        if SIDEPULSE_NOTCH_FEATURE_ENABLED and self.settings.virtual_status_device_enabled:
            self.virtual_status_device.show()
        else:
            self.virtual_status_device.hide()

        if self.open_settings_on_launch:
            self.show_settings_window()
        elif self.open_menu_on_launch and self.setup_window is None:
            # Let the status item reach the menu bar before opening its menu.
            self.performSelector_withObject_afterDelay_("openStatusMenu:", None, 0.3)

    def applicationShouldHandleReopen_hasVisibleWindows_(self, _application, _visible):
        # Launching the app again from Spotlight, Finder or the Dock.
        self.show_status_menu()
        return True

    @objc.IBAction
    def openStatusMenu_(self, _sender):
        self.show_status_menu()

    def show_status_menu(self) -> None:
        item = self.status_item
        if item is None or not item.isVisible():
            # A hidden menu-bar icon has no menu to open.
            self.show_settings_window()
            return
        self.refresh_(None)  # Show current sessions, not a menu from before the service started.
        item.button().performClick_(None)

    @objc.IBAction
    def refresh_(self, _sender):
        try:
            snapshot = self.monitor.snapshot(include_stale=False)
        except Exception as exc:
            log_status_bar(f"refresh error: {exc}")
            self.set_status(STATE_ASK)
            self.refresh_t3_monitoring({})
            battery_snapshot = self.read_battery_snapshot()
            self.sync_leds(AgentMode.BLOCKED_ERROR, battery_snapshot, LED_DISPLAY_AGENT)
            self.status_item.setMenu_(build_error_menu(exc, self))
            unavailable = isinstance(exc.__cause__, (FileNotFoundError, ConnectionRefusedError))
            now = time.monotonic()
            if unavailable:
                first = getattr(self, 'daemon_unavailable_since', now)
                self.daemon_unavailable_since = first
                if now - first >= 5 and now >= getattr(self, 'next_daemon_recovery', 0):
                    self.restartDaemon_(None)
            return

        self.daemon_unavailable_since = time.monotonic()
        self.last_snapshot = snapshot
        self.refresh_t3_monitoring()
        battery_snapshot = self.read_battery_snapshot()
        state = state_for_mode(snapshot.aggregate.mode)
        self.observe_connected_devices()
        self.check_firmware()
        self.sync_leds(
            snapshot.aggregate.mode,
            battery_snapshot,
            self.active_led_display_kind(battery_snapshot),
        )
        self.set_status(state)
        self.status_item.setMenu_(build_menu(snapshot, state, self))

    @objc.IBAction
    def forceRefresh_(self, _sender):
        self.firmware_roots = ()
        self.refresh_(None)

    @objc.IBAction
    def openAppUpdates_(self, _sender):
        open_url(GITHUB_MAIN_URL)

    def check_firmware(self) -> None:
        roots = tuple(
            device.root for device in self.status_bar_devices(remember=False)
            if device.connected and device.remote_link is None and device.device_id != VIRTUAL_DEVICE_ID
        )
        if self.firmware_check_in_flight or self.firmware_upgrade_root is not None:
            return
        if roots == self.firmware_roots:
            return
        self.firmware_status = {root: status for root, status in self.firmware_status.items() if root in roots}
        self.firmware_messages = {root: message for root, message in self.firmware_messages.items() if root in roots}
        self.firmware_roots = roots
        self.firmware_check_in_flight = True
        threading.Thread(target=self.read_firmware_worker, args=(roots,), daemon=True).start()

    def read_firmware_worker(self, roots) -> None:
        try:
            statuses = self.firmware_reader.read(roots)
        except Exception as exc:
            statuses = {root: FirmwareStatus(error=str(exc)) for root in roots}
        self.performSelectorOnMainThread_withObject_waitUntilDone_(
            "handleFirmwareStatus:", statuses, False,
        )

    def handleFirmwareStatus_(self, statuses):
        self.firmware_status = dict(statuses)
        self.firmware_messages = {
            root: message for root, message in self.firmware_messages.items()
            if root == self.firmware_upgrade_root
        }
        self.firmware_check_in_flight = False
        self.rebuild_firmware_menu()

    def rebuild_firmware_menu(self) -> None:
        if self.status_item is not None and self.last_snapshot is not None:
            self.status_item.setMenu_(build_menu(self.last_snapshot, self.current_state, self))

    @objc.IBAction
    def upgradeFirmware_(self, sender):
        root = Path(str(sender.representedObject()))
        status = self.firmware_status.get(root)
        connected = any(
            device.connected and device.root == root
            for device in self.status_bar_devices(remember=False)
        )
        if self.firmware_upgrade_root is not None or not connected or status is None or not status.outdated:
            return
        try:
            daemon_command({'type': 'output_control', 'pause_seconds': 300}, timeout=1)
        except Exception as exc:
            self.firmware_messages[root] = ("Could not pause LED output", str(exc))
            self.rebuild_firmware_menu()
            return
        self.firmware_upgrade_root = root
        self.firmware_messages[root] = ("Updating firmware…", "Keep the device connected")
        self.close_status_menu()
        self.rebuild_firmware_menu()
        threading.Thread(target=self.upgrade_firmware_worker, args=(status,), daemon=True).start()

    def upgrade_firmware_worker(self, status) -> None:
        try:
            install_update(status.device, status.latest)
            message = (
                f"Firmware {status.latest} transferred. Leave the device connected for at least "
                "10 seconds, then reconnect to confirm installation."
            )
            success = True
        except Exception as exc:
            message = f"Firmware upgrade failed: {exc}"
            success = False
        self.performSelectorOnMainThread_withObject_waitUntilDone_(
            "handleFirmwareUpgrade:", (str(status.device.root), message, success), False,
        )

    def handleFirmwareUpgrade_(self, payload):
        root, message, success = payload
        self.firmware_upgrade_root = None
        self.firmware_led_hold_until = time.monotonic() + 10
        try:
            daemon_command({'type': 'output_control', 'pause_seconds': 10})
        except Exception as exc:
            log_status_bar(f'firmware output resume error: {exc}')
        title = "Reconnect to confirm firmware update" if success else "Firmware upgrade failed"
        self.firmware_messages[Path(root)] = (title, message)
        self.rebuild_firmware_menu()
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Firmware transferred" if success else "Firmware upgrade failed")
        alert.setInformativeText_(message)
        alert.addButtonWithTitle_("OK")
        alert.runModal()

    @objc.IBAction
    def openDeepLink_(self, sender):
        url = sender.representedObject()
        if not url:
            return
        open_url(str(url))

    @objc.IBAction
    def resumeSession_(self, sender):
        command = sender.representedObject()
        if command:
            open_terminal_command(
                str(command),
                terminal_app=self.settings.session_terminal_app,
                custom_terminal_path=self.settings.custom_terminal_path,
            )

    @objc.IBAction
    def openSession_(self, sender):
        self.open_session(sender.representedObject(), None, remember=False)

    @objc.IBAction
    def openSessionPrimary_(self, sender):
        self.open_session(
            sender.representedObject(),
            None,
            remember=False,
        )
        self.close_status_menu()

    @objc.IBAction
    def openSessionOptions_(self, sender):
        status = sender.representedObject()
        if not isinstance(status, AgentStatus):
            return
        menu = build_session_options_menu(status, datetime.now().astimezone(), self)
        try:
            height = sender.bounds().size.height
        except Exception:
            try:
                height = sender.bounds()[1][1]
            except Exception:
                height = 0
        menu.popUpMenuPositioningItem_atLocation_inView_(None, (0, height), sender)

    @objc.IBAction
    def reviewAntigravityAccess_(self, sender):
        status = sender.representedObject()
        if not isinstance(status, AgentStatus):
            return
        if confirm_antigravity_access():
            self.antigravity_open_queue.submit(self.open_antigravity_conversation, status.session_id, True)

    @objc.IBAction
    def openSessionWithAction_(self, sender):
        payload = sender.representedObject()
        if not isinstance(payload, dict):
            return
        self.open_session(payload.get("status"), payload.get("action"), remember=True)
        self.close_status_menu()

    @objc.IBAction
    def setProviderOpenPreference_(self, sender):
        selected = sender.selectedItem()
        payload = selected.representedObject() if selected is not None else None
        if not isinstance(payload, dict):
            return
        provider = payload.get("provider")
        action = payload.get("action")
        if not isinstance(provider, str) or not isinstance(action, str):
            return
        label = "T3 Code" if provider == "t3code" else provider.title()
        try:
            self.settings = self.settings.with_provider_session_open_action(
                provider, None if action == "automatic" else action
            )
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save {label} opener: {exc}")
            self.settings = load_settings()
            self.refresh_settings_window()
            return
        self.set_settings_message(
            f"{label} sessions: "
            f"{provider_open_action_label(provider, action, self.settings)}."
        )

    @objc.IBAction
    def setSessionTerminal_(self, sender):
        selected = sender.selectedItem()
        terminal = selected.representedObject() if selected is not None else None
        if not isinstance(terminal, str):
            return
        terminal = normalize_terminal_app(terminal)
        if terminal == TERMINAL_APP_CUSTOM and not self.settings.custom_terminal_path:
            self.choose_session_terminal_app()
            return
        if terminal != TERMINAL_APP_CUSTOM and not terminal_app_installed(terminal):
            self.set_settings_message(f"{terminal_app_label(terminal)} is not installed.")
            self.refresh_settings_window()
            return
        self.set_session_terminal(terminal)

    @objc.IBAction
    def setHistoryTimeframe_(self, sender):
        selected = sender.selectedItem()
        value = selected.representedObject() if selected is not None else None
        if not isinstance(value, (int, float)):
            return
        try:
            self.settings = self.settings.with_history_timeframe(float(value))
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save history timeframe: {exc}")
            self.settings = load_settings()
            self.refresh_settings_window()
            return

        self.refresh_history_chart()
        self.set_settings_message(
            f"History timeframe: {history_timeframe_label(self.settings.history_timeframe_seconds)}."
        )

    @objc.IBAction
    def chooseSessionTerminal_(self, _sender):
        self.choose_session_terminal_app()

    @objc.IBAction
    def toggleDeviceConnection_(self, _sender):
        if self.device_connected():
            self.disconnect_device()
        else:
            self.connect_device()
        self.refresh_(None)

    @objc.IBAction
    def toggleKeepAwake_(self, _sender):
        enabled = getattr(self.monitor, 'runtime', {}).get('keep_awake_enabled', True)
        daemon_command({'type': 'output_control', 'keep_awake_enabled': not enabled})
        self.refresh_(None)

    @objc.IBAction
    def setClosedLidAwakePolicy_(self, sender):
        self.set_sleep_prevention_policy(sender.representedObject())

    @objc.IBAction
    def setOpenLidAwakePolicy_(self, sender):
        self.set_sleep_prevention_policy(sender.representedObject())

    @objc.IBAction
    def setSleepPreventionPolicy_(self, sender):
        self.set_sleep_prevention_policy(sender.representedObject())

    @objc.IBAction
    def openSettings_(self, _sender):
        self.show_settings_window()

    @objc.IBAction
    def setMenuBarIconFromCheckbox_(self, sender):
        settings = self.settings.with_menu_bar_icon(sender.state() == NSOnState)
        save_settings(settings)
        self.settings = settings
        if self.status_item is not None:
            self.status_item.setVisible_(settings.show_menu_bar_icon)
        self.update_status_icon_animation()
        self.refresh_settings_window()

    @objc.IBAction
    def saveDarkHours_(self, _sender):
        controls = self.settings_fields["dark_hours"]
        schedule = DarkHours(
            enabled=checkbox_is_on(controls["enabled"]),
            start_minute=dark_hours_picker_minute(controls["start"]),
            end_minute=dark_hours_picker_minute(controls["end"]),
            weekdays=tuple(i for i, button in enumerate(controls["weekdays"]) if checkbox_is_on(button)),
            allow_waiting=checkbox_is_on(controls["allow_waiting"]),
            allow_error=checkbox_is_on(controls["allow_error"]),
        )
        try:
            settings = replace(load_settings(), dark_hours=schedule)
            save_settings(settings)
        except OSError as exc:
            refresh_dark_hours_controls(controls, self.settings.dark_hours)
            self.set_settings_message(f"Could not save Dark Hours: {exc}")
            return
        self.settings = settings
        refresh_dark_hours_controls(controls, schedule)
        self.set_settings_message("")

    @objc.IBAction
    def setHideSessionsOnExit_(self, sender):
        settings = self.settings.with_hide_sessions_on_exit(checkbox_is_on(sender))
        try:
            save_settings(settings)
        except OSError as exc:
            self.set_settings_message(f"Could not save the session exit setting: {exc}")
            set_checkbox_state(sender, self.settings.hide_sessions_on_exit)
            return
        self.settings = settings
        self.refresh_(None)

    @objc.IBAction
    def openSetup_(self, _sender):
        self.show_setup_window()

    @objc.IBAction
    def runFirstLaunchSetup_(self, _sender):
        self.run_first_launch_setup()

    @objc.IBAction
    def skipFirstLaunchSetup_(self, _sender):
        self.complete_first_launch_setup("Setup skipped.")

    @objc.IBAction
    def uninstallSdEjectGuard_(self, _sender):
        self.uninstall_sd_eject_guard_from_setup()

    @objc.IBAction
    def installCodexHooks_(self, _sender):
        self.update_hooks("codex", install=True)

    @objc.IBAction
    def uninstallCodexHooks_(self, _sender):
        self.update_hooks("codex", install=False)

    @objc.IBAction
    def installClaudeHooks_(self, _sender):
        self.update_hooks("claude", install=True)

    @objc.IBAction
    def uninstallClaudeHooks_(self, _sender):
        self.update_hooks("claude", install=False)

    @objc.IBAction
    def setUpClaudeCloud_(self, _sender):
        try:
            prompt = claude_cloud_setup_prompt()
        except Exception as exc:
            log_status_bar(f"Claude cloud setup error: {type(exc).__name__}")
            alert = NSAlert.alloc().init()
            alert.setMessageText_("Could not prepare Claude cloud setup")
            alert.setInformativeText_("SidePulse could not read or create this Mac's link code.")
            alert.addButtonWithTitle_("OK")
            alert.runModal()
            return
        if show_claude_cloud_setup(prompt):
            clipboard = NSPasteboard.generalPasteboard()
            clipboard.clearContents()
            clipboard.setString_forType_(prompt, NSPasteboardTypeString)

    @objc.IBAction
    def installGrokHooks_(self, _sender):
        self.update_hooks("grok", install=True)

    @objc.IBAction
    def uninstallGrokHooks_(self, _sender):
        self.update_hooks("grok", install=False)

    @objc.IBAction
    def installCursorHooks_(self, _sender):
        self.update_hooks("cursor", install=True)

    @objc.IBAction
    def uninstallCursorHooks_(self, _sender):
        self.update_hooks("cursor", install=False)

    @objc.IBAction
    def installAntigravityHooks_(self, _sender):
        self.update_hooks("antigravity", install=True)

    @objc.IBAction
    def uninstallAntigravityHooks_(self, _sender):
        self.update_hooks("antigravity", install=False)

    @objc.IBAction
    def installJunieHooks_(self, _sender):
        self.update_hooks("junie", install=True)

    @objc.IBAction
    def uninstallJunieHooks_(self, _sender):
        self.update_hooks("junie", install=False)

    @objc.IBAction
    def installOpenCodePlugin_(self, _sender):
        self.update_hooks("opencode", install=True)

    @objc.IBAction
    def uninstallOpenCodePlugin_(self, _sender):
        self.update_hooks("opencode", install=False)

    @objc.IBAction
    def installHerdrPlugin_(self, _sender):
        self.update_herdr_plugin(uninstall=False)

    @objc.IBAction
    def uninstallHerdrPlugin_(self, _sender):
        self.update_herdr_plugin(uninstall=True)

    @objc.IBAction
    def installT3CodeMonitoring_(self, _sender):
        self.update_t3code_monitoring(True)

    @objc.IBAction
    def uninstallT3CodeMonitoring_(self, _sender):
        self.update_t3code_monitoring(False)

    def update_t3code_monitoring(self, enabled: bool) -> None:
        try:
            configure_t3code_monitoring(enabled)
            self.settings = load_settings()
            message = f"T3 Code monitoring {'enabled' if enabled else 'disabled'}."
        except OSError as exc:
            message = f"Could not update T3 Code monitoring: {exc}"
        self.set_settings_message(message)
        self.refresh_settings_window()

    @objc.IBAction
    def enableChatGptCloudMonitoring_(self, _sender):
        self.update_chatgpt_cloud_monitoring(True)

    @objc.IBAction
    def disableChatGptCloudMonitoring_(self, _sender):
        self.update_chatgpt_cloud_monitoring(False)

    def update_chatgpt_cloud_monitoring(self, enabled: bool) -> None:
        try:
            configure_chatgpt_cloud_monitoring(enabled)
            self.settings = load_settings()
            message = f"ChatGPT cloud monitoring {'enabled' if enabled else 'disabled'}."
        except OSError as exc:
            message = f"Could not update ChatGPT cloud monitoring: {exc}"
        self.set_settings_message(message)
        self.refresh_settings_window()

    def update_herdr_plugin(self, *, uninstall: bool) -> None:
        try:
            message = configure_herdr_plugin(uninstall=uninstall)
        except Exception as exc:
            message = f"Herdr plugin setup failed: {exc}"
        self.set_settings_message(message)
        self.refresh_settings_window()

    @objc.IBAction
    def toggleCodexTranscripts_(self, sender):
        self.set_transcript_monitoring("codex", sender.state() == NSOnState)

    @objc.IBAction
    def toggleClaudeTranscripts_(self, sender):
        self.set_transcript_monitoring("claude", sender.state() == NSOnState)

    @objc.IBAction
    def toggleBatteryLedDisplay_(self, _sender):
        self.set_battery_led_display(self.settings.led_display != LED_DISPLAY_BATTERY)

    @objc.IBAction
    def toggleBatteryPowerPreview_(self, _sender):
        self.set_battery_power_preview(not self.settings.battery_show_on_power_change)

    @objc.IBAction
    def setBatteryPowerPreviewFromCheckbox_(self, sender):
        self.set_battery_power_preview(sender.state() == NSOnState)

    @objc.IBAction
    def setAgentAnimationStyle_(self, sender):
        item = sender.selectedItem()
        payload = item.representedObject() if item is not None else None
        if not isinstance(payload, dict):
            return
        mode = payload.get("mode")
        animation_id = payload.get("animation_id")
        if animation_id == AGENT_ANIMATION_ADD_CUSTOM:
            self.show_agent_animation_editor(mode)
            return
        self.set_agent_animation_style(mode, animation_id)

    @objc.IBAction
    def addCustomAgentAnimation_(self, _sender):
        self.show_agent_animation_editor(None)

    @objc.IBAction
    def editAgentAnimation_(self, sender):
        self.show_agent_animation_editor(
            sender.representedObject(),
            edit_selected=True,
        )

    @objc.IBAction
    def applyAgentAnimationProfile_(self, sender):
        item = sender.selectedItem()
        profile_id = item.representedObject() if item is not None else None
        self.apply_agent_animation_profile(
            str(profile_id) if profile_id is not None else None
        )

    @objc.IBAction
    def showAgentAnimationProfileEditor_(self, _sender):
        self.show_agent_animation_profile_editor()

    @objc.IBAction
    def saveAgentAnimationProfile_(self, _sender):
        self.save_agent_animation_profile()

    @objc.IBAction
    def cancelAgentAnimationProfile_(self, _sender):
        if self.agent_animation_profile_editor_window is not None:
            self.agent_animation_profile_editor_window.orderOut_(None)

    @objc.IBAction
    def deleteAgentAnimationProfile_(self, _sender):
        self.delete_matching_agent_animation_profile()

    @objc.IBAction
    def exportAgentAnimationProfile_(self, _sender):
        self.export_agent_animation_profile()

    @objc.IBAction
    def importAgentAnimationProfile_(self, _sender):
        self.import_agent_animation_profile()

    @objc.IBAction
    def showAgentAnimationOnDevice_(self, sender):
        self.show_agent_animation_on_device(sender.representedObject())

    @objc.IBAction
    def showAgentAnimationEditorOnDevice_(self, _sender):
        self.show_agent_animation_editor_on_device()

    @objc.IBAction
    def saveAgentAnimationCustom_(self, _sender):
        self.save_custom_agent_animation()

    @objc.IBAction
    def cancelAgentAnimationCustom_(self, _sender):
        if self.agent_animation_editor_window is not None:
            self.agent_animation_editor_window.orderOut_(None)
        self.refresh_settings_window()

    @objc.IBAction
    def saveAgentListTiming_(self, _sender):
        self.save_agent_list_timing_from_fields()

    def windowShouldClose_(self, window):
        if window == self.settings_window:
            window.makeFirstResponder_(None)
        return True

    def tabView_shouldSelectTabViewItem_(self, _tab_view, _tab_item):
        if self.settings_window is not None:
            self.settings_window.makeFirstResponder_(None)
        return True

    @objc.IBAction
    def togglePhoneSessionSync_(self, sender):
        self.toggle_phone_session_sync(str(sender.representedObject()))

    def toggle_phone_session_sync(self, link_id: str) -> None:
        enabled = not self.settings.sync_sessions_to_phone(link_id)
        try:
            self.settings = self.settings.with_phone_session_sync(link_id, enabled)
            save_settings(self.settings)
        except Exception as exc:
            self.settings = load_settings()
            self.set_settings_message(f"Could not save session sync: {exc}")
            return
        self.set_settings_message("Session syncing enabled." if enabled else "Session syncing paused. The phone keeps its last received sessions.")
        self.refresh_(None)

    @objc.IBAction
    def setDeviceDisplayAgent_(self, sender):
        self.set_device_display(sender.representedObject(), LED_DISPLAY_AGENT)

    @objc.IBAction
    def setDeviceDisplayBattery_(self, sender):
        self.set_device_display(sender.representedObject(), LED_DISPLAY_BATTERY)

    @objc.IBAction
    def setDeviceDisplayCustom_(self, sender):
        self.set_device_display(sender.representedObject(), LED_DISPLAY_CUSTOM)

    @objc.IBAction
    def setDeviceBrightness_(self, sender):
        device_id = sender.identifier()
        if device_id is None:
            return
        self.set_device_brightness(str(device_id), sender.doubleValue())

    @objc.IBAction
    def toggleVirtualStatusDevice_(self, _sender):
        if not SIDEPULSE_NOTCH_FEATURE_ENABLED:
            self.set_virtual_status_device(False)
            return
        self.set_virtual_status_device(not self.settings.virtual_status_device_enabled)

    @objc.IBAction
    def saveLidAnimations_(self, _sender):
        self.save_lid_animations_from_fields()

    @objc.IBAction
    def previewLidClosedAnimation_(self, _sender):
        animation = self.lid_animation_from_fields(LID_ANIMATION_CLOSED)
        if animation is not None:
            self.play_lid_animation(LID_ANIMATION_CLOSED, animation=animation)

    @objc.IBAction
    def previewLidOpenAnimation_(self, _sender):
        animation = self.lid_animation_from_fields(LID_ANIMATION_OPEN)
        if animation is not None:
            self.play_lid_animation(LID_ANIMATION_OPEN, animation=animation)

    @objc.IBAction
    def resetLidClosedAnimation_(self, _sender):
        self.reset_lid_animation(LID_ANIMATION_CLOSED)

    @objc.IBAction
    def resetLidOpenAnimation_(self, _sender):
        self.reset_lid_animation(LID_ANIMATION_OPEN)

    @objc.IBAction
    def removeRememberedDevice_(self, sender):
        self.remove_remembered_device(sender.representedObject())

    @objc.IBAction
    def removeLinkedPhone_(self, sender):
        self.remove_linked_phone(sender.representedObject())

    @objc.IBAction
    def quit_(self, _sender):
        NSApp.activateIgnoringOtherApps_(True)
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Also stop the SidePulse background service?")
        alert.setInformativeText_("Keeping the service running lets SidePulse continue monitoring sessions and updating devices.")
        alert.addButtonWithTitle_("Quit Status Bar Only")
        alert.addButtonWithTitle_("Stop Service and Quit")
        alert.addButtonWithTitle_("Cancel").setKeyEquivalent_("\x1b")
        choice = alert.runModal()
        if choice == NSAlertSecondButtonReturn:
            # Finish any pending recovery before unloading the service.
            if self.daemon_recovery_thread is not None:
                self.daemon_recovery_thread.join()
            try:
                if not stop_service() and service_is_running():
                    raise RuntimeError("The background service is still running.")
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                error = NSAlert.alloc().init()
                error.setMessageText_("Couldn’t stop the SidePulse background service")
                error.setInformativeText_(str(exc))
                error.runModal()
                return
        elif choice != NSAlertFirstButtonReturn:
            return
        NSApp.terminate_(self)

    def applicationWillTerminate_(self, _notification):
        NSWorkspace.sharedWorkspace().notificationCenter().removeObserver_name_object_(
            self, NSWorkspaceAccessibilityDisplayOptionsDidChangeNotification, None,
        )
        self.stop_status_icon_animation()
        if self.status_icon_renderer is not None:
            self.status_icon_renderer.close()
        self.stop_agent_animation_preview_timer()
        self.stop_event_server()

    def set_status(self, state: StatusBarState) -> None:
        previous = self.current_state
        self.current_state = state
        if self.status_item is None:
            return
        button = self.status_item.button()
        if button is None:
            return
        label = f"SidePulse Agent Monitor: {state.label}"
        if self.device_errors:
            label += " — LED output failed"
        button.setToolTip_(label)
        button.setAccessibilityLabel_(label)
        self.update_status_icon_animation()
        if previous != state:
            log_status_bar(f"state={state.label}")

    def menuWillOpen_(self, menu):
        self.tracking_status_menu = menu
        self.update_status_menu_icons()

    def menuDidClose_(self, menu):
        if self.tracking_status_menu == menu:
            self.tracking_status_menu = None
        self.update_status_menu_icons()

    def stop_status_icon_animation(self) -> None:
        if self.status_icon_timer is not None:
            self.status_icon_timer.invalidate()
            self.status_icon_timer = None

    @objc.IBAction
    def animateStatusMenuIcons_(self, _timer):
        self.update_status_menu_icons()

    @objc.IBAction
    def statusIconAccessibilityChanged_(self, _notification):
        self.performSelectorOnMainThread_withObject_waitUntilDone_(
            "refreshStatusIconAnimation:", None, False,
        )

    @objc.IBAction
    def refreshStatusIconAnimation_(self, _sender):
        self.update_status_icon_animation()

    def update_status_icon_animation(self) -> None:
        if self.status_item is not None:
            renderer = self.status_icon_renderer
            if self.status_item.isVisible():
                button = self.status_item.button()
                if button is not None:
                    if renderer is None and not self.status_icon_native_failed:
                        renderer = NativeStatusIconRenderer(
                            button, duration=STATUS_ICON_FRAME_SECONDS * STATUS_ICON_FRAME_COUNT,
                        )
                        self.status_icon_renderer = renderer
                    self.update_status_button_icon(button, renderer)
            elif renderer is not None:
                renderer.hide()
        self.update_status_menu_icons()

    def update_status_button_icon(self, button, renderer) -> None:
        state = self.current_state
        motion = None
        if renderer is not None and not NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceMotion():
            motion = {STATE_WORKING: "spin", STATE_ASK: "pulse"}.get(state)
        static_icon = image_for_symbol(state.symbol, state.label)
        if renderer is not None:
            try:
                image = animated_status_icon(state, 0) if motion else static_icon
                renderer.update(image, motion)
                return
            except Exception as exc:
                log_status_bar(f"native status icon unavailable: {exc}")
                renderer.close()
                self.status_icon_renderer = None
                self.status_icon_native_failed = True
        if button.image() != static_icon:
            button.setImage_(static_icon)

    def update_status_menu_icons(self) -> None:
        rows = []
        if self.tracking_status_menu is not None:
            for item in self.tracking_status_menu.itemArray():
                status = item.representedObject()
                if isinstance(status, AgentStatus) and item.action() == "openSessionPrimary:":
                    rows.append((item, status))
        animated = (
            any(state_for_mode(status.mode) in (STATE_WORKING, STATE_ASK) for _, status in rows)
            and not NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceMotion()
        )
        if animated and self.status_icon_timer is None:
            self.status_icon_timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
                STATUS_ICON_FRAME_SECONDS, self, "animateStatusMenuIcons:", None, True,
            )
            self.status_icon_timer.setTolerance_(0.005)
            run_loop = NSRunLoop.mainRunLoop()
            run_loop.addTimer_forMode_(self.status_icon_timer, NSRunLoopCommonModes)
            run_loop.addTimer_forMode_(self.status_icon_timer, NSEventTrackingRunLoopMode)
        elif not animated:
            self.stop_status_icon_animation()

        if rows:
            frame = (
                int(time.monotonic() / STATUS_ICON_FRAME_SECONDS) % STATUS_ICON_FRAME_COUNT
                if animated else None
            )
            dark_mode = is_dark_appearance(self.tracking_status_menu.effectiveAppearance())
            for item, status in rows:
                item.setImage_(session_row_icon_for_status(
                    status, frame, dark_mode=dark_mode,
                ))

    def build_monitor(self):
        from .program_presentation import DaemonMonitor
        return DaemonMonitor()

    def reload_monitor(self) -> None:
        self.monitor = self.build_monitor()

    def start_event_server(self) -> None:
        self.stop_event_server()
        self.event_server = UICommandServer(
            on_open_settings=self.schedule_open_settings, on_open_menu=self.schedule_open_menu,
        )
        try:
            socket_path = self.event_server.start()
            log_status_bar(f"event_server listening={socket_path}")
        except Exception as exc:
            self.event_server = None
            log_status_bar(f"event_server error: {exc}")

    def stop_event_server(self) -> None:
        if self.event_server is not None:
            self.event_server.stop()
            self.event_server = None

    def schedule_open_settings(self) -> None:
        self.performSelectorOnMainThread_withObject_waitUntilDone_(
            "openSettings:", None, False,
        )

    def schedule_open_menu(self) -> None:
        self.performSelectorOnMainThread_withObject_waitUntilDone_(
            "openStatusMenu:", None, False,
        )

    def schedule_event_refresh(self) -> None:
        if self.event_refresh_pending:
            return
        self.event_refresh_pending = True
        self.performSelectorOnMainThread_withObject_waitUntilDone_(
            "refreshFromEvent:",
            None,
            False,
        )

    @objc.IBAction
    def refreshFromEvent_(self, _sender):
        self.event_refresh_pending = False
        self.refresh_(None)

    def show_settings_window(self) -> None:
        if self.settings_window is None:
            self.settings_window = build_settings_window(self)
        self.refresh_settings_window()
        self.settings_window.makeKeyAndOrderFront_(None)
        if self.animation_previews_visible():
            self.start_agent_animation_preview_timer()
        NSApp.activateIgnoringOtherApps_(True)

    def tabView_didSelectTabViewItem_(self, tab_view, tab_item) -> None:
        window = self.settings_window or tab_view.window()
        if window is None:
            return
        identifier = str(tab_item.identifier())
        if identifier == "animations" and window.isVisible():
            self.start_agent_animation_preview_timer()
        if identifier == 'history' and self.settings_window is not None:
            self.refresh_history_chart()
        height = {
            "agents": SETTINGS_AGENTS_WINDOW_HEIGHT,
            "animations": SETTINGS_ANIMATIONS_WINDOW_HEIGHT,
        }.get(identifier, SETTINGS_WINDOW_HEIGHT)
        width = (
            SETTINGS_ANIMATIONS_WINDOW_WIDTH
            if identifier == "animations"
            else SETTINGS_WINDOW_WIDTH
        )
        current_width = float(window.contentView().frame().size.width)
        current_height = float(window.contentView().frame().size.height)
        if abs(current_width - width) < 0.5 and abs(current_height - height) < 0.5:
            return
        window.setContentSize_((width, height))
        tab_view.setFrame_(
            (
                (20, SETTINGS_TAB_Y),
                (
                    width - 40,
                    height - SETTINGS_TAB_Y - SETTINGS_TAB_TOP_MARGIN,
                ),
            )
        )
        message = self.settings_fields.get("message")
        if message is not None:
            message.setFrameSize_((width - 48, 22))
        window.center()

    def animation_previews_visible(self) -> bool:
        return (
            self.settings_window is not None and self.settings_window.isVisible()
            and str(self.settings_fields["tabs"].selectedTabViewItem().identifier()) == "animations"
        )

    def start_agent_animation_preview_timer(self) -> None:
        if self.agent_animation_preview_timer is not None:
            return
        self.agent_animation_preview_timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
            FRAME_INTERVAL,
            self,
            "redrawAgentAnimationPreviews:",
            None,
            True,
        )
        run_loop = NSRunLoop.mainRunLoop()
        run_loop.addTimer_forMode_(
            self.agent_animation_preview_timer,
            NSRunLoopCommonModes,
        )
        run_loop.addTimer_forMode_(
            self.agent_animation_preview_timer,
            NSEventTrackingRunLoopMode,
        )

    def stop_agent_animation_preview_timer(self) -> None:
        if self.agent_animation_preview_timer is not None:
            self.agent_animation_preview_timer.invalidate()
            self.agent_animation_preview_timer = None

    @objc.IBAction
    def redrawAgentAnimationPreviews_(self, _sender):
        settings_visible = self.animation_previews_visible()
        editor_visible = (
            self.agent_animation_editor_window is not None
            and self.agent_animation_editor_window.isVisible()
        )
        if not settings_visible and not editor_visible:
            self.stop_agent_animation_preview_timer()
            return
        if settings_visible:
            for mode_value in ANIMATION_UI_STATES:
                preview = self.settings_fields.get(
                    f"agent_animation_preview_{mode_value}"
                )
                if preview is not None:
                    preview.setNeedsDisplay_(True)
                popup = self.settings_fields.get(f"agent_animation_{mode_value}")
                if popup is not None:
                    for index in range(popup.numberOfItems()):
                        menu_view = popup.itemAtIndex_(index).view()
                        menu_preview = getattr(menu_view, "animation_preview", None)
                        if menu_preview is not None:
                            menu_preview.setNeedsDisplay_(True)
        if editor_visible and self.agent_animation_editor_preview is not None:
            self.agent_animation_editor_preview.setNeedsDisplay_(True)

    def show_setup_window_if_needed(self) -> None:
        if should_show_setup_window(self.settings):
            self.show_setup_window()

    def show_setup_window(self) -> None:
        if self.setup_window is None:
            self.setup_window = build_setup_window(self)
        self.refresh_setup_window()
        self.setup_window.makeKeyAndOrderFront_(None)
        NSApp.activateIgnoringOtherApps_(True)

    def refresh_setup_window(self) -> None:
        if self.setup_window is None:
            return

        launch_installed = launch_agent_installed()
        eject_installed = sd_eject_guard_installed()
        sleep_installed = sleep_helper_installed()

        set_field_value(
            self.setup_fields.get("launch_status"),
            "Installed" if launch_installed else "Not installed",
        )
        set_field_value(
            self.setup_fields.get("eject_status"),
            "Installed" if eject_installed else "Not installed",
        )
        set_field_value(
            self.setup_fields.get("sleep_status"),
            "Installed" if sleep_installed else "Needs administrator setup",
        )
        self.set_setup_checkbox("launch", True, enabled=not launch_installed)
        self.set_setup_checkbox("eject_guard", True, enabled=not eject_installed)
        self.set_setup_checkbox("sleep_helper", True, enabled=not sleep_installed)
        herdr_available = bool(herdr_executable_path())
        herdr = detect_herdr_config()
        set_field_value(self.setup_fields.get("herdr_status"), hook_status_text(herdr))
        self.set_setup_checkbox("herdr", herdr_available, enabled=herdr_available and not herdr.hooks_enabled)
        self.set_setup_checkbox("t3code", True, enabled=not self.settings.t3code_enabled)
        eject_uninstall = self.setup_buttons.get("eject_guard_uninstall")
        if eject_uninstall is not None:
            eject_uninstall.setEnabled_(eject_installed)
        self.refresh_t3_monitoring()
        from .chatgpt_cloud import monitoring_status_label

        set_field_value(
            self.settings_fields.get("chatgpt_cloud_status"),
            monitoring_status_label(self.settings.chatgpt_cloud_enabled),
        )

    def refresh_t3_monitoring(self, runtime=None) -> None:
        setup_status = self.setup_fields.get("t3code_status")
        agents_status = self.settings_fields.get("t3code_status")
        detail_status = self.settings_fields.get("t3code_diagnostics_status")
        if all(field is None for field in (setup_status, agents_status, detail_status)):
            return

        from .t3code import monitoring_status, monitoring_status_label

        runtime = getattr(self.monitor, "runtime", {}) if runtime is None else runtime
        status = runtime.get("t3code")
        if status is None:
            status = monitoring_status(enabled=self.settings.t3code_enabled)
        label = monitoring_status_label(status)
        set_field_value(setup_status, label)
        set_field_value(agents_status, label)
        set_field_value(detail_status, label)
        log_path = self.settings_fields.get("t3code_log_directory")
        if log_path is not None:
            directory = status["log_directory"]
            set_field_value(log_path, f"Provider logs: {directory}")
            log_path.setToolTip_(directory)
        links = ""
        if status.get("files_read") is not None:
            links = "Thread links: available" if status["thread_links_available"] else "Thread links: waiting for environment ID"
        set_field_value(self.settings_fields.get("t3code_links"), links)

    def set_setup_checkbox(self, key: str, checked: bool, *, enabled: bool) -> None:
        button = self.setup_buttons.get(key)
        if button is None:
            return
        set_checkbox_state(button, checked)
        button.setEnabled_(enabled)

    def run_first_launch_setup(self) -> None:
        messages: list[str] = []
        errors: list[str] = []
        opened_sleep_installer = False

        if checkbox_is_on(self.setup_buttons.get("launch")) and not launch_agent_installed():
            try:
                result = install_launch_agent(start=False)
                messages.append("Run at Login installed." if result.changed else "Run at Login already installed.")
            except Exception as exc:
                errors.append(f"Run at Login failed: {exc}")

        if checkbox_is_on(self.setup_buttons.get("eject_guard")) and not sd_eject_guard_installed():
            try:
                result = install_sd_eject_guard(scope="auto", start=True)
                scope_label = "system" if result.scope == "system" else "user"
                messages.append(f"{SD_EJECT_GUARD_DISPLAY_NAME} installed ({scope_label}).")
            except Exception as exc:
                errors.append(f"{SD_EJECT_GUARD_DISPLAY_NAME} failed: {exc}")

        if checkbox_is_on(self.setup_buttons.get("sleep_helper")) and not sleep_helper_installed():
            try:
                path = open_terminal_setup_command(sleep_helper_install_command())
                messages.append(f"Sleep prevention installer opened: {path}")
                opened_sleep_installer = True
            except Exception as exc:
                errors.append(f"Sleep prevention installer failed: {exc}")

        if checkbox_is_on(self.setup_buttons.get("herdr")) and not detect_herdr_config().hooks_enabled:
            try:
                messages.append(configure_herdr_plugin())
            except Exception as exc:
                errors.append(f"Herdr plugin setup failed: {exc}")

        if checkbox_is_on(self.setup_buttons.get("t3code")) and not self.settings.t3code_enabled:
            try:
                configure_t3code_monitoring(True)
                self.settings = load_settings()
                messages.append("T3 Code monitoring enabled.")
            except OSError as exc:
                errors.append(f"T3 Code monitoring setup failed: {exc}")

        if errors:
            set_field_value(self.setup_fields.get("message"), "  ".join(errors))
            log_status_bar(f"setup errors: {'; '.join(errors)}")
            self.refresh_setup_window()
            return

        if opened_sleep_installer:
            message = "Finish the Terminal setup, then click Set Up again."
            set_field_value(self.setup_fields.get("message"), message)
            log_status_bar(f"setup waiting: {message}")
            self.refresh_setup_window()
            return

        if not messages:
            messages.append("Nothing to install.")
        self.complete_first_launch_setup("  ".join(messages))

    def uninstall_sd_eject_guard_from_setup(self) -> None:
        try:
            results = uninstall_sd_eject_guard(scope="auto")
        except Exception as exc:
            set_field_value(
                self.setup_fields.get("message"),
                f"Could not uninstall {SD_EJECT_GUARD_DISPLAY_NAME}: {exc}",
            )
            self.refresh_setup_window()
            return

        removed = [path for result in results for path in result.removed_paths]
        skipped = [result.skipped for result in results if result.skipped]
        if skipped:
            message = "  ".join(str(item) for item in skipped)
        elif removed:
            message = f"{SD_EJECT_GUARD_DISPLAY_NAME} uninstalled."
        else:
            message = f"{SD_EJECT_GUARD_DISPLAY_NAME} is not installed."
        set_field_value(self.setup_fields.get("message"), message)
        log_status_bar(f"setup: {message}")
        self.refresh_setup_window()

    def complete_first_launch_setup(self, message: str) -> None:
        try:
            self.settings = self.settings.with_setup_screen_completed(True)
            save_settings(self.settings)
        except Exception as exc:
            set_field_value(self.setup_fields.get("message"), f"Could not save setup: {exc}")
            return

        log_status_bar(f"setup complete: {message}")
        set_field_value(self.setup_fields.get("message"), message)
        if self.setup_window is not None:
            self.setup_window.performClose_(None)
        self.refresh_(None)

    def refresh_settings_window(self) -> None:
        if self.settings_window is None:
            return

        if controls := self.settings_fields.get("dark_hours"):
            refresh_dark_hours_controls(controls, self.settings.dark_hours)

        set_checkbox_state(
            self.settings_buttons.get("show_menu_bar_icon"),
            self.settings.show_menu_bar_icon,
        )

        set_checkbox_state(
            self.settings_buttons.get("hide_sessions_on_exit"), self.settings.hide_sessions_on_exit,
        )

        codex = detect_codex_config()
        claude = detect_claude_config()
        grok = detect_grok_config()
        cursor = detect_cursor_config()
        set_field_value(
            self.settings_fields.get("antigravity_hook_status"),
            hook_status_text(detect_antigravity_config()),
        )
        junie = detect_junie_config()
        opencode = detect_opencode_config()
        self.refresh_t3_monitoring()
        set_field_value(
            self.settings_fields.get("codex_hook_status"),
            hook_status_text(codex),
        )
        set_field_value(
            self.settings_fields.get("claude_hook_status"),
            hook_status_text(claude),
        )
        set_field_value(
            self.settings_fields.get("grok_hook_status"),
            hook_status_text(grok),
        )
        set_field_value(
            self.settings_fields.get("cursor_hook_status"),
            hook_status_text(cursor),
        )
        set_field_value(
            self.settings_fields.get("junie_hook_status"),
            hook_status_text(junie),
        )
        set_field_value(
            self.settings_fields.get("opencode_hook_status"),
            hook_status_text(opencode),
        )
        set_field_value(
            self.settings_fields.get("herdr_hook_status"),
            hook_status_text(detect_herdr_config()),
        )
        set_field_value(
            self.settings_fields.get("settings_path"),
            f"Settings: {default_settings_path()}",
        )
        set_field_value(
            self.settings_fields.get("debug_log_status"),
            debug_log_status_text(),
        )
        set_field_value(self.settings_fields.get("log_retention"), log_retention_text())
        set_checkbox_state(
            self.settings_buttons.get("codex_transcripts"),
            self.settings.codex_transcripts_enabled,
        )
        set_checkbox_state(
            self.settings_buttons.get("claude_transcripts"),
            self.settings.claude_transcripts_enabled,
        )
        set_checkbox_state(
            self.settings_buttons.get("battery_power_preview"),
            self.settings.battery_show_on_power_change,
        )
        for mode_value in ANIMATION_UI_STATES:
            popup = self.settings_fields.get(f"agent_animation_{mode_value}")
            if popup is not None:
                refresh_agent_animation_popup(
                    popup,
                    mode_value,
                    self.settings,
                    self.settings.agent_animation_id(mode_value),
                )
            preview = self.settings_fields.get(
                f"agent_animation_preview_{mode_value}"
            )
            if preview is not None:
                preview.setProgram_(animation_state_program(self.settings, mode_value))
        profile_popup = self.settings_fields.get("agent_animation_profile")
        if profile_popup is not None:
            refresh_agent_animation_profile_popup(
                profile_popup,
                self.settings,
                self.selected_agent_animation_profile_id,
            )
        delete_profile = self.settings_buttons.get("delete_agent_animation_profile")
        if delete_profile is not None:
            delete_profile.setEnabled_(
                self.selected_agent_animation_profile_id
                in self.settings.agent_animation_profiles
                and self.selected_agent_animation_profile_id
                not in AGENT_ANIMATION_BUILT_IN_PROFILE_IDS
            )
        for provider in ("codex", "claude", "grok", "junie", "t3code"):
            popup = self.settings_fields.get(f"{provider}_session_opener")
            if popup is not None:
                refresh_provider_opener_popup(
                    popup,
                    provider,
                    self.settings.session_open_action(provider)
                    or default_provider_open_action(provider),
                    self.settings,
                )
        terminal_popup = self.settings_fields.get("session_terminal")
        if terminal_popup is not None:
            refresh_terminal_popup(
                terminal_popup,
                self.settings.session_terminal_app,
            )
        set_field_value(
            self.settings_fields.get("custom_terminal_path"),
            terminal_settings_detail(self.settings),
        )
        closed = self.settings.lid_closed_animation
        opened = self.settings.lid_open_animation
        set_text_control_value(
            self.settings_fields.get("closed_animation_program"),
            closed.program,
        )
        set_text_control_value(
            self.settings_fields.get("closed_animation_duration"),
            f"{closed.duration_seconds:g}",
        )
        set_text_control_value(
            self.settings_fields.get("open_animation_program"),
            opened.program,
        )
        set_text_control_value(
            self.settings_fields.get("open_animation_duration"),
            f"{opened.duration_seconds:g}",
        )
        set_text_control_value(
            self.settings_fields.get("session_timeout_minutes"),
            f"{self.settings.session_timeout_seconds / 60:g}",
        )
        set_text_control_value(
            self.settings_fields.get("sleep_prevention_min_battery_percent"),
            f"{self.settings.sleep_prevention_min_battery_percent:g}",
        )
        timeframe_popup = self.settings_fields.get("status_history_timeframe")
        if timeframe_popup is not None:
            refresh_history_timeframe_popup(
                timeframe_popup,
                self.settings.history_timeframe_seconds,
            )
        tabs = self.settings_fields.get('tabs')
        if tabs is not None and str(tabs.selectedTabViewItem().identifier()) == 'history':
            self.refresh_history_chart()

    def refresh_history_chart(self) -> None:
        chart = self.settings_fields.get("status_history_chart")
        status_label = self.settings_fields.get("status_history_status")
        timeframe_seconds = self.settings.history_timeframe_seconds
        try:
            records = read_status_history_records(
                limit=history_record_limit_for_timeframe(timeframe_seconds)
            )
            records = filter_status_history_records(records, timeframe_seconds)
        except Exception as exc:
            records = []
            set_field_value(status_label, f"History: {exc}")
        else:
            set_field_value(
                status_label,
                status_history_status_text(records, timeframe_seconds),
            )
        if chart is not None and hasattr(chart, "setRecords_"):
            if hasattr(chart, "setTimeframeSeconds_"):
                chart.setTimeframeSeconds_(timeframe_seconds)
            chart.setRecords_(records)

    def set_settings_message(self, message: str) -> None:
        set_field_value(self.settings_fields.get("message"), message)
        if message:
            log_status_bar(f"settings: {message}")

    def set_session_terminal(
        self,
        terminal_app: str,
        *,
        custom_path: str | None = None,
    ) -> None:
        try:
            self.settings = self.settings.with_session_terminal(
                terminal_app,
                custom_path,
            )
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save terminal: {exc}")
            self.settings = load_settings()
            self.refresh_settings_window()
            return

        self.refresh_settings_window()
        self.set_settings_message(
            f"Session resumes open in {terminal_app_label(self.settings.session_terminal_app)}."
        )

    def choose_session_terminal_app(self) -> None:
        path = choose_terminal_app()
        if path is None:
            self.refresh_settings_window()
            return
        self.set_session_terminal(TERMINAL_APP_CUSTOM, custom_path=str(path))

    @objc.IBAction
    def exportDebugCsv_(self, _sender):
        self.export_debug_log("csv")

    @objc.IBAction
    def exportDebugHtml_(self, _sender):
        self.export_debug_log("html")

    @objc.IBAction
    def deleteLogs_(self, _sender):
        if not confirm_delete_logs():
            return
        removed, skipped = delete_logs()
        self.refresh_settings_window()
        self.refresh_history_chart()
        if skipped:
            names = ", ".join(str(path) for path in skipped)
            self.set_settings_message(f"Could not delete some logs: {names}")
        else:
            self.set_settings_message(f"Deleted {format_byte_count(removed)} of logs.")

    @objc.IBAction
    def refreshHistoryChart_(self, _sender):
        self.refresh_history_chart()

    def export_debug_log(self, format_name: str) -> None:
        path = choose_debug_export_path(format_name)
        if path is None:
            return
        try:
            if format_name == "csv":
                count = export_status_audit_csv(path)
            else:
                count = export_status_audit_html(path)
        except Exception as exc:
            self.set_settings_message(f"Debug export failed: {exc}")
            return
        self.set_settings_message(f"Exported {count} debug events to {path}.")

    def update_hooks(self, provider: str, *, install: bool) -> None:
        try:
            if provider == "codex" and install:
                result = install_codex_hooks()
            elif provider == "codex":
                result = uninstall_codex_hooks()
            elif provider == "claude" and install:
                result = install_claude_hooks()
            elif provider == "claude":
                result = uninstall_claude_hooks()
            elif provider == "grok" and install:
                result = install_grok_hooks()
            elif provider == "grok":
                result = uninstall_grok_hooks()
            elif provider == "cursor" and install:
                result = install_cursor_hooks()
            elif provider == "cursor":
                result = uninstall_cursor_hooks()
            elif provider == "antigravity":
                result = configure_antigravity_hooks(uninstall=not install)
            elif provider == "junie" and install:
                result = install_junie_hooks()
            elif provider == "junie":
                result = uninstall_junie_hooks()
            elif provider == "opencode":
                result = install_opencode_plugin() if install else uninstall_opencode_plugin()
            else:
                raise ValueError(f"Unsupported hook provider: {provider}")
        except Exception as exc:
            self.set_settings_message(f"{provider.title()} hooks failed: {exc}")
            self.refresh_settings_window()
            return

        action = "installed" if install else "removed"
        if not result.changed:
            action = "already installed" if install else "already removed"
        if provider == "opencode":
            message = f"OpenCode plugin {result.note or action}."
            if result.changed:
                message += " Restart OpenCode to apply the change."
        else:
            message = f"{provider.title()} hooks {action}."
        if provider == "codex" and install and result.changed:
            message += " Restart Codex to activate them in new sessions."
        self.set_settings_message(message)
        self.reload_monitor()
        self.refresh_settings_window()
        self.refresh_(None)

    def set_transcript_monitoring(self, provider: str, enabled: bool) -> None:
        try:
            self.settings = self.settings.with_transcript_provider(provider, enabled)
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save settings: {exc}")
            self.settings = load_settings()
            self.refresh_settings_window()
            return

        self.reload_monitor()
        self.set_settings_message(
            f"{provider.title()} transcript CLI fallback {'enabled' if enabled else 'disabled'}."
        )
        self.refresh_settings_window()
        self.refresh_(None)

    def save_agent_list_timing_from_fields(self) -> None:
        timeout_text = text_control_value(self.settings_fields.get("session_timeout_minutes"))
        battery_text = text_control_value(
            self.settings_fields.get("sleep_prevention_min_battery_percent")
        )
        try:
            timeout_minutes = float(timeout_text) if timeout_text else (
                DEFAULT_SESSION_TIMEOUT_SECONDS / 60
            )
            min_battery_percent = float(battery_text) if battery_text else (
                DEFAULT_SLEEP_PREVENTION_MIN_BATTERY_PERCENT
            )
        except ValueError:
            self.set_settings_message("Advanced settings must be numeric.")
            return

        if not all(math.isfinite(value) for value in (timeout_minutes * 60, min_battery_percent)):
            self.set_settings_message("Advanced settings must be finite numbers.")
            return

        try:
            settings = self.settings.with_session_timeout(timeout_minutes * 60)
            settings = settings.with_sleep_prevention_battery_safeguard(
                min_battery_percent
            )
            if settings == self.settings:
                return
            save_settings(settings)
            self.settings = settings
        except Exception as exc:
            self.set_settings_message(f"Could not save advanced settings: {exc}")
            self.settings = load_settings()
            self.refresh_settings_window()
            return

        self.reload_monitor()
        self.set_settings_message("Advanced settings saved.")
        self.refresh_settings_window()
        self.refresh_(None)

    def set_battery_led_display(self, enabled: bool) -> None:
        try:
            display = LED_DISPLAY_BATTERY if enabled else LED_DISPLAY_AGENT
            self.settings = self.settings.with_led_display(display)
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save settings: {exc}")
            self.settings = load_settings()
            self.refresh_settings_window()
            return

        self.reset_led_controllers_for_display_change()
        self.set_settings_message(f"LED display set to {self.settings.led_display}.")
        self.refresh_settings_window()
        self.refresh_(None)

    def set_device_display(self, device_id: str | None, display: str) -> None:
        if not device_id:
            return
        device = next(
            (
                entry
                for entry in self.status_bar_devices(remember=False)
                if entry.device_id == str(device_id)
            ),
            None,
        )
        try:
            self.settings = self.settings.with_device_display(
                str(device_id),
                display,
                name=device.name if device else None,
                path=str(device.root) if device else None,
            )
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save device display: {exc}")
            self.settings = load_settings()
            return

        self.reset_led_controllers_for_device(str(device_id))
        label = device_display_label(display)
        clear_error = None
        if display == LED_DISPLAY_CUSTOM:
            clear_error = self.clear_manual_device_display(device)
        name = device.name if device else device_id
        if clear_error:
            self.set_settings_message(f"{name}: {label}, clear failed: {clear_error}")
        elif display == LED_DISPLAY_CUSTOM and device is not None and device.connected:
            self.set_settings_message(f"{name}: {label}, LEDs cleared.")
        else:
            self.set_settings_message(f"{name}: {label}.")
        self.refresh_settings_window()
        self.refresh_(None)

    def clear_manual_device_display(self, device: StatusBarDevice | None) -> str | None:
        if device is None or not device.connected:
            return None
        if device.device_id == VIRTUAL_DEVICE_ID:
            self.virtual_status_device.hide()
            return None
        try:
            if device.remote_link is not None:
                send_ios_program(
                    device.remote_link,
                    "off",
                    data=remote_event_data(getattr(self, "last_battery_snapshot", None)),
                )
                target = f"linked phone {device.remote_link.link_id}"
            else:
                target = write_led_program("off", device_path=device.target)
        except Exception as exc:
            error = str(exc)
            self.device_errors[device.device_id] = error
            self.last_led_error = error
            log_status_bar(f"manual clear error {device.name}: {error}")
            return error

        self.device_errors.pop(device.device_id, None)
        self.last_led_error = next(iter(self.device_errors.values()), None)
        log_status_bar(f"manual clear device={device.name} target={target}")
        return None

    def set_device_brightness(self, device_id: str | None, brightness: int | float) -> None:
        if not device_id:
            return
        device = next(
            (
                entry
                for entry in self.status_bar_devices(remember=False)
                if entry.device_id == str(device_id)
            ),
            None,
        )
        value = normalize_brightness(brightness)
        try:
            self.settings = self.settings.with_device_brightness(
                str(device_id),
                value,
                name=device.name if device else None,
                path=str(device.root) if device else None,
            )
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save brightness: {exc}")
            self.settings = load_settings()
            return

        self.reset_led_controllers_for_device(str(device_id))
        self.set_settings_message(
            f"{device.name if device else device_id}: brightness {brightness_percent(value)}%."
        )
        self.refresh_settings_window()
        if self.last_snapshot is not None:
            self.sync_leds(
                self.last_snapshot.aggregate.mode,
                self.last_battery_snapshot,
                self.active_led_display_kind(self.last_battery_snapshot),
            )

    def set_virtual_status_device(self, enabled: bool) -> None:
        if not SIDEPULSE_NOTCH_FEATURE_ENABLED:
            try:
                self.settings = self.settings.with_virtual_status_device(False)
                save_settings(self.settings)
            except Exception as exc:
                self.set_settings_message(f"Could not disable SidePulse Notch: {exc}")
                return
            self.virtual_status_device.hide()
            self.set_settings_message("SidePulse Notch is disabled for now.")
            self.refresh_(None)
            return

        try:
            self.settings = self.settings.with_virtual_status_device(enabled)
            if enabled:
                self.settings = self.settings.with_remembered_device(
                    device_id=VIRTUAL_DEVICE_ID,
                    name=VIRTUAL_DEVICE_NAME,
                    path=VIRTUAL_DEVICE_ID,
                )
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save SidePulse Notch: {exc}")
            return
        if enabled:
            self.virtual_status_device.show()
        else:
            self.virtual_status_device.hide()
        self.refresh_(None)

    def set_sleep_prevention_policy(self, policy: str | None) -> None:
        if policy not in SLEEP_PREVENTION_CHOICES:
            return
        try:
            self.settings = self.settings.with_sleep_prevention_policy(str(policy))
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save sleep prevention setting: {exc}")
            self.settings = load_settings()
            return

        self.set_settings_message(
            f"Sleep prevention: {SLEEP_PREVENTION_LABELS[self.settings.sleep_prevention_policy]}."
        )
        self.refresh_settings_window()
        self.refresh_(None)

    def set_closed_lid_awake_policy(self, policy: str | None) -> None:
        self.set_sleep_prevention_policy(policy)

    def set_open_lid_awake_policy(self, policy: str | None) -> None:
        self.set_sleep_prevention_policy(policy)

    def lid_animation_from_fields(self, kind: str) -> LedAnimationSetting | None:
        program_field = self.settings_fields.get(f"{kind}_animation_program")
        duration_field = self.settings_fields.get(f"{kind}_animation_duration")
        current = self.settings.lid_animation(kind)
        program = text_control_value(program_field) or current.program
        duration_text = text_control_value(duration_field)
        try:
            duration = float(duration_text) if duration_text else current.duration_seconds
        except ValueError:
            self.set_settings_message(f"{LID_ANIMATION_LABELS[kind]} duration is not a number.")
            return None

        animation = LedAnimationSetting(
            program=normalize_led_text(program),
            duration_seconds=normalize_animation_duration(duration),
        )
        try:
            validate_lid_animation(animation)
        except DeviceWriteError as exc:
            self.set_settings_message(f"{LID_ANIMATION_LABELS[kind]} animation invalid: {exc}")
            return None
        return animation

    def save_lid_animations_from_fields(self) -> None:
        closed = self.lid_animation_from_fields(LID_ANIMATION_CLOSED)
        if closed is None:
            return
        opened = self.lid_animation_from_fields(LID_ANIMATION_OPEN)
        if opened is None:
            return
        try:
            self.settings = self.settings.with_lid_animation(
                LID_ANIMATION_CLOSED,
                program=closed.program,
                duration_seconds=closed.duration_seconds,
            )
            self.settings = self.settings.with_lid_animation(
                LID_ANIMATION_OPEN,
                program=opened.program,
                duration_seconds=opened.duration_seconds,
            )
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save lid animations: {exc}")
            self.settings = load_settings()
            self.refresh_settings_window()
            return

        self.set_settings_message("Lid animations saved.")
        self.refresh_settings_window()

    def reset_lid_animation(self, kind: str) -> None:
        animation = default_lid_animation(kind)
        try:
            self.settings = self.settings.with_lid_animation(
                kind,
                program=animation.program,
                duration_seconds=animation.duration_seconds,
            )
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not reset {LID_ANIMATION_LABELS[kind]}: {exc}")
            self.settings = load_settings()
            self.refresh_settings_window()
            return

        self.set_settings_message(f"{LID_ANIMATION_LABELS[kind]} reset.")
        self.refresh_settings_window()

    def remove_remembered_device(self, device_id: str | None) -> None:
        if not device_id:
            return
        device = next(
            (
                entry
                for entry in self.status_bar_devices(remember=False)
                if entry.device_id == str(device_id)
            ),
            None,
        )
        try:
            self.settings = self.settings.without_device(str(device_id))
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not remove device: {exc}")
            self.settings = load_settings()
            return

        self.reset_led_controllers_for_device(str(device_id))
        self.set_settings_message(f"{device.name if device else device_id}: removed.")
        self.refresh_settings_window()
        self.refresh_(None)

    def remove_linked_phone(self, token: str | None) -> None:
        if not token:
            return
        link = next(
            (entry for entry in self.linked_phone_links() if entry.token == str(token)),
            None,
        )
        if link is None:
            self.set_settings_message("That phone is no longer linked.")
            self.refresh_(None)
            return
        if not confirm_linked_phone_removal(link.name):
            return

        device_id = linked_phone_device_id(link)
        try:
            removed = remove_ios_link(link.token)
            if removed is None:
                self.set_settings_message("That phone is no longer linked.")
            else:
                self.settings = self.settings.without_device(device_id)
                save_settings(self.settings)
                self.set_settings_message(f"{link.name}: unlinked.")
        except Exception as exc:
            self.set_settings_message(f"Could not remove {link.name}: {exc}")
            self.settings = load_settings()
            return

        self.reset_led_controllers_for_device(device_id)
        self.refresh_settings_window()
        self.refresh_(None)

    def open_session(self, status: AgentStatus | object, action: str | None, *, remember: bool) -> None:
        if not isinstance(status, AgentStatus) or status.is_remote_herdr:
            return
        if action is None and (identity := live_pane_identity(status)):
            try:
                pid, title, attach = focus_herdr_pane(status, identity)
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                self.set_settings_message(f"Could not open Herdr session. {exc}")
                return
            terminal = herdr_client_terminal(pid, title)
            if terminal is None or not focus_agent_terminal(terminal, provider="herdr"):
                open_terminal_command(
                    attach,
                    terminal_app=self.settings.session_terminal_app,
                    custom_terminal_path=self.settings.custom_terminal_path,
                )
            return
        provider = status.provider.lower()
        open_origin = session_open_origin(status)
        requested_action = action or self.settings.session_open_action(provider, open_origin)
        prefer_host = is_t3_origin(open_origin) or jetbrains_terminal_ide(status) is not None

        def focus_live_terminal() -> bool:
            lookup = {"junie": junie_session_terminal, "claude": claude_session_terminal}.get(provider)
            terminal = lookup(status.session_id) if lookup else None
            if terminal is None:
                return False
            if not focus_agent_terminal(terminal, provider=provider, session_id=status.session_id):
                self.set_settings_message(
                    f"{provider_label(provider)} is running, but its terminal tab could not be selected."
                )
            return True

        if not prefer_host and action in {None, SESSION_OPEN_TERMINAL} and focus_live_terminal():
            return

        target = session_open_target(status, requested_action) if requested_action else None
        if target is None:
            default = default_session_open_target(status, skip_action=requested_action)
            if default is not None:
                requested_action, target = default

        if prefer_host and requested_action == SESSION_OPEN_TERMINAL and focus_live_terminal():
            return
        if target is None:
            self.set_settings_message(f"No open action available for {status.display_name}.")
            return

        kind, value = target
        if kind == "url":
            open_url(value)
        elif kind == "terminal":
            open_terminal_command(
                value,
                terminal_app=self.settings.session_terminal_app,
                custom_terminal_path=self.settings.custom_terminal_path,
                session_hints=terminal_session_hints(status),
            )
        elif kind == "antigravity":
            request_access = False
            if not self.settings.antigravity_access_explained and antigravity_access_missing():
                request_access = confirm_antigravity_access()
                self.settings = replace(self.settings, antigravity_access_explained=True)
                try:
                    save_settings(self.settings)
                except OSError as exc:
                    log_status_bar(f"Could not remember the Antigravity permission choice: {exc}")
            self.antigravity_open_queue.submit(self.open_antigravity_conversation, value, request_access)
        elif kind == "ide":
            args = ["open", "-a", value.app_path] if value.app_path else ["open", "-b", value.bundle_id]
            if value.project_path:
                args.append(value.project_path)
            subprocess.Popen(args)
        else:
            self.set_settings_message(f"Unknown open action for {status.display_name}.")
            return

        if remember:
            try:
                self.settings = self.settings.with_session_open_action(
                    provider,
                    requested_action,
                    open_origin,
                )
                save_settings(self.settings)
            except Exception as exc:
                self.set_settings_message(f"Could not save open preference: {exc}")
                self.settings = load_settings()

    @objc.python_method
    def open_antigravity_conversation(self, session_id: str, request_access: bool) -> None:
        try:
            subprocess.run(
                ["/usr/bin/open", "-b", "com.google.antigravity"], check=True,
                capture_output=True, timeout=8,
            )
            message = run_antigravity_helper(
                "request-and-select" if request_access else "select", session_id,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log_status_bar(f"Antigravity session opening failed: {exc}")
            message = "Could not open the conversation in the Antigravity app."
        if message:
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                "showAntigravityOpenError:", message, False,
            )

    def showAntigravityOpenError_(self, message):
        self.set_settings_message(message)
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Open in Antigravity")
        alert.setInformativeText_(message)
        alert.runModal()

    def close_status_menu(self) -> None:
        try:
            menu = self.status_item.menu()
            if menu is not None:
                menu.cancelTracking()
        except Exception:
            pass

    def set_battery_power_preview(self, enabled: bool) -> None:
        try:
            self.settings = self.settings.with_battery_power_change_preview(enabled=enabled)
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save settings: {exc}")
            self.settings = load_settings()
            self.refresh_settings_window()
            return

        self.set_settings_message(
            f"Battery power-change preview {'enabled' if enabled else 'disabled'}."
        )
        self.refresh_settings_window()
        self.refresh_(None)

    def set_agent_animation_style(
        self,
        mode_value: str | None,
        animation_id: str | None,
    ) -> None:
        try:
            state = str(mode_value)
            if state not in ANIMATION_STATES:
                raise ValueError(f"Unknown animation state: {state}")
            if animation_id is None:
                return
            self.settings = self.settings.with_agent_animation(
                state,
                str(animation_id),
            )
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save animation: {exc}")
            self.settings = load_settings()
            self.refresh_settings_window()
            return

        self.reset_led_controllers_for_display_change()
        self.selected_agent_animation_profile_id = AGENT_ANIMATION_PROFILE_CUSTOM
        self.set_settings_message(
            f"{ANIMATION_STATE_LABELS[state]} animation: "
            f"{agent_animation_label(self.settings, str(animation_id))}."
        )
        self.refresh_settings_window()
        self.refresh_(None)

    def apply_agent_animation_profile(self, profile_id: str | None) -> None:
        if not profile_id or profile_id == AGENT_ANIMATION_PROFILE_CUSTOM:
            self.selected_agent_animation_profile_id = AGENT_ANIMATION_PROFILE_CUSTOM
            self.refresh_settings_window()
            return
        try:
            profile = self.settings.agent_animation_profiles.get(profile_id)
            if profile is None:
                raise ValueError(f"Unknown animation profile: {profile_id}")
            self.settings = self.settings.with_applied_agent_animation_profile(
                profile_id
            )
            label = profile.name
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not apply animation profile: {exc}")
            self.settings = load_settings()
            self.refresh_settings_window()
            return

        self.reset_led_controllers_for_display_change()
        self.selected_agent_animation_profile_id = profile_id
        self.set_settings_message(f"Animation profile applied: {label}.")
        self.refresh_settings_window()
        self.refresh_(None)

    def show_agent_animation_profile_editor(self) -> None:
        if self.agent_animation_profile_editor_window is None:
            self.agent_animation_profile_editor_window = (
                build_agent_animation_profile_editor_window(self)
            )
        set_field_value(self.agent_animation_profile_editor_name, "")
        self.agent_animation_profile_editor_window.makeKeyAndOrderFront_(None)
        NSApp.activateIgnoringOtherApps_(True)

    def save_agent_animation_profile(self) -> None:
        name = text_control_value(self.agent_animation_profile_editor_name).strip()
        if not name:
            self.set_settings_message("Enter a profile name.")
            return
        try:
            profile_id = agent_animation_profile_id(
                name,
                self.settings.agent_animation_profiles,
            )
            self.settings = self.settings.with_agent_animation_profile(
                profile_id,
                name=name,
            )
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not save animation profile: {exc}")
            return

        self.agent_animation_profile_editor_window.orderOut_(None)
        self.selected_agent_animation_profile_id = profile_id
        self.set_settings_message(f"Animation profile saved: {name}.")
        self.refresh_settings_window()

    def delete_matching_agent_animation_profile(self) -> None:
        profile_id = self.selected_agent_animation_profile_id
        if profile_id not in self.settings.agent_animation_profiles:
            self.set_settings_message("Choose a saved profile before deleting it.")
            return
        if profile_id in AGENT_ANIMATION_BUILT_IN_PROFILE_IDS:
            self.set_settings_message("Built-in animation profiles cannot be deleted.")
            return
        name = self.settings.agent_animation_profiles[profile_id].name
        try:
            self.settings = self.settings.without_agent_animation_profile(profile_id)
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not delete animation profile: {exc}")
            return
        self.selected_agent_animation_profile_id = AGENT_ANIMATION_PROFILE_CUSTOM
        self.set_settings_message(f"Animation profile deleted: {name}.")
        self.refresh_settings_window()

    def export_agent_animation_profile(self) -> None:
        profile_id = self.selected_agent_animation_profile_id or None
        if profile_id is not None and profile_id not in self.settings.agent_animation_profiles:
            profile_id = None
        try:
            document = agent_animation_profile_document(self.settings, profile_id)
        except Exception as exc:
            self.set_settings_message(f"Could not prepare animation profile: {exc}")
            return
        path = choose_animation_profile_export_path(str(document["name"]))
        if path is None:
            return
        try:
            path.write_text(
                json.dumps(document, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except Exception as exc:
            self.set_settings_message(f"Could not export animation profile: {exc}")
            return
        self.set_settings_message(f"Animation profile exported: {path.name}.")

    def import_agent_animation_profile(self) -> None:
        path = choose_animation_profile_import_path()
        if path is None:
            return
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            raw_custom = document.get("custom_animations", {})
            if isinstance(raw_custom, dict):
                for raw in raw_custom.values():
                    if isinstance(raw, dict) and isinstance(raw.get("program"), str):
                        validate_agent_animation_program(raw["program"])
            self.settings, profile_id = with_imported_agent_animation_profile(
                self.settings,
                document,
            )
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not import animation profile: {exc}")
            return

        self.selected_agent_animation_profile_id = profile_id
        self.reset_led_controllers_for_display_change()
        profile = self.settings.agent_animation_profiles[profile_id]
        self.set_settings_message(f"Animation profile imported: {profile.name}.")
        self.refresh_settings_window()
        self.refresh_(None)

    def show_agent_animation_on_device(self, mode_value: str | None) -> None:
        if not self.leds_enabled:
            self.set_settings_message("Connect LEDs before showing an animation.")
            return
        try:
            state = str(mode_value)
            if state not in ANIMATION_STATES:
                raise ValueError(f"Unknown animation state: {state}")
            animation = self.settings.agent_animation(state)
        except Exception as exc:
            self.set_settings_message(f"Could not show animation: {exc}")
            return

        lid_kind = LID_KIND_BY_ANIMATION_STATE.get(state)
        if lid_kind is not None:
            self.play_lid_animation(lid_kind)
            self.set_settings_message(
                f"Showing {ANIMATION_STATE_LABELS[state]} on device."
            )
            return

        mode = AgentMode(state)

        devices = [
            device
            for device in self.status_bar_devices()
            if (
                device.connected
                and device.device_id != VIRTUAL_DEVICE_ID
                and device.remote_link is None
                and device.display != LED_DISPLAY_CUSTOM
            )
        ]
        if not devices:
            self.set_settings_message("No connected agent-display device to show it on.")
            return

        self.set_settings_message(
            f"Showing {MODE_LABELS[mode]} on device for "
            f"{AGENT_ANIMATION_DEVICE_PREVIEW_SECONDS:g} seconds."
        )
        thread = threading.Thread(
            target=self.show_agent_animation_on_device_worker,
            args=(mode, animation.style, animation.custom_program, devices),
            daemon=True,
        )
        thread.start()

    def show_agent_animation_on_device_worker(
        self,
        mode: AgentMode,
        animation_style: str,
        custom_program: str,
        devices: list[StatusBarDevice],
    ) -> None:
        for device in devices:
            try:
                program = program_for_agent_mode(
                    mode,
                    led_count=led_count_for_target(device.target),
                    brightness=device.brightness,
                    animation_style=animation_style,
                    custom_program=custom_program,
                )
                target = write_led_program(
                    program,
                    device_path=device.target,
                    hold_seconds=AGENT_ANIMATION_DEVICE_PREVIEW_SECONDS,
                )
                log_status_bar(
                    f"animation device preview={MODE_LABELS[mode]} "
                    f"device={device.name} target={target}"
                )
            except Exception as exc:
                log_status_bar(
                    f"animation device preview error {MODE_LABELS[mode]} "
                    f"device={device.name}: {exc}"
                )

    def show_agent_animation_editor(
        self,
        mode_value: str | None,
        *,
        edit_selected: bool = False,
    ) -> None:
        state = None
        if mode_value is not None:
            state = str(mode_value)
            if state not in ANIMATION_STATES:
                self.set_settings_message(f"Unknown animation state: {mode_value}")
                self.refresh_settings_window()
                return
        if self.agent_animation_editor_window is None:
            self.agent_animation_editor_window = build_agent_animation_editor_window(self)
        self.agent_animation_editor_mode = state
        self.agent_animation_editor_existing_id = None
        program = (
            animation_state_program(self.settings, state)
            if state is not None
            else program_for_agent_mode(AgentMode.WORKING, led_count=8)
        )
        title = "Add Custom Animation"
        name = ""
        if edit_selected and state is not None:
            animation_id = self.settings.agent_animation_id(state)
            custom = self.settings.custom_agent_animations.get(animation_id)
            if custom is not None:
                self.agent_animation_editor_existing_id = animation_id
                title = "Edit Custom Animation"
                name = custom.name
                program = custom.program
            else:
                title = "Clone Built-in Animation"
                name = f"{agent_animation_label(self.settings, animation_id)} Copy"
        self.agent_animation_editor_window.setTitle_(title)
        set_field_value(self.agent_animation_editor_name, name)
        set_text_control_value(self.agent_animation_editor_program, program)
        self.refresh_agent_animation_editor_preview()
        self.agent_animation_editor_window.makeKeyAndOrderFront_(None)
        self.start_agent_animation_preview_timer()
        NSApp.activateIgnoringOtherApps_(True)

    def textDidChange_(self, notification) -> None:
        if notification.object() is self.agent_animation_editor_program:
            self.refresh_agent_animation_editor_preview()

    def refresh_agent_animation_editor_preview(self) -> None:
        preview = self.agent_animation_editor_preview
        status = self.agent_animation_editor_preview_status
        if preview is None:
            return
        program = normalize_led_text(
            text_control_value(self.agent_animation_editor_program)
        )
        try:
            validate_agent_animation_program(program)
            preview.setProgram_(program)
            if preview.wasm_error:
                raise ValueError(preview.wasm_error)
        except Exception as exc:
            preview.setProgram_("off")
            if status is not None:
                status.setStringValue_(str(exc))
                status.setTextColor_(NSColor.systemRedColor())
            return
        if status is not None:
            status.setStringValue_("Updates as you type")
            status.setTextColor_(NSColor.secondaryLabelColor())

    def show_agent_animation_editor_on_device(self) -> None:
        status = self.agent_animation_editor_preview_status
        try:
            if not self.leds_enabled:
                raise ValueError("Connect LEDs before showing this animation.")
            program = normalize_led_text(
                text_control_value(self.agent_animation_editor_program)
            )
            validate_agent_animation_program(program)
            devices = [
                device
                for device in self.status_bar_devices()
                if (
                    device.connected
                    and device.device_id != VIRTUAL_DEVICE_ID
                    and device.remote_link is None
                    and device.display != LED_DISPLAY_CUSTOM
                )
            ]
            if not devices:
                raise ValueError("No connected physical LED device found.")
        except Exception as exc:
            if status is not None:
                status.setStringValue_(str(exc))
                status.setTextColor_(NSColor.systemRedColor())
            return

        if status is not None:
            status.setStringValue_(
                f"Showing for {AGENT_ANIMATION_EDITOR_DEVICE_PREVIEW_SECONDS:g} seconds"
            )
            status.setTextColor_(NSColor.secondaryLabelColor())
        thread = threading.Thread(
            target=self.show_animation_program_on_device_worker,
            args=(program, devices),
            daemon=True,
        )
        thread.start()

    def show_animation_program_on_device_worker(
        self,
        program: str,
        devices: list[StatusBarDevice],
    ) -> None:
        for device in devices:
            try:
                scaled_program = apply_brightness(program, device.brightness)
                target = write_led_program(
                    scaled_program,
                    device_path=device.target,
                    hold_seconds=AGENT_ANIMATION_EDITOR_DEVICE_PREVIEW_SECONDS,
                )
                log_status_bar(
                    f"custom animation preview device={device.name} target={target}"
                )
            except Exception as exc:
                log_status_bar(
                    f"custom animation preview error {device.name}: {exc}"
                )

    def save_custom_agent_animation(self) -> None:
        mode = self.agent_animation_editor_mode
        existing_id = self.agent_animation_editor_existing_id
        name = text_control_value(self.agent_animation_editor_name).strip()
        program = normalize_led_text(
            text_control_value(self.agent_animation_editor_program)
        )
        try:
            if not name:
                raise ValueError("Animation name is required.")
            validate_agent_animation_program(program)
            animation_id = existing_id or custom_agent_animation_id(
                name, self.settings.custom_agent_animations
            )
            self.settings = self.settings.with_custom_agent_animation(
                animation_id,
                name=name,
                program=program,
            )
            if mode is not None:
                self.settings = self.settings.with_agent_animation(mode, animation_id)
            save_settings(self.settings)
        except Exception as exc:
            self.set_settings_message(f"Could not add custom animation: {exc}")
            return

        self.agent_animation_editor_window.orderOut_(None)
        if mode is not None:
            self.selected_agent_animation_profile_id = AGENT_ANIMATION_PROFILE_CUSTOM
        self.reset_led_controllers_for_display_change()
        action = "updated" if existing_id is not None else "added"
        self.set_settings_message(f"Custom animation {action}: {name}.")
        self.refresh_settings_window()
        self.refresh_(None)

    def read_battery_snapshot(self) -> BatterySnapshot | None:
        """Return the daemon observation; the UI never polls Mac power itself."""
        runtime = getattr(self.monitor, 'runtime', {})
        data = runtime.get('battery')
        if data is not None:
            from .battery import PDProfile
            data = dict(data)
            data['pd_profiles'] = tuple(PDProfile(**row) for row in data.get('pd_profiles', ()))
            snapshot = BatterySnapshot(**data)
        else:
            snapshot = None
        self.last_battery_snapshot = snapshot
        self.last_battery_error = runtime.get('battery_error')
        self.battery_preview_until = runtime.get('battery_preview_until', 0.0)
        self.leds_enabled = getattr(self.monitor, 'outputs_enabled', True)
        return snapshot


    def active_led_display_kind(self, snapshot: BatterySnapshot | None) -> str:
        if self.settings.led_display == LED_DISPLAY_CUSTOM:
            return LED_DISPLAY_CUSTOM
        if self.settings.led_display == LED_DISPLAY_BATTERY:
            return LED_DISPLAY_BATTERY
        if snapshot is not None and time.monotonic() < self.battery_preview_until:
            return LED_DISPLAY_BATTERY
        return LED_DISPLAY_AGENT

    def reset_led_controllers_for_display_change(self) -> None:
        self.last_led_error = None

    def reset_led_controllers_for_device(self, device_id: str) -> None:
        self.device_errors.pop(device_id, None)
        self.last_led_error = None

    @objc.IBAction
    def copySessionLink_(self, sender):
        value = sender.representedObject()
        if not isinstance(value, str) or not value.startswith('sidepulse://sessions?'):
            return
        clipboard = NSPasteboard.generalPasteboard()
        clipboard.clearContents()
        clipboard.setString_forType_(value, NSPasteboardTypeString)

    @objc.IBAction
    def restartDaemon_(self, _sender):
        if self.daemon_recovery_thread is not None and self.daemon_recovery_thread.is_alive():
            return
        self.next_daemon_recovery = time.monotonic() + 60
        def recover():
            try:
                from .service_launch import restart_service
                result = restart_service()
                if not result.started:
                    log_status_bar('Daemon could not be restarted: ' + result.detail)
            except Exception as exc:
                log_status_bar(f'Daemon restart failed: {exc}')
        self.daemon_recovery_thread = threading.Thread(target=recover, daemon=True)
        self.daemon_recovery_thread.start()

    def status_bar_devices(self, *, remember: bool = True) -> list[StatusBarDevice]:
        entries_by_id: dict[str, StatusBarDevice] = {}
        candidates = getattr(self.monitor, 'devices', [])

        for candidate in candidates:
            device_id = candidate.device_id or device_id_for_root(candidate.root)
            name = candidate.model or device_display_name(candidate.root.name)
            entries_by_id[device_id] = StatusBarDevice(
                device_id=device_id,
                name=name,
                root=candidate.root,
                target=candidate.target,
                connected=True,
                display=self.settings.display_for_device(device_id),
                brightness=self.settings.brightness_for_device(device_id),
                reason=candidate.reason,
            )

        for link in self.linked_phone_links():
            device_id = linked_phone_device_id(link)
            saved_display = self.settings.display_for_device(device_id)
            entries_by_id[device_id] = StatusBarDevice(
                device_id=device_id,
                name=link.name,
                root=Path(device_id),
                target=Path(device_id),
                connected=True,
                display=(
                    LED_DISPLAY_CUSTOM
                    if saved_display == LED_DISPLAY_CUSTOM
                    else LED_DISPLAY_AGENT
                ),
                reason=f"linked through {link.server}",
                remote_link=link,
            )

        for device in self.settings.devices:
            if device.device_id == VIRTUAL_DEVICE_ID:
                if (
                    SIDEPULSE_NOTCH_FEATURE_ENABLED
                    and self.settings.virtual_status_device_enabled
                ):
                    entries_by_id[device.device_id] = StatusBarDevice(
                        device_id=device.device_id,
                        name=VIRTUAL_DEVICE_NAME,
                        root=Path(VIRTUAL_DEVICE_ID),
                        target=Path(VIRTUAL_DEVICE_ID),
                        connected=True,
                        display=device.led_display,
                        brightness=device.brightness,
                        reason="on-screen device",
                    )
                continue
            if device.device_id.startswith(LINKED_PHONE_DEVICE_PREFIX):
                continue
            if device.device_id in entries_by_id:
                continue
            root = Path(device.path).expanduser()
            entries_by_id[device.device_id] = StatusBarDevice(
                device_id=device.device_id,
                name=device.name,
                root=root,
                target=target_from_device_path(root, DEFAULT_FILE_NAME),
                connected=False,
                display=device.led_display,
                brightness=device.brightness,
                reason="previously connected",
            )

        entries = sorted(
            entries_by_id.values(),
            key=lambda item: (not item.connected, normalized_device_name(item.name), str(item.root)),
        )
        entries = disambiguate_device_names(entries)
        if remember:
            self.remember_connected_devices(entries)
        return entries

    def linked_phone_links(self) -> tuple[IOSLink, ...]:
        try:
            return load_ios_links()
        except Exception as exc:
            log_status_bar(f"linked phone discovery error: {exc}")
            return ()

    def observe_connected_devices(self) -> bool:
        devices = self.status_bar_devices()
        signature = device_connection_signature(devices)
        previous = self.last_connected_device_signature
        self.last_connected_device_signature = signature
        if previous is None or previous == signature:
            return False

        self.firmware_roots = ()

        previous_by_id = {entry[0]: entry for entry in previous}
        current_by_id = {entry[0]: entry for entry in signature}
        reset_ids = {
            device_id
            for device_id, entry in current_by_id.items()
            if previous_by_id.get(device_id) != entry
        }
        reset_ids.update(set(previous_by_id) - set(current_by_id))
        for device_id in sorted(reset_ids):
            self.reset_led_controllers_for_device(device_id)

        connected_names = [
            device.name
            for device in devices
            if device.connected and device.device_id in reset_ids
        ]
        disconnected_ids = sorted(set(previous_by_id) - set(current_by_id))
        if connected_names:
            log_status_bar(f"device connected: {', '.join(connected_names)}")
        if disconnected_ids:
            log_status_bar(f"device disconnected: {', '.join(disconnected_ids)}")
        return True

    def remember_connected_devices(self, devices: list[StatusBarDevice]) -> None:
        settings = self.settings
        for device in devices:
            if not device.connected or device.remote_link is not None:
                continue
            settings = settings.with_remembered_device(
                device_id=device.device_id,
                name=device.name,
                path=str(device.root),
            )
        if settings != self.settings:
            self.settings = settings
            try:
                save_settings(self.settings)
            except Exception as exc:
                log_status_bar(f"device remember error: {exc}")

    def active_led_display_kind_for_device(
        self,
        device: StatusBarDevice,
        battery_snapshot: BatterySnapshot | None,
    ) -> str:
        if device.display == LED_DISPLAY_CUSTOM:
            return LED_DISPLAY_CUSTOM
        if device.display == LED_DISPLAY_BATTERY:
            return LED_DISPLAY_BATTERY
        if battery_snapshot is not None and time.monotonic() < self.battery_preview_until:
            return LED_DISPLAY_BATTERY
        return LED_DISPLAY_AGENT

    def sync_leds(self, mode, battery_snapshot, display_kind) -> None:
        # The virtual Notch is a view. Physical output and timers belong to the daemon.
        if self.leds_enabled:
            self.sync_virtual_status_device(mode, battery_snapshot)
        self.sync_leds_now(mode, battery_snapshot, display_kind)

    def sync_virtual_status_device(
        self,
        mode: AgentMode,
        battery_snapshot: BatterySnapshot | None,
    ) -> None:
        if not SIDEPULSE_NOTCH_FEATURE_ENABLED:
            self.virtual_status_device.hide()
            return
        if not self.settings.virtual_status_device_enabled:
            return
        device = next(
            (
                item for item in self.status_bar_devices(remember=False)
                if item.device_id == VIRTUAL_DEVICE_ID
            ),
            None,
        )
        if device is None:
            return
        display = self.active_led_display_kind_for_device(device, battery_snapshot)
        if display == LED_DISPLAY_CUSTOM:
            self.virtual_status_device.hide()
            return
        if display == LED_DISPLAY_BATTERY and battery_snapshot is not None:
            self.virtual_status_device.set_program(
                program_for_battery(
                    battery_snapshot,
                    led_count=8,
                    brightness=device.brightness,
                )
            )
        else:
            animation = self.settings.agent_animation(mode)
            try:
                program = program_for_agent_mode(
                    mode,
                    led_count=8,
                    brightness=device.brightness,
                    animation_style=animation.style,
                    custom_program=animation.custom_program,
                )
            except DeviceWriteError as exc:
                log_status_bar(f"virtual animation error {MODE_LABELS[mode]}: {exc}")
                return
            self.virtual_status_device.set_program(program)


    def sync_leds_now(self, mode, battery_snapshot, display_kind) -> None:
        self.device_errors = dict(getattr(getattr(self, 'monitor', None), 'output_errors', {}))
        self.last_led_error = next(iter(self.device_errors.values()), None)

    def play_lid_animation(self, kind, *, animation=None) -> None:
        try:
            command = {'type': 'play_lid_animation', 'kind': kind}
            if animation is not None:
                command.update(program=animation.program, duration_seconds=animation.duration_seconds)
            daemon_command(command, timeout=5)
        except Exception as exc:
            self.set_settings_message(f'Could not play lid animation: {exc}')


    def connect_device(self) -> None:
        daemon_command({'type': 'output_control', 'enabled': True})
        self.leds_enabled = True
        self.last_led_error = None

    def disconnect_device(self) -> None:
        try:
            daemon_command({'type': 'output_control', 'enabled': False})
            self.leds_enabled = False
        except Exception as exc:
            self.last_led_error = str(exc)

    def device_connected(self) -> bool:
        connected = [
            device
            for device in self.status_bar_devices(remember=False)
            if device.connected
        ]
        return (
            self.leds_enabled
            and bool(self.current_led_targets() or connected)
            and self.last_led_error is None
            and not self.device_errors
        )

    def current_led_target(self) -> Path | None:
        targets = self.current_led_targets()
        return targets[0] if targets else None

    def current_led_targets(self) -> list[Path]:
        return [device.target for device in self.status_bar_devices(remember=False)
            if device.connected and device.remote_link is None and device.device_id != VIRTUAL_DEVICE_ID]

    def ensure_device_selection(self) -> None:
        # Selection is a daemon concern; the tray only lists available devices.
        self.status_bar_devices()


    @objc.IBAction
    def pollDevices_(self, _sender):
        self.poll_devices_once()

    def poll_devices_once(self) -> None:
        if not self.observe_connected_devices():
            return
        if self.last_snapshot is not None:
            self.refresh_(None)


def build_menu(snapshot, state: StatusBarState, target: StatusBarController) -> NSMenu:
    menu = NSMenu.alloc().init()
    menu.setDelegate_(target)

    add_app_info(menu, target)
    menu.addItem_(NSMenuItem.separatorItem())

    sections = [("Agents", recent_statuses(snapshot, target.settings))]
    remote = recent_statuses(snapshot, target.settings, remote_herdr=True)
    if remote:
        sections.append(("Remote Herdr", remote))
    for title, statuses in sections:
        menu.addItem_(disabled_menu_item(title))
        if not statuses:
            menu.addItem_(disabled_menu_item("No recent sessions"))
        collision_keys = session_title_collision_keys(statuses)
        for status in statuses:
            session_item = build_session_menu_item(
                status,
                snapshot.collected_at,
                target,
                disambiguate_title=session_title_collision_key(status) in collision_keys,
            )
            menu.addItem_(session_item)

    menu.addItem_(NSMenuItem.separatorItem())
    devices = target.status_bar_devices()
    errors = getattr(target, 'device_errors', {})
    failed = any(device.connected and errors.get(device.device_id) for device in devices)
    menu.addItem_(disabled_menu_item("Devices — LED output failed" if failed else "Devices"))
    for device in devices:
        menu.addItem_(build_device_menu_item(device, target))
    if not devices:
        menu.addItem_(disabled_menu_item("No devices"))
    if SIDEPULSE_NOTCH_FEATURE_ENABLED and not target.settings.virtual_status_device_enabled:
        virtual_toggle = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Add SidePulse Notch",
            "toggleVirtualStatusDevice:",
            "",
        )
        virtual_toggle.setTarget_(target)
        menu.addItem_(virtual_toggle)

    menu.addItem_(NSMenuItem.separatorItem())
    menu.addItem_(disabled_menu_item("Closed-Lid Sleep Prevention"))
    for policy in SLEEP_PREVENTION_CHOICES:
        menu.addItem_(build_sleep_prevention_policy_item(policy, target))

    menu.addItem_(NSMenuItem.separatorItem())
    settings = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "Settings...",
        "openSettings:",
        ",",
    )
    settings.setTarget_(target)
    menu.addItem_(settings)

    quit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "Quit",
        "quit:",
        "q",
    )
    quit_item.setTarget_(target)
    menu.addItem_(quit_item)

    return menu


def add_app_info(menu, target):
    build = getattr(target, 'app_build', None) or BuildInfo.current()
    details = build.version.split('+', 1)[0]
    try:
        details += ' · ' + datetime.fromisoformat(build.built_at.replace('Z', '+00:00')).astimezone().strftime('%Y-%m-%d')
    except ValueError:
        pass
    status = getattr(getattr(target, 'monitor', None), 'runtime', {}).get('app_update', {}).get('status', 'not_checked')
    labels = {'current': 'Up to date with GitHub main', 'available': 'Update available from GitHub main…',
              'checking': 'Checking GitHub main…', 'unavailable': 'Could not check GitHub main',
              'not_checked': 'GitHub main check pending'}
    if status == 'available':
        details += ' · Update available'
    title = 'SidePulse  ' + details
    if status == 'available':
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, 'openAppUpdates:', '')
        item.setTarget_(target)
    else:
        item = disabled_menu_item(title)
    attributed = NSMutableAttributedString.alloc().initWithString_attributes_(
        title, {NSFontAttributeName: NSFont.menuFontOfSize_(0)},
    )
    attributed.addAttributes_range_({
        NSFontAttributeName: NSFont.systemFontOfSize_(11),
        NSForegroundColorAttributeName: NSColor.secondaryLabelColor(),
    }, (len('SidePulse'), len(title) - len('SidePulse')))
    item.setAttributedTitle_(attributed)
    item.setToolTip_(f'{build.version}\n{build.date_label()}\n{labels.get(status, labels["unavailable"])}')
    menu.addItem_(item)


def build_sleep_prevention_policy_item(policy: str, target: StatusBarController) -> NSMenuItem:
    item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        SLEEP_PREVENTION_LABELS[policy],
        "setSleepPreventionPolicy:",
        "",
    )
    item.setTarget_(target)
    item.setRepresentedObject_(policy)
    item.setState_(1 if target.settings.sleep_prevention_policy == policy else 0)
    return item


def build_device_menu_item(device: StatusBarDevice, target: StatusBarController) -> NSMenuItem:
    error = getattr(target, 'device_errors', {}).get(device.device_id) if device.connected else None
    title = f"⚠ {device.name}" if error else device.name
    item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, None, "")
    item.setState_(1 if device.connected else 0)
    submenu = NSMenu.alloc().init()
    if error:
        item.setToolTip_(error)
        warning = disabled_menu_item("LED update failed")
        warning.setToolTip_(error)
        submenu.addItem_(warning)
        submenu.addItem_(disabled_menu_item(error))
        submenu.addItem_(NSMenuItem.separatorItem())

    if device.remote_link is not None:
        capable = device.remote_link.status_protocol == 2
        sync = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Forward sessions", "togglePhoneSessionSync:" if capable else None, "",
        )
        sync.setTarget_(target)
        sync.setRepresentedObject_(device.remote_link.link_id)
        sync.setState_(1 if capable and target.settings.sync_sessions_to_phone(device.remote_link.link_id) else 0)
        sync.setEnabled_(capable)
        submenu.addItem_(sync)
        submenu.addItem_(disabled_menu_item("Patterns are set on the phone" if capable else "Update the phone app and link again to sync"))
    else:
        agent = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Agent Status",
            "setDeviceDisplayAgent:",
            "",
        )
        agent.setTarget_(target)
        agent.setRepresentedObject_(device.device_id)
        agent.setState_(1 if device.display == LED_DISPLAY_AGENT else 0)
        submenu.addItem_(agent)

        battery = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Battery Level",
            "setDeviceDisplayBattery:",
            "",
        )
        battery.setTarget_(target)
        battery.setRepresentedObject_(device.device_id)
        battery.setState_(1 if device.display == LED_DISPLAY_BATTERY else 0)
        submenu.addItem_(battery)

        custom = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Manual",
            "setDeviceDisplayCustom:",
            "",
        )
        custom.setTarget_(target)
        custom.setRepresentedObject_(device.device_id)
        custom.setState_(1 if device.display == LED_DISPLAY_CUSTOM else 0)
        submenu.addItem_(custom)

    if device.device_id != VIRTUAL_DEVICE_ID and device.remote_link is None:
        submenu.addItem_(NSMenuItem.separatorItem())
        if device.connected:
            status = target.firmware_status.get(device.root)
            version = "checking…" if status is None else "unavailable"
            revision = ""
            if status is not None and status.device is not None:
                version = status.device.version
                if status.device.board_revision is not None:
                    revision = f" · Dot rev{status.device.board_revision}"
            submenu.addItem_(disabled_menu_item(f"Firmware {version}{revision}"))
            message = target.firmware_messages.get(device.root)
            if message:
                entry = disabled_menu_item(message[0])
                entry.setToolTip_(message[1])
                submenu.addItem_(entry)
            elif status is not None and status.error:
                entry = disabled_menu_item("Firmware update check unavailable")
                entry.setToolTip_(status.error)
                submenu.addItem_(entry)
            elif status is not None and status.outdated:
                upgrade = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    f"Upgrade to {status.latest}…", "upgradeFirmware:", "",
                )
                upgrade.setTarget_(target)
                upgrade.setRepresentedObject_(str(device.root))
                upgrade.setEnabled_(target.firmware_upgrade_root is None)
                submenu.addItem_(upgrade)
            elif status is not None and status.latest:
                submenu.addItem_(disabled_menu_item("Firmware up to date" if version != "unknown" else "Firmware version unknown"))
            submenu.addItem_(NSMenuItem.separatorItem())
        submenu.addItem_(disabled_menu_item(f"Brightness {brightness_percent(device.brightness)}%"))
        submenu.addItem_(build_brightness_slider_item(device, target))

    if device.remote_link is not None:
        submenu.addItem_(NSMenuItem.separatorItem())
        submenu.addItem_(disabled_menu_item("Linked phone"))
        submenu.addItem_(disabled_menu_item(f"ID {device.remote_link.link_id}"))
        submenu.addItem_(disabled_menu_item(device.remote_link.server))
        remove_phone = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Remove phone...",
            "removeLinkedPhone:",
            "",
        )
        remove_phone.setTarget_(target)
        remove_phone.setRepresentedObject_(device.remote_link.token)
        submenu.addItem_(remove_phone)

    if device.device_id == VIRTUAL_DEVICE_ID:
        submenu.addItem_(NSMenuItem.separatorItem())
        remove_sidepulse_notch = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Remove SidePulse Notch",
            "toggleVirtualStatusDevice:",
            "",
        )
        remove_sidepulse_notch.setTarget_(target)
        submenu.addItem_(remove_sidepulse_notch)

    if not device.connected:
        submenu.addItem_(NSMenuItem.separatorItem())
        submenu.addItem_(disabled_menu_item("Not connected"))
        remove = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Remove",
            "removeRememberedDevice:",
            "",
        )
        remove.setTarget_(target)
        remove.setRepresentedObject_(device.device_id)
        submenu.addItem_(remove)

    item.setSubmenu_(submenu)
    return item


def build_brightness_slider_item(
    device: StatusBarDevice,
    target: StatusBarController,
) -> NSMenuItem:
    item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("", None, "")
    view = NSView.alloc().initWithFrame_(((0, 0), (230, 34)))
    slider = NSSlider.alloc().initWithFrame_(((14, 6), (202, 22)))
    slider.setMinValue_(0.0)
    slider.setMaxValue_(255.0)
    slider.setDoubleValue_(float(normalize_brightness(device.brightness)))
    slider.setContinuous_(False)
    slider.setTarget_(target)
    slider.setAction_("setDeviceBrightness:")
    slider.setIdentifier_(device.device_id)
    view.addSubview_(slider)
    item.setView_(view)
    return item


def build_setup_window(target: StatusBarController) -> NSWindow:
    width = 620
    height = 412
    style = (
        NSWindowStyleMaskTitled
        | NSWindowStyleMaskClosable
        | NSWindowStyleMaskMiniaturizable
    )
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((0, 0), (width, height)),
        style,
        NSBackingStoreBuffered,
        False,
    )
    window.setTitle_("SidePulse Setup")
    window.setReleasedWhenClosed_(False)
    window.center()
    content = window.contentView()

    add_label(content, "SidePulse", 24, 364, 180, 28)
    add_label(content, "Finish setup for this Mac.", 24, 336, 340, 22)

    launch = add_checkbox(
        content,
        "Run at Login",
        32,
        288,
        190,
        24,
        target,
        "",
    )
    add_label(content, "Start the menu-bar app automatically.", 56, 266, 300, 20)
    launch_status = add_label(content, "", 380, 288, 140, 22)

    eject_guard = add_checkbox(
        content,
        SD_EJECT_GUARD_DISPLAY_NAME,
        32,
        228,
        300,
        24,
        target,
        "",
    )
    add_label(content, "Keep SidePulse Pro/SidePulse Dot available after sleep.", 56, 206, 390, 20)
    eject_status = add_label(content, "", 398, 228, 88, 22)
    eject_uninstall = add_button(content, "Uninstall", 498, 224, 92, 28, target, "uninstallSdEjectGuard:")

    sleep_helper = add_checkbox(
        content,
        "Closed-Lid Sleep Prevention",
        32,
        168,
        260,
        24,
        target,
        "",
    )
    add_label(content, "Open a one-time administrator setup in Terminal.", 56, 146, 360, 20)
    sleep_status = add_label(content, "", 398, 168, 190, 22)

    herdr = add_checkbox(content, "Herdr", 32, 112, 260, 24, target, "")
    add_label(content, "Show Herdr agent activity in SidePulse.", 56, 90, 320, 20)
    herdr_status = add_label(content, "", 398, 112, 190, 22)

    t3code = add_checkbox(content, "T3 Code", 32, 58, 168, 24, target, "")
    t3code_status = add_label(content, "", 211, 58, 379, 22)
    message = add_label(content, "", 24, 36, width - 48, 20)

    add_button(content, "Skip", 392, 8, 84, 28, target, "skipFirstLaunchSetup:")
    add_button(content, "Set Up", 490, 8, 100, 28, target, "runFirstLaunchSetup:")

    target.setup_fields = {
        "launch_status": launch_status,
        "eject_status": eject_status,
        "sleep_status": sleep_status,
        "herdr_status": herdr_status,
        "t3code_status": t3code_status,
        "message": message,
    }
    target.setup_buttons = {
        "launch": launch,
        "eject_guard": eject_guard,
        "eject_guard_uninstall": eject_uninstall,
        "sleep_helper": sleep_helper,
        "herdr": herdr,
        "t3code": t3code,
    }
    return window


def antigravity_access_missing() -> bool:
    try:
        return run_antigravity_helper("check") == "missing"
    except (OSError, subprocess.SubprocessError) as exc:
        log_status_bar(f"Could not check Antigravity accessibility access: {exc}")
        return False


def confirm_antigravity_access() -> bool:
    alert = NSAlert.alloc().init()
    alert.setMessageText_("Open the selected chat in Antigravity?")
    alert.setInformativeText_(
        "SidePulse can use Accessibility access to open ⌘K in Antigravity, type the chat title, and press Return. "
        "In System Settings, enable SidePulse Chat Opener. If it’s missing, drag the selected "
        "app from Finder into the list. Then click the session again.\n\n"
        "Choose Open App Only to bring Antigravity forward. You can then press ⌘K to choose a chat. "
        "You can change access later in System Settings → Privacy & Security → Accessibility."
    )
    alert.addButtonWithTitle_("Review Permission…")
    decline = alert.addButtonWithTitle_("Open App Only")
    decline.setKeyEquivalent_("\x1b")
    return alert.runModal() == NSAlertFirstButtonReturn


CLAUDE_CLOUD_SETUP_STEPS = (
    "Claude Code sessions that run in the cloud don’t use the hooks installed on this Mac. "
    "To see them in SidePulse:\n\n"
    "1. Click Copy Prompt, paste it into Claude, and send it. Claude adds one line to your "
    "cloud environment’s setup script and allows the SidePulse bridge host.\n"
    "2. If Claude can’t change the environment, add the line and the host yourself in the "
    "cloud environment’s settings.\n"
    "3. Start a new cloud session.\n\n"
    "The prompt contains this Mac’s link code. Treat it like a password."
)


def claude_cloud_setup_prompt() -> str:
    from .relay import claude_cloud_prompt, ensure_receiver_config, relay_link_command

    # Creating the code also turns on this Mac's receiver, as `sidepulse link` does.
    return claude_cloud_prompt(relay_link_command(ensure_receiver_config()))


def show_claude_cloud_setup(prompt: str) -> bool:
    """Show the steps and the prompt; True when the user chose to copy it."""
    return claude_cloud_setup_alert(prompt).runModal() == NSAlertFirstButtonReturn


def claude_cloud_setup_alert(prompt: str):
    alert = NSAlert.alloc().init()
    alert.setMessageText_("Set up Claude Code cloud sessions")
    alert.setInformativeText_(CLAUDE_CLOUD_SETUP_STEPS)
    scroll = NSScrollView.alloc().initWithFrame_(((0, 0), (460, 130)))
    scroll.setHasVerticalScroller_(True)
    scroll.setHasHorizontalScroller_(False)
    text_view = NSTextView.alloc().initWithFrame_(((0, 0), (460, 130)))
    text_view.setString_(prompt)
    text_view.setEditable_(False)
    text_view.setSelectable_(True)
    text_view.setFont_(NSFont.monospacedSystemFontOfSize_weight_(11.0, 0.0))
    scroll.setDocumentView_(text_view)
    alert.setAccessoryView_(scroll)
    alert.addButtonWithTitle_("Copy Prompt")
    close = alert.addButtonWithTitle_("Close")
    close.setKeyEquivalent_("\x1b")
    return alert


def confirm_linked_phone_removal(name: str) -> bool:
    alert = NSAlert.alloc().init()
    alert.setMessageText_(f"Remove {name}?")
    alert.setInformativeText_(
        "This Mac will stop sending SidePulse updates to this phone. "
        "You can link it again later."
    )
    alert.addButtonWithTitle_("Remove")
    alert.addButtonWithTitle_("Cancel")
    return alert.runModal() == NSAlertFirstButtonReturn


def confirm_delete_logs() -> bool:
    alert = NSAlert.alloc().init()
    alert.setMessageText_("Delete SidePulse’s saved logs?")
    alert.setInformativeText_(
        "This deletes the debug log, saved agent events, and status history, and clears the "
        "History chart. SidePulse may not be able to reopen terminals for current Junie "
        "sessions until their next event.\n\nYour agents’ own chats aren’t affected. "
        "This can’t be undone."
    )
    delete = alert.addButtonWithTitle_("Delete Logs")
    if hasattr(delete, "setHasDestructiveAction_"):
        delete.setHasDestructiveAction_(True)
    cancel = alert.addButtonWithTitle_("Cancel")
    cancel.setKeyEquivalent_("\x1b")
    return alert.runModal() == NSAlertFirstButtonReturn


def choose_debug_export_path(format_name: str) -> Path | None:
    extension = "csv" if format_name == "csv" else "html"
    panel = NSSavePanel.savePanel()
    panel.setTitle_("Export SidePulse Debug Log")
    panel.setNameFieldStringValue_(f"sidepulse-agent-debug.{extension}")
    if hasattr(panel, "setAllowedFileTypes_"):
        panel.setAllowedFileTypes_([extension])
    if panel.runModal() != 1:
        return None
    url = panel.URL()
    if url is None:
        return None
    return Path(str(url.path()))


def choose_animation_profile_export_path(profile_name: str) -> Path | None:
    safe_name = "-".join(str(profile_name).strip().lower().split()) or "current"
    safe_name = "".join(
        char for char in safe_name if char.isalnum() or char in {"-", "_"}
    )
    panel = NSSavePanel.savePanel()
    panel.setTitle_("Export SidePulse Animation Profile")
    panel.setNameFieldStringValue_(f"sidepulse-{safe_name}-profile.json")
    if hasattr(panel, "setAllowedFileTypes_"):
        panel.setAllowedFileTypes_(["json"])
    if panel.runModal() != 1:
        return None
    url = panel.URL()
    if url is None:
        return None
    return Path(str(url.path()))


def choose_animation_profile_import_path() -> Path | None:
    panel = NSOpenPanel.openPanel()
    panel.setTitle_("Import SidePulse Animation Profile")
    panel.setCanChooseFiles_(True)
    panel.setCanChooseDirectories_(False)
    panel.setAllowsMultipleSelection_(False)
    if hasattr(panel, "setAllowedFileTypes_"):
        panel.setAllowedFileTypes_(["json"])
    if panel.runModal() != 1:
        return None
    url = panel.URL()
    if url is None:
        return None
    return Path(str(url.path()))


def choose_terminal_app() -> Path | None:
    panel = NSOpenPanel.openPanel()
    panel.setTitle_("Choose Terminal App")
    panel.setCanChooseFiles_(True)
    panel.setCanChooseDirectories_(False)
    panel.setAllowsMultipleSelection_(False)
    if hasattr(panel, "setAllowedFileTypes_"):
        panel.setAllowedFileTypes_(["app"])
    if panel.runModal() != 1:
        return None
    url = panel.URL()
    if url is None:
        return None
    return Path(str(url.path()))


def log_retention_text() -> str:
    days = read_log_retention_days() or DEFAULT_LOG_RETENTION_DAYS
    return f"Logs are kept for up to {days:g} days."


def debug_log_status_text() -> str:
    path = default_status_audit_log_path()
    try:
        size = path.stat().st_size
    except OSError:
        return f"Log: {path} (empty)"
    return f"Log: {path} ({format_byte_count(size)})"


def format_byte_count(size: int) -> str:
    units = ("B", "KB", "MB", "GB")
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024


class StatusHistoryChartView(NSView):
    def initWithFrame_(self, frame):
        self = objc.super(StatusHistoryChartView, self).initWithFrame_(frame)
        if self is None:
            return None
        self.records = ()
        self.timeframe_seconds = DEFAULT_HISTORY_TIMEFRAME_SECONDS
        return self

    def setRecords_(self, records):
        self.records = tuple(records or ())
        self.setNeedsDisplay_(True)

    def setTimeframeSeconds_(self, seconds):
        if isinstance(seconds, (int, float)):
            self.timeframe_seconds = float(seconds)
        self.setNeedsDisplay_(True)

    def drawRect_(self, _dirty_rect):
        draw_status_history_chart(
            self.bounds(),
            getattr(self, "records", ()),
            getattr(self, "timeframe_seconds", DEFAULT_HISTORY_TIMEFRAME_SECONDS),
        )


def status_history_status_text(
    records: list[dict[str, object]],
    timeframe_seconds: float | None = None,
) -> str:
    timeframe = history_timeframe_label(timeframe_seconds)
    if not records:
        return f"History: {timeframe} - no samples"

    latest = records[-1]
    pieces = [
        timeframe,
        f"{len(records)} samples",
        f"latest {compact_history_time(latest.get('recorded_at'))}",
    ]
    battery = numeric_history_value(latest.get("battery_level"))
    if battery is not None:
        pieces.append(f"battery {battery:.0f}%")
    charger = numeric_history_value(latest.get("charger_power_watts"))
    if charger is not None:
        pieces.append(f"charger {charger:.0f}W")
    return "History: " + " - ".join(pieces)


def compact_history_time(value: object) -> str:
    parsed = parse_history_timestamp(value)
    if parsed is None:
        return "unknown"
    return datetime.fromtimestamp(parsed, timezone.utc).astimezone().strftime("%H:%M:%S")


def history_timeframe_label(seconds: float | None) -> str:
    if seconds is None:
        seconds = DEFAULT_HISTORY_TIMEFRAME_SECONDS
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        value = float(DEFAULT_HISTORY_TIMEFRAME_SECONDS)
    for choice, label in HISTORY_TIMEFRAME_LABELS.items():
        if abs(value - float(choice)) < 0.5:
            return label
    hours = max(1.0, value / 3600.0)
    return f"Last {hours:g}h"


def history_record_limit_for_timeframe(seconds: float | None) -> int:
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        value = float(DEFAULT_HISTORY_TIMEFRAME_SECONDS)
    estimate = value / STATUS_HISTORY_SAMPLE_SECONDS
    return max(
        STATUS_BAR_HISTORY_CHART_RECORD_LIMIT,
        int(estimate * STATUS_BAR_HISTORY_CHART_RECORD_LIMIT_MULTIPLIER)
        + STATUS_BAR_HISTORY_CHART_RECORD_LIMIT_PADDING,
    )


def filter_status_history_records(
    records: list[dict[str, object]],
    timeframe_seconds: float | None,
) -> list[dict[str, object]]:
    if not records:
        return []
    try:
        window = float(timeframe_seconds)
    except (TypeError, ValueError):
        window = float(DEFAULT_HISTORY_TIMEFRAME_SECONDS)
    if window <= 0:
        return list(records)

    dated: list[tuple[float, dict[str, object]]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        timestamp = parse_history_timestamp(record.get("recorded_at"))
        if timestamp is None:
            continue
        dated.append((timestamp, record))
    if not dated:
        return []

    end = max(timestamp for timestamp, _record in dated)
    start = end - window
    return [record for timestamp, record in dated if timestamp >= start]


def draw_status_history_chart(bounds, records, timeframe_seconds: float | None = None) -> None:
    x, y, width, height = rect_parts(bounds)
    fill_rounded_rect(x, y, width, height, 8, chart_color("#FBFBFD"))

    points = history_points(records)
    if not points:
        draw_chart_text("No history yet", x + 18, y + height / 2 - 8, width - 36, 16)
        return

    end = max(points[-1][0], points[0][0] + 1.0)
    try:
        window = float(timeframe_seconds)
    except (TypeError, ValueError):
        window = float(DEFAULT_HISTORY_TIMEFRAME_SECONDS)
    if window > 0:
        start = end - max(60.0, window)
    else:
        start = points[0][0]
        if end - start < 60.0:
            end = start + 60.0

    label_width = 96.0
    value_width = 58.0
    chart_x = x + label_width
    chart_width = max(20.0, width - label_width - value_width - 18.0)
    top_padding = 16.0
    legend_height = 54.0
    bottom_padding = legend_height + 14.0
    rows = (
        ("Agent", "agent"),
        ("Battery", "battery"),
        ("Charger", "charger"),
        ("CPU °C", "cpu_temperature_c"),
        ("Case °C", "case_temperature_c"),
        ("SidePulse", "sidepulse"),
        ("macOS Sleep", "mac_sleep"),
        ("Lid", "lid"),
    )
    row_height = (height - top_padding - bottom_padding) / len(rows)
    for index, (label, kind) in enumerate(rows):
        row_y = y + height - top_padding - (index + 1) * row_height
        if index % 2 == 1:
            fill_rect(
                chart_x,
                row_y + 2.0,
                chart_width,
                max(1.0, row_height - 4.0),
                chart_color("#FFFFFF", 0.42),
            )
        fill_rect(
            chart_x,
            row_y + row_height / 2 - 0.5,
            chart_width,
            1.0,
            chart_color("#E6E6E8"),
        )
        draw_chart_text(label, x + 12, row_y + row_height / 2 - 7, label_width - 18, 14)
        if kind == "agent":
            draw_history_segments(
                points,
                start,
                end,
                chart_x,
                chart_width,
                row_y + row_height * 0.33,
                row_height * 0.34,
                history_status_color,
            )
        elif kind == "battery":
            draw_history_line(
                points,
                "battery_level",
                100.0,
                start,
                end,
                chart_x,
                chart_width,
                row_y + row_height * 0.16,
                row_height * 0.68,
                chart_color("#1F7AFF", 0.95),
                chart_color("#1F7AFF", 0.09),
            )
            draw_current_history_value(
                points,
                "battery_level",
                "%",
                chart_x + chart_width + 8.0,
                row_y + row_height / 2 - 7,
                value_width - 8.0,
            )
        elif kind == "charger":
            charger_max = nice_history_max(
                numeric_history_value(record.get("charger_power_watts")) or 0.0
                for _timestamp, record in points
            )
            draw_history_line(
                points,
                "charger_power_watts",
                charger_max,
                start,
                end,
                chart_x,
                chart_width,
                row_y + row_height * 0.16,
                row_height * 0.68,
                chart_color("#1FA463", 0.95),
                chart_color("#1FA463", 0.08),
            )
            draw_current_history_value(
                points,
                "charger_power_watts",
                "W",
                chart_x + chart_width + 8.0,
                row_y + row_height / 2 - 7,
                value_width - 8.0,
            )
        elif kind in {"cpu_temperature_c", "case_temperature_c"}:
            color = chart_color("#E87522" if kind == "cpu_temperature_c" else "#B54CAB", 0.95)
            draw_history_line(points, kind, 120.0, start, end, chart_x, chart_width,
                row_y + row_height * 0.16, row_height * 0.68, color, NSColor.clearColor())
            draw_current_history_value(points, kind, "°", chart_x + chart_width + 8.0,
                row_y + row_height / 2 - 7, value_width - 8.0)
        elif kind == "sidepulse":
            draw_history_segments(
                points,
                start,
                end,
                chart_x,
                chart_width,
                row_y + row_height * 0.33,
                row_height * 0.34,
                sidepulse_awake_color,
            )
        elif kind == "mac_sleep":
            draw_history_segments(
                points,
                start,
                end,
                chart_x,
                chart_width,
                row_y + row_height * 0.33,
                row_height * 0.34,
                mac_sleep_color,
            )
        else:
            draw_history_segments(
                points,
                start,
                end,
                chart_x,
                chart_width,
                row_y + row_height * 0.33,
                row_height * 0.34,
                lid_color,
            )

    draw_history_legend(chart_x, y + 8.0, chart_width + value_width, legend_height)


def draw_history_line(
    points,
    key: str,
    max_value: float,
    start: float,
    end: float,
    x: float,
    width: float,
    y: float,
    height: float,
    line_color,
    fill_color,
) -> None:
    if max_value <= 0:
        return
    draw_metric_grid(x, width, y, height)
    baseline = y + 1.0
    segments = history_line_segments(points, key, max_value, start, end, x, width, y, height)
    for segment in segments:
        if len(segment) == 1:
            point_x, point_y = segment[0]
            fill_rect(point_x - 0.5, point_y - 0.5, 1.0, 1.0, line_color)
            continue
        area_path = NSBezierPath.bezierPath()
        area_path.moveToPoint_((segment[0][0], baseline))
        for point_x, point_y in segment:
            area_path.lineToPoint_((point_x, point_y))
        area_path.lineToPoint_((segment[-1][0], baseline))
        area_path.closePath()
        fill_color.set()
        area_path.fill()

        line_path = NSBezierPath.bezierPath()
        line_path.moveToPoint_(segment[0])
        for point in segment[1:]:
            line_path.lineToPoint_(point)
        line_path.setLineWidth_(1.8)
        line_color.set()
        line_path.stroke()


def draw_metric_grid(x: float, width: float, y: float, height: float) -> None:
    for ratio, alpha in ((0.0, 0.65), (0.5, 0.42), (1.0, 0.65)):
        fill_rect(
            x,
            y + height * ratio,
            width,
            1.0,
            chart_color("#D9DADD", alpha),
        )


def history_line_segments(
    points,
    key: str,
    max_value: float,
    start: float,
    end: float,
    x: float,
    width: float,
    y: float,
    height: float,
) -> list[list[tuple[float, float]]]:
    segments: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] = []
    if max_value <= 0:
        return segments
    for timestamp, record in points:
        value = numeric_history_value(record.get(key))
        if value is None:
            if current:
                segments.append(current)
                current = []
            continue
        clamped = max(0.0, min(max_value, value))
        point_x = x_for_history_time(timestamp, start, end, x, width)
        point_y = y + height * (clamped / max_value)
        current.append((point_x, point_y))
    if current:
        segments.append(current)
    return segments


def draw_current_history_value(
    points,
    key: str,
    suffix: str,
    x: float,
    y: float,
    width: float,
) -> None:
    if key in {'cpu_temperature_c', 'case_temperature_c'}:
        value = numeric_history_value(points[-1][1].get(key)) if points else None
    else:
        value = latest_numeric_history_value(points, key)
    if value is None:
        text = "-"
    elif suffix == "%":
        text = f"{value:.0f}%"
    elif suffix == "W":
        text = f"{value:.0f}W"
    elif suffix == "°":
        text = f"{value:.1f}°"
    else:
        text = f"{value:g}{suffix}"
    draw_chart_text(text, x, y, width, 14)


def latest_numeric_history_value(points, key: str) -> float | None:
    for _timestamp, record in reversed(points):
        value = numeric_history_value(record.get(key))
        if value is not None:
            return value
    return None


def nice_history_max(values) -> float:
    peak = max((float(value) for value in values), default=0.0)
    if peak <= 30.0:
        return 30.0
    for ceiling in (45.0, 60.0, 75.0, 90.0, 100.0, 140.0, 180.0, 240.0):
        if peak <= ceiling:
            return ceiling
    return ((int(peak) // 50) + 1) * 50.0


def draw_history_segments(
    points,
    start: float,
    end: float,
    x: float,
    width: float,
    y: float,
    height: float,
    color_fn,
) -> None:
    for index, (timestamp, record) in enumerate(points):
        next_timestamp = points[index + 1][0] if index + 1 < len(points) else end
        left = x_for_history_time(timestamp, start, end, x, width)
        right = x_for_history_time(next_timestamp, start, end, x, width)
        fill_rect(left, y, max(1.0, right - left), height, color_fn(record))


def history_points(records) -> list[tuple[float, dict[str, object]]]:
    points: list[tuple[float, dict[str, object]]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        timestamp = parse_history_timestamp(record.get("recorded_at"))
        if timestamp is None:
            continue
        points.append((timestamp, record))
    points.sort(key=lambda item: item[0])
    return points


def parse_history_timestamp(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def numeric_history_value(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def x_for_history_time(
    timestamp: float,
    start: float,
    end: float,
    x: float,
    width: float,
) -> float:
    return x + width * ((timestamp - start) / max(1.0, end - start))


def history_status_color(record: dict[str, object]):
    status = " ".join(
        str(record.get(key, "")).lower()
        for key in ("display_status", "agent_status")
    )
    if "ask" in status or "waiting" in status or "blocked" in status:
        return chart_color("#FF8A00", 0.9)
    if "work" in status or "tool" in status or "progress" in status:
        return chart_color("#00AEEF", 0.9)
    if "done" in status or "complete" in status:
        return chart_color("#22B14C", 0.9)
    return chart_color("#A8A8A8", 0.72)


def sidepulse_awake_color(record: dict[str, object]):
    if record.get("sleep_prevention_battery_safeguard_active") is True:
        return chart_color("#FF4A00", 0.9)
    if (
        record.get("sidepulse_keep_awake_active") is True
        or record.get("sidepulse_closed_lid_awake_active") is True
    ):
        return chart_color("#7B61FF", 0.86)
    if (
        record.get("sidepulse_keep_awake_requested") is True
        or record.get("sidepulse_closed_lid_awake_requested") is True
    ):
        return chart_color("#B7A7FF", 0.86)
    return chart_color("#C9CDD3", 0.72)


def mac_sleep_color(record: dict[str, object]):
    status = str(record.get("mac_sleep_status", "")).lower()
    if record.get("mac_sleep_prevented") is True or status == "prevented":
        return chart_color("#FFB000", 0.88)
    if record.get("mac_sleep_prevented") is False or status == "allowed":
        return chart_color("#36B37E", 0.78)
    return chart_color("#C9CDD3", 0.72)


def lid_color(record: dict[str, object]):
    if record.get("lid_closed") is True or record.get("lid_status") == "closed":
        return chart_color("#FF6B00", 0.88)
    if record.get("lid_closed") is False or record.get("lid_status") == "open":
        return chart_color("#4AA3FF", 0.72)
    return chart_color("#C9CDD3", 0.72)


def history_legend_rows() -> tuple[tuple[object, ...], ...]:
    return (
        (
            "Agent",
            ("#FF8A00", "Ask"),
            ("#00AEEF", "Working"),
            ("#22B14C", "Done"),
            ("#A8A8A8", "Idle"),
            ("#1F7AFF", "Battery"),
            ("#1FA463", "Charger"),
        ),
        (
            "SidePulse",
            ("#7B61FF", "Awake"),
            ("#B7A7FF", "Requested"),
            ("#FF4A00", "Safeguard"),
            ("#C9CDD3", "Off"),
        ),
        (
            "macOS",
            ("#FFB000", "Prevented"),
            ("#36B37E", "Allowed"),
            ("#FF6B00", "Lid closed"),
            ("#4AA3FF", "Lid open"),
        ),
    )


def draw_history_legend(x: float, y: float, width: float, height: float) -> None:
    rows = history_legend_rows()
    row_height = height / max(1, len(rows))
    for row_index, row in enumerate(rows):
        cursor = x
        row_y = y + height - (row_index + 1) * row_height + 2.0
        heading = str(row[0])
        draw_chart_text(heading, cursor, row_y, 58.0, 14.0)
        cursor += 62.0
        for item in row[1:]:
            if not isinstance(item, tuple) or len(item) != 2:
                continue
            color, label = item
            label_text = str(label)
            fill_rounded_rect(
                cursor,
                row_y + 3.0,
                10.0,
                8.0,
                2.0,
                chart_color(str(color), 0.92),
            )
            draw_chart_text(label_text, cursor + 14.0, row_y, 92.0, 14.0)
            cursor += min(108.0, max(44.0, 18.0 + len(label_text) * 6.5))
            if cursor > x + width - 48.0:
                break


def fill_rounded_rect(
    x: float,
    y: float,
    width: float,
    height: float,
    radius: float,
    color,
) -> None:
    color.set()
    path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        ((x, y), (width, height)),
        radius,
        radius,
    )
    path.fill()


def fill_rect(x: float, y: float, width: float, height: float, color) -> None:
    color.set()
    path = NSBezierPath.bezierPathWithRect_(((x, y), (width, height)))
    path.fill()


def draw_chart_text(text: str, x: float, y: float, width: float, height: float) -> None:
    attrs = {
        NSFontAttributeName: NSFont.systemFontOfSize_(11.0),
        NSForegroundColorAttributeName: chart_color("#676767"),
    }
    NSString.stringWithString_(str(text)).drawInRect_withAttributes_(
        ((x, y), (width, height)),
        attrs,
    )


def chart_color(hex_color: str, alpha: float = 1.0):
    text = hex_color.strip().lstrip("#")
    if len(text) != 6:
        return NSColor.colorWithCalibratedWhite_alpha_(0.5, alpha)
    red = int(text[0:2], 16) / 255.0
    green = int(text[2:4], 16) / 255.0
    blue = int(text[4:6], 16) / 255.0
    return NSColor.colorWithCalibratedRed_green_blue_alpha_(red, green, blue, alpha)


def rect_parts(rect) -> tuple[float, float, float, float]:
    return (
        float(rect.origin.x),
        float(rect.origin.y),
        float(rect.size.width),
        float(rect.size.height),
    )


def build_settings_window(target: StatusBarController) -> NSWindow:
    width = SETTINGS_WINDOW_WIDTH
    height = SETTINGS_AGENTS_WINDOW_HEIGHT
    style = (
        NSWindowStyleMaskTitled
        | NSWindowStyleMaskClosable
        | NSWindowStyleMaskMiniaturizable
    )
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((0, 0), (width, height)),
        style,
        NSBackingStoreBuffered,
        False,
    )
    window.setTitle_("SidePulse Settings")
    window.setDelegate_(target)
    window.setReleasedWhenClosed_(False)
    window.center()
    content = window.contentView()

    tab_width = width - 40
    tab_height = height - SETTINGS_TAB_Y - SETTINGS_TAB_TOP_MARGIN
    tab_view = NSTabView.alloc().initWithFrame_(
        ((20, SETTINGS_TAB_Y), (tab_width, tab_height))
    )
    tab_view.setDelegate_(target)
    agents_tab = add_settings_tab(tab_view, "agents", "Agents", tab_width, tab_height)
    animations_tab = add_settings_tab(
        tab_view,
        "animations",
        "Animations",
        tab_width,
        tab_height,
    )
    dark_hours_tab = add_settings_tab(tab_view, "dark_hours", "Dark Hours", tab_width, tab_height)
    behavior_tab = add_settings_tab(
        tab_view,
        "behavior",
        "Advanced",
        tab_width,
        tab_height,
    )
    history_tab = add_settings_tab(
        tab_view,
        "history",
        "History",
        tab_width,
        tab_height,
    )
    diagnostics_tab = add_settings_tab(
        tab_view,
        "diagnostics",
        "Diagnostics",
        tab_width,
        tab_height,
    )
    content.addSubview_(tab_view)

    agent_animations_tab = animations_tab

    # The Agents tab sits on one grid: a label column, a value column and two
    # equal action columns that end as far from the right edge as the labels
    # start from the left. Rows step down from the top by fixed amounts.
    section_x = 24
    label_x = 32
    value_x = 130
    gutter = 8
    action_width = 100
    secondary_action_x = tab_width - label_x - action_width
    primary_action_x = secondary_action_x - gutter - action_width
    label_width = value_x - label_x - gutter
    value_width = primary_action_x - value_x - gutter
    actions_width = 2 * action_width + gutter
    # Rounded buttons draw inside their frame. Text and pop-ups in the action
    # columns are inset to line up with the visible button edges.
    button_inset = 5
    popup_inset = 4
    row_pitch = 26
    popup_pitch = 28
    heading_to_row = 32
    row_to_separator = 14
    separator_to_heading = 36

    y = tab_height - 34 - 38
    add_label(agents_tab, "Agent Integrations", section_x, y, 240, 24)
    y -= heading_to_row

    def add_hook_row(
        title: str,
        install_selector: str,
        uninstall_selector: str | None,
        *,
        install_title: str = "Install",
        uninstall_title: str = "Uninstall",
        status_text: str = "",
    ):
        nonlocal y
        add_label(agents_tab, title, label_x, y, label_width, 22)
        status = add_label(agents_tab, status_text, value_x, y, value_width, 22)
        add_button(
            agents_tab, install_title, primary_action_x, y - 4, action_width, 28,
            target, install_selector,
        )
        if uninstall_selector is not None:
            add_button(
                agents_tab, uninstall_title, secondary_action_x, y - 4, action_width, 28,
                target, uninstall_selector,
            )
        y -= row_pitch
        return status

    codex_status = add_hook_row("Codex", "installCodexHooks:", "uninstallCodexHooks:")
    claude_status = add_hook_row("Claude", "installClaudeHooks:", "uninstallClaudeHooks:")
    # Cloud sessions can't use this Mac's hooks; the button explains the setup.
    add_hook_row(
        "Claude Cloud", "setUpClaudeCloud:", None,
        install_title="Set Up…", status_text="Sessions that run in Claude’s cloud",
    )
    grok_status = add_hook_row("Grok", "installGrokHooks:", "uninstallGrokHooks:")
    cursor_status = add_hook_row("Cursor", "installCursorHooks:", "uninstallCursorHooks:")
    junie_status = add_hook_row("Junie", "installJunieHooks:", "uninstallJunieHooks:")
    opencode_status = add_hook_row(
        "OpenCode", "installOpenCodePlugin:", "uninstallOpenCodePlugin:"
    )
    herdr_status = add_hook_row("Herdr", "installHerdrPlugin:", "uninstallHerdrPlugin:")
    t3code_status = add_hook_row(
        "T3 Code", "installT3CodeMonitoring:", "uninstallT3CodeMonitoring:",
        install_title="Enable", uninstall_title="Disable",
    )
    antigravity_status = add_hook_row(
        "Antigravity", "installAntigravityHooks:", "uninstallAntigravityHooks:"
    )
    chatgpt_cloud_status = add_hook_row(
        "ChatGPT", "enableChatGptCloudMonitoring:", "disableChatGptCloudMonitoring:",
        install_title="Enable", uninstall_title="Disable",
    )

    y += row_pitch - row_to_separator
    add_separator(agents_tab, section_x, y, tab_width - 2 * section_x)
    y -= separator_to_heading
    add_label(agents_tab, "Session Opening", section_x, y, 240, 24)
    add_label(
        agents_tab, "Terminal App", primary_action_x + button_inset, y,
        actions_width - button_inset, 24,
    )
    y -= heading_to_row

    openers = {}
    opener_rows = []
    for provider, title in (
        ("codex", "Codex"), ("claude", "Claude"), ("grok", "Grok"),
        ("junie", "Junie"), ("t3code", "T3 Code"),
    ):
        add_label(agents_tab, title, label_x, y, label_width, 22)
        openers[provider] = add_provider_opener_popup(
            agents_tab, provider, value_x, y - 2, target, width=value_width
        )
        opener_rows.append(y)
        y -= popup_pitch
    codex_opener = openers["codex"]
    claude_opener = openers["claude"]
    grok_opener = openers["grok"]
    junie_opener = openers["junie"]
    t3code_opener = openers["t3code"]

    # The terminal controls share the opener rows: the picker on the first, the
    # installed list across the next two, and Choose… on the fourth.
    terminal_popup = add_terminal_popup(
        agents_tab, primary_action_x + popup_inset, opener_rows[0] - 2, target,
        width=actions_width - 2 * popup_inset,
    )
    custom_terminal_path = add_label(
        agents_tab, "", primary_action_x + button_inset, opener_rows[2],
        actions_width - 2 * button_inset, popup_pitch + 22,
    )
    add_button(
        agents_tab, "Choose…", secondary_action_x, opener_rows[3] - 4, action_width, 28,
        target, "chooseSessionTerminal:",
    )

    y += popup_pitch - row_to_separator
    add_separator(agents_tab, section_x, y, tab_width - 2 * section_x)
    y -= separator_to_heading
    add_label(agents_tab, "Transcript Monitoring", section_x, y, 240, 24)
    y -= heading_to_row - 2
    codex_transcripts = add_checkbox(
        agents_tab, "CLI fallback: Codex transcripts", label_x, y,
        tab_width // 2 - label_x - gutter, 24, target, "toggleCodexTranscripts:",
    )
    claude_transcripts = add_checkbox(
        agents_tab, "CLI fallback: Claude transcripts", tab_width // 2, y,
        tab_width // 2 - label_x, 24, target, "toggleClaudeTranscripts:",
    )

    add_label(agent_animations_tab, "Profile", 32, 360, 56, 24)
    animation_profile = add_agent_animation_profile_popup(
        agent_animations_tab,
        88,
        360,
        target,
    )
    add_button(
        agent_animations_tab,
        "Save Profile…",
        288,
        359,
        112,
        28,
        target,
        "showAgentAnimationProfileEditor:",
    )
    delete_animation_profile = add_button(
        agent_animations_tab,
        "Delete",
        408,
        359,
        82,
        28,
        target,
        "deleteAgentAnimationProfile:",
    )
    selected_profile_id = getattr(
        target,
        "selected_agent_animation_profile_id",
        AGENT_ANIMATION_PROFILE_CUSTOM,
    )
    target_settings = getattr(target, "settings", AgentMonitorSettings())
    delete_animation_profile.setEnabled_(
        selected_profile_id in target_settings.agent_animation_profiles
        and selected_profile_id not in AGENT_ANIMATION_BUILT_IN_PROFILE_IDS
    )
    add_button(
        agent_animations_tab,
        "Export JSON",
        32,
        321,
        110,
        28,
        target,
        "exportAgentAnimationProfile:",
    )
    add_button(
        agent_animations_tab,
        "Import JSON",
        150,
        321,
        110,
        28,
        target,
        "importAgentAnimationProfile:",
    )
    add_button(
        agent_animations_tab,
        "Add Custom…",
        492,
        321,
        138,
        28,
        target,
        "addCustomAgentAnimation:",
    )
    add_label(agent_animations_tab, "State", 24, 287, 178, 24)
    add_label(agent_animations_tab, "Animation", 210, 287, 190, 24)
    add_label(agent_animations_tab, "Live Preview", 410, 287, 90, 24)
    add_label(agent_animations_tab, "Actions", 510, 287, 126, 24)
    animation_popups = {}
    animation_previews = {}
    for index, mode_value in enumerate(ANIMATION_UI_STATES):
        row_y = 253 - index * 28
        add_label(
            agent_animations_tab,
            ANIMATION_STATE_LABELS[mode_value],
            24,
            row_y + 2,
            178,
            22,
        )
        animation_popups[mode_value] = add_agent_animation_popup(
            agent_animations_tab,
            mode_value,
            210,
            row_y,
            target,
        )
        preview = VirtualLedView.alloc().initWithFrame_(
            ((410, row_y - 1), (90, 28))
        )
        preview.setCompactPreview_(True)
        agent_animations_tab.addSubview_(preview)
        animation_previews[mode_value] = preview
        show_button = add_button(
            agent_animations_tab,
            "Show",
            510,
            row_y - 1,
            58,
            28,
            target,
            "showAgentAnimationOnDevice:",
        )
        show_button.setRepresentedObject_(mode_value)
        edit_button = add_button(
            agent_animations_tab,
            "Edit",
            574,
            row_y - 1,
            62,
            28,
            target,
            "editAgentAnimation:",
        )
        edit_button.setRepresentedObject_(mode_value)

    add_label(behavior_tab, "Agent List", 24, 398, 240, 24)
    add_label(behavior_tab, "Remove sessions after", 32, 356, 162, 22)
    session_timeout = add_editable_field(behavior_tab, "", 200, 354, 58, 24)
    add_label(behavior_tab, "minutes without an update", 268, 356, 220, 22)
    add_label(behavior_tab, "Applies to finished sessions and built-in agents that stop reporting.",
              32, 323, 530, 22)
    hide_sessions_on_exit = add_checkbox(
        behavior_tab, "Hide sessions when the agent exits", 32, 290, 340, 24,
        target, "setHideSessionsOnExit:",
    )
    add_separator(behavior_tab, 24, 272, tab_width - 48)
    add_label(behavior_tab, "Sleep Prevention", 24, 238, 240, 24)
    add_label(behavior_tab, "Let Mac sleep on battery below", 32, 196, 210, 22)
    min_battery_percent = add_editable_field(behavior_tab, "", 260, 194, 58, 24)
    add_label(behavior_tab, "%", 328, 196, 24, 22)
    for field in (session_timeout, min_battery_percent):
        field.setTarget_(target)
        field.setAction_("saveAgentListTiming:")
        field.cell().setSendsActionOnEndEditing_(True)
    add_separator(behavior_tab, 24, 140, tab_width - 48)
    battery_power_preview = add_checkbox(
        behavior_tab,
        "Show battery for 7s on plug/unplug",
        32,
        106,
        320,
        24,
        target,
        "setBatteryPowerPreviewFromCheckbox:",
    )
    add_separator(behavior_tab, 24, 96, tab_width - 48)
    show_menu_bar_icon = add_checkbox(
        behavior_tab, "Show menu bar icon", 32, 60, 280, 24,
        target, "setMenuBarIconFromCheckbox:",
    )
    add_button(
        behavior_tab, "Open Setup…", 474, 58, 126, 28,
        target, "openSetup:",
    )
    settings_hint = add_label(
        behavior_tab, "Reopen settings anytime: run sidepulse settings in Terminal.",
        32, 28, 588, 22,
    )
    hint_text = str(settings_hint.stringValue())
    hint = NSMutableAttributedString.alloc().initWithString_attributes_(
        hint_text,
        {
            NSFontAttributeName: settings_hint.font(),
            NSForegroundColorAttributeName: NSColor.labelColor(),
        },
    )
    hint.addAttribute_value_range_(
        NSFontAttributeName,
        NSFont.monospacedSystemFontOfSize_weight_(
            settings_hint.font().pointSize(), NSFontWeightBold,
        ),
        (hint_text.index("sidepulse settings"), len("sidepulse settings")),
    )
    settings_hint.setAttributedStringValue_(hint)
    settings_hint.setSelectable_(True)

    add_label(history_tab, "Status History", 24, 398, 240, 24)
    add_label(history_tab, "Timeframe", 430, 398, 76, 22)
    history_timeframe = add_history_timeframe_popup(history_tab, 508, 394, target)
    history_status = add_label(history_tab, "", 32, 360, 588, 22)
    history_chart = StatusHistoryChartView.alloc().initWithFrame_(((24, 86), (612, 250)))
    history_tab.addSubview_(history_chart)
    add_button(history_tab, "Refresh", 32, 42, 90, 28, target, "refreshHistoryChart:")
    add_label(
        history_tab,
        "CPU: die/package °C · Case: palm-rest skin °C · Missing sensors stay blank.",
        134,
        46,
        480,
        22,
    )

    add_label(diagnostics_tab, "Debug Log", 24, 398, 240, 24)
    add_button(diagnostics_tab, "Delete Logs…", 282, 318, 120, 28, target, "deleteLogs:")
    log_retention = add_label(diagnostics_tab, "", 414, 318, 206, 22)
    debug_log_status = add_label(diagnostics_tab, "", 32, 360, 588, 22)
    add_button(diagnostics_tab, "Export CSV", 32, 318, 110, 28, target, "exportDebugCsv:")
    add_button(diagnostics_tab, "Export HTML", 152, 318, 120, 28, target, "exportDebugHtml:")
    add_separator(diagnostics_tab, 24, 280, tab_width - 48)
    add_label(diagnostics_tab, "Settings File", 24, 246, 240, 24)
    settings_path = add_label(diagnostics_tab, "", 32, 208, 588, 22)
    add_separator(diagnostics_tab, 24, 190, tab_width - 48)
    add_label(diagnostics_tab, "T3 Code", 24, 156, 240, 24)
    t3code_diagnostics_status = add_label(diagnostics_tab, "", 32, 124, 588, 22)
    t3code_log_directory = add_label(diagnostics_tab, "", 32, 96, 588, 22)
    t3code_links = add_label(diagnostics_tab, "", 32, 68, 588, 22)

    message = add_label(content, "", 24, 12, width - 48, 22)

    target.settings_fields = {
        "tabs": tab_view,
        "dark_hours": build_dark_hours_controls(dark_hours_tab, target, target_settings.dark_hours),
        "codex_hook_status": codex_status,
        "claude_hook_status": claude_status,
        "grok_hook_status": grok_status,
        "cursor_hook_status": cursor_status,
        "antigravity_hook_status": antigravity_status,
        "junie_hook_status": junie_status,
        "opencode_hook_status": opencode_status,
        "herdr_hook_status": herdr_status,
        "t3code_status": t3code_status,
        "chatgpt_cloud_status": chatgpt_cloud_status,
        "t3code_diagnostics_status": t3code_diagnostics_status,
        "t3code_log_directory": t3code_log_directory,
        "t3code_links": t3code_links,
        "debug_log_status": debug_log_status,
        "log_retention": log_retention,
        "codex_session_opener": codex_opener,
        "claude_session_opener": claude_opener,
        "grok_session_opener": grok_opener,
        "junie_session_opener": junie_opener,
        "t3code_session_opener": t3code_opener,
        "session_terminal": terminal_popup,
        "custom_terminal_path": custom_terminal_path,
        "session_timeout_minutes": session_timeout,
        "sleep_prevention_min_battery_percent": min_battery_percent,
        "status_history_timeframe": history_timeframe,
        "status_history_status": history_status,
        "status_history_chart": history_chart,
        "agent_animation_profile": animation_profile,
        "message": message,
        "settings_path": settings_path,
        **{
            f"agent_animation_{mode}": popup
            for mode, popup in animation_popups.items()
        },
        **{
            f"agent_animation_preview_{mode}": preview
            for mode, preview in animation_previews.items()
        },
    }
    target.settings_buttons = {
        "show_menu_bar_icon": show_menu_bar_icon,
        "hide_sessions_on_exit": hide_sessions_on_exit,
        "codex_transcripts": codex_transcripts,
        "claude_transcripts": claude_transcripts,
        "battery_power_preview": battery_power_preview,
        "delete_agent_animation_profile": delete_animation_profile,
    }
    return window


def build_agent_animation_editor_window(target: StatusBarController) -> NSWindow:
    install_standard_edit_menu()
    width = 640
    height = 400
    style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((0, 0), (width, height)),
        style,
        NSBackingStoreBuffered,
        False,
    )
    window.setTitle_("Custom Agent Animation")
    window.setReleasedWhenClosed_(False)
    window.center()
    content = window.contentView()
    add_label(content, "Name", 20, 354, 70, 24)
    target.agent_animation_editor_name = add_editable_field(
        content,
        "",
        90,
        352,
        530,
        24,
    )
    add_label(
        content,
        "Enter a LEDS.LED program (maximum 512 bytes and 20 lines).",
        20,
        316,
        600,
        24,
    )
    add_label(content, "Live Preview", 20, 274, 90, 24)
    target.agent_animation_editor_preview = VirtualLedView.alloc().initWithFrame_(
        ((116, 272), (220, 28))
    )
    target.agent_animation_editor_preview.setCompactPreview_(True)
    content.addSubview_(target.agent_animation_editor_preview)
    target.agent_animation_editor_preview_status = add_label(
        content,
        "Updates as you type",
        350,
        274,
        270,
        24,
    )
    target.agent_animation_editor_preview_status.setTextColor_(
        NSColor.secondaryLabelColor()
    )
    target.agent_animation_editor_program = add_text_view(
        content,
        "",
        20,
        70,
        600,
        190,
    )
    target.agent_animation_editor_program.setDelegate_(target)
    add_button(
        content,
        "Show on Device",
        20,
        22,
        150,
        30,
        target,
        "showAgentAnimationEditorOnDevice:",
    )
    add_button(
        content,
        "Cancel",
        420,
        22,
        90,
        30,
        target,
        "cancelAgentAnimationCustom:",
    )
    add_button(
        content,
        "Save",
        520,
        22,
        100,
        30,
        target,
        "saveAgentAnimationCustom:",
    )
    return window


STANDARD_EDIT_MENU_ITEMS = (
    ("Cut", "cut:", "x"),
    ("Copy", "copy:", "c"),
    ("Paste", "paste:", "v"),
    ("Select All", "selectAll:", "a"),
)


def install_standard_edit_menu(app=None) -> NSMenu | None:
    """Install first-responder text shortcuts for the accessory application."""
    application = app or NSApp
    if application is None:
        return None
    main_menu = application.mainMenu()
    if main_menu is None:
        main_menu = NSMenu.alloc().initWithTitle_("Main Menu")
        application.setMainMenu_(main_menu)

    for index in range(main_menu.numberOfItems()):
        existing = main_menu.itemAtIndex_(index).submenu()
        if existing is not None and str(existing.title()) == "Edit":
            return existing

    edit_menu = NSMenu.alloc().initWithTitle_("Edit")
    edit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "Edit",
        None,
        "",
    )
    edit_item.setSubmenu_(edit_menu)
    main_menu.addItem_(edit_item)
    for title, action, key in STANDARD_EDIT_MENU_ITEMS:
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            title,
            action,
            key,
        )
        edit_menu.addItem_(item)
    return edit_menu


def build_agent_animation_profile_editor_window(
    target: StatusBarController,
) -> NSWindow:
    width = 420
    height = 150
    style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((0, 0), (width, height)),
        style,
        NSBackingStoreBuffered,
        False,
    )
    window.setTitle_("Save Animation Profile")
    window.setReleasedWhenClosed_(False)
    window.center()
    content = window.contentView()
    add_label(content, "Profile Name", 20, 98, 100, 24)
    target.agent_animation_profile_editor_name = add_editable_field(
        content,
        "",
        122,
        96,
        278,
        24,
    )
    add_button(
        content,
        "Cancel",
        220,
        30,
        82,
        30,
        target,
        "cancelAgentAnimationProfile:",
    )
    add_button(
        content,
        "Save",
        312,
        30,
        88,
        30,
        target,
        "saveAgentAnimationProfile:",
    )
    return window


def build_dark_hours_controls(parent, target, schedule: DarkHours):
    def checkbox(title, x, y, width):
        return add_checkbox(parent, title, x, y, width, 24, target, "saveDarkHours:")

    controls = {"enabled": checkbox("Enable Dark Hours", 28, 396, 220)}
    add_label(parent, "Turn off agent and battery LEDs on SidePulse Pro and Dot. Times are local.", 32, 366, 580, 22)
    for key, label, x in (("start", "From", 32), ("end", "Until", 252)):
        add_label(parent, label, x, 315, 62, 24)
        picker = NSDatePicker.alloc().initWithFrame_(((x + 60, 312), (126, 28)))
        picker.setDatePickerStyle_(NSTextFieldAndStepperDatePickerStyle)
        picker.setDatePickerElements_(NSHourMinuteDatePickerElementFlag)
        # Use a fixed reference date and zone for editing wall-clock hours and minutes.
        picker.setTimeZone_(NSTimeZone.timeZoneForSecondsFromGMT_(0))
        picker.setTarget_(target)
        picker.setAction_("saveDarkHours:")
        picker.cell().setSendsActionOnEndEditing_(True)
        parent.addSubview_(picker)
        controls[key] = picker

    add_label(parent, "Start days", 32, 266, 140, 24)
    controls["weekdays"] = [
        checkbox(day, 32 + index * 78, 237, 74)
        for index, day in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"))
    ]
    add_label(parent, "Overnight schedules continue into the next day. Matching times span 24 hours.",
              32, 205, 570, 24)
    add_separator(parent, 24, 180, 580)
    add_label(parent, "Allow these alerts during Dark Hours", 32, 140, 360, 24)
    controls["allow_waiting"] = checkbox("Waiting for input", 32, 106, 200)
    controls["allow_error"] = checkbox("Blocked / Error", 32, 76, 200)
    refresh_dark_hours_controls(controls, schedule)
    return controls


def dark_hours_picker_minute(picker) -> int:
    return int(picker.dateValue().timeIntervalSince1970() // 60) % 1440


def refresh_dark_hours_controls(controls, schedule: DarkHours) -> None:
    for key in ("enabled", "allow_waiting", "allow_error"):
        set_checkbox_state(controls[key], getattr(schedule, key))
    for key, minute in (("start", schedule.start_minute), ("end", schedule.end_minute)):
        picker = controls[key]
        if dark_hours_picker_minute(picker) != minute:
            picker.setDateValue_(NSDate.dateWithTimeIntervalSince1970_(minute * 60))
    for index, button in enumerate(controls["weekdays"]):
        set_checkbox_state(button, index in schedule.weekdays)


def add_settings_tab(tab_view, identifier: str, title: str, width: int, height: int):
    item = NSTabViewItem.alloc().initWithIdentifier_(identifier)
    item.setLabel_(title)
    view = NSView.alloc().initWithFrame_(((0, 0), (width, height - 34)))
    item.setView_(view)
    tab_view.addTabViewItem_(item)
    return view


def add_label(parent, text: str, x: int, y: int, width: int, height: int):
    label = NSTextField.alloc().initWithFrame_(((x, y), (width, height)))
    label.setStringValue_(text)
    label.setBezeled_(False)
    label.setDrawsBackground_(False)
    label.setEditable_(False)
    label.setSelectable_(False)
    parent.addSubview_(label)
    return label


def add_button(
    parent,
    title: str,
    x: int,
    y: int,
    width: int,
    height: int,
    target: StatusBarController,
    selector: str,
):
    button = NSButton.alloc().initWithFrame_(((x, y), (width, height)))
    button.setTitle_(title)
    button.setBezelStyle_(NSBezelStyleRounded)
    button.setTarget_(target)
    button.setAction_(selector)
    parent.addSubview_(button)
    return button


def add_checkbox(
    parent,
    title: str,
    x: int,
    y: int,
    width: int,
    height: int,
    target: StatusBarController | None,
    selector: str,
):
    checkbox = NSButton.alloc().initWithFrame_(((x, y), (width, height)))
    checkbox.setButtonType_(NSButtonTypeSwitch)
    checkbox.setTitle_(title)
    if target is not None:
        checkbox.setTarget_(target)
    if selector:
        checkbox.setAction_(selector)
    parent.addSubview_(checkbox)
    return checkbox


def add_agent_animation_popup(parent, state: str, x: int, y: int, target):
    popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(
        ((x, y), (190, 26)), False
    )
    popup.setTarget_(target)
    popup.setAction_("setAgentAnimationStyle:")
    refresh_agent_animation_popup(
        popup,
        state,
        getattr(target, "settings", AgentMonitorSettings()),
        getattr(target, "settings", AgentMonitorSettings()).agent_animation_id(state),
    )
    parent.addSubview_(popup)
    return popup


def agent_animation_label(settings: AgentMonitorSettings, animation_id: str) -> str:
    built_in = {
        AGENT_ANIMATION_SLOW_OFF: "Slow Off",
        AGENT_ANIMATION_IMMEDIATE_OFF: "Immediate Off",
        AGENT_ANIMATION_IDLE_PULSE: "Idle Pulse",
        AGENT_ANIMATION_CYAN_ROLL: "Cyan Roll",
        AGENT_ANIMATION_CYAN_COMPLETE: "Cyan Complete",
        AGENT_ANIMATION_AMBER_PULSE: "Amber Pulse",
        AGENT_ANIMATION_SOLID_GREEN: "Solid Green",
        AGENT_ANIMATION_KITT: "KITT Scanner",
        AGENT_ANIMATION_KITT_RED: "KITT Scanner Red",
        AGENT_ANIMATION_EMBER_IDLE: "Ember Idle",
        AGENT_ANIMATION_EMBER_TIDE: "Ember Tide",
        AGENT_ANIMATION_EMBER_ATTENTION: "Ember Attention",
        AGENT_ANIMATION_EMBER_COMPLETE: "Ember Complete",
        AGENT_ANIMATION_EMBER_LID_OPEN: "Ember Lid Open",
        AGENT_ANIMATION_PURPLE_IDLE: "Purple Idle",
        AGENT_ANIMATION_PURPLE_TIDE: "Purple Tide",
        AGENT_ANIMATION_PURPLE_ATTENTION: "Purple Attention",
        AGENT_ANIMATION_PURPLE_COMPLETE: "Purple Complete",
        AGENT_ANIMATION_PURPLE_LID_OPEN: "Purple Lid Open",
        AGENT_ANIMATION_NEON_IDLE: "Neon Idle",
        AGENT_ANIMATION_NEON_ROLL: "Neon Roll",
        AGENT_ANIMATION_NEON_ATTENTION: "Neon Attention",
        AGENT_ANIMATION_NEON_COMPLETE: "Neon Complete",
        AGENT_ANIMATION_NEON_LID_OPEN: "Neon Lid Open",
        AGENT_ANIMATION_NIGHT_RIDER: "Night Rider",
        AGENT_ANIMATION_LID_OPEN: "Lid Open Sweep",
        AGENT_ANIMATION_LID_CLOSED: "Lid Closed Sweep",
    }.get(animation_id)
    if built_in is not None:
        return built_in
    custom = settings.custom_agent_animations.get(animation_id)
    return custom.name if custom is not None else "Default"


def refresh_agent_animation_popup(
    popup,
    state: str,
    settings: AgentMonitorSettings,
    selected_animation_id: str,
) -> None:
    popup.removeAllItems()
    for animation_id in settings.agent_animation_choices():
        label = agent_animation_label(settings, animation_id)
        popup.addItemWithTitle_(label)
        item = popup.lastItem()
        item.setRepresentedObject_(
            {"mode": state, "animation_id": animation_id}
        )
        menu_view = AgentAnimationMenuItemView.alloc().initWithFrame_(
            ((0, 0), (204, 32))
        )
        menu_view.configurePopup_mode_animation_label_program_(
            popup,
            state,
            animation_id,
            label,
            agent_animation_catalog_program(settings, state, animation_id),
        )
        item.setView_(menu_view)
    popup.menu().addItem_(NSMenuItem.separatorItem())
    popup.addItemWithTitle_("Add Custom…")
    popup.lastItem().setRepresentedObject_(
        {"mode": state, "animation_id": AGENT_ANIMATION_ADD_CUSTOM}
    )
    for index in range(popup.numberOfItems()):
        payload = popup.itemAtIndex_(index).representedObject()
        if (
            isinstance(payload, dict)
            and payload.get("animation_id") == selected_animation_id
        ):
            popup.selectItemAtIndex_(index)
            return
    popup.selectItemAtIndex_(0)


def agent_animation_catalog_program(
    settings: AgentMonitorSettings,
    state: str,
    animation_id: str,
) -> str:
    selected = settings.with_agent_animation(state, animation_id)
    animation = selected.agent_animation(state)
    mode = AgentMode(state) if state in AGENT_ANIMATION_MODES else AgentMode.IDLE_READY
    return program_for_agent_mode(
        mode,
        led_count=8,
        animation_style=animation.style,
        custom_program=animation.custom_program,
    )


def animation_state_program(
    settings: AgentMonitorSettings,
    state: str,
    *,
    led_count: int = 8,
) -> str:
    animation = settings.agent_animation(state)
    mode = AgentMode(state) if state in AGENT_ANIMATION_MODES else AgentMode.IDLE_READY
    return program_for_agent_mode(
        mode,
        led_count=led_count,
        animation_style=animation.style,
        custom_program=animation.custom_program,
    )


def add_agent_animation_profile_popup(parent, x: int, y: int, target):
    popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(
        ((x, y), (190, 26)), False
    )
    popup.setTarget_(target)
    popup.setAction_("applyAgentAnimationProfile:")
    refresh_agent_animation_profile_popup(
        popup,
        getattr(target, "settings", AgentMonitorSettings()),
        getattr(target, "selected_agent_animation_profile_id", ""),
    )
    parent.addSubview_(popup)
    return popup


def refresh_agent_animation_profile_popup(
    popup,
    settings: AgentMonitorSettings,
    selected_profile_id: str = AGENT_ANIMATION_PROFILE_CUSTOM,
) -> None:
    popup.removeAllItems()
    popup.addItemWithTitle_("Current")
    popup.lastItem().setRepresentedObject_(AGENT_ANIMATION_PROFILE_CUSTOM)
    for profile_id, profile in sorted(
        settings.agent_animation_profiles.items(),
        key=lambda item: (item[1].name.casefold(), item[0]),
    ):
        popup.addItemWithTitle_(profile.name)
        popup.lastItem().setRepresentedObject_(profile_id)

    selected = (
        selected_profile_id
        if selected_profile_id in settings.agent_animation_profiles
        else AGENT_ANIMATION_PROFILE_CUSTOM
    )
    for index in range(popup.numberOfItems()):
        if str(popup.itemAtIndex_(index).representedObject()) == selected:
            popup.selectItemAtIndex_(index)
            return


def add_provider_opener_popup(
    parent,
    provider: str,
    x: int,
    y: int,
    target,
    *,
    width: int = 180,
):
    popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(
        ((x, y), (width, 26)), False
    )
    popup.setTarget_(target)
    popup.setAction_("setProviderOpenPreference:")
    for action in provider_open_actions(provider):
        popup.addItemWithTitle_(provider_open_action_label(provider, action))
        popup.lastItem().setRepresentedObject_(
            {"provider": provider, "action": action}
        )
    parent.addSubview_(popup)
    return popup


def add_terminal_popup(parent, x: int, y: int, target, *, width: int = 150):
    popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(
        ((x, y), (width, 26)), False
    )
    popup.setTarget_(target)
    popup.setAction_("setSessionTerminal:")
    for terminal_app in TERMINAL_APP_CHOICES:
        popup.addItemWithTitle_(terminal_app_menu_label(terminal_app))
        item = popup.lastItem()
        item.setRepresentedObject_(terminal_app)
        item.setEnabled_(terminal_app_selectable(terminal_app))
    parent.addSubview_(popup)
    return popup


def add_history_timeframe_popup(parent, x: int, y: int, target):
    popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(
        ((x, y), (112, 26)), False
    )
    popup.setTarget_(target)
    popup.setAction_("setHistoryTimeframe:")
    for seconds in HISTORY_TIMEFRAME_CHOICES:
        popup.addItemWithTitle_(history_timeframe_label(seconds))
        popup.lastItem().setRepresentedObject_(float(seconds))
    parent.addSubview_(popup)
    return popup


def provider_open_actions(provider: str) -> tuple[str, ...]:
    if provider == "t3code":
        return (SESSION_OPEN_T3, SESSION_OPEN_TERMINAL, SESSION_OPEN_APP)
    if provider == "junie":
        return ("automatic", SESSION_OPEN_TERMINAL, SESSION_OPEN_JETBRAINS)
    if provider == "claude":
        return (SESSION_OPEN_VSCODE, SESSION_OPEN_APP, SESSION_OPEN_TERMINAL)
    if provider == "codex":
        return (SESSION_OPEN_APP, SESSION_OPEN_TERMINAL)
    return (SESSION_OPEN_TERMINAL,)


def default_provider_open_action(provider: str) -> str:
    return provider_open_actions(provider)[0]


def provider_open_action_label(provider: str, action: str, settings=None) -> str:
    if action == "automatic":
        return "Automatic"
    if action == SESSION_OPEN_T3:
        return "Open in T3 Code"
    if provider == "t3code" and action == SESSION_OPEN_APP:
        return "Open Provider App"
    if action == SESSION_OPEN_VSCODE:
        return "VS Code"
    if action == SESSION_OPEN_TERMINAL:
        return "Resume in Terminal"
    if action == SESSION_OPEN_JETBRAINS:
        return "JetBrains IDE"
    return {"codex": "Codex", "claude": "Claude"}.get(provider, "App")


def refresh_provider_opener_popup(popup, provider: str, action: str, settings) -> None:
    for index in range(popup.numberOfItems()):
        item = popup.itemAtIndex_(index)
        payload = item.representedObject()
        if isinstance(payload, dict) and payload.get("action") == action:
            item.setTitle_(
                provider_open_action_label(provider, str(payload.get("action")), settings)
            )
            popup.selectItemAtIndex_(index)
        elif isinstance(payload, dict):
            item.setTitle_(
                provider_open_action_label(
                    provider,
                    str(payload.get("action")),
                    settings,
                )
            )


def refresh_terminal_popup(popup, terminal_app: str) -> None:
    selected = normalize_terminal_app(terminal_app)
    for index in range(popup.numberOfItems()):
        item = popup.itemAtIndex_(index)
        item_terminal = item.representedObject()
        if not isinstance(item_terminal, str):
            continue
        item.setTitle_(terminal_app_menu_label(item_terminal))
        item.setEnabled_(terminal_app_selectable(item_terminal) or item_terminal == selected)
        if item_terminal == selected:
            popup.selectItemAtIndex_(index)


def refresh_history_timeframe_popup(popup, selected_seconds: float) -> None:
    for index in range(popup.numberOfItems()):
        item = popup.itemAtIndex_(index)
        value = item.representedObject()
        if isinstance(value, (int, float)) and abs(float(value) - selected_seconds) < 0.5:
            popup.selectItemAtIndex_(index)
            return


def terminal_app_label(terminal_app: str) -> str:
    return TERMINAL_APP_LABELS.get(normalize_terminal_app(terminal_app), "Terminal")


def resume_terminal_label(settings=None) -> str:
    return f"Resume in {resume_terminal_app_label(settings)}"


def resume_terminal_app_label(settings=None) -> str:
    if settings is None:
        return "Terminal"
    terminal = normalize_terminal_app(getattr(settings, "session_terminal_app", None))
    if terminal == TERMINAL_APP_CUSTOM:
        path = str(getattr(settings, "custom_terminal_path", "") or "").strip()
        if path:
            return custom_terminal_app_label(path)
        return "Custom Terminal"
    return terminal_app_label(terminal)


def custom_terminal_app_label(path: str) -> str:
    name = Path(path).name
    if name.endswith(".app"):
        return name[:-4] or "Custom Terminal"
    return name or "Custom Terminal"


def terminal_app_menu_label(terminal_app: str) -> str:
    terminal = normalize_terminal_app(terminal_app)
    label = terminal_app_label(terminal)
    if terminal == TERMINAL_APP_CUSTOM:
        return label
    if terminal_app_installed(terminal):
        return f"{label} (Installed)"
    return f"{label} (Not Installed)"


def terminal_app_selectable(terminal_app: str) -> bool:
    terminal = normalize_terminal_app(terminal_app)
    return terminal == TERMINAL_APP_CUSTOM or terminal_app_installed(terminal)


def terminal_settings_detail(settings) -> str:
    if settings.session_terminal_app == TERMINAL_APP_CUSTOM:
        return settings.custom_terminal_path or "No custom terminal selected"
    installed = [
        terminal_app_label(spec.key)
        for spec in TERMINAL_APP_SPECS
        if terminal_app_installed(spec.key)
    ]
    return "Installed: " + ", ".join(installed or ["none detected"])


def terminal_app_installed(
    terminal_app: str,
    *,
    app_dirs: tuple[Path, ...] | None = None,
) -> bool:
    if normalize_terminal_app(terminal_app) == TERMINAL_APP_TERMINAL:
        return True
    return installed_terminal_app_path(terminal_app, app_dirs=app_dirs) is not None


def installed_terminal_app_path(
    terminal_app: str,
    *,
    app_dirs: tuple[Path, ...] | None = None,
) -> Path | None:
    terminal = normalize_terminal_app(terminal_app)
    spec = terminal_app_spec(terminal)
    if spec is None:
        return None

    for path_text in spec.system_paths:
        path = Path(path_text).expanduser()
        if path.exists():
            return path

    for directory in app_dirs or default_terminal_app_dirs():
        for app_name in spec.app_names:
            path = directory.expanduser() / app_name
            if path.exists():
                return path
    return None


def terminal_app_spec(terminal_app: str) -> TerminalAppSpec | None:
    terminal = normalize_terminal_app(terminal_app)
    for spec in TERMINAL_APP_SPECS:
        if spec.key == terminal:
            return spec
    return None


def default_terminal_app_dirs() -> tuple[Path, ...]:
    return (Path("/Applications"), Path.home() / "Applications")


def add_editable_field(parent, text: str, x: int, y: int, width: int, height: int):
    field = NSTextField.alloc().initWithFrame_(((x, y), (width, height)))
    field.setStringValue_(text)
    field.setEditable_(True)
    field.setSelectable_(True)
    parent.addSubview_(field)
    return field


def add_text_view(parent, text: str, x: int, y: int, width: int, height: int):
    scroll = NSScrollView.alloc().initWithFrame_(((x, y), (width, height)))
    scroll.setHasVerticalScroller_(True)
    scroll.setHasHorizontalScroller_(False)
    text_view = AnimationProgramTextView.alloc().initWithFrame_(
        ((0, 0), (width, height))
    )
    text_view.setString_(text)
    text_view.setVerticallyResizable_(True)
    text_view.setHorizontallyResizable_(False)
    try:
        text_view.setFont_(NSFont.monospacedSystemFontOfSize_weight_(11.0, 0.0))
    except Exception:
        pass
    scroll.setDocumentView_(text_view)
    parent.addSubview_(scroll)
    return text_view


def add_separator(parent, x: int, y: int, width: int):
    separator = NSTextField.alloc().initWithFrame_(((x, y), (width, 1)))
    separator.setStringValue_("")
    separator.setBezeled_(False)
    separator.setEditable_(False)
    separator.setDrawsBackground_(True)
    parent.addSubview_(separator)
    return separator


def set_field_value(field, value: str) -> None:
    if field is not None:
        field.setStringValue_(value)


def set_text_control_value(control, value: str) -> None:
    if control is None:
        return
    if hasattr(control, "setString_"):
        control.setString_(value)
    else:
        control.setStringValue_(value)


def text_control_value(control) -> str:
    if control is None:
        return ""
    if hasattr(control, "string"):
        return str(control.string())
    return str(control.stringValue())


def set_checkbox_state(button, enabled: bool) -> None:
    if button is not None:
        button.setState_(NSOnState if enabled else NSOffState)


def checkbox_is_on(button) -> bool:
    return button is not None and button.state() == NSOnState


def should_show_setup_window(settings) -> bool:
    return not getattr(settings, "setup_screen_completed", False)


def open_terminal_setup_command(command: str, *, filename: str = "install-sleep-helper.command") -> Path:
    state_dir = default_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    script_path = state_dir / filename
    script = "\n".join(
        [
            "#!/bin/zsh",
            "clear",
            'echo "SidePulse Sleep Prevention Setup"',
            'echo ""',
            'echo "macOS may ask for your administrator password."',
            'echo ""',
            command,
            "status=$?",
            'echo ""',
            'if [ "$status" -eq 0 ]; then',
            '  echo "Done. You can close this window."',
            "else",
            '  echo "Setup failed. Leave this window open if you want to inspect it."',
            "fi",
            'echo ""',
            'read -k 1 "?Press any key to close this window. "',
            "",
        ]
    )
    script_path.write_text(script, encoding="utf-8")
    script_path.chmod(0o700)
    subprocess.Popen(
        ["/usr/bin/open", str(script_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return script_path


def validate_lid_animation(animation: LedAnimationSetting) -> None:
    program = normalize_led_text(animation.program)
    validate_led_text(program)
    validate_led_text(apply_brightness(program, 1))
    normalize_animation_duration(animation.duration_seconds)


def validate_agent_animation_program(program: str) -> None:
    normalized = normalize_led_text(program)
    validate_led_text(normalized)
    validate_led_text(apply_brightness(normalized, 1))


def program_for_lid_animation(
    animation: LedAnimationSetting,
    *,
    brightness: int | float = 255,
) -> str:
    validate_lid_animation(animation)
    return apply_brightness(normalize_led_text(animation.program), brightness)


def hook_status_text(config: ProviderConfig) -> str:
    if config.provider == "herdr":
        if config.hooks_enabled:
            return "Plugin installed"
        if config.exists:
            return "Plugin disabled"
        return "Plugin not installed" if herdr_executable_path() else "Herdr not found"
    if config.provider == "opencode":
        if config.hooks_enabled:
            return "Plugin installed"
        return "Existing plugin is unmanaged" if config.exists else "Plugin not installed"
    if config.provider == "antigravity" and config.hook_events and not config.hooks_enabled:
        return "Disabled in Antigravity"
    if not config.exists:
        return "Not installed — config created on install"
    if config.hook_events:
        event_count = len(config.hook_events)
        suffix = "event" if event_count == 1 else "events"
        return f"Installed ({event_count} {suffix})"
    return "Not installed"


def device_id_for_root(root: Path) -> str:
    return str(root.expanduser())


def linked_phone_device_id(link: IOSLink) -> str:
    return f"{LINKED_PHONE_DEVICE_PREFIX}{link.link_id}"


def remote_event_data(snapshot: BatterySnapshot | None) -> dict[str, object]:
    source: dict[str, object] = {"name": socket.gethostname()}
    if snapshot is not None and snapshot.battery_present:
        source["battery"] = {
            "level": snapshot.percent,
            "charging": snapshot.is_charging,
            "plugged_in": snapshot.is_plugged,
        }
    return {"source": source}


def device_connection_signature(
    devices: list[StatusBarDevice],
) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        sorted(
            (
                device.device_id,
                str(device.target),
                (
                    f"remote/{device.remote_link.name}:{device.remote_link.server}"
                    if device.remote_link is not None
                    else device_mount_key(device.root)
                ),
            )
            for device in devices
            if device.connected
        )
    )


def device_mount_key(root: Path) -> str:
    try:
        stat = root.stat()
    except OSError:
        return "missing"
    return f"{stat.st_dev}:{stat.st_ino}"


def device_display_name(name: str) -> str:
    normalized = normalized_device_name(name)
    if re.fullmatch(r'Dot-[0-9]{3}-[0-9]{3}', name):
        return "SidePulse Dot"
    if "sidepulsedot" in normalized or "pulsedot" in normalized:
        return "SidePulse Dot"
    if "sidepulsepro" in normalized:
        return "SidePulse Pro"
    return name or "SidePulse Device"


def device_display_label(display: str) -> str:
    if display == LED_DISPLAY_BATTERY:
        return "Battery Level"
    if display == LED_DISPLAY_CUSTOM:
        return "Manual"
    return "Agent Status"


def disabled_menu_item(title: str) -> NSMenuItem:
    item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, None, "")
    item.setEnabled_(False)
    return item


def disambiguate_device_names(devices: list[StatusBarDevice]) -> list[StatusBarDevice]:
    counts: dict[str, int] = {}
    for device in devices:
        counts[device.name] = counts.get(device.name, 0) + 1
    if all(count == 1 for count in counts.values()):
        return devices

    result: list[StatusBarDevice] = []
    for device in devices:
        if counts.get(device.name, 0) <= 1:
            result.append(device)
            continue
        suffix = duplicate_device_suffix(device)
        result.append(
            StatusBarDevice(
                device_id=device.device_id,
                name=f"{device.name} {suffix}" if suffix else device.name,
                root=device.root,
                target=device.target,
                connected=device.connected,
                display=device.display,
                brightness=device.brightness,
                reason=device.reason,
                remote_link=device.remote_link,
            )
        )
    return result


def duplicate_device_suffix(device: StatusBarDevice) -> str:
    root_name = device.root.name
    normalized_root = normalized_device_name(root_name)
    normalized_name = normalized_device_name(device.name)
    if normalized_root.startswith(normalized_name):
        suffix = root_name[len(device.name) :].strip()
        return suffix
    return root_name


def preferred_status_bar_device(candidates: list[DeviceCandidate]) -> DeviceCandidate:
    return sorted(candidates, key=status_bar_device_sort_key)[0]


def status_bar_device_sort_key(candidate: DeviceCandidate) -> tuple[int, str]:
    name = normalized_device_name(candidate.root.name)
    for index, hint in enumerate(STATUS_BAR_DEVICE_PRIORITY):
        if hint in name:
            return (index, candidate.root.name.lower())
    return (len(STATUS_BAR_DEVICE_PRIORITY), candidate.root.name.lower())


def build_session_menu_item(
    status: AgentStatus,
    now: datetime,
    target: StatusBarController,
    *,
    width: float | None = None,
    disambiguate_title: bool = False,
) -> NSMenuItem:
    item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        native_session_menu_title(status, disambiguate=disambiguate_title),
        None if status.is_remote_herdr else "openSessionPrimary:",
        "",
    )
    item.setTarget_(target)
    item.setRepresentedObject_(status)
    if status.mode == AgentMode.WAITING_FOR_INPUT and status.message:
        title, _ = session_title_parts(status)
        item.setToolTip_(f"{title}\n{status.message}")
    elif status.is_remote_herdr or live_pane_identity(status):
        item.setToolTip_("Open this session in Herdr.")
    image = session_row_icon_for_status(status)
    if image is not None:
        item.setImage_(image)
    return item


def native_session_menu_title(status: AgentStatus, *, disambiguate: bool = False) -> str:
    title, project = session_title_parts(status)
    if status.mode == AgentMode.WAITING_FOR_INPUT and status.message:
        title = truncate_text(" ".join(status.message.split()), 120)
    if disambiguate and status.session_id:
        short_id = status.session_id.removeprefix(PROGRAM_ID_PREFIX)[:8]
        title = f"{title} ({short_id})"
    parts = [title]
    if status.is_remote_herdr:
        parts.insert(0, status.origin.removeprefix(REMOTE_HERDR_ORIGIN))
    if project:
        parts.append(project)
    return "  ".join(parts)


def build_session_options_menu(
    status: AgentStatus,
    now: datetime,
    target: StatusBarController,
) -> NSMenu:
    menu = NSMenu.alloc().init()
    menu.addItem_(disabled_menu_item(flatten_menu_title(menu_title_for_status(status, now))))
    menu.addItem_(disabled_menu_item(session_detail_for_status(status, now)))
    menu.addItem_(NSMenuItem.separatorItem())

    if getattr(target, "settings", None) is not None:
        selected = target.settings.session_open_action(status.provider, session_open_origin(status))
    else:
        selected = None
    open_targets = available_session_open_targets(status)
    if selected not in open_targets:
        selected = next(
            (action for action in preferred_session_open_actions(status) if action in open_targets),
            None,
        )
    for action, open_target in open_targets.items():
        add_session_open_action_item(
            menu,
            session_open_action_title(
                status, action, getattr(target, "settings", None), open_target
            ),
            status,
            action,
            target,
            selected=action == selected,
        )
    if status.provider == "antigravity" and status.origin == "Antigravity App" and status.session_id:
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Review Chat Access…", "reviewAntigravityAccess:", "",
        )
        item.setRepresentedObject_(status)
        item.setTarget_(target)
        menu.addItem_(item)
    if status.session_link:
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Copy mobile session link", "copySessionLink:", "")
        item.setTarget_(target)
        item.setRepresentedObject_(status.session_link)
        menu.addItem_(item)

    return menu


def add_session_open_action_item(
    menu: NSMenu,
    title: str,
    status: AgentStatus,
    action: str,
    target: StatusBarController,
    *,
    selected: bool,
) -> None:
    item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        title,
        "openSessionWithAction:",
        "",
    )
    item.setTarget_(target)
    item.setRepresentedObject_({"status": status, "action": action})
    item.setState_(1 if selected else 0)
    menu.addItem_(item)


def session_open_action_title(
    status: AgentStatus, action: str, settings=None, open_target: SessionOpenTarget | None = None
) -> str:
    if action == SESSION_OPEN_TERMINAL:
        return resume_terminal_label(settings)
    return session_open_action_label(status, action, open_target)


def session_row_icon_for_status(
    status: AgentStatus, animation_frame: int | None = None, *, dark_mode: bool | None = None,
):
    if dark_mode is None:
        dark_mode = is_dark_appearance()
    state = state_for_mode(status.mode)
    if animation_frame is not None and state in (STATE_WORKING, STATE_ASK):
        return animated_session_row_icon(
            state, animation_frame, session_origin_icon_for_status(status), dark_mode,
        )
    cache_key = (
        status.mode.value,
        status.provider.lower(),
        normalized_origin_text(status.origin),
        dark_mode,
    )
    if cache_key in _session_row_icon_cache:
        return _session_row_icon_cache[cache_key]

    status_icon = status_icon_for_status(status)
    origin_icon = session_origin_icon_for_status(status)
    if origin_icon is None:
        image = status_icon
    elif status_icon is None:
        image = origin_icon
    else:
        image = horizontal_icon_pair(status_icon, origin_icon, dark_mode=dark_mode)
    _session_row_icon_cache[cache_key] = image
    return image


def status_icon_for_status(status: AgentStatus):
    state = state_for_mode(status.mode)
    return image_for_symbol(state.symbol, state.label)


@lru_cache(maxsize=STATUS_ICON_FRAME_COUNT * 2)
def animated_status_icon(state: StatusBarState, frame: int):
    source = image_for_symbol(state.symbol, state.label)
    if source is None:
        return None
    phase = frame / STATUS_ICON_FRAME_COUNT
    pulse = (1.0 + math.cos(2.0 * math.pi * phase)) / 2.0
    scale = 1.0 if state == STATE_WORKING else 0.82 + 0.18 * pulse
    opacity = 1.0 if state == STATE_WORKING else 0.45 + 0.55 * pulse
    image = NSImage.alloc().initWithSize_((18.0, 18.0))
    image.lockFocus()
    NSGraphicsContext.saveGraphicsState()
    try:
        transform = NSAffineTransform.transform()
        transform.translateXBy_yBy_(9.0, 9.0)
        if state == STATE_WORKING:
            transform.rotateByDegrees_(-360.0 * phase)
        transform.scaleBy_(scale)
        transform.concat()
        source.drawInRect_fromRect_operation_fraction_(
            ((-7.5, -7.5), (15.0, 15.0)), image_source_rect(source),
            NSCompositingOperationSourceOver, opacity,
        )
    finally:
        NSGraphicsContext.restoreGraphicsState()
        image.unlockFocus()
    image.setTemplate_(True)
    return image


@lru_cache(maxsize=512)
def animated_session_row_icon(state: StatusBarState, frame: int, origin_icon, dark_mode: bool = False):
    # Only the status glyph moves; the provider/host badge remains stationary.
    icon = animated_status_icon(state, frame)
    if origin_icon is None:
        return icon
    if icon is None:
        return origin_icon
    return horizontal_icon_pair(icon, origin_icon, dark_mode=dark_mode)


def session_origin_icon_for_status(status: AgentStatus):
    provider_icon = provider_icon_for_status(status)
    host_icon = host_icon_for_origin(status.origin)
    if host_icon is None:
        return provider_icon
    return composite_app_icons(host_icon, provider_icon)


def provider_icon_for_status(status: AgentStatus):
    return provider_icon_for_provider(status.provider)


def provider_icon_for_provider(provider: str):
    provider = provider.lower()
    if provider in _provider_icon_cache:
        return _provider_icon_cache[provider]
    image = None
    if provider == "codex":
        for path in ("/Applications/Codex.app", "/Applications/ChatGPT.app"):
            image = app_icon(path)
            if image is not None:
                break
    elif provider == "claude":
        image = app_icon("/Applications/Claude.app")
    elif provider == "grok":
        image = app_icon("/Applications/Grok.app")
    else:
        # Resolve apps outside /Applications as well, including new providers.
        image = provider_app_icon(provider)
    if image is None:
        image = builtin_provider_icon(provider)
    _provider_icon_cache[provider] = image
    return image


def host_icon_for_origin(origin: str | None):
    normalized = normalized_origin_text(origin)
    if not normalized:
        return None
    if normalized in _origin_icon_cache:
        return _origin_icon_cache[normalized]
    image = None
    if is_t3_origin(origin):
        image = provider_app_icon("T3 Code") or image_for_symbol("macwindow", "T3 Code")
    elif "vs code" in normalized or "vscode" in normalized or "visual studio code" in normalized:
        image = first_app_icon(
            (
                "/Applications/Visual Studio Code.app",
                "/Applications/Visual Studio Code - Insiders.app",
            )
        ) or image_for_symbol("chevron.left.forwardslash.chevron.right", "VS Code")
    elif "cursor" in normalized:
        image = first_app_icon(("/Applications/Cursor.app",)) or image_for_symbol(
            "cursorarrow",
            "Cursor",
        )
    elif "windsurf" in normalized:
        image = first_app_icon(("/Applications/Windsurf.app",)) or image_for_symbol(
            "wind",
            "Windsurf",
        )
    elif any(token in normalized for token in ("cli", "terminal", "command line")):
        image = first_app_icon(
            (
                "/System/Applications/Utilities/Terminal.app",
                "/Applications/iTerm.app",
                "/Applications/iTerm2.app",
            )
        ) or image_for_symbol("terminal", "Terminal")
    elif "transcript" in normalized:
        image = image_for_symbol("doc.text", "Transcript")
    _origin_icon_cache[normalized] = image
    return image


def first_app_icon(paths: tuple[str, ...]):
    for path in paths:
        image = app_icon(path)
        if image is not None:
            return image
    return None


def composite_app_icons(host_icon, provider_icon):
    if provider_icon is None:
        return host_icon
    if host_icon is None:
        return provider_icon

    image = NSImage.alloc().initWithSize_((24.0, 18.0))
    try:
        image.lockFocus()
        host_icon.drawInRect_fromRect_operation_fraction_(
            ((0.0, 1.0), (15.5, 15.5)),
            image_source_rect(host_icon),
            NSCompositingOperationSourceOver,
            1.0,
        )
        provider_icon.drawInRect_fromRect_operation_fraction_(
            ((8.0, 1.0), (15.5, 15.5)),
            image_source_rect(provider_icon),
            NSCompositingOperationSourceOver,
            1.0,
        )
    finally:
        image.unlockFocus()
    image.setSize_((24.0, 18.0))
    return image


def is_dark_appearance(appearance=None) -> bool:
    appearance = appearance or NSApplication.sharedApplication().effectiveAppearance()
    return appearance.bestMatchFromAppearancesWithNames_(
        [NSAppearanceNameAqua, NSAppearanceNameDarkAqua],
    ) == NSAppearanceNameDarkAqua


def horizontal_icon_pair(left_icon, right_icon, *, dark_mode: bool | None = None):
    if dark_mode is None:
        dark_mode = is_dark_appearance()
    left_width = 15.5
    right_width = float(right_icon.size().width)
    width = left_width + 3.0 + right_width
    height = 18.0
    image = NSImage.alloc().initWithSize_((width, height))
    try:
        image.lockFocus()
        left_icon.drawInRect_fromRect_operation_fraction_(
            ((0.0, 1.25), (left_width, left_width)),
            image_source_rect(left_icon),
            NSCompositingOperationSourceOver,
            1.0,
        )
        # The combined image contains a full-color app badge and cannot be a
        # template. Tint only the status glyph, preserving its animated alpha.
        (NSColor.whiteColor() if dark_mode else NSColor.blackColor()).set()
        NSRectFillUsingOperation(
            ((0.0, 0.0), (left_width, height)), NSCompositingOperationSourceIn,
        )
        right_icon.drawInRect_fromRect_operation_fraction_(
            ((left_width + 3.0, 0.0), (right_width, height)),
            image_source_rect(right_icon),
            NSCompositingOperationSourceOver,
            1.0,
        )
    finally:
        image.unlockFocus()
    image.setSize_((width, height))
    return image


def image_source_rect(image) -> tuple[tuple[float, float], tuple[float, float]]:
    size = image.size()
    return ((0.0, 0.0), (float(size.width), float(size.height)))


def normalized_origin_text(origin: str | None) -> str:
    return " ".join(str(origin or "").strip().lower().replace("-", " ").split())


_app_icon_cache = {}
_provider_icon_cache = {}
_origin_icon_cache = {}
_session_row_icon_cache = {}
_symbol_icon_cache = {}


# Drawn locally so CLI-only agents need neither an installed app nor SF Symbols.
_BUILTIN_PROVIDER_BADGES = {
    "codex": ("CX", (0.12, 0.38, 0.32)),
    "claude": ("CL", (0.65, 0.31, 0.21)),
    "grok": ("G", (0.05, 0.055, 0.065)),
    "cursor": ("CU", (0.23, 0.27, 0.34)),
    "junie": ("J", (0.36, 0.24, 0.70)),
    "opencode": ("OC", (0.18, 0.36, 0.58)),
}


@lru_cache(maxsize=128)
def builtin_provider_icon(provider: str):
    """Return an 18-point badge for any provider, including custom agents."""
    provider = provider.lower()
    initials = "".join(char for char in provider if char.isalnum())[:2].upper() or "A"
    label, color = _BUILTIN_PROVIDER_BADGES.get(
        provider, (initials, (0.32, 0.36, 0.43)),
    )

    image = NSImage.alloc().initWithSize_((18, 18))
    try:
        image.lockFocus()
        NSColor.colorWithCalibratedRed_green_blue_alpha_(*color, 1.0).set()
        badge = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            ((1.0, 1.0), (16.0, 16.0)),
            4.0,
            4.0,
        )
        badge.fill()

        attrs = {
            NSFontAttributeName: NSFont.boldSystemFontOfSize_(12.0 if len(label) == 1 else 8.5),
            NSForegroundColorAttributeName: NSColor.whiteColor(),
        }
        text = NSString.stringWithString_(label)
        size = text.sizeWithAttributes_(attrs)
        text.drawInRect_withAttributes_(
            (((18.0 - size.width) / 2, (18.0 - size.height) / 2), (size.width, size.height)),
            attrs,
        )
    finally:
        image.unlockFocus()
    image.setSize_((18, 18))
    image.setAccessibilityDescription_(provider_label(provider) or "Agent")
    return image


def provider_app_icon(provider: str):
    """Resolve a provider's own application icon by name.

    LaunchServices matches an application name case-insensitively, so a provider named
    "opencode" finds OpenCode.app and "ghostty" finds Ghostty.app. This keeps new
    providers from needing a branch in provider_icon_for_provider. Returns None when no
    application matches, which includes every provider that is not an installed app.
    """
    try:
        path = NSWorkspace.sharedWorkspace().fullPathForApplication_(provider)
    except Exception:
        return None
    return app_icon(path) if path else None


def app_icon(path: str):
    if path in _app_icon_cache:
        return _app_icon_cache[path]
    if not Path(path).exists():
        _app_icon_cache[path] = None
        return None
    image = NSWorkspace.sharedWorkspace().iconForFile_(path)
    if image is not None:
        image.setSize_((18, 18))
    _app_icon_cache[path] = image
    return image


def flatten_menu_title(title: str) -> str:
    return " · ".join(part.strip() for part in title.splitlines() if part.strip())


def add_action_item(
    menu: NSMenu,
    title: str,
    selector: str,
    represented_object: str | None,
    target: StatusBarController,
) -> None:
    item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        title if represented_object else f"{title} unavailable",
        selector,
        "",
    )
    item.setTarget_(target)
    item.setEnabled_(represented_object is not None)
    if represented_object is not None:
        item.setRepresentedObject_(represented_object)
    menu.addItem_(item)


def build_error_menu(exc: Exception, target=None) -> NSMenu:
    menu = NSMenu.alloc().init()
    if target is not None:
        add_app_info(menu, target)
        menu.addItem_(NSMenuItem.separatorItem())
    item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        f"Daemon unavailable: {exc}",
        None,
        "",
    )
    item.setEnabled_(False)
    menu.addItem_(item)
    if target is not None:
        menu.addItem_(NSMenuItem.separatorItem())
        for title, selector, shortcut in [('Restart daemon', 'restartDaemon:', ''), ('Settings...', 'openSettings:', ','), ('Quit', 'quit:', 'q')]:
            action = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, selector, shortcut)
            action.setTarget_(target)
            menu.addItem_(action)
    return menu


def recent_statuses(
    snapshot,
    settings=None,
    *,
    limit: int = RECENT_SESSION_LIMIT,
    remote_herdr: bool = False,
) -> list[AgentStatus]:
    statuses = coalesced_menu_statuses(
        row for row in menu_statuses(snapshot, settings) if row.is_remote_herdr == remote_herdr
    )
    statuses.sort(key=lambda status: (status.priority, -status.updated_at.timestamp()))
    return statuses[:limit]


def menu_statuses(snapshot, settings=None) -> tuple[AgentStatus, ...]:
    now = snapshot.collected_at
    retention_seconds = (
        settings.session_timeout_seconds
        if settings is not None
        else DEFAULT_SESSION_TIMEOUT_SECONDS
    )
    statuses = [
        status for status in snapshot.statuses
        if status.mode != AgentMode.COMPLETED or status.age_seconds(now) <= retention_seconds
    ]
    statuses.extend(
        status
        for status in getattr(snapshot, "stale_statuses", ())
        if status.mode == AgentMode.COMPLETED
        and status.age_seconds(now) <= retention_seconds
    )
    if settings is not None and settings.hide_sessions_on_exit:
        statuses = [status for status in statuses if status.event_name not in {"SessionEnd", SESSION_CLOSED_EVENT}]
    return tuple(statuses)


def session_title_collision_keys(statuses: list[AgentStatus]) -> set[tuple[str, str]]:
    counts: dict[tuple[str, str], int] = {}
    for status in statuses:
        key = session_title_collision_key(status)
        counts[key] = counts.get(key, 0) + 1
    return {key for key, count in counts.items() if count > 1}


def session_title_collision_key(status: AgentStatus) -> tuple[str, str]:
    return (
        status.provider.lower(),
        normalized_menu_part(native_session_menu_title(status)),
    )


def coalesced_menu_statuses(statuses) -> list[AgentStatus]:
    return coalesce_statuses_by_key(statuses, menu_session_coalesce_key)


def coalesce_statuses_by_key(statuses, key_fn) -> list[AgentStatus]:
    by_key: dict[tuple[str, ...], AgentStatus] = {}
    passthrough: list[AgentStatus] = []
    for status in statuses:
        key = key_fn(status)
        if key is None:
            passthrough.append(status)
            continue
        previous = by_key.get(key)
        if previous is None or menu_status_sort_key(status) < menu_status_sort_key(previous):
            by_key[key] = status
    return [*by_key.values(), *passthrough]


def menu_session_coalesce_key(status: AgentStatus) -> tuple[str, ...] | None:
    if status.is_remote_herdr and status.session_link:
        return ("remote_herdr", status.session_link)
    if not status.session_id:
        return None
    return ("session", status.provider.lower(), status.session_id)


def menu_status_sort_key(status: AgentStatus) -> tuple[int, int, float]:
    subagent_penalty = 1 if ":agent:" in status.agent_id else 0
    return (status.priority, subagent_penalty, -status.updated_at.timestamp())


def menu_title_for_status(status: AgentStatus, now: datetime) -> str:
    state = state_for_mode(status.mode)
    title, project = session_title_parts(status)
    origin = menu_origin_label(status)
    if origin:
        first_line = f"{state.label}  {origin}  {title}"
    else:
        first_line = f"{state.label}  {title}"
    if project:
        return f"{first_line}\n{project}"
    return first_line


def session_detail_for_status(status: AgentStatus, now: datetime) -> str:
    state = state_for_mode(status.mode)
    age = format_age(status.age_seconds(now))
    details = [state.label, age]
    if status.origin:
        details.append(status.origin)
    if status.tool_name:
        details.append(status.tool_name)
    return " · ".join(details)


def menu_origin_label(status: AgentStatus) -> str | None:
    if not status.origin:
        return None
    return status.origin


def primary_session_open_action(status: AgentStatus | object) -> str | None:
    if not isinstance(status, AgentStatus):
        return None
    return default_session_open_action(status)


def session_title_parts(status: AgentStatus) -> tuple[str, str | None]:
    project = project_name_from_cwd(status.cwd)
    title = strip_session_short_id(status.display_name, status.session_id)
    if project and title.startswith(f"{project}: "):
        title = title[len(project) + 2 :]
    elif ": " in title and not (status.t3_link or is_t3_origin(status.origin)):
        maybe_project, maybe_title = title.split(": ", 1)
        if not project:
            project = maybe_project
        title = maybe_title
    if project and normalized_menu_part(project) == normalized_menu_part(title):
        project = None
    return title or status.display_name, project


def normalized_menu_part(text: str) -> str:
    return " ".join(text.replace("_", " ").replace("-", " ").split()).casefold()


def strip_session_short_id(display_name: str, session_id: str | None) -> str:
    text = display_name.strip()
    if session_id:
        suffix = f" ({session_id[:8]})"
        if text.endswith(suffix):
            return text[: -len(suffix)].strip()
    if text.endswith(")") and " (" in text:
        prefix, suffix = text.rsplit(" (", 1)
        token = suffix[:-1]
        if 6 <= len(token) <= 12 and all(char.isalnum() or char == "-" for char in token):
            return prefix.strip()
    return text


def project_name_from_cwd(cwd: str | None) -> str | None:
    if not cwd:
        return None
    # Reuse directory probes across menu refreshes, but notice new or moved repositories.
    return _cached_project_name(cwd, int(time.monotonic() // 60))


@lru_cache(maxsize=512)
def _cached_project_name(cwd: str, time_bucket: int) -> str:
    path = Path(cwd)
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate.name or str(candidate)
    return path.name or cwd


def image_for_symbol(symbol: str, description: str):
    cache_key = (symbol, description)
    if cache_key in _symbol_icon_cache:
        return _symbol_icon_cache[cache_key]
    try:
        image = NSImage.imageWithSystemSymbolName_accessibilityDescription_(
            symbol,
            description,
        )
        if image is not None:
            image.setTemplate_(True)
    except Exception:
        image = None
    _symbol_icon_cache[cache_key] = image
    return image


def log_status_bar(message: str) -> None:
    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"{timestamp} {message}", flush=True)


def compact_path(path: str, max_len: int = 48) -> str:
    if len(path) <= max_len:
        return path
    keep = max_len - 1
    return "." + path[-keep:]


def format_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, rest = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def open_url(url: str) -> None:
    ns_url = NSURL.URLWithString_(url)
    if ns_url is not None:
        NSWorkspace.sharedWorkspace().openURL_(ns_url)


def open_terminal_command(
    command: str,
    *,
    terminal_app: str = TERMINAL_APP_TERMINAL,
    custom_terminal_path: str = "",
    session_hints: TerminalSessionHints | None = None,
) -> None:
    terminal = normalize_terminal_app(terminal_app)
    if session_hints is not None and focus_existing_terminal_session(
        terminal,
        custom_terminal_path,
        session_hints,
    ):
        return

    launch_command = command_for_terminal_session(command, session_hints)
    if (
        terminal not in {TERMINAL_APP_TERMINAL, TERMINAL_APP_CUSTOM}
        and not terminal_app_installed(terminal)
    ):
        open_macos_terminal_command(launch_command)
        return
    if terminal == TERMINAL_APP_ITERM:
        open_iterm_command(launch_command)
        return
    if terminal == TERMINAL_APP_GHOSTTY:
        open_ghostty_command(launch_command, session_hints)
        return
    if terminal == TERMINAL_APP_WARP:
        open_command_script_in_terminal_app(launch_command, terminal_open_target(terminal))
        return
    if terminal == TERMINAL_APP_KITTY:
        open_exec_terminal_command(launch_command, terminal_open_target(terminal))
        return
    if terminal == TERMINAL_APP_WEZTERM:
        open_wezterm_command(launch_command, terminal_open_target(terminal))
        return
    if terminal == TERMINAL_APP_ALACRITTY:
        open_exec_terminal_command(launch_command, terminal_open_target(terminal))
        return
    if terminal == TERMINAL_APP_CUSTOM:
        open_custom_terminal_command(launch_command, custom_terminal_path)
        return
    open_macos_terminal_command(launch_command)


def terminal_session_hints(status: AgentStatus) -> TerminalSessionHints:
    title, project = session_title_parts(status)
    label_parts = [provider_label(status.provider)]
    if title:
        label_parts.append(title)
    if project:
        label_parts.append(project)
    return TerminalSessionHints(
        provider=status.provider.lower(),
        session_id=status.session_id or "",
        cwd=status.cwd or "",
        title=" ".join(part for part in label_parts if part).strip(),
        match_title=title,
    )


def command_for_terminal_session(
    command: str,
    hints: TerminalSessionHints | None,
) -> str:
    if hints is None:
        return command
    title = terminal_session_title(hints)
    if not title:
        return command
    return f"{terminal_title_command(title)}; {command}"


def terminal_session_title(hints: TerminalSessionHints) -> str:
    parts = ["SidePulse"]
    if hints.title:
        parts.append(hints.title)
    if hints.session_id:
        parts.append(f"({hints.session_id[:8]})")
    return " ".join(parts)


def terminal_title_command(title: str) -> str:
    return "printf '\\033]0;%s\\007' " + shlex.quote(title)


def terminal_session_match_terms(hints: TerminalSessionHints) -> tuple[str, ...]:
    terms: list[str] = []
    for term in (
        hints.session_id,
        hints.cwd,
        hints.title,
        terminal_session_title(hints),
    ):
        term = str(term or "").strip()
        if term and term not in terms:
            terms.append(term)
    return tuple(terms)


def focus_existing_terminal_session(
    terminal_app: str,
    custom_terminal_path: str,
    hints: TerminalSessionHints,
) -> bool:
    terminal = normalize_terminal_app(terminal_app)
    if terminal == TERMINAL_APP_CUSTOM:
        terminal = terminal_app_from_custom_path(custom_terminal_path)
    terms = terminal_session_match_terms(hints)
    if not terms:
        return False
    if terminal == TERMINAL_APP_TERMINAL:
        return focus_macos_terminal_session(terms)
    if terminal == TERMINAL_APP_ITERM:
        return focus_iterm_session(terms)
    if terminal == TERMINAL_APP_GHOSTTY:
        return focus_ghostty_session(hints)
    return False


def terminal_app_from_custom_path(path: str) -> str:
    app_name = Path(path.strip()).name.casefold()
    if app_name == "terminal.app":
        return TERMINAL_APP_TERMINAL
    if app_name in {"iterm.app", "iterm2.app"} or "iterm" in app_name:
        return TERMINAL_APP_ITERM
    if "ghost" in app_name:
        return TERMINAL_APP_GHOSTTY
    if "warp" in app_name:
        return TERMINAL_APP_WARP
    if "kitty" in app_name:
        return TERMINAL_APP_KITTY
    if "wezterm" in app_name:
        return TERMINAL_APP_WEZTERM
    if "alacritty" in app_name:
        return TERMINAL_APP_ALACRITTY
    return TERMINAL_APP_CUSTOM


def focus_agent_terminal(
    terminal: AgentTerminal, *, provider: str, session_id: str | None = None
) -> bool:
    if terminal.app == TERMINAL_APP_TERMINAL:
        return focus_macos_terminal_session(tty=terminal.tty)
    if terminal.app == TERMINAL_APP_ITERM:
        return focus_iterm_session(tty=terminal.tty)
    if terminal.app == TERMINAL_APP_GHOSTTY:
        app = ghostty_application()
        if app is None or not sb_bool(app, "isRunning"):
            return False
        if sb_text(app, "version").split(".")[:2] == ["1", "3"]:
            if provider == "herdr":
                return bool(terminal.title) and focus_matching_ghostty_terminal(
                    app, (), include_working_directory=False, require_unique=True,
                    match_terminal=lambda pane: sb_text(pane, "name") == terminal.title,
                )
            if provider == "claude":
                return focus_matching_ghostty_terminal(
                    app, (), include_working_directory=False, require_unique=True,
                    match_terminal=lambda pane: claude_ghostty_pane_matches(pane, terminal),
                )
            session = junie_session_info(session_id)
            return bool(
                session and session.task_name
                and focus_matching_ghostty_terminal(
                    app, (), include_working_directory=False, require_unique=True,
                    match_terminal=lambda pane: sb_text(pane, "name") == session.task_name,
                )
            )
        tty = terminal.tty.removeprefix("/dev/")
        return focus_matching_ghostty_terminal(
            app, (), include_working_directory=False, require_unique=True,
            match_terminal=lambda pane: sb_text(pane, "tty").removeprefix("/dev/") == tty,
        )
    return False


def claude_ghostty_pane_matches(pane, terminal: AgentTerminal) -> bool:
    if not terminal.cwd or sb_text(pane, "workingDirectory") != terminal.cwd:
        return False
    name = normalize_match_text(sb_text(pane, "name"))
    return bool(name and (
        name == normalize_match_text(terminal.title)
        or re.search(r"^claude(?:\s|$)|\bclaude code\b", name)
    ))


def focus_macos_terminal_session(terms: tuple[str, ...] = (), *, tty: str | None = None) -> bool:
    match_lines = []
    if tty:
        condition = f"tty of tabRef is {applescript_quote(tty)}"
    else:
        condition = applescript_contains_any(("tabTitle", "tabText"), terms)
        match_lines = [
            '      set tabTitle to ""',
            '      set tabText to ""',
            "      try",
            "        set tabTitle to custom title of tabRef",
            "      end try",
            "      try",
            "        set tabText to contents of tabRef",
            "      end try",
        ]
    script = "\n".join(
        [
            'tell application "Terminal"',
            "  repeat with windowRef in windows",
            "    repeat with tabRef in tabs of windowRef",
            *match_lines,
            f"      if {condition} then",
            "        set selected tab of windowRef to tabRef",
            "        set miniaturized of windowRef to false",
            "        set index of windowRef to 1",
            "        activate",
            '        return "1"',
            "      end if",
            "    end repeat",
            "  end repeat",
            "end tell",
            'return "0"',
        ]
    )
    return run_osascript_bool(script)


def focus_iterm_session(terms: tuple[str, ...] = (), *, tty: str | None = None) -> bool:
    match_lines = []
    if tty:
        condition = f"tty of sessionRef is {applescript_quote(tty)}"
    else:
        condition = applescript_contains_any(("sessionName", "sessionText"), terms)
        match_lines = [
            '        set sessionName to ""',
            '        set sessionText to ""',
            "        try",
            "          set sessionName to name of sessionRef",
            "        end try",
            "        try",
            "          set sessionText to contents of sessionRef",
            "        end try",
        ]
    script = "\n".join(
        [
            'tell application "iTerm"',
            "  repeat with windowRef in windows",
            "    repeat with tabRef in tabs of windowRef",
            "      repeat with sessionRef in sessions of tabRef",
            *match_lines,
            f"        if {condition} then",
            "          select tabRef",
            "          select sessionRef",
            "          set miniaturized of windowRef to false",
            "          set index of windowRef to 1",
            "          activate",
            '          return "1"',
            "        end if",
            "      end repeat",
            "    end repeat",
            "  end repeat",
            "end tell",
            'return "0"',
        ]
    )
    return run_osascript_bool(script)


def focus_ghostty_session(hints: TerminalSessionHints) -> bool:
    app = ghostty_application()
    if app is None or not sb_bool(app, "isRunning"):
        return False
    marker_terms = terminal_session_marker_match_terms(hints)
    if marker_terms and focus_matching_ghostty_terminal(
        app,
        marker_terms,
        include_working_directory=False,
    ):
        return True
    title_terms = terminal_session_title_match_terms(hints)
    return bool(
        title_terms
        and focus_matching_ghostty_terminal(
            app,
            title_terms,
            include_working_directory=False,
            require_unique=True,
        )
    )


def terminal_session_marker_match_terms(hints: TerminalSessionHints) -> tuple[str, ...]:
    terms: list[str] = []
    for term in (
        hints.session_id,
        hints.session_id[:8] if hints.session_id else "",
        terminal_session_title(hints),
        hints.title,
    ):
        term = str(term or "").strip()
        if term and term not in terms:
            terms.append(term)
    return tuple(terms)


def terminal_session_title_match_terms(hints: TerminalSessionHints) -> tuple[str, ...]:
    title = str(hints.match_title or "").strip()
    return (title,) if title else ()


def focus_matching_ghostty_terminal(
    app,
    terms: tuple[str, ...],
    *,
    include_working_directory: bool,
    require_unique: bool = False,
    match_terminal: Callable[[object], bool] | None = None,
) -> bool:
    normalized_terms = tuple(normalize_match_text(term) for term in terms if term)
    if not normalized_terms and match_terminal is None:
        return False
    matches: list[tuple[object, object, object]] = []
    for window in sb_elements(sb_call(app, "windows")):
        window_name = sb_text(window, "name")
        for tab in sb_elements(sb_call(window, "tabs")):
            tab_name = sb_text(tab, "name")
            for terminal in sb_elements(sb_call(tab, "terminals")):
                if match_terminal is not None:
                    matched = match_terminal(terminal)
                else:
                    values = [window_name, tab_name, sb_text(terminal, "name")]
                    if include_working_directory:
                        values.append(sb_text(terminal, "workingDirectory"))
                    matched = values_match_terms(values, normalized_terms)
                if matched:
                    matches.append((window, tab, terminal))
    if require_unique and len(matches) != 1:
        return False
    if not matches:
        return False
    window, tab, terminal = matches[0]
    focus_ghostty_terminal(window, tab, terminal, app)
    return True


def focus_ghostty_terminal(window, tab, terminal, app) -> None:
    sb_call(tab, "selectTab")
    sb_call(terminal, "focus")
    sb_call(window, "activateWindow")
    sb_call(app, "activate")


def values_match_terms(values: list[str], normalized_terms: tuple[str, ...]) -> bool:
    normalized_values = [normalize_match_text(value) for value in values if value]
    return any(
        term in value
        for term in normalized_terms
        for value in normalized_values
    )


def normalize_match_text(value: str) -> str:
    return str(value or "").strip().casefold()


def applescript_contains_any(variable_names: tuple[str, ...], terms: tuple[str, ...]) -> str:
    clauses = [
        f"{variable_name} contains {applescript_quote(term)}"
        for variable_name in variable_names
        for term in terms
    ]
    return " or ".join(clauses) if clauses else "false"


def open_macos_terminal_command(command: str) -> None:
    script = "\n".join(
        [
            'tell application "Terminal"',
            "  activate",
            f"  do script {applescript_quote(command)}",
            "end tell",
        ]
    )
    run_osascript(script)


def open_iterm_command(command: str) -> None:
    script = "\n".join(
        [
            'tell application "iTerm"',
            "  activate",
            "  if (count of windows) = 0 then",
            f"    create window with default profile command {applescript_quote(command)}",
            "  else",
            "    tell current window",
            f"      create tab with default profile command {applescript_quote(command)}",
            "    end tell",
            "  end if",
            "end tell",
        ]
    )
    run_osascript(script)


def open_ghostty_command(
    command: str,
    hints: TerminalSessionHints | None = None,
) -> None:
    if open_ghostty_command_with_scripting_bridge(command, hints):
        return
    open_exec_terminal_command(command, terminal_open_target(TERMINAL_APP_GHOSTTY))


def open_ghostty_command_with_scripting_bridge(
    command: str,
    hints: TerminalSessionHints | None = None,
) -> bool:
    app = ghostty_application()
    if app is None:
        return False
    try:
        config = {
            "command": f"/bin/zsh -lc {shlex.quote(command)}",
            "waitAfterCommand": True,
        }
        if hints is not None and hints.cwd:
            config["workingDirectory"] = hints.cwd
        surface_config = app.newSurfaceConfigurationFrom_(config)
        if sb_bool(app, "isRunning"):
            if hints is not None:
                app.newWindowWithConfiguration_(surface_config)
            else:
                window = sb_call(app, "frontWindow")
                if window is None:
                    app.newWindowWithConfiguration_(surface_config)
                else:
                    app.newTabIn_withConfiguration_(window, surface_config)
        else:
            app.newWindowWithConfiguration_(surface_config)
        sb_call(app, "activate")
    except Exception:
        return False
    return True


def ghostty_application():
    if SBApplication is None:
        return None
    app_path = installed_terminal_app_path(TERMINAL_APP_GHOSTTY)
    if app_path is not None:
        try:
            return SBApplication.applicationWithURL_(
                NSURL.fileURLWithPath_(str(app_path))
            )
        except Exception:
            pass
    try:
        return SBApplication.applicationWithBundleIdentifier_("com.mitchellh.ghostty")
    except Exception:
        return None


def sb_elements(collection) -> tuple[object, ...]:
    if collection is None:
        return ()
    try:
        return tuple(collection)
    except TypeError:
        pass
    try:
        return tuple(collection.objectAtIndex_(index) for index in range(collection.count()))
    except Exception:
        return ()


def sb_call(obj, method: str):
    try:
        return getattr(obj, method)()
    except Exception:
        return None


def sb_text(obj, method: str) -> str:
    value = sb_call(obj, method)
    return str(value or "")


def sb_bool(obj, method: str) -> bool:
    return bool(sb_call(obj, method))


def open_custom_terminal_command(command: str, custom_terminal_path: str) -> None:
    path = custom_terminal_path.strip()
    if not path:
        open_macos_terminal_command(command)
        return
    if path.startswith("/") and not Path(path).expanduser().exists():
        open_macos_terminal_command(command)
        return

    app_name = Path(path).name.casefold()
    if app_name == "terminal.app":
        open_macos_terminal_command(command)
        return
    if app_name in {"iterm.app", "iterm2.app"} or "iterm" in app_name:
        open_iterm_command(command)
        return
    if "warp" in app_name:
        open_command_script_in_terminal_app(command, path)
        return
    if "wezterm" in app_name:
        open_wezterm_command(command, path)
        return
    open_exec_terminal_command(command, path)


def terminal_open_target(terminal_app: str) -> str:
    terminal = normalize_terminal_app(terminal_app)
    installed = installed_terminal_app_path(terminal)
    if installed is not None:
        return str(installed)
    return terminal_app_label(terminal)


def open_wezterm_command(command: str, app: str) -> None:
    open_terminal_app_with_args(
        app,
        ["start", "--new-tab", "--", "/bin/zsh", "-lc", command],
    )


def open_exec_terminal_command(command: str, app: str) -> None:
    open_terminal_app_with_args(app, ["-e", "/bin/zsh", "-lc", command])


def open_terminal_app_with_args(app: str, app_args: list[str]) -> None:
    args = ["/usr/bin/open", "-n"]
    if app.startswith("/") or app.endswith(".app"):
        args.append(app)
    else:
        args.extend(["-a", app])
    args.extend(["--args", *app_args])
    subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def open_command_script_in_terminal_app(command: str, app: str) -> None:
    script_path = write_resume_command_script(command)
    args = ["/usr/bin/open"]
    if app.startswith("/") or app.endswith(".app"):
        args.extend(["-a", app, str(script_path)])
    else:
        args.extend(["-a", app, str(script_path)])
    subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def write_resume_command_script(command: str) -> Path:
    state_dir = default_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    script_path = state_dir / "resume-session.command"
    script = "\n".join(
        [
            "#!/bin/zsh",
            command,
            "",
        ]
    )
    script_path.write_text(script, encoding="utf-8")
    script_path.chmod(0o700)
    return script_path


def run_osascript(script: str) -> None:
    subprocess.Popen(
        ["/usr/bin/osascript", "-e", script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def run_osascript_bool(script: str) -> bool:
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() == "1"


def applescript_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def run_status_bar(*, show_settings: bool = False, show_menu: bool = False) -> None:
    app = NSApplication.sharedApplication()
    controller = StatusBarController.alloc().init()
    controller.open_settings_on_launch = show_settings
    controller.open_menu_on_launch = show_menu
    app.setDelegate_(controller)
    app.run()


def main(*, show_settings: bool = False, show_menu: bool = False) -> int:
    if show_settings or show_menu:
        from .ipc import request_settings_window, request_status_menu

        if (request_settings_window if show_settings else request_status_menu)():
            return 0
    run_status_bar(show_settings=show_settings, show_menu=show_menu)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
