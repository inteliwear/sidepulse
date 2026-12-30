"""Status-bar UI tests.

The status bar is 4k lines of AppKit that no other test touches, because
importing it needs PyObjC and CI historically ran nothing. That is how a
missing ``ScriptingBridge`` dependency shipped.

Everything here runs headlessly against real AppKit objects -- a real
``StatusBarController``, a real ``NSMenu``, real ``NSWindow`` hierarchies.
No ``NSApplication.run()``, so nothing appears on screen and nothing blocks.

The highest-value test in this file is ``test_every_selector_literal_resolves``:
menu items and buttons refer to their handlers by *string*, so renaming a
controller method leaves a menu entry that crashes when clicked and that no
type checker or import test would notice.
"""

from __future__ import annotations

import ast
import os
import re
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

if sys.platform != "darwin":  # pragma: no cover
    raise unittest.SkipTest("status-bar UI tests require macOS")

REPO_ROOT = Path(__file__).resolve().parents[1]

_ENV_PATCH = None
_DAEMON_PATCH = None


def setUpModule():
    """Point config lookups at a scratch home for the duration of this module.

    Settings are read when the controller is constructed (in setUpClass), not
    at import time, so scoping the patch here keeps it from leaking into other
    test modules while still landing before anything reads configuration.
    """
    global _ENV_PATCH, _DAEMON_PATCH
    scratch = tempfile.mkdtemp(prefix="sidepulse-ui-tests-")
    _ENV_PATCH = patch.dict(
        os.environ,
        {"HOME": scratch, "XDG_CONFIG_HOME": str(Path(scratch) / ".config")},
    )
    _ENV_PATCH.start()
    _DAEMON_PATCH = patch.object(sb,"daemon_command",return_value={"ok":True,"output_errors":{}})
    _DAEMON_PATCH.start()


def tearDownModule():
    if _DAEMON_PATCH is not None:
        _DAEMON_PATCH.stop()
    if _ENV_PATCH is not None:
        _ENV_PATCH.stop()


from AppKit import (  # noqa: E402
    NSApplication,
    NSBitmapImageRep,
    NSButton,
    NSControl,
    NSEvent,
    NSEventModifierFlagCommand,
    NSEventTypeKeyDown,
    NSImage,
    NSMenu,
    NSPasteboard,
    NSPasteboardTypeString,
    NSView,
    NSWindow,
)

from sidepulse import status_bar as sb  # noqa: E402
from sidepulse import virtual_device as vd  # noqa: E402
from sidepulse.firmware import FirmwareDevice  # noqa: E402
from sidepulse.firmware_status import FirmwareStatus  # noqa: E402
from sidepulse.collector import MonitorSnapshot, SourceSpec  # noqa: E402
from sidepulse.models import AgentMode, AgentStatus, AggregateStatus  # noqa: E402
from sidepulse.providers import HOOK_PROVIDERS  # noqa: E402
from sidepulse.session_actions import IdeOpenTarget  # noqa: E402
from sidepulse.settings import AgentMonitorSettings, save_settings  # noqa: E402


# A selector literal: camelCase identifier ending in a single colon.
SELECTOR_LITERAL = re.compile(r"^[a-z][A-Za-z0-9_]*:$")

# Classes that can legally be the target of a selector in this codebase.
def target_classes():
    return (sb.StatusBarController, vd.VirtualStatusDevice)


def make_status(
    *,
    provider: str = "claude",
    agent_id: str = "agent-1",
    display_name: str = "sidepulse",
    mode: AgentMode = AgentMode.WORKING,
    age_seconds: float = 5.0,
    cwd: str | None = "/Users/test/project",
    origin: str | None = None,
    stale: bool = False,
    now: datetime | None = None,
) -> AgentStatus:
    now = now or datetime.now(timezone.utc)
    return AgentStatus(
        provider=provider,
        agent_id=agent_id,
        display_name=display_name,
        mode=mode,
        updated_at=now - timedelta(seconds=age_seconds),
        event_name="PostToolUse",
        session_id=f"session-{agent_id}",
        cwd=cwd,
        tool_name="Bash",
        message="doing a thing",
        origin=origin,
        stale=stale,
    )


def test_antigravity_desktop_primary_action_opens_the_clicked_conversation():
    status = make_status(provider="antigravity", origin="Antigravity App")
    controller = sb.StatusBarController.alloc().init()
    controller.settings = AgentMonitorSettings()
    sender = sb.build_session_menu_item(status, datetime.now(timezone.utc), controller)
    assert sender.action() == "openSessionPrimary:"
    with patch.object(sb, "antigravity_access_missing", return_value=False), \
         patch.object(sb, "confirm_antigravity_access") as offer, \
         patch.object(controller.antigravity_open_queue, "submit") as submit:
        controller.openSessionPrimary_(sender)
    offer.assert_not_called()
    submit.assert_called_once_with(controller.open_antigravity_conversation, status.session_id, False)
    assert sb.default_session_open_target(replace(status, origin="Antigravity CLI"))[0] == "terminal"
    assert sb.default_session_open_target(replace(status, session_id=None)) is None


def test_antigravity_permission_choice_is_remembered_for_both_answers(tmp_path):
    status = make_status(provider="antigravity", origin="Antigravity App")
    for review in (False, True):
        path = tmp_path / str(review) / "settings.json"
        controller = sb.StatusBarController.alloc().init()
        controller.settings = sb.load_settings(path)
        with patch.object(sb, "antigravity_access_missing", return_value=True) as check, \
             patch.object(sb, "confirm_antigravity_access", return_value=review) as offer, \
             patch.object(sb, "save_settings", side_effect=lambda s: save_settings(s, path)), \
             patch.object(controller.antigravity_open_queue, "submit") as submit:
            controller.open_session(status, None, remember=False)
            assert submit.call_args.args[1:] == (status.session_id, review)
            controller.settings = sb.load_settings(path)
            controller.open_session(status, None, remember=False)
            assert submit.call_args.args[1:] == (status.session_id, False)
        check.assert_called_once()
        offer.assert_called_once()


def test_antigravity_opens_the_app_for_both_choices():
    controller = sb.StatusBarController.alloc().init()
    for review, action in ((False, "select"), (True, "request-and-select")):
        with patch.object(sb.subprocess, "run") as run, \
             patch.object(sb, "run_antigravity_helper", return_value="") as helper:
            controller.open_antigravity_conversation("example-chat", review)
        assert run.call_args.args[0] == ["/usr/bin/open", "-b", "com.google.antigravity"]
        helper.assert_called_once_with(action, "example-chat")


def make_snapshot(statuses=(), stale_statuses=()) -> MonitorSnapshot:
    now = datetime.now(timezone.utc)
    statuses = tuple(statuses)
    representative = statuses[0] if statuses else None
    return MonitorSnapshot(
        aggregate=AggregateStatus(
            mode=representative.mode if representative else AgentMode.IDLE_READY,
            active_count=len(statuses),
            stale_count=len(stale_statuses),
            representative=representative,
        ),
        statuses=statuses,
        stale_statuses=tuple(stale_statuses),
        sources=(SourceSpec("event-bus", Path("/tmp/does-not-exist.sock")),),
        collected_at=now,
    )


def walk_menu(menu: NSMenu):
    """Yield every item in a menu tree, descending into submenus."""
    for index in range(menu.numberOfItems()):
        item = menu.itemAtIndex_(index)
        yield item
        submenu = item.submenu()
        if submenu is not None:
            yield from walk_menu(submenu)


def make_device(
    name: str = "PULSEDOT",
    *,
    device_id: str | None = None,
    connected: bool = True,
) -> sb.StatusBarDevice:
    root = Path("/Volumes") / name
    return sb.StatusBarDevice(
        device_id=device_id or name.lower(),
        name=name,
        root=root,
        target=root / "leds.txt",
        connected=connected,
        display=sb.LED_DISPLAY_AGENT,
        brightness=255,
        reason="test",
    )


def walk_views(view: NSView):
    """Yield every view in a view tree."""
    yield view
    for subview in view.subviews():
        yield subview
        yield from walk_views(subview)


class StatusBarTestCase(unittest.TestCase):
    """Shared headless AppKit setup."""

    @classmethod
    def setUpClass(cls):
        # A shared application instance must exist before AppKit objects are
        # created. We never call run(), so this stays headless.
        #
        # Some CI runners have no window server. Skipping there beats a red
        # build, but set SIDEPULSE_REQUIRE_UI_TESTS=1 on any machine that is
        # supposed to have one, so the coverage cannot silently disappear.
        try:
            cls.app = NSApplication.sharedApplication()
            cls.controller = sb.StatusBarController.alloc().init()
        except Exception as exc:  # pragma: no cover - environment dependent
            if os.environ.get("SIDEPULSE_REQUIRE_UI_TESTS") == "1":
                raise
            raise unittest.SkipTest(f"AppKit unavailable in this session: {exc}")
        if cls.controller is None:
            raise unittest.SkipTest("StatusBarController could not be created")


class MenuBarVisibilityTests(StatusBarTestCase):
    def test_status_updates_keep_only_icon_with_accessible_state(self):
        controller = sb.StatusBarController.alloc().init()
        self.addCleanup(controller.stop_status_icon_animation)
        controller.status_item = Mock()
        button = NSButton.alloc().initWithFrame_(((0, 0), (22, 24)))
        button.setTitle_("")
        controller.status_item.button.return_value = button
        workspace = Mock()
        workspace.accessibilityDisplayShouldReduceMotion.return_value = False
        with patch.object(sb, "NSWorkspace") as workspace_class:
            workspace_class.sharedWorkspace.return_value = workspace
            for state in (sb.STATE_IDLE, sb.STATE_WORKING, sb.STATE_DONE, sb.STATE_ASK):
                controller.set_status(state)
                if state == sb.STATE_IDLE:
                    self.addCleanup(controller.status_icon_renderer.close)
                self.assertEqual(button.title(), "")
                if state in (sb.STATE_WORKING, sb.STATE_ASK):
                    self.assertFalse(controller.status_icon_renderer.view.isHidden())
                else:
                    self.assertIsNotNone(button.image())
                label = f"SidePulse Agent Monitor: {state.label}"
                self.assertEqual(button.toolTip(), label)
                self.assertEqual(button.accessibilityLabel(), label)

    def test_hide_and_restore_preserve_controller_and_settings_window(self):
        controller = sb.StatusBarController.alloc().init()
        controller.status_item = Mock()
        controller.settings_window = sb.build_settings_window(controller)
        checkbox = controller.settings_buttons["show_menu_bar_icon"]
        monitor = controller.monitor
        with (
            patch.object(sb, "save_settings") as save,
            patch.object(sb.StatusBarController, "refresh_settings_window"),
        ):
            for visible in (False, True):
                checkbox.setState_(sb.NSOnState if visible else sb.NSOffState)
                controller.setMenuBarIconFromCheckbox_(checkbox)
                controller.status_item.setVisible_.assert_called_with(visible)
                self.assertEqual(save.call_args.args[0].show_menu_bar_icon, visible)
                self.assertEqual(controller.settings.show_menu_bar_icon, visible)
                self.assertIs(controller.monitor, monitor)
                self.assertIsNotNone(controller.settings_window)

    def test_external_settings_request_is_dispatched_to_main_thread(self):
        controller = Mock()
        sb.StatusBarController.schedule_open_settings(controller)
        controller.performSelectorOnMainThread_withObject_waitUntilDone_.assert_called_once_with(
            "openSettings:", None, False,
        )

    def test_finder_reopen_opens_settings(self):
        controller = sb.StatusBarController.alloc().init()
        with patch.object(sb.StatusBarController, "show_settings_window") as show:
            self.assertTrue(controller.applicationShouldHandleReopen_hasVisibleWindows_(
                None, False,
            ))
            show.assert_called_once_with()


class AdvancedAutosaveTests(StatusBarTestCase):
    def setUp(self):
        self.target = sb.StatusBarController.alloc().init()
        self.target.settings_window = sb.build_settings_window(self.target)
        self.window = self.target.settings_window
        self.tabs = next(
            view for view in self.window.contentView().subviews()
            if hasattr(view, "numberOfTabViewItems")
        )
        self.tabs.selectTabViewItemWithIdentifier_("behavior")
        for key, value in (
            ("session_timeout_minutes", "60"),
            ("sleep_prevention_min_battery_percent", "20"),
        ):
            self.target.settings_fields[key].setStringValue_(value)
        self.saved = []
        for context in (
            patch.object(sb, "save_settings", side_effect=self.saved.append),
            patch.object(sb.StatusBarController, "reload_monitor"),
            patch.object(sb.StatusBarController, "refresh_settings_window"),
            patch.object(sb.StatusBarController, "refresh_"),
        ):
            context.start()
            self.addCleanup(context.stop)

    def edit(self, key, value):
        field = self.target.settings_fields[key]
        field.selectText_(None)
        editor = field.currentEditor()
        self.assertIsNotNone(editor)
        editor.setString_(value)

    def test_leaving_each_numeric_field_saves_without_a_button(self):
        for key, value, attribute, expected in (
            ("session_timeout_minutes", "15", "session_timeout_seconds", 900),
            ("sleep_prevention_min_battery_percent", "30", "sleep_prevention_min_battery_percent", 30),
        ):
            self.edit(key, value)
            self.window.makeFirstResponder_(None)
            self.assertEqual(getattr(self.saved[-1], attribute), expected)
        self.assertEqual(len(self.saved), 2)

    def test_hide_sessions_on_exit_is_off_by_default_and_saves(self):
        checkbox = self.target.settings_buttons["hide_sessions_on_exit"]
        self.assertFalse(sb.AgentMonitorSettings().hide_sessions_on_exit)
        self.assertEqual(checkbox.state(), sb.NSOffState)
        checkbox.performClick_(None)
        self.assertTrue(self.saved[-1].hide_sessions_on_exit)
        checkbox.performClick_(None)
        self.assertFalse(self.saved[-1].hide_sessions_on_exit)

    def test_dark_hours_tab_saves_times_start_days_and_alerts(self):
        self.tabs.selectTabViewItemWithIdentifier_("dark_hours")
        controls = self.target.settings_fields["dark_hours"]
        self.assertFalse(sb.checkbox_is_on(controls["enabled"]))
        self.assertEqual(sb.dark_hours_picker_minute(controls["end"]), 390)
        self.assertTrue(all(sb.checkbox_is_on(day) for day in controls["weekdays"]))
        controls["enabled"].performClick_(None)
        picker = controls["start"]
        picker.setDateValue_(sb.NSDate.dateWithTimeIntervalSince1970_(23 * 3600))
        picker.sendAction_to_(picker.action(), picker.target())
        controls["weekdays"][0].performClick_(None)
        controls["allow_error"].performClick_(None)
        self.assertEqual(self.saved[-1].dark_hours, sb.DarkHours(
            enabled=True, start_minute=1380, weekdays=tuple(range(1, 7)), allow_error=True,
        ))

    def test_menu_hides_exits_only_when_enabled(self):
        from sidepulse.program_adapter import hook_report
        from sidepulse.program_presentation import ProgramMonitor
        from sidepulse.program_status import ProgramState, SESSION_CLOSED_EVENT

        state = ProgramState(publisher="exit-check")
        for provider, event, session in (
            ("claude", "SessionEnd", "claude-exited"),
            ("junie", "SessionEnd", "junie-exited"),
            ("claude", "Stop", "turn-finished"),
        ):
            state.submit(hook_report(provider, {"session_id": session, "hook_event_name": event}))
        session = "herdr-closed"
        working = hook_report("claude", {"session_id": session, "hook_event_name": "UserPromptSubmit"})
        state.submit(working)
        state.submit({"v": 1, "type": "program_status", "scope": working["scope"],
                      "status": {"state": "clear"}, "context": {"event_name": SESSION_CLOSED_EVENT}})

        snapshot = ProgramMonitor(state).snapshot()
        default = sb.AgentMonitorSettings()
        assert {row.session_id for row in sb.recent_statuses(snapshot, default)} == {
            "claude-exited", "junie-exited", "turn-finished", "herdr-closed",
        }
        assert [row.session_id for row in sb.recent_statuses(
            snapshot, default.with_hide_sessions_on_exit(True),
        )] == ["turn-finished"]

    def test_switching_tabs_commits_the_active_field(self):
        self.edit("session_timeout_minutes", "10")
        self.tabs.selectTabViewItemWithIdentifier_("agents")
        self.assertEqual(self.saved[-1].session_timeout_seconds, 600)

    def test_closing_window_commits_the_active_field(self):
        self.edit("session_timeout_minutes", "5")
        self.assertTrue(self.target.windowShouldClose_(self.window))
        self.assertEqual(self.saved[-1].session_timeout_seconds, 300)

    def test_invalid_input_keeps_last_saved_setting(self):
        original = self.target.settings
        for value in ("oops", "nan", "inf"):
            self.edit("session_timeout_minutes", value)
            self.window.makeFirstResponder_(None)
            self.assertEqual(self.target.settings, original)
        self.assertEqual(self.saved, [])


class SelectorWiringTests(StatusBarTestCase):
    """Menu and button actions are strings; a rename must not go unnoticed."""

    def selector_literals(self, path: Path) -> set[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        return {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and SELECTOR_LITERAL.match(node.value)
        }

    def test_every_selector_literal_resolves(self):
        """Every selector-shaped string in the UI must exist on a real class.

        Catches the "renamed the handler, forgot the menu entry" bug, which
        only surfaces when a user clicks the item and the app dies.
        """
        sources = [
            REPO_ROOT / "src/sidepulse/status_bar.py",
            REPO_ROOT / "src/sidepulse/virtual_device.py",
        ]
        classes = target_classes()
        unresolved = []
        for path in sources:
            for selector in sorted(self.selector_literals(path)):
                if selector in {item[1] for item in sb.STANDARD_EDIT_MENU_ITEMS}:
                    continue
                if not any(c.instancesRespondToSelector_(selector) for c in classes):
                    unresolved.append(f"{path.relative_to(REPO_ROOT)}: {selector}")
        self.assertEqual(
            [],
            unresolved,
            "Selectors with no implementation:\n  " + "\n  ".join(unresolved),
        )

    def test_scan_finds_the_selectors_we_expect(self):
        """Guard the guard: a regex that matches nothing would pass silently."""
        found = self.selector_literals(REPO_ROOT / "src/sidepulse/status_bar.py")
        for expected in ("openSettings:", "openSetup:", "quit:", "refresh:"):
            self.assertIn(expected, found)

    def test_controller_implements_application_delegate_hook(self):
        self.assertTrue(
            sb.StatusBarController.instancesRespondToSelector_(
                "applicationDidFinishLaunching:"
            )
        )


class FirmwareMenuTests(StatusBarTestCase):
    def setUp(self):
        self.device = make_device()
        self.firmware_device = FirmwareDevice(self.device.root, "dot", "1.1.0", "SPD-123", 5)
        self.controller.firmware_status = {}
        self.controller.firmware_messages = {}
        self.controller.firmware_upgrade_root = None

    def menu(self, status=None, device=None):
        if status is not None:
            self.controller.firmware_status[self.device.root] = status
        return sb.build_device_menu_item(device or self.device, self.controller).submenu()

    def test_outdated_device_shows_version_and_wired_upgrade(self):
        menu = self.menu(FirmwareStatus(self.firmware_device, "1.1.14"))
        titles = [item.title() for item in walk_menu(menu)]
        self.assertIn("Firmware 1.1.0 · Dot rev5", titles)
        upgrade = next(item for item in walk_menu(menu) if item.title() == "Upgrade to 1.1.14…")
        self.assertEqual(str(upgrade.action()), "upgradeFirmware:")
        self.assertEqual(upgrade.representedObject(), str(self.device.root))
        self.assertTrue(upgrade.target().respondsToSelector_(upgrade.action()))

    def test_equal_or_newer_firmware_has_no_upgrade(self):
        for latest in ("1.1.0", "1.0.5"):
            menu = self.menu(FirmwareStatus(self.firmware_device, latest))
            titles = [item.title() for item in walk_menu(menu)]
            self.assertIn("Firmware up to date", titles)
            self.assertFalse(any(title.startswith("Upgrade to") for title in titles))

    def test_offline_keeps_installed_version_and_reports_check_failure(self):
        menu = self.menu(FirmwareStatus(self.firmware_device, error="offline"))
        items = {item.title(): item for item in walk_menu(menu)}
        self.assertIn("Firmware 1.1.0 · Dot rev5", items)
        self.assertIn("Firmware update check unavailable", items)
        self.assertEqual(items["Firmware update check unavailable"].toolTip(), "offline")
        self.assertNotIn("Firmware up to date", items)

    def test_disconnected_and_virtual_devices_have_no_firmware_actions(self):
        for device in (make_device(connected=False), make_device(device_id=sb.VIRTUAL_DEVICE_ID)):
            titles = [item.title() for item in walk_menu(self.menu(device=device))]
            self.assertFalse(any(title.startswith(("Firmware", "Upgrade to")) for title in titles))

    def test_updating_message_hides_duplicate_offer(self):
        self.controller.firmware_upgrade_root = self.device.root
        self.controller.firmware_messages[self.device.root] = ("Updating firmware…", "Keep the device connected")
        titles = [item.title() for item in walk_menu(self.menu(FirmwareStatus(self.firmware_device, "1.1.14")))]
        self.assertIn("Updating firmware…", titles)
        self.assertFalse(any(title.startswith("Upgrade to") for title in titles))

    def test_click_checks_connection_and_starts_only_one_worker(self):
        status = FirmwareStatus(self.firmware_device, "1.1.14")
        menu = self.menu(status)
        sender = next(item for item in walk_menu(menu) if item.title().startswith("Upgrade to"))
        with patch.object(sb.StatusBarController, "status_bar_devices", return_value=[self.device]), patch.object(
            sb.StatusBarController, "close_status_menu",
        ), patch.object(sb.StatusBarController, "rebuild_firmware_menu"), patch.object(sb.threading, "Thread") as thread:
            self.controller.upgradeFirmware_(sender)
            self.controller.upgradeFirmware_(sender)
            thread.assert_called_once()
            self.assertEqual(thread.call_args.kwargs["args"], (status,))
        self.controller.firmware_upgrade_root = None
        with patch.object(sb.StatusBarController, "status_bar_devices", return_value=[]), patch.object(sb.threading, "Thread") as thread:
            self.controller.upgradeFirmware_(sender)
            thread.assert_not_called()

    def test_worker_reports_transfer_and_failure_on_main_thread(self):
        status = FirmwareStatus(self.firmware_device, "1.1.14")
        for error in (None, OSError("read-only drive")):
            dispatch = Mock()
            target = SimpleNamespace(performSelectorOnMainThread_withObject_waitUntilDone_=dispatch)
            with patch.object(sb, "install_update", side_effect=error):
                sb.StatusBarController.upgrade_firmware_worker(target, status)
                selector, payload, wait = dispatch.call_args.args
                self.assertEqual(selector, "handleFirmwareUpgrade:")
                self.assertEqual(payload[0], str(self.device.root))
                self.assertEqual(payload[2], error is None)
                self.assertIn("reconnect" if error is None else "read-only drive", payload[1])
                self.assertFalse(wait)

    def test_version_checks_run_in_one_background_worker(self):
        self.controller.firmware_check_in_flight = False
        self.controller.firmware_roots = ()
        with patch.object(sb.StatusBarController, "status_bar_devices", return_value=[self.device]), patch.object(
            sb.threading, "Thread",
        ) as thread, patch.object(self.controller.firmware_reader, "read") as read:
            self.controller.check_firmware()
            self.controller.check_firmware()
            self.controller.firmware_check_in_flight = False
            with patch.object(sb.time, "monotonic", return_value=1_000_000):
                self.controller.check_firmware()  # Time passing alone never rereads a device.
            thread.assert_called_once()
            self.assertEqual(thread.call_args.kwargs["args"], ((self.device.root,),))
            read.assert_not_called()
        self.controller.firmware_check_in_flight = False


class MenuBuildTests(StatusBarTestCase):
    """build_menu must produce a wired, clickable menu for any snapshot."""

    def setUp(self):
        # Real device discovery would make these tests depend on whatever
        # hardware happens to be plugged in.
        self.controller.monitor.devices = []
        link_patcher = patch.object(sb, "load_ios_links", return_value=())
        self.load_ios_links = link_patcher.start()
        self.addCleanup(link_patcher.stop)

    def test_unavailable_daemon_menu_keeps_recovery_settings_and_quit(self):
        menu = sb.build_error_menu(RuntimeError('offline'), self.controller)
        actions = {item.title(): str(item.action()) for item in menu.itemArray() if item.action() is not None}
        self.assertEqual(actions, {'Restart daemon': 'restartDaemon:', 'Settings...': 'openSettings:', 'Quit': 'quit:'})

    def test_device_failure_is_visible_without_changing_session_state(self):
        device = make_device()
        snapshot = make_snapshot([make_status()])
        error = 'Built-in animation is missing: cyan-roll-2.LED'
        with patch.object(self.controller, 'status_bar_devices', return_value=[device]), \
             patch.object(self.controller, 'device_errors', {device.device_id:error}):
            menu = sb.build_menu(snapshot, sb.STATE_WORKING, self.controller)
            titles = [item.title() for item in walk_menu(menu)]
            self.assertIn('Devices — LED output failed', titles)
            warning = next(item for item in menu.itemArray() if item.title() == '⚠ ' + device.name)
            self.assertEqual(warning.toolTip(), error)
            self.assertIn(error, titles)
            self.assertEqual(snapshot.aggregate.mode, AgentMode.WORKING)
            self.controller.device_errors.clear()
            menu = sb.build_menu(snapshot, sb.STATE_WORKING, self.controller)
            titles = [item.title() for item in walk_menu(menu)]
            self.assertIn('Devices', titles)
            self.assertIn(device.name, titles)
            self.assertNotIn(error, titles)

    def test_disconnected_device_does_not_show_old_output_failure(self):
        device = make_device(connected=False)
        with patch.object(self.controller, 'status_bar_devices', return_value=[device]), \
             patch.object(self.controller, 'device_errors', {device.device_id:'Old failure'}):
            menu = sb.build_menu(make_snapshot(), sb.STATE_IDLE, self.controller)
        titles = [item.title() for item in walk_menu(menu)]
        self.assertIn('Devices', titles)
        self.assertIn(device.name, titles)
        self.assertNotIn('Old failure', titles)

    def test_menu_header_shows_version_build_date_and_main_update(self):
        build = sb.BuildInfo('0.2.4.dev15+g4735acb1f', '4735acb1f', '2026-10-24T12:30:00Z')
        with patch.object(self.controller, 'app_build', build), patch.object(
            self.controller.monitor, 'runtime', {'app_update': {'status': 'available'}}
        ):
            for menu in (sb.build_menu(make_snapshot(), sb.STATE_IDLE, self.controller),
                         sb.build_error_menu(RuntimeError('offline'), self.controller)):
                header = menu.itemAtIndex_(0)
                self.assertEqual(header.title(), 'SidePulse  0.2.4.dev15 · ' + build.date_label().split()[1] + ' · Update available')
                self.assertTrue(menu.itemAtIndex_(1).isSeparatorItem())
                self.assertEqual(header.toolTip(), build.version + '\n' + build.date_label() + '\nUpdate available from GitHub main…')
                self.assertEqual(str(header.action()), 'openAppUpdates:')
                font, _ = header.attributedTitle().attribute_atIndex_effectiveRange_(sb.NSFontAttributeName, len('SidePulse  '), None)
                self.assertEqual(font.pointSize(), 11)
                self.assert_menu_is_wired(menu)
            with patch.object(sb, 'open_url') as open_url:
                self.controller.openAppUpdates_(None)
                open_url.assert_called_once_with(sb.GITHUB_MAIN_URL)

    def test_session_options_offer_the_daemon_supplied_mobile_link(self):
        from dataclasses import replace
        status = replace(make_status(), session_link='sidepulse://sessions?publisher=mac&scope=s')
        menu = sb.build_session_options_menu(status, datetime.now(timezone.utc), self.controller)
        link = next(item for item in menu.itemArray() if item.title() == 'Copy mobile session link')
        self.assertEqual(str(link.action()), 'copySessionLink:')
        self.assertEqual(link.representedObject(), status.session_link)

    def test_storage_disabled_dot_is_connected_and_menu_controls_use_usb(self):
        root = Path('/dev/sidepulse-usb/Dot-002-001')
        self.controller.monitor.devices = [sb.DeviceCandidate(
            root, root, 'USB control; storage off', 'sidepulse-usb:SPD-000006',
        )]
        with patch.object(sb, 'save_settings'):
            devices = self.controller.status_bar_devices(remember=False)
        dot = next(device for device in devices if device.root == root)
        self.assertTrue(dot.connected)
        self.assertEqual(dot.name, 'SidePulse Dot')
        self.assertEqual(dot.target, root)
        self.assertEqual(dot.device_id, 'sidepulse-usb:SPD-000006')
        item = sb.build_device_menu_item(dot, self.controller)
        self.assertEqual(item.state(), 1)
        titles = [entry.title() for entry in walk_menu(item.submenu())]
        self.assertIn('Agent Status', titles)
        self.assertIn('Battery Level', titles)


    def assert_menu_is_wired(self, menu: NSMenu):
        for item in walk_menu(menu):
            if item.submenu() is not None:
                continue  # AppKit owns submenuAction: on parent items
            action = item.action()
            if action is None:
                continue
            selector = action if isinstance(action, str) else action.decode()
            target = item.target()
            if target is None:
                # Nil-targeted items go up the responder chain; the controller
                # is the app delegate, so it must still implement the action.
                self.assertTrue(
                    any(c.instancesRespondToSelector_(selector) for c in target_classes()),
                    f"menu item {item.title()!r} has unroutable action {selector}",
                )
                continue
            self.assertTrue(
                target.respondsToSelector_(selector),
                f"menu item {item.title()!r} targets {target} "
                f"which does not implement {selector}",
            )

    def test_empty_snapshot_builds_menu(self):
        menu = sb.build_menu(make_snapshot(), sb.STATE_IDLE, self.controller)
        self.assertGreater(menu.numberOfItems(), 0)
        titles = [item.title() for item in walk_menu(menu)]
        self.assertIn("No recent sessions", titles)
        self.assert_menu_is_wired(menu)

    def test_populated_snapshot_builds_menu(self):
        snapshot = make_snapshot(
            statuses=[
                make_status(agent_id="a", display_name="alpha"),
                make_status(agent_id="b", display_name="beta", provider="codex"),
            ]
        )
        menu = sb.build_menu(snapshot, sb.STATE_WORKING, self.controller)
        titles = " ".join(item.title() for item in walk_menu(menu))
        self.assertNotIn("No recent sessions", titles)
        self.assert_menu_is_wired(menu)

    def test_remote_herdr_rows_are_visible_when_local_agent_list_is_full(self):
        locals = [make_status(agent_id=f"local-{i}") for i in range(15)]
        remote = make_status(agent_id="remote", origin="Herdr · Workbox · Disconnected",
                             display_name="Remote project", mode=AgentMode.IDLE_READY)
        snapshot = make_snapshot(statuses=[*locals, remote])
        menu = sb.build_menu(snapshot, sb.STATE_WORKING, self.controller)
        self.assertIn("Remote Herdr", [item.title() for item in menu.itemArray()])
        item, = [item for item in menu.itemArray()
                 if isinstance(item.representedObject(), AgentStatus) and item.representedObject() == remote]
        self.assertIn("Workbox · Disconnected", item.title())
        self.assertIsNone(item.action())
        self.assertEqual(len(sb.recent_statuses(snapshot)), 10)

    def test_menu_builds_for_every_agent_mode(self):
        for mode in AgentMode:
            with self.subTest(mode=mode.value):
                snapshot = make_snapshot(statuses=[make_status(mode=mode)])
                menu = sb.build_menu(snapshot, sb.STATE_WORKING, self.controller)
                self.assertGreater(menu.numberOfItems(), 0)
                self.assert_menu_is_wired(menu)

    def test_menu_builds_for_every_provider(self):
        for provider in ("claude", "codex", "grok", "unknown-provider"):
            with self.subTest(provider=provider):
                snapshot = make_snapshot(statuses=[make_status(provider=provider)])
                menu = sb.build_menu(snapshot, sb.STATE_IDLE, self.controller)
                self.assert_menu_is_wired(menu)

    def test_menu_handles_colliding_session_titles(self):
        """Two sessions with the same name must still produce distinct rows."""
        snapshot = make_snapshot(
            statuses=[
                make_status(agent_id="a", display_name="same", cwd="/one"),
                make_status(agent_id="b", display_name="same", cwd="/two"),
            ]
        )
        menu = sb.build_menu(snapshot, sb.STATE_WORKING, self.controller)
        self.assert_menu_is_wired(menu)

    def test_same_project_with_synthetic_ids_has_distinct_menu_rows(self):
        rows = [replace(make_status(agent_id=key, display_name="same", cwd=None),
                        session_id=f"program:{key * 64}") for key in ("a", "b")]
        menu = sb.build_menu(make_snapshot(rows), sb.STATE_WORKING, self.controller)
        titles = {item.title() for item in menu.itemArray() if isinstance(item.representedObject(), AgentStatus)}
        self.assertEqual(titles, {"same (aaaaaaaa)", "same (bbbbbbbb)"})

    def test_t3_session_title_keeps_its_colon_without_a_project(self):
        status = make_status(
            provider="codex", display_name="Fix: welcome screen", cwd=None, origin="Codex in T3 Code",
        )
        self.assertEqual(sb.native_session_menu_title(status), "Fix: welcome screen")

    def test_pending_question_is_menu_title_and_session_name_returns_when_resolved(self):
        question = "What would you most like to improve in Cardflow?"
        status = replace(make_status(
            provider="codex", display_name="Explain the Project’s Purpose", cwd=None,
            mode=AgentMode.WAITING_FOR_INPUT,
        ), message=question)
        item = sb.build_session_menu_item(status, datetime.now(timezone.utc), self.controller)
        self.assertEqual(str(item.title()), question)
        self.assertIn("Explain the Project’s Purpose", str(item.toolTip()))
        self.assertEqual(item.representedObject(), status)
        self.assertIn(status.session_id[:8], sb.native_session_menu_title(status, disambiguate=True))
        self.assertEqual(
            sb.native_session_menu_title(replace(status, mode=AgentMode.COMPLETED)),
            "Explain the Project’s Purpose",
        )

    def test_menu_handles_hostile_session_names(self):
        """Session titles come from user directories and must not break layout."""
        for name in ("", " ", "a" * 500, "emoji 🚀 name", "with\nnewline", "%s %d {}"):
            with self.subTest(name=repr(name)):
                snapshot = make_snapshot(statuses=[make_status(display_name=name)])
                menu = sb.build_menu(snapshot, sb.STATE_WORKING, self.controller)
                self.assertGreater(menu.numberOfItems(), 0)

    def test_menu_includes_core_actions(self):
        menu = sb.build_menu(make_snapshot(), sb.STATE_IDLE, self.controller)
        titles = [item.title() for item in walk_menu(menu)]
        for expected in ("Settings...", "Quit"):
            self.assertIn(expected, titles)
        self.assertNotIn("Setup...", titles)

    def test_menu_shows_linked_iphone_as_connected_device(self):
        link = sb.IOSLink(
            "Peter's iPhone",
            "a" * 64,
            server="https://bridge.sidepulse.io",
        )
        self.load_ios_links.return_value = (link,)

        menu = sb.build_menu(make_snapshot(), sb.STATE_IDLE, self.controller)
        item = next(
            menu.itemAtIndex_(index)
            for index in range(menu.numberOfItems())
            if menu.itemAtIndex_(index).title() == "Peter's iPhone"
        )

        self.assertEqual(item.state(), 1)
        submenu_titles = [
            item.submenu().itemAtIndex_(index).title()
            for index in range(item.submenu().numberOfItems())
            if item.submenu().itemAtIndex_(index).title()
        ]
        self.assertIn("Forward sessions", submenu_titles)
        self.assertNotIn("Agent Status", submenu_titles)
        self.assertNotIn("Manual", submenu_titles)
        self.assertNotIn("Battery Level", submenu_titles)
        self.assertIn("Linked phone", submenu_titles)
        self.assertIn("ID aaaaaaaaaaaa", submenu_titles)
        self.assertIn("Remove phone...", submenu_titles)
        self.assertNotIn("Brightness 100%", submenu_titles)

    def test_phone_sync_menu_toggle_persists_without_sending_colors(self):
        from sidepulse.settings import load_settings, save_settings
        link = sb.IOSLink("Session phone", "b" * 64, status_protocol=2)
        device = sb.StatusBarDevice(device_id=sb.linked_phone_device_id(link), name=link.name,
            root=Path("ios/phone"), target=Path("ios/phone"), connected=True,
            display="custom", remote_link=link)
        target = SimpleNamespace(settings=AgentMonitorSettings(), set_settings_message=Mock(), refresh_=Mock())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            with patch("sidepulse.status_bar.save_settings", side_effect=lambda settings: save_settings(settings, path)), patch("sidepulse.status_bar.send_ios_program") as send:
                for expected in (False, True):
                    menu = sb.build_device_menu_item(device, target).submenu()
                    toggle = menu.itemAtIndex_(0)
                    self.assertEqual(toggle.title(), "Forward sessions")
                    self.assertTrue(toggle.isEnabled())
                    self.assertEqual(toggle.state(), int(not expected))
                    sb.StatusBarController.toggle_phone_session_sync(target, str(toggle.representedObject()))
                    self.assertEqual(load_settings(path).sync_sessions_to_phone(link.link_id), expected)
                send.assert_not_called()

    def test_remove_linked_iphone_requires_confirmation_and_deletes_link(self):
        link = sb.IOSLink("Peter's iPhone", "a" * 64)
        target = SimpleNamespace(
            linked_phone_links=lambda: (link,),
            settings=AgentMonitorSettings(),
            set_settings_message=Mock(),
            reset_led_controllers_for_device=Mock(),
            refresh_settings_window=Mock(),
            refresh_=Mock(),
        )
        with (
            patch("sidepulse.status_bar.confirm_linked_phone_removal", return_value=True),
            patch("sidepulse.status_bar.remove_ios_link", return_value=link) as remove_link,
            patch("sidepulse.status_bar.save_settings"),
        ):
            sb.StatusBarController.remove_linked_phone(target, link.token)

        remove_link.assert_called_once_with(link.token)
        target.reset_led_controllers_for_device.assert_called_once_with(
            sb.linked_phone_device_id(link)
        )
        target.refresh_.assert_called_once_with(None)

    def test_remove_linked_iphone_cancel_keeps_link(self):
        link = sb.IOSLink("Peter's iPhone", "a" * 64)
        target = SimpleNamespace(
            linked_phone_links=lambda: (link,),
        )
        with (
            patch("sidepulse.status_bar.confirm_linked_phone_removal", return_value=False),
            patch("sidepulse.status_bar.remove_ios_link") as remove_link,
        ):
            sb.StatusBarController.remove_linked_phone(target, link.token)

        remove_link.assert_not_called()

    def test_recent_statuses_are_capped(self):
        """The menu must not grow unbounded with session count."""
        snapshot = make_snapshot(
            statuses=[make_status(agent_id=f"a{i}") for i in range(50)]
        )
        self.assertLessEqual(len(sb.recent_statuses(snapshot)), 12)


class WindowBuildTests(StatusBarTestCase):
    """Settings and setup windows construct hundreds of views; a crash is a crash."""

    def assert_controls_are_wired(self, window: NSWindow):
        content = window.contentView()
        self.assertIsNotNone(content)
        for view in walk_views(content):
            if not isinstance(view, NSControl):
                continue
            action = view.action()
            if action is None:
                continue
            selector = action if isinstance(action, str) else action.decode()
            target = view.target()
            if target is None:
                self.assertTrue(
                    any(c.instancesRespondToSelector_(selector) for c in target_classes()),
                    f"control has unroutable action {selector}",
                )
                continue
            self.assertTrue(
                target.respondsToSelector_(selector),
                f"control targets {target} which does not implement {selector}",
            )

    def test_reopening_the_app_opens_the_menu_or_settings_when_the_icon_is_hidden(self):
        clicks = []
        button = SimpleNamespace(performClick_=clicks.append)
        visible = [True]
        self.controller.status_item = SimpleNamespace(isVisible=lambda: visible[0], button=lambda: button)
        with (
            patch.object(sb.StatusBarController, "show_settings_window") as settings,
            patch.object(sb.StatusBarController, "refresh_"),
        ):
            self.assertTrue(self.controller.applicationShouldHandleReopen_hasVisibleWindows_(None, False))
            self.assertEqual(clicks, [None])
            settings.assert_not_called()
            visible[0] = False
            self.controller.show_status_menu()
            self.assertEqual(clicks, [None])
            settings.assert_called_once_with()

    def test_settings_window_builds(self):
        window = sb.build_settings_window(self.controller)
        self.assertIsNotNone(window)
        self.assertTrue(window.title())
        self.assertEqual(window.contentView().frame().size.height, sb.SETTINGS_AGENTS_WINDOW_HEIGHT)
        self.assertIn("cursor_hook_status", self.controller.settings_fields)
        aligned_fields = (
            "codex_hook_status",
            "claude_hook_status",
            "grok_hook_status",
            "cursor_hook_status",
            "junie_hook_status",
            "opencode_hook_status",
            "herdr_hook_status",
            "t3code_status",
            "chatgpt_cloud_status",
            "t3code_session_opener",
            "codex_session_opener",
            "claude_session_opener",
            "grok_session_opener",
            "junie_session_opener",
        )
        self.assertEqual(
            {
                self.controller.settings_fields[name].frame().origin.x
                for name in aligned_fields
            },
            {130.0},
        )
        self.assert_controls_are_wired(window)

    def test_claude_cloud_row_offers_setup_and_copies_the_prompt(self):
        window = sb.build_settings_window(self.controller)
        # walk_views visits nested views more than once.
        buttons = list({id(view): view for view in walk_views(window.contentView())
                        if isinstance(view, sb.NSButton) and str(view.action()) == "setUpClaudeCloud:"}.values())
        self.assertEqual([str(button.title()) for button in buttons], ["Set Up…"])
        # It sits in the same column as every Install button.
        install = next(view for view in walk_views(window.contentView())
                       if isinstance(view, sb.NSButton) and str(view.action()) == "installClaudeHooks:")
        self.assertEqual(buttons[0].frame().origin.x, install.frame().origin.x)
        self.assertEqual(buttons[0].frame().size.width, install.frame().size.width)

        with (patch.object(sb, "claude_cloud_setup_prompt", return_value="the prompt"),
              patch.object(sb, "show_claude_cloud_setup", return_value=True) as shown,
              patch.object(sb, "NSPasteboard") as pasteboard):
            self.controller.setUpClaudeCloud_(None)
        shown.assert_called_once_with("the prompt")
        pasteboard.generalPasteboard().setString_forType_.assert_called_once_with(
            "the prompt", sb.NSPasteboardTypeString)

        with (patch.object(sb, "claude_cloud_setup_prompt", return_value="the prompt"),
              patch.object(sb, "show_claude_cloud_setup", return_value=False),
              patch.object(sb, "NSPasteboard") as pasteboard):
            self.controller.setUpClaudeCloud_(None)
        pasteboard.generalPasteboard.assert_not_called()

    def test_claude_cloud_dialog_shows_the_prompt_and_offers_to_copy_it(self):
        alert = sb.claude_cloud_setup_alert("the prompt")
        self.assertEqual([str(button.title()) for button in alert.buttons()], ["Copy Prompt", "Close"])
        self.assertEqual(str(alert.accessoryView().documentView().string()), "the prompt")
        self.assertFalse(alert.accessoryView().documentView().isEditable())

    def test_claude_cloud_prompt_uses_this_macs_link_code(self):
        from sidepulse.relay import RelayConfig
        config = RelayConfig(server="https://bridge.sidepulse.io", receiver_channel="a" * 22)
        with patch("sidepulse.relay.ensure_receiver_config", return_value=config):
            prompt = sb.claude_cloud_setup_prompt()
        self.assertIn(f"bash -s -- {'a' * 22}\n", prompt)
        self.assertIn("bridge.sidepulse.io", prompt)

    def test_t3_monitoring_status_uses_the_service_on_all_setup_surfaces(self):
        sb.build_settings_window(self.controller)
        sb.build_setup_window(self.controller)
        self.controller.refresh_t3_monitoring({"t3code": {
            "log_directory": "/service/t3/logs/provider",
            "log_directory_exists": True,
            "files_read": 1,
            "thread_links_available": True,
        }})
        expected = "Enabled · Reading provider logs"
        self.assertEqual(self.controller.setup_fields["t3code_status"].stringValue(), expected)
        for field in ("t3code_status", "t3code_diagnostics_status"):
            self.assertEqual(self.controller.settings_fields[field].stringValue(), expected)
        field = self.controller.settings_fields["t3code_log_directory"]
        self.assertEqual(field.toolTip(), "/service/t3/logs/provider")
        self.assertEqual(self.controller.settings_fields["t3code_links"].stringValue(), "Thread links: available")

    def test_phpstorm_terminal_click_focuses_ide(self):
        status = make_status(origin="Claude CLI in PhpStorm")
        with (
            patch.object(self.controller, "settings", AgentMonitorSettings()),
            patch("sidepulse.session_actions.installed_app_paths_for_bundle_id", return_value=("/ide",)),
            patch("sidepulse.session_actions.vscode_url_available", return_value=False),
            patch.object(sb, "claude_session_terminal") as terminal,
            patch.object(sb, "open_terminal_command") as resume,
            patch.object(sb.subprocess, "Popen") as launch,
        ):
            menu = sb.build_session_options_menu(status, datetime.now(timezone.utc), self.controller)
            self.assertEqual(menu.itemWithTitle_("Open in PhpStorm").state(), 1)
            self.assertIsNone(menu.itemWithTitle_("Open in VS Code"))
            self.controller.open_session(status, None, remember=False)

        launch.assert_called_once_with(["open", "-b", "com.jetbrains.PhpStorm"])
        terminal.assert_not_called()
        resume.assert_not_called()

    def test_open_junie_session_in_ide_uses_bundle_identifier_fallback(self):
        status = make_status(provider="junie", cwd="/tmp/junie-project")
        with (
            patch(
                "sidepulse.status_bar.session_open_target",
                return_value=(
                    "ide",
                    IdeOpenTarget("com.jetbrains.intellij", "/tmp/junie-project"),
                ),
            ),
            patch("sidepulse.status_bar.subprocess.Popen") as popen,
        ):
            self.controller.open_session(
                status,
                sb.SESSION_OPEN_JETBRAINS,
                remember=False,
            )

        popen.assert_called_once_with(
            ["open", "-b", "com.jetbrains.intellij", "/tmp/junie-project"]
        )

    def test_unavailable_junie_ide_preference_falls_back_to_terminal(self):
        status = make_status(
            provider="junie", cwd="/tmp/junie-project", origin="Junie in JetBrains IDE"
        )
        settings = AgentMonitorSettings().with_provider_session_open_action(
            "junie", sb.SESSION_OPEN_JETBRAINS
        )
        with (
            patch.object(self.controller, "settings", settings),
            patch("sidepulse.session_actions.jetbrains_launch_for_project", return_value=None) as resolve,
            patch("sidepulse.status_bar.open_terminal_command") as open_terminal,
        ):
            menu = sb.build_session_options_menu(
                status, datetime.now(timezone.utc), self.controller
            )
            self.assertEqual(menu.itemWithTitle_("Resume in Terminal").state(), 1)
            resolve.assert_called_once()
            resolve.reset_mock()

            self.controller.open_session(status, None, remember=False)

        resolve.assert_called_once()
        open_terminal.assert_called_once()

    def test_primary_herdr_click_never_opens_a_desktop_thread_or_resumes_a_copy(self):
        status = replace(
            make_status(provider="codex", origin="Herdr"), event_name="HerdrStatus",
            session_link="sidepulse://sessions?publisher=local&scope=herdr-" + "a" * 32 + "-" + "b" * 32,
        )
        sender = sb.build_session_menu_item(status, datetime.now(timezone.utc), self.controller)
        self.assertEqual(sender.toolTip(), "Open this session in Herdr.")
        settings = AgentMonitorSettings().with_provider_session_open_action("codex", sb.SESSION_OPEN_APP)
        with (
            patch.object(self.controller, "settings", settings),
            patch.object(sb, "focus_herdr_pane", return_value=(123, "host: project", "herdr terminal attach term_1")) as pane,
            patch.object(sb, "herdr_client_terminal") as client,
            patch.object(sb, "focus_agent_terminal", return_value=True) as focus,
            patch.object(sb, "open_terminal_command") as launch,
            patch.object(sb, "open_url") as browser,
        ):
            self.controller.openSessionPrimary_(sender)
            pane.assert_called_once_with(status, sb.live_pane_identity(status))
            client.assert_called_once_with(123, "host: project")
            focus.assert_called_once_with(client.return_value, provider="herdr")
            launch.assert_not_called()
            client.return_value = None
            self.controller.openSessionPrimary_(sender)
            self.assertEqual(launch.call_args.args, ("herdr terminal attach term_1",))
            pane.side_effect = ValueError("pane closed")
            self.controller.openSessionPrimary_(sender)
            self.assertEqual(launch.call_count, 1)
            browser.assert_not_called()

    def test_open_running_junie_session_uses_its_terminal_tab(self):
        status = make_status(provider="junie")
        terminal = sb.AgentTerminal("/dev/ttys028", sb.TERMINAL_APP_TERMINAL)
        settings = AgentMonitorSettings().with_provider_session_open_action(
            "junie", sb.SESSION_OPEN_JETBRAINS
        )
        with (
            patch.object(self.controller, "settings", settings),
            patch.object(sb, "junie_session_terminal", return_value=terminal),
            patch.object(sb, "run_osascript_bool", return_value=True) as focus,
            patch.object(sb, "open_terminal_command") as resume,
            patch.object(sb, "session_open_target") as resolve,
        ):
            self.controller.open_session(status, None, remember=False)

        script = focus.call_args.args[0]
        self.assertIn('tty of tabRef is "/dev/ttys028"', script)
        self.assertIn("set selected tab of windowRef to tabRef", script)
        self.assertNotIn("contents of tabRef", script)
        resolve.assert_not_called()
        resume.assert_not_called()

    def test_open_running_junie_session_does_not_resume_if_tab_cannot_be_focused(self):
        status = make_status(provider="junie")
        terminal = sb.AgentTerminal("/dev/ttys028", None)
        with (
            patch.object(sb, "junie_session_terminal", return_value=terminal),
            patch.object(sb, "open_terminal_command") as resume,
        ):
            self.controller.open_session(status, sb.SESSION_OPEN_TERMINAL, remember=False)

        resume.assert_not_called()

    def test_focus_running_junie_in_ghostty_matches_the_terminal_device(self):
        first = SimpleNamespace(tty=lambda: "/dev/ttys028")
        second = SimpleNamespace(tty=lambda: "ttys029")
        tab = SimpleNamespace(terminals=lambda: [first, second])
        window = SimpleNamespace(tabs=lambda: [tab])
        app = SimpleNamespace(isRunning=lambda: True, windows=lambda: [window])
        terminal = sb.AgentTerminal("/dev/ttys029", sb.TERMINAL_APP_GHOSTTY)
        with (
            patch.object(sb, "ghostty_application", return_value=app),
            patch.object(sb, "focus_ghostty_terminal") as focus,
        ):
            self.assertTrue(sb.focus_agent_terminal(terminal, provider="junie"))

        focus.assert_called_once_with(window, tab, second, app)

    def test_focus_running_junie_in_ghostty_1_3_requires_a_unique_exact_task_name(self):
        task_name = "Continue reviewing the complete task name even when the menu title is shortened"
        session = SimpleNamespace(task_name=task_name)
        terminal = sb.AgentTerminal("/dev/ttys029", sb.TERMINAL_APP_GHOSTTY)
        pane = SimpleNamespace(name=lambda: task_name)
        for other_name, should_focus in [(f"{task_name} 2", True), (task_name, False)]:
            with self.subTest(other_name=other_name):
                other = SimpleNamespace(name=lambda: other_name)
                tab = SimpleNamespace(terminals=lambda: [other, pane])
                window = SimpleNamespace(tabs=lambda: [tab])
                app = SimpleNamespace(
                    version=lambda: "1.3.1",
                    isRunning=lambda: True,
                    windows=lambda: [window],
                )
                with (
                    patch.object(sb, "ghostty_application", return_value=app),
                    patch.object(sb, "junie_session_info", return_value=session) as lookup,
                    patch.object(sb, "focus_ghostty_terminal") as focus,
                ):
                    self.assertEqual(
                        sb.focus_agent_terminal(terminal, provider="junie", session_id="junie-session"),
                        should_focus,
                    )
                lookup.assert_called_once_with("junie-session")
                if should_focus:
                    focus.assert_called_once_with(window, tab, pane, app)
                else:
                    focus.assert_not_called()

    def test_open_t3_hosted_claude_prefers_thread_over_running_terminal(self):
        link = "t3code://threads/environment-id/thread-id"
        self.controller.settings = self.controller.settings.with_provider_session_open_action(
            "claude", sb.SESSION_OPEN_APP
        )
        for origin in ("Claude in T3 Code", "Custom label"):
            with (
                self.subTest(origin=origin),
                patch.object(sb, "claude_session_terminal") as terminal_lookup,
                patch.object(sb, "open_url") as open_url,
            ):
                status = replace(make_status(provider="claude", origin=origin), t3_link=link)
                menu = sb.build_session_options_menu(status, datetime.now(timezone.utc), self.controller)
                self.assertEqual(menu.itemWithTitle_("Open in T3 Code").state(), 1)
                self.controller.open_session(status, None, remember=False)
                terminal_lookup.assert_not_called()
                open_url.assert_called_once_with(link)

    def test_open_running_claude_in_ghostty_1_3_requires_a_unique_pane_in_its_project(self):
        status = make_status(provider="claude", origin="Claude Code CLI")
        terminal = sb.AgentTerminal("/dev/ttys029", sb.TERMINAL_APP_GHOSTTY, "/work/project")
        pane = SimpleNamespace(name=lambda: "Claude Code", workingDirectory=lambda: "/work/project")
        for other_cwd, should_focus in [("/work/other", True), ("/work/project", False)]:
            with self.subTest(other_cwd=other_cwd):
                other = SimpleNamespace(name=lambda: "Claude Code", workingDirectory=lambda: other_cwd)
                tab = SimpleNamespace(terminals=lambda: [other, pane])
                window = SimpleNamespace(tabs=lambda: [tab])
                app = SimpleNamespace(
                    version=lambda: "1.3.1",
                    isRunning=lambda: True,
                    windows=lambda: [window],
                )
                with (
                    patch.object(sb, "claude_session_terminal", return_value=terminal),
                    patch.object(sb, "ghostty_application", return_value=app),
                    patch.object(sb, "focus_ghostty_terminal") as focus,
                    patch.object(sb, "open_terminal_command") as resume,
                ):
                    self.controller.open_session(status, None, remember=False)
                resume.assert_not_called()
                if should_focus:
                    focus.assert_called_once_with(window, tab, pane, app)
                else:
                    focus.assert_not_called()

    def test_open_junie_session_in_exact_ide_app_uses_app_path(self):
        status = make_status(provider="junie", cwd="/tmp/junie-project")
        with (
            patch(
                "sidepulse.status_bar.session_open_target",
                return_value=(
                    "ide",
                    IdeOpenTarget(
                        "com.jetbrains.intellij",
                        "/tmp/junie-project",
                        "/Applications/IntelliJ IDEA 2025.1.app",
                    ),
                ),
            ),
            patch("sidepulse.status_bar.subprocess.Popen") as popen,
        ):
            self.controller.open_session(
                status,
                sb.SESSION_OPEN_JETBRAINS,
                remember=False,
            )

        popen.assert_called_once_with(
            [
                "open",
                "-a",
                "/Applications/IntelliJ IDEA 2025.1.app",
                "/tmp/junie-project",
            ]
        )

    def test_advanced_settings_can_open_setup(self):
        window = sb.build_settings_window(self.controller)
        tab_view = next(
            view for view in window.contentView().subviews()
            if hasattr(view, "numberOfTabViewItems")
        )
        advanced = tab_view.tabViewItemAtIndex_(
            tab_view.indexOfTabViewItemWithIdentifier_("behavior")
        ).view()
        setup = next(
            view for view in walk_views(advanced)
            if isinstance(view, NSButton) and view.title() == "Open Setup…"
        )
        self.assertIn(setup.action(), ("openSetup:", b"openSetup:"))
        self.assertEqual(setup.target(), self.controller)

    def test_settings_window_resizes_for_compact_animations_tab(self):
        window = sb.build_settings_window(self.controller)
        self.controller.settings_window = window
        tab_view = next(
            view
            for view in window.contentView().subviews()
            if hasattr(view, "numberOfTabViewItems")
        )
        items = {
            str(tab_view.tabViewItemAtIndex_(index).identifier()):
            tab_view.tabViewItemAtIndex_(index)
            for index in range(tab_view.numberOfTabViewItems())
        }

        tab_view.selectTabViewItem_(items["animations"])
        self.assertEqual(
            window.contentView().frame().size.height,
            sb.SETTINGS_ANIMATIONS_WINDOW_HEIGHT,
        )
        self.assertEqual(
            window.contentView().frame().size.width,
            sb.SETTINGS_ANIMATIONS_WINDOW_WIDTH,
        )
        agent_animations = items["animations"].view()
        profile_label = next(
            view
            for view in agent_animations.subviews()
            if hasattr(view, "stringValue") and str(view.stringValue()) == "Profile"
        )
        profile_popup = self.controller.settings_fields["agent_animation_profile"]
        self.assertEqual(
            profile_label.frame().origin.y,
            profile_popup.frame().origin.y,
        )
        for view in agent_animations.subviews():
            frame = view.frame()
            self.assertGreaterEqual(frame.origin.x, 0)
            self.assertGreaterEqual(frame.origin.y, 0)
            self.assertLessEqual(
                frame.origin.x + frame.size.width,
                agent_animations.frame().size.width,
            )
            self.assertLessEqual(
                frame.origin.y + frame.size.height,
                agent_animations.frame().size.height,
            )

        tab_view.selectTabViewItem_(items["agents"])
        self.assertEqual(
            window.contentView().frame().size.height,
            sb.SETTINGS_AGENTS_WINDOW_HEIGHT,
        )
        self.assertEqual(
            window.contentView().frame().size.width,
            sb.SETTINGS_WINDOW_WIDTH,
        )

    def test_setup_window_builds(self):
        window = sb.build_setup_window(self.controller)
        self.assertIsNotNone(window)
        self.assertIn("herdr", self.controller.setup_buttons)
        self.assertIn("herdr_status", self.controller.setup_fields)
        self.assert_controls_are_wired(window)

    def test_custom_agent_animation_editor_builds(self):
        window = sb.build_agent_animation_editor_window(self.controller)
        self.assertIsNotNone(window)
        self.assertTrue(window.title())
        self.assertIsNotNone(self.controller.agent_animation_editor_name)
        self.assertIsNotNone(self.controller.agent_animation_editor_program)
        self.assertIsInstance(
            self.controller.agent_animation_editor_preview,
            vd.VirtualLedView,
        )
        self.assertTrue(self.controller.agent_animation_editor_preview.compact_preview)
        self.assertIs(
            self.controller.agent_animation_editor_program.delegate(),
            self.controller,
        )
        self.assertIn(
            "Show on Device",
            {
                str(view.title())
                for view in window.contentView().subviews()
                if hasattr(view, "title")
            },
        )
        self.assert_controls_are_wired(window)

    def test_custom_animation_editor_installs_native_edit_shortcuts(self):
        window = sb.build_agent_animation_editor_window(self.controller)
        edit_menu = sb.install_standard_edit_menu(self.app)
        self.assertIsNotNone(edit_menu)
        shortcuts = {
            str(edit_menu.itemAtIndex_(index).action()): str(
                edit_menu.itemAtIndex_(index).keyEquivalent()
            )
            for index in range(edit_menu.numberOfItems())
        }
        self.assertEqual(
            shortcuts,
            {
                "cut:": "x",
                "copy:": "c",
                "paste:": "v",
                "selectAll:": "a",
            },
        )
        count = self.app.mainMenu().numberOfItems()
        self.assertIs(sb.install_standard_edit_menu(self.app), edit_menu)
        self.assertEqual(self.app.mainMenu().numberOfItems(), count)
        self.assertIsNotNone(window)

    def test_custom_animation_editor_command_c_copies_selected_program(self):
        window = sb.build_agent_animation_editor_window(self.controller)
        program = self.controller.agent_animation_editor_program
        program.setString_("off 2s\ncopy me")
        program.setSelectedRange_((0, 6))
        window.makeFirstResponder_(program)
        pasteboard = NSPasteboard.generalPasteboard()
        pasteboard.clearContents()
        event = NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
            NSEventTypeKeyDown,
            (0, 0),
            NSEventModifierFlagCommand,
            0.0,
            window.windowNumber(),
            None,
            "c",
            "c",
            False,
            8,
        )

        self.assertTrue(program.performKeyEquivalent_(event))
        self.assertEqual(
            pasteboard.stringForType_(NSPasteboardTypeString),
            "off 2s",
        )

    def test_custom_agent_animation_editor_preview_updates_and_reports_errors(self):
        sb.build_agent_animation_editor_window(self.controller)
        sb.set_text_control_value(
            self.controller.agent_animation_editor_program,
            "#FF0000 1s pulse\nrepeat",
        )
        self.controller.refresh_agent_animation_editor_preview()
        preview = self.controller.agent_animation_editor_preview
        self.assertEqual(preview.current_program, "#FF0000 1s pulse\nrepeat")
        self.assertIsNone(preview.wasm_error)
        self.assertEqual(
            str(self.controller.agent_animation_editor_preview_status.stringValue()),
            "Updates as you type",
        )

        sb.set_text_control_value(self.controller.agent_animation_editor_program, "")
        self.controller.refresh_agent_animation_editor_preview()
        self.assertEqual(preview.current_program, "off")
        self.assertNotEqual(
            str(self.controller.agent_animation_editor_preview_status.stringValue()),
            "Updates as you type",
        )

    def test_edit_animation_clones_builtins_and_edits_custom_in_place(self):
        original_settings = self.controller.settings
        try:
            self.controller.settings = original_settings.with_agent_animation(
                AgentMode.WORKING,
                sb.AGENT_ANIMATION_KITT_RED,
            )
            self.controller.show_agent_animation_editor(
                AgentMode.WORKING.value,
                edit_selected=True,
            )
            self.assertEqual(
                str(self.controller.agent_animation_editor_window.title()),
                "Clone Built-in Animation",
            )
            self.assertIsNone(self.controller.agent_animation_editor_existing_id)
            self.assertEqual(
                str(self.controller.agent_animation_editor_name.stringValue()),
                "KITT Scanner Red Copy",
            )

            custom_id = "custom:purple-sweep"
            self.controller.settings = (
                original_settings.with_custom_agent_animation(
                    custom_id,
                    name="Purple Sweep",
                    program="#AA44FF 700ms pulse\nrepeat",
                ).with_agent_animation(AgentMode.WORKING, custom_id)
            )
            self.controller.show_agent_animation_editor(
                AgentMode.WORKING.value,
                edit_selected=True,
            )
            self.assertEqual(
                str(self.controller.agent_animation_editor_window.title()),
                "Edit Custom Animation",
            )
            self.assertEqual(
                self.controller.agent_animation_editor_existing_id,
                custom_id,
            )
            self.assertEqual(
                sb.text_control_value(self.controller.agent_animation_editor_program),
                "#AA44FF 700ms pulse\nrepeat",
            )
        finally:
            if self.controller.agent_animation_editor_window is not None:
                self.controller.agent_animation_editor_window.orderOut_(None)
            self.controller.settings = original_settings

    def test_saving_edited_custom_animation_persists_updated_program_to_disk(self):
        original_settings = self.controller.settings
        original_profile_id = self.controller.selected_agent_animation_profile_id
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            custom_id = "custom:working"
            initial = (
                original_settings.with_custom_agent_animation(
                    custom_id,
                    name="Working",
                    program="#00E5FF 500ms pulse\nrepeat",
                ).with_agent_animation(AgentMode.WORKING, custom_id)
            )
            sb.save_settings(initial, settings_path)
            self.controller.settings = sb.load_settings(settings_path)
            try:
                self.controller.show_agent_animation_editor(
                    AgentMode.WORKING.value,
                    edit_selected=True,
                )
                rainbow_program = "#FF0000 300ms\n#00FF00 300ms\n#0000FF 300ms\nrepeat"
                sb.set_field_value(
                    self.controller.agent_animation_editor_name,
                    "Working Rainbow",
                )
                sb.set_text_control_value(
                    self.controller.agent_animation_editor_program,
                    rainbow_program,
                )
                real_save_settings = sb.save_settings
                with (
                    patch.object(
                        sb,
                        "save_settings",
                        side_effect=lambda s: real_save_settings(s, settings_path),
                    ),
                    patch.object(self.controller, "refresh_"),
                ):
                    self.controller.save_custom_agent_animation()

                reloaded = sb.load_settings(settings_path)
                self.assertEqual(
                    reloaded.custom_agent_animations[custom_id].name,
                    "Working Rainbow",
                )
                self.assertEqual(
                    reloaded.agent_animation(AgentMode.WORKING).custom_program,
                    rainbow_program,
                )
            finally:
                if self.controller.agent_animation_editor_window is not None:
                    self.controller.agent_animation_editor_window.orderOut_(None)
                self.controller.settings = original_settings
                self.controller.selected_agent_animation_profile_id = original_profile_id

    def test_custom_editor_device_preview_applies_device_brightness(self):
        device = sb.StatusBarDevice(
            device_id="sidepulse",
            name="SidePulse",
            root=Path("/Volumes/SidePulse"),
            target=Path("/Volumes/SidePulse/LEDS.LED"),
            connected=True,
            display=sb.LED_DISPLAY_AGENT,
            brightness=128,
            reason="test",
        )
        program = "brightness 200\n#FF0000 1s pulse\nrepeat"
        with (
            patch.object(sb, "write_led_program") as write_program,
            patch.object(sb.time, "sleep") as sleep,
            patch.object(
                self.controller,
                "performSelectorOnMainThread_withObject_waitUntilDone_",
            ),
        ):
            self.controller.show_animation_program_on_device_worker(
                program,
                [device],
            )

        write_program.assert_called_once_with(
            sb.apply_brightness(program, 128),
            device_path=device.target,
            hold_seconds=sb.AGENT_ANIMATION_EDITOR_DEVICE_PREVIEW_SECONDS,
        )
        sleep.assert_not_called()
        self.assertEqual(sb.AGENT_ANIMATION_EDITOR_DEVICE_PREVIEW_SECONDS, 10.0)

    def test_agent_animation_profile_editor_builds(self):
        window = sb.build_agent_animation_profile_editor_window(self.controller)
        self.assertIsNotNone(window)
        self.assertIsNotNone(self.controller.agent_animation_profile_editor_name)
        self.assert_controls_are_wired(window)

    def test_settings_window_registers_its_fields(self):
        """The controller reads values back out of this dict when saving."""
        self.controller.settings_fields = {}
        sb.build_settings_window(self.controller)
        self.assertTrue(
            self.controller.settings_fields,
            "settings window built no addressable fields; saving would be a no-op",
        )
        for mode in sb.ANIMATION_UI_STATES:
            preview = self.controller.settings_fields[
                f"agent_animation_preview_{mode}"
            ]
            self.assertIsInstance(preview, vd.VirtualLedView)
        profile_popup = self.controller.settings_fields["agent_animation_profile"]
        self.assertEqual(str(profile_popup.titleOfSelectedItem()), "Cyan")
        self.assertEqual(
            [
                str(profile_popup.itemAtIndex_(index).title())
                for index in range(profile_popup.numberOfItems())
            ],
            ["Current", "Cyan", "Ember", "Neon", "Purple"],
        )
        self.assertFalse(
            self.controller.settings_buttons[
                "delete_agent_animation_profile"
            ].isEnabled()
        )

    def test_settings_window_has_profile_json_controls(self):
        window = sb.build_settings_window(self.controller)
        tab_view = next(
            view
            for view in window.contentView().subviews()
            if hasattr(view, "numberOfTabViewItems")
        )
        animations = next(
            tab_view.tabViewItemAtIndex_(index).view()
            for index in range(tab_view.numberOfTabViewItems())
            if str(tab_view.tabViewItemAtIndex_(index).identifier()) == "animations"
        )
        titles = {
            str(view.title())
            for view in walk_views(animations)
            if hasattr(view, "title")
        }
        self.assertIn("Export JSON", titles)
        self.assertIn("Import JSON", titles)

    def test_settings_animation_previews_use_wasm_programs(self):
        window = sb.build_settings_window(self.controller)
        self.controller.settings_window = window
        self.controller.refresh_settings_window()

        for mode in sb.ANIMATION_UI_STATES:
            with self.subTest(mode=mode):
                preview = self.controller.settings_fields[
                    f"agent_animation_preview_{mode}"
                ]
                self.assertTrue(preview.compact_preview)
                self.assertIsNotNone(preview.current_program)
                self.assertIsNotNone(preview.wasm_controller)
                self.assertIsNone(preview.wasm_error)

        for state in (sb.ANIMATION_STATE_LID_OPEN, sb.ANIMATION_STATE_LID_CLOSED):
            preview = self.controller.settings_fields[
                f"agent_animation_preview_{state}"
            ]
            self.assertNotIn("repeat", preview.current_program)
            self.assertEqual(preview.rendered_program.splitlines()[-1], "repeat")

        lid_closed_preview = self.controller.settings_fields[
            f"agent_animation_preview_{sb.ANIMATION_STATE_LID_CLOSED}"
        ]
        self.assertTrue(lid_closed_preview.current_program.startswith("0:#000000"))
        self.assertTrue(lid_closed_preview.rendered_program.startswith("#00E5FF\n"))

    def test_every_state_popup_uses_the_same_animation_catalog(self):
        original_settings = self.controller.settings
        try:
            animation_id = "custom:purple-sweep"
            self.controller.settings = original_settings.with_custom_agent_animation(
                animation_id,
                name="Purple Sweep",
                program="#AA44FF 700ms pulse\nrepeat",
            )
            sb.build_settings_window(self.controller)
            catalogs = []
            for mode in sb.ANIMATION_UI_STATES:
                popup = self.controller.settings_fields[
                    f"agent_animation_{mode}"
                ]
                catalogs.append(
                    [
                        item.representedObject()["animation_id"]
                        for item in (
                            popup.itemAtIndex_(index)
                            for index in range(popup.numberOfItems())
                        )
                        if isinstance(item.representedObject(), dict)
                    ]
                )
            self.assertTrue(catalogs)
            self.assertTrue(all(catalog == catalogs[0] for catalog in catalogs))
            self.assertIn("kitt", catalogs[0])
            self.assertIn(animation_id, catalogs[0])
            self.assertEqual(catalogs[0][-1], "add-custom")
            working_popup = self.controller.settings_fields[
                f"agent_animation_{AgentMode.WORKING.value}"
            ]
            self.assertEqual(
                [
                    str(working_popup.itemAtIndex_(index).title())
                    for index in range(working_popup.numberOfItems())
                    if isinstance(
                        working_popup.itemAtIndex_(index).representedObject(),
                        dict,
                    )
                ],
                [
                    "Slow Off",
                    "Immediate Off",
                    "Idle Pulse",
                    "Cyan Roll",
                    "Cyan Complete",
                    "Amber Pulse",
                    "Solid Green",
                    "KITT Scanner",
                    "KITT Scanner Red",
                    "Ember Idle",
                    "Ember Tide",
                    "Ember Attention",
                    "Ember Complete",
                    "Ember Lid Open",
                    "Purple Idle",
                    "Purple Tide",
                    "Purple Attention",
                    "Purple Complete",
                    "Purple Lid Open",
                    "Neon Idle",
                    "Neon Roll",
                    "Neon Attention",
                    "Neon Complete",
                    "Neon Lid Open",
                    "Night Rider",
                    "Lid Open Sweep",
                    "Lid Closed Sweep",
                    "Purple Sweep",
                    "Add Custom…",
                ],
            )
            animated_rows = [
                working_popup.itemAtIndex_(index).view()
                for index in range(working_popup.numberOfItems())
                if isinstance(
                    working_popup.itemAtIndex_(index).representedObject(),
                    dict,
                )
                and working_popup.itemAtIndex_(index).representedObject()[
                    "animation_id"
                ]
                != "add-custom"
            ]
            self.assertTrue(animated_rows)
            for row in animated_rows:
                self.assertIsInstance(row, sb.AgentAnimationMenuItemView)
                self.assertIsNone(row.animation_preview.wasm_controller)
                row.viewWillDraw()
                self.assertIsNotNone(row.animation_preview.wasm_controller)
                self.assertIsNone(row.animation_preview.wasm_error)
        finally:
            self.controller.settings = original_settings

    def test_settings_window_is_not_visible(self):
        window = sb.build_settings_window(self.controller)
        self.assertFalse(window.isVisible(), "building a window must not show it")

    def test_history_chart_displays_temperatures_and_accepts_older_records(self):
        chart = sb.StatusHistoryChartView.alloc().initWithFrame_(((0, 0), (612, 250)))
        for temperatures in ({}, {'cpu_temperature_c': 75.5, 'case_temperature_c': 32.1}):
            chart.setRecords_([{'recorded_at': '2026-10-30T07:00:00Z', **temperatures}])
            image = NSImage.alloc().initWithSize_((612, 250))
            image.lockFocus()
            try:
                with patch.object(sb, 'draw_chart_text', wraps=sb.draw_chart_text) as labels:
                    chart.drawRect_(chart.bounds())
                text = [call.args[0] for call in labels.call_args_list]
                self.assertIn('CPU °C', text)
                self.assertIn('Case °C', text)
                self.assertIn('75.5°' if temperatures else '-', text)
                if temperatures:
                    self.assertIn('32.1°', text)
                    missing = {'cpu_temperature_c': None, 'case_temperature_c': None}
                    with patch.object(sb, 'draw_chart_text') as latest_label:
                        sb.draw_current_history_value([(0, temperatures), (15, missing)],
                            'cpu_temperature_c', '°', 0, 0, 50)
                    self.assertEqual(latest_label.call_args.args[0], '-')
            finally:
                image.unlockFocus()

    def test_settings_previews_only_animate_on_the_animations_tab(self):
        controller = sb.StatusBarController.alloc().init()
        with patch.object(sb, 'read_status_history_records') as read_history:
            controller.show_settings_window()
            read_history.assert_not_called()
            tabs = controller.settings_fields['tabs']
            self.assertIsNone(controller.agent_animation_preview_timer)
            tabs.selectTabViewItemWithIdentifier_('animations')
            self.assertIsNotNone(controller.agent_animation_preview_timer)
            tabs.selectTabViewItemWithIdentifier_('dark_hours')
            controller.redrawAgentAnimationPreviews_(None)
            self.assertIsNone(controller.agent_animation_preview_timer)
            tabs.selectTabViewItemWithIdentifier_('history')
            read_history.assert_called_once()
        try:
            self.assertTrue(controller.settings_window.isVisible())
            self.assertIsNone(controller.agent_animation_preview_timer)
        finally:
            controller.stop_agent_animation_preview_timer()
            controller.settings_window.orderOut_(None)


class StatusIconAnimationTests(StatusBarTestCase):
    def setUp(self):
        self.target = sb.StatusBarController.alloc().init()
        self.addCleanup(self.target.stop_status_icon_animation)
        self.target.status_item = Mock()
        self.target.status_item.isVisible.return_value = True
        self.renderer = Mock()
        renderer_patch = patch.object(sb, "NativeStatusIconRenderer", return_value=self.renderer)
        renderer_patch.start()
        self.addCleanup(renderer_patch.stop)
        self.workspace = Mock()
        self.workspace.accessibilityDisplayShouldReduceMotion.return_value = False
        self.workspace.fullPathForApplication_.return_value = None
        context = patch.object(sb, "NSWorkspace")
        context.start().sharedWorkspace.return_value = self.workspace
        self.addCleanup(context.stop)

    def test_working_and_ask_frames_change_but_keep_template_and_size(self):
        for state in (sb.STATE_WORKING, sb.STATE_ASK):
            first = sb.animated_status_icon(state, 0)
            later = sb.animated_status_icon(state, 12)
            self.assertNotEqual(bytes(first.TIFFRepresentation()), bytes(later.TIFFRepresentation()))
            self.assertTrue(first.isTemplate())
            self.assertEqual(first.size(), later.size())
            self.assertIs(first, sb.animated_status_icon(state, 0))

    def test_output_failure_tooltip_keeps_actual_working_state(self):
        self.target.device_errors = {'dot':'Missing animation'}
        self.target.set_status(sb.STATE_WORKING)
        self.assertEqual(self.target.current_state, sb.STATE_WORKING)
        button = self.target.status_item.button()
        self.assertIn('LED output failed', button.setToolTip_.call_args.args[0])
        self.assertEqual(button.setAccessibilityLabel_.call_args, button.setToolTip_.call_args)
        self.target.device_errors.clear()
        self.target.set_status(sb.STATE_WORKING)
        self.assertNotIn('LED output failed', button.setToolTip_.call_args.args[0])

    def test_provider_badge_pixels_stay_stationary(self):
        # Supply a real provider image independent of installed applications.
        origin = sb.image_for_symbol("terminal", "Terminal")
        frames = [sb.animated_session_row_icon(sb.STATE_WORKING, frame, origin) for frame in (0, 12)]
        bitmaps = [NSBitmapImageRep.imageRepWithData_(frame.TIFFRepresentation()) for frame in frames]
        start_x = int(19 * bitmaps[0].pixelsWide() / frames[0].size().width)
        for y in range(bitmaps[0].pixelsHigh()):
            for x in range(start_x, bitmaps[0].pixelsWide()):
                self.assertEqual(bitmaps[0].colorAtX_y_(x, y), bitmaps[1].colorAtX_y_(x, y))

    def test_active_icon_never_starts_a_frame_timer(self):
        for state, motion in ((sb.STATE_WORKING, "spin"), (sb.STATE_ASK, "pulse")):
            self.target.status_item.isVisible.return_value = True
            self.target.set_status(state)
            self.assertIsNone(self.target.status_icon_timer)
            self.renderer.update.assert_called_with(sb.animated_status_icon(state, 0), motion)
            self.target.status_item.isVisible.return_value = False
            self.target.update_status_icon_animation()
            self.assertIsNone(self.target.status_icon_timer)
            self.renderer.hide.assert_called()
        self.target.status_item.isVisible.return_value = True
        for state in (sb.STATE_IDLE, sb.STATE_DONE):
            self.target.set_status(state)
            self.assertIsNone(self.target.status_icon_timer)
            self.renderer.update.assert_called_with(sb.image_for_symbol(state.symbol, state.label), None)

    def test_native_failure_falls_back_to_a_static_icon_without_retrying(self):
        self.renderer.update.side_effect = RuntimeError("native layer unavailable")
        state = sb.STATE_WORKING
        static_icon = sb.image_for_symbol(state.symbol, state.label)
        self.target.set_status(state)
        button = self.target.status_item.button()
        button.setImage_.assert_called_once_with(static_icon)
        self.renderer.close.assert_called_once()
        self.assertIsNone(self.target.status_icon_timer)

        button.image.return_value = static_icon
        self.target.update_status_icon_animation()
        self.assertEqual(self.renderer.update.call_count, 1)
        button.setImage_.assert_called_once_with(static_icon)

    def test_open_menu_animates_rows_and_closing_stops_row_animation(self):
        self.target.set_status(sb.STATE_WORKING)
        self.renderer.update.reset_mock()
        menu = NSMenu.alloc().init()
        for mode in (AgentMode.WORKING, AgentMode.WAITING_FOR_INPUT, AgentMode.COMPLETED):
            status = make_status(mode=mode, provider="nonsense")
            menu.addItem_(sb.build_session_menu_item(status, datetime.now(timezone.utc), self.target))
        with patch.object(sb.time, "monotonic", return_value=0):
            self.target.menuWillOpen_(menu)
        first = [bytes(item.image().TIFFRepresentation()) for item in menu.itemArray()]
        with patch.object(sb.time, "monotonic", return_value=0.4):
            self.target.animateStatusMenuIcons_(None)
        later = [bytes(item.image().TIFFRepresentation()) for item in menu.itemArray()]
        self.assertNotEqual(first[0], later[0])
        self.assertNotEqual(first[1], later[1])
        self.assertEqual(first[2], later[2])
        self.assertIsNotNone(self.target.status_icon_timer)
        self.target.menuDidClose_(menu)
        self.assertIsNone(self.target.status_icon_timer)
        self.assertIsNone(self.target.tracking_status_menu)
        self.renderer.update.assert_not_called()

    def test_reduce_motion_keeps_static_icons(self):
        self.target.set_status(sb.STATE_WORKING)
        self.workspace.accessibilityDisplayShouldReduceMotion.return_value = True
        self.target.refreshStatusIconAnimation_(None)
        self.assertIsNone(self.target.status_icon_timer)
        self.renderer.update.assert_called_with(
            sb.image_for_symbol(sb.STATE_WORKING.symbol, sb.STATE_WORKING.label),
            None,
        )


class NativeStatusIconRendererTests(StatusBarTestCase):
    def setUp(self):
        self.button = NSButton.alloc().initWithFrame_(((0, 0), (22, 24)))
        self.renderer = sb.NativeStatusIconRenderer(self.button, duration=1.6)
        self.addCleanup(self.renderer.close)

    def test_rotation_and_scale_keep_the_glyph_center_fixed(self):
        from Quartz import CATransform3DMakeRotation, CATransform3DMakeScale

        self.renderer.update(sb.animated_status_icon(sb.STATE_WORKING, 0), "spin")
        view = self.renderer.view
        glyph = view.glyph_layer
        self.assertFalse(view.layer().animationKeys())
        self.assertEqual(set(glyph.animationKeys()), {"spin"})
        self.assertEqual(glyph.anchorPoint(), (0.5, 0.5))
        self.assertEqual(glyph.position(), (9, 9))
        glyph.removeAllAnimations()
        transforms = [CATransform3DMakeRotation(angle, 0, 0, 1)
                      for angle in (0, sb.math.pi / 2, sb.math.pi, 3 * sb.math.pi / 2)]
        transforms += [CATransform3DMakeScale(scale, scale, 1)
                       for scale in (0.82, 0.9, 1.0)]
        for transform in transforms:
            glyph.setTransform_(transform)
            center = glyph.convertPoint_toLayer_((9, 9), view.layer())
            self.assertAlmostEqual(center.x, 9)
            self.assertAlmostEqual(center.y, 9)

    def test_spin_uses_original_frame_geometry_and_does_not_restart_on_refresh(self):
        image = sb.animated_status_icon(sb.STATE_WORKING, 0)
        self.renderer.update(image, "spin")
        view = self.renderer.view
        animation = view.glyph_layer.animationForKey_("spin")
        self.assertEqual(view.source_image, image)
        self.assertEqual(view.frame().origin, (2, 3))
        self.assertEqual(view.frame().size, (18, 18))
        self.assertAlmostEqual(animation.duration(), 1.6)
        self.assertAlmostEqual(float(animation.toValue()), -2 * sb.math.pi)
        self.assertIsNone(view.hitTest_((9, 9)))
        # An unchanged status refresh must not replace/restart a layer animation.
        view.glyph_layer.removeAnimationForKey_("spin")
        self.renderer.update(image, "spin")
        self.assertIsNone(view.glyph_layer.animationForKey_("spin"))

    def test_pulse_preserves_period_opacity_and_scale(self):
        self.renderer.update(sb.animated_status_icon(sb.STATE_ASK, 0), "pulse")
        layer = self.renderer.view.glyph_layer
        for key, minimum in (("opacity", 0.45), ("transform.scale", 0.82)):
            animation = layer.animationForKey_(key)
            self.assertAlmostEqual(animation.duration(), 1.6)
            self.assertAlmostEqual(min(animation.values()), minimum)
            self.assertAlmostEqual(max(animation.values()), 1.0)
            self.assertEqual(animation.values()[0], animation.values()[-1])

    def test_layer_bitmap_preserves_the_original_mask_with_template_tint(self):
        from AppKit import NSColorSpace

        for state, motion in ((sb.STATE_WORKING, "spin"), (sb.STATE_ASK, "pulse")):
            image = sb.animated_status_icon(state, 0)
            self.renderer.update(image, motion)
            original = NSBitmapImageRep.imageRepWithData_(image.TIFFRepresentation())
            rendered = NSBitmapImageRep.alloc().initWithCGImage_(
                self.renderer.view.glyph_layer.contents()
            )
            tint_alpha = []
            self.renderer.view.effectiveAppearance().performAsCurrentDrawingAppearance_(
                lambda: tint_alpha.append(
                    sb.NSColor.labelColor().colorUsingColorSpace_(
                        NSColorSpace.deviceRGBColorSpace()
                    ).alphaComponent()
                )
            )
            self.assertEqual(original.pixelsWide(), rendered.pixelsWide())
            self.assertEqual(original.pixelsHigh(), rendered.pixelsHigh())
            for y in range(original.pixelsHigh()):
                for x in range(original.pixelsWide()):
                    self.assertAlmostEqual(
                        original.colorAtX_y_(x, y).alphaComponent() * tint_alpha[0],
                        rendered.colorAtX_y_(x, y).alphaComponent(),
                        delta=1 / 255,
                    )

    def test_static_hidden_and_reappearing_states_remove_and_restore_motion(self):
        image = sb.animated_status_icon(sb.STATE_WORKING, 0)
        self.renderer.update(image, "spin")
        self.renderer.hide()
        self.assertFalse(self.renderer.view.glyph_layer.animationKeys())
        self.assertTrue(self.renderer.view.isHidden())
        self.renderer.update(image, "spin")
        self.assertIsNotNone(self.renderer.view.glyph_layer.animationForKey_("spin"))
        static = sb.image_for_symbol(sb.STATE_DONE.symbol, sb.STATE_DONE.label)
        self.renderer.update(static, None)
        self.assertFalse(self.renderer.view.glyph_layer.animationKeys())
        self.assertTrue(self.renderer.view.isHidden())
        self.assertEqual(self.button.image(), static)
        view = self.renderer.view
        self.assertEqual(view.superview(), self.button)
        other_subviews = [child for child in self.button.subviews() if child != view]
        self.renderer.close()
        self.assertIsNone(self.renderer.view)
        self.assertIsNone(view.superview())
        self.assertEqual(list(self.button.subviews()), other_subviews)



class IconTests(StatusBarTestCase):
    """Icon builders return real images rather than None."""

    def test_status_icons_exist_for_every_mode(self):
        for mode in AgentMode:
            with self.subTest(mode=mode.value):
                status = make_status(mode=mode)
                self.assertIsInstance(sb.session_row_icon_for_status(status), NSImage)

    def test_provider_icons_do_not_raise(self):
        for provider in (*HOOK_PROVIDERS, "nonsense"):
            with self.subTest(provider=provider):
                self.assertIsInstance(sb.provider_icon_for_provider(provider), NSImage)

    def test_every_provider_has_a_distinct_builtin_icon_without_apps_or_symbols(self):
        rendered = set()
        providers = (*HOOK_PROVIDERS, "custom-agent", "")
        with (
            patch.dict(sb._provider_icon_cache, clear=True),
            patch.object(sb, "app_icon", return_value=None),
            patch.object(sb, "provider_app_icon", return_value=None),
            patch.object(sb, "image_for_symbol", return_value=None),
        ):
            for provider in providers:
                with self.subTest(provider=provider):
                    image = sb.provider_icon_for_provider(provider)
                    self.assertIsInstance(image, NSImage)
                    self.assertEqual(tuple(image.size()), (18, 18))
                    self.assertFalse(image.isTemplate())
                    bitmap = NSBitmapImageRep.imageRepWithData_(image.TIFFRepresentation())
                    self.assertGreater(bitmap.colorAtX_y_(
                        bitmap.pixelsWide() // 2, bitmap.pixelsHigh() // 2,
                    ).alphaComponent(), 0)
                    rendered.add(bytes(image.TIFFRepresentation()))
                    self.assertIs(sb.provider_icon_for_provider(provider.upper()), image)
        self.assertEqual(len(rendered), len(providers))

    def test_mapped_providers_look_up_their_own_bundle(self):
        """The generic fallback would absorb a deleted branch without failing.

        provider_app_icon("codex") resolves ChatGPT.app by name on its own, so removing
        the codex branch still yields an icon and no test notices. Pin the bundle that
        each explicit branch reads.
        """
        wanted = {
            "codex": "/Applications/Codex.app",
            "claude": "/Applications/Claude.app",
            "grok": "/Applications/Grok.app",
        }
        for provider, bundle in wanted.items():
            with self.subTest(provider=provider):
                looked_up: list[str] = []
                sb._provider_icon_cache.pop(provider, None)
                self.addCleanup(sb._provider_icon_cache.pop, provider, None)
                with patch.object(
                    sb, "app_icon", lambda path: looked_up.append(path) and None
                ):
                    sb.provider_icon_for_provider(provider)
                self.assertIn(bundle, looked_up)

    def test_opencode_uses_generic_app_resolution(self):
        """OpenCode may be registered outside the system Applications directory."""
        expected = NSImage.alloc().initWithSize_((18, 18))
        sb._provider_icon_cache.pop("opencode", None)
        self.addCleanup(sb._provider_icon_cache.pop, "opencode", None)
        with patch.object(sb, "provider_app_icon", return_value=expected) as resolve:
            image = sb.provider_icon_for_provider("opencode")
        resolve.assert_called_once_with("opencode")
        self.assertIs(image, expected)

    def test_unmapped_provider_tries_its_own_app_before_the_glyph(self):
        """The terminal glyph always returns an image, so it hides a missing lookup.

        Assert that an unmapped provider consults its own application first. Without that
        step a new agent silently renders as a bare terminal icon.
        """
        looked_up: list[str] = []
        sb._provider_icon_cache.pop("someagent", None)
        self.addCleanup(sb._provider_icon_cache.pop, "someagent", None)
        with patch.object(sb, "provider_app_icon", lambda p: looked_up.append(p) and None):
            image = sb.provider_icon_for_provider("someagent")
        self.assertEqual(looked_up, ["someagent"])
        self.assertIsInstance(image, NSImage)

    def test_provider_app_icon_resolves_an_installed_app_by_name(self):
        """Pin the name matching itself, which is what makes the generic path work."""
        installed = next(
            (
                name
                for name, path in (
                    ("opencode", "/Applications/OpenCode.app"),
                    ("claude", "/Applications/Claude.app"),
                    ("grok", "/Applications/Grok.app"),
                )
                if Path(path).exists()
            ),
            None,
        )
        if installed is None:  # pragma: no cover
            self.skipTest("no known agent application installed")
        self.assertIsInstance(sb.provider_app_icon(installed), NSImage)
        self.assertIsNone(sb.provider_app_icon("definitely-not-an-installed-app"))

    def test_state_symbols_render(self):
        for state in (sb.STATE_IDLE, sb.STATE_WORKING, sb.STATE_DONE, sb.STATE_ASK):
            with self.subTest(state=state.label):
                self.assertIsInstance(
                    sb.image_for_symbol(state.symbol, state.label), NSImage
                )


class PureUiLogicTests(unittest.TestCase):
    def test_project_label_reuses_probes_and_detects_new_repositories(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(sb.time, "monotonic") as clock:
            cwd = str(Path(directory) / "child")
            clock.return_value = 60
            self.assertEqual(sb.project_name_from_cwd(cwd), "child")
            (Path(directory) / ".git").mkdir()
            with patch.object(Path, "exists", side_effect=AssertionError("repeated filesystem probe")):
                self.assertEqual(sb.project_name_from_cwd(cwd), "child")
            clock.return_value += 60
            self.assertEqual(sb.project_name_from_cwd(cwd), Path(directory).name)

    """Label and formatting helpers -- no AppKit objects, fast and exhaustive."""

    def test_format_byte_count_is_monotonic_and_labelled(self):
        for size in (0, 1, 1023, 1024, 1024**2, 1024**3, 1024**4):
            with self.subTest(size=size):
                text = sb.format_byte_count(size)
                self.assertTrue(text)
                self.assertRegex(text, r"\d")

    def test_terminal_app_labels_exist_for_every_choice(self):
        for app in sb.TERMINAL_APP_CHOICES:
            with self.subTest(app=app):
                self.assertTrue(sb.terminal_app_label(app))
                self.assertTrue(sb.terminal_app_menu_label(app))

    def test_provider_open_actions_have_labels(self):
        for provider in ("claude", "codex", "grok", "junie"):
            actions = sb.provider_open_actions(provider)
            self.assertTrue(actions, f"{provider} has no open actions")
            self.assertIn(sb.default_provider_open_action(provider), actions)
            for action in actions:
                with self.subTest(provider=provider, action=action):
                    self.assertTrue(sb.provider_open_action_label(provider, action))

        self.assertEqual(
            sb.provider_open_actions("junie"),
            ("automatic", sb.SESSION_OPEN_TERMINAL, sb.SESSION_OPEN_JETBRAINS),
        )
        self.assertEqual(sb.default_provider_open_action("junie"), "automatic")
        self.assertEqual(
            sb.provider_open_action_label("junie", sb.SESSION_OPEN_JETBRAINS),
            "JetBrains IDE",
        )

    def test_device_name_disambiguation(self):
        # macOS mounts a second volume of the same name as "NAME 1", so both
        # devices report display name "SIDEPULSE" but differ by mount root.
        first = make_device("SIDEPULSE", device_id="one")
        second = make_device("SIDEPULSE", device_id="two")
        second = sb.StatusBarDevice(
            **{
                **second.__dict__,
                "root": Path("/Volumes/SIDEPULSE 1"),
                "target": Path("/Volumes/SIDEPULSE 1/leds.txt"),
            }
        )
        result = sb.disambiguate_device_names([first, second])
        self.assertEqual(2, len(result))
        self.assertEqual(
            2,
            len({device.name for device in result}),
            "duplicate device names must be made distinct in the menu",
        )

    def test_distinct_device_names_are_left_alone(self):
        devices = [make_device("ALPHA"), make_device("BETA")]
        result = sb.disambiguate_device_names(devices)
        self.assertEqual(["ALPHA", "BETA"], [device.name for device in result])

    def test_applescript_quote_escapes_injection(self):
        """Session titles reach AppleScript; quoting must not let them break out."""
        quoted = sb.applescript_quote('evil" & do shell script "rm -rf /')
        self.assertTrue(quoted.startswith('"') and quoted.endswith('"'))
        self.assertNotIn('" & do shell script "', quoted)

    def test_normalize_match_text_is_stable(self):
        self.assertEqual(
            sb.normalize_match_text("  Mixed CASE  "),
            sb.normalize_match_text("mixed case"),
        )


if __name__ == "__main__":
    unittest.main()


class TrayDaemonOwnershipTests(unittest.TestCase):
    def test_recovery_restarts_existing_service_without_installing(self):
        target = sb.StatusBarController.alloc().init()
        with patch('sidepulse.service_launch.restart_service') as restart, \
             patch('sidepulse.service_launch.install_service') as install, \
             patch.object(sb.threading, 'Thread') as thread:
            target.restartDaemon_(None)
            target.restartDaemon_(None)
            self.assertEqual(thread.call_count, 1)
            thread.call_args.kwargs['target']()
        restart.assert_called_once_with()
        install.assert_not_called()
        thread.return_value.start.assert_called_once_with()

    def test_quit_prompt_choices(self):
        target = sb.StatusBarController.alloc().init()
        from AppKit import NSAlertThirdButtonReturn

        for choice, should_quit, should_stop in (
            (sb.NSAlertFirstButtonReturn, True, False),
            (sb.NSAlertSecondButtonReturn, True, True),
            (NSAlertThirdButtonReturn, False, False),
        ):
            with self.subTest(choice=choice), patch.object(sb, 'NSApp') as app, \
                 patch.object(sb, 'NSAlert') as alerts, patch.object(sb, 'stop_service') as stop:
                alert = alerts.alloc.return_value.init.return_value
                alert.runModal.return_value = choice
                target.quit_(None)
                self.assertEqual(
                    [call.args[0] for call in alert.addButtonWithTitle_.call_args_list],
                    ['Quit Status Bar Only', 'Stop Service and Quit', 'Cancel'],
                )
                self.assertEqual(stop.call_count, int(should_stop))
                self.assertEqual(app.terminate_.call_count, int(should_quit))

    def test_quit_waits_for_recovery_and_handles_service_stop_failure(self):
        target = sb.StatusBarController.alloc().init()
        target.daemon_recovery_thread = Mock()
        def stop():
            target.daemon_recovery_thread.join.assert_called_once_with()
            return False

        for running in (True, False):
            with self.subTest(running=running), patch.object(sb, 'NSApp') as app, \
                 patch.object(sb, 'NSAlert') as alerts, patch.object(sb, 'stop_service', side_effect=stop), \
                 patch.object(sb, 'service_is_running', return_value=running):
                target.daemon_recovery_thread.reset_mock()
                alert = alerts.alloc.return_value.init.return_value
                alert.runModal.return_value = sb.NSAlertSecondButtonReturn
                target.quit_(None)
                if running:
                    app.terminate_.assert_not_called()
                    self.assertEqual(alert.runModal.call_count, 2)
                else:
                    app.terminate_.assert_called_once_with(target)

    def test_tray_termination_only_cleans_up_ui_resources(self):
        target = sb.StatusBarController.alloc().init()
        with patch.object(sb.StatusBarController, 'stop_status_icon_animation') as icons, patch.object(sb.StatusBarController, 'stop_agent_animation_preview_timer') as preview, patch.object(sb.StatusBarController, 'stop_event_server') as events, patch.object(sb, 'daemon_command') as command:
            target.applicationWillTerminate_(None)
        icons.assert_called_once()
        preview.assert_called_once()
        events.assert_called_once()
        command.assert_not_called()
