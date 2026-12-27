"""Settings remain reachable without a menu bar item."""

import tempfile
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from sidepulse.cli import sidepulse_main
from sidepulse.ipc import UICommandServer, request_settings_window
from sidepulse.settings import AgentMonitorSettings, load_settings, save_settings


class SettingsAccessTests(unittest.TestCase):
    def test_explicit_status_bar_start_restores_hidden_icon_before_launch(self):
        for args in (["status-bar"], ["status-bar", "start"]):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                hidden = AgentMonitorSettings().with_menu_bar_icon(False)
                save_settings(hidden, path)

                def launch(**kwargs):
                    self.assertTrue(load_settings(path).show_menu_bar_icon)
                    return Mock(changed=False, started=True, plist_path="test.plist")

                with (
                    patch("sidepulse.settings.default_settings_path", return_value=path),
                    patch("sidepulse.status_bar_launch.install_launch_agent", side_effect=launch) as install,
                ):
                    self.assertEqual(sidepulse_main(args), 0)
                    install.assert_called_once_with(start=True)
                self.assertEqual(load_settings(path), hidden.with_menu_bar_icon(True))

    def test_launch_agent_foreground_start_preserves_hidden_preference(self):
        app = Mock()
        app.main.return_value = 0
        with (
            patch.dict(sys.modules, {"sidepulse.status_bar": app}),
            patch("sidepulse.cli.save_settings") as save,
        ):
            self.assertEqual(sidepulse_main(["status-bar", "--foreground"]), 0)
            app.main.assert_called_once_with()
            save.assert_not_called()

    def test_stopping_status_bar_does_not_change_icon_preference(self):
        with (
            patch("sidepulse.status_bar_launch.uninstall_launch_agent"),
            patch("sidepulse.cli.save_settings") as save,
        ):
            self.assertEqual(sidepulse_main(["status-bar", "stop"]), 0)
            save.assert_not_called()

    def test_icon_visibility_defaults_visible_and_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text("{}")
            self.assertTrue(load_settings(path).show_menu_bar_icon)
            for visible in (False, True):
                settings = AgentMonitorSettings().with_menu_bar_icon(visible)
                save_settings(settings, path)
                self.assertEqual(load_settings(path).show_menu_bar_icon, visible)

    @unittest.skipIf(os.name == 'nt', 'macOS/POSIX desktop launcher or UI socket')
    def test_settings_request_is_acknowledged_only_by_a_ui_listener(self):
        with tempfile.TemporaryDirectory(dir=None if os.name == 'nt' else '/tmp') as directory:
            path = Path(directory) / "events.sock"
            self.assertFalse(request_settings_window(socket_path=path))
            for has_ui in (False, True):
                open_settings = Mock()
                on_event = Mock()
                server = UICommandServer(
                    socket_path=path,
                    on_open_settings=open_settings if has_ui else None,
                )
                try:
                    server.start()
                    self.assertEqual(request_settings_window(socket_path=path), has_ui)
                    self.assertEqual(open_settings.call_count, int(has_ui))
                    on_event.assert_not_called()
                finally:
                    server.stop()
                    server.thread.join(timeout=2)

    @unittest.skipIf(os.name == 'nt', 'macOS/POSIX desktop launcher or UI socket')
    def test_menu_request_reaches_only_its_own_handler(self):
        from sidepulse.ipc import request_status_menu

        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            path = Path(directory) / "events.sock"
            open_settings, open_menu = Mock(), Mock()
            server = UICommandServer(socket_path=path, on_open_settings=open_settings, on_open_menu=open_menu)
            try:
                server.start()
                self.assertTrue(request_status_menu(socket_path=path))
                open_menu.assert_called_once_with()
                open_settings.assert_not_called()
            finally:
                server.stop()
                server.thread.join(timeout=2)
            # A UI from before the menu request existed does not acknowledge it.
            server = UICommandServer(socket_path=path, on_open_settings=open_settings)
            try:
                server.start()
                self.assertFalse(request_status_menu(socket_path=path))
            finally:
                server.stop()
                server.thread.join(timeout=2)

    def test_launcher_app_is_a_small_script_for_this_install_and_spares_other_apps(self):
        import plistlib
        from sidepulse.status_bar_launch import install_launcher_app, uninstall_launcher_app

        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / "SidePulse.app"
            self.assertTrue(install_launcher_app(app, python_executable="/opt/side pulse/python"))
            self.assertFalse(install_launcher_app(app, python_executable="/opt/side pulse/python"))
            script = app / "Contents/MacOS/SidePulse"
            self.assertEqual(script.read_text(), "#!/bin/sh\nexec '/opt/side pulse/python' -m sidepulse menu\n")
            self.assertTrue(os.access(script, os.X_OK))
            info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
            self.assertTrue(info["LSUIElement"])
            self.assertTrue((app / "Contents/Resources" / info["CFBundleIconFile"]).is_file())
            self.assertLess(sum(f.stat().st_size for f in app.rglob("*") if f.is_file()), 300_000)

            other = Path(directory) / "Other.app"
            (other / "Contents").mkdir(parents=True)
            (other / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "io.sidepulse.cli"}))
            self.assertFalse(install_launcher_app(other))
            self.assertFalse(uninstall_launcher_app(other))
            self.assertTrue(other.exists())
            self.assertTrue(uninstall_launcher_app(app))
            self.assertFalse(app.exists())

    @patch("sidepulse.cli.sys.platform", "darwin")
    def test_menu_command_reuses_or_starts_the_app(self):
        with (
            patch("sidepulse.service_launch.ensure_service_running") as service,
            patch("sidepulse.ipc.request_status_menu", side_effect=[True, False, True]),
            patch("sidepulse.status_bar_launch.install_launch_agent") as install,
            patch("sidepulse.cli.time.sleep"),
        ):
            self.assertEqual(sidepulse_main(["menu"]), 0)
            install.assert_not_called()
            self.assertEqual(sidepulse_main(["menu"]), 0)
            install.assert_called_once_with(start=True)
            self.assertEqual(service.call_count, 2)

    def test_stopped_service_is_started_and_a_running_one_is_left_alone(self):
        from sidepulse import service_launch
        from sidepulse.program_status import StatusError
        from sidepulse.service_launch import ServiceInstallResult

        down = StatusError("unavailable")
        down.__cause__ = ConnectionRefusedError()
        with (
            patch("sidepulse.program_transport.daemon_command", side_effect=[{}, down, {}, down, {}]),
            patch.object(service_launch, "restart_service",
                         side_effect=[ServiceInstallResult(Path(), False, True),
                                      ServiceInstallResult(Path(), False, False)]) as restart,
            patch.object(service_launch, "install_service") as install,
        ):
            service_launch.ensure_service_running()
            restart.assert_not_called()
            service_launch.ensure_service_running()
            restart.assert_called_once_with()
            install.assert_not_called()
            # Never installed: register it, as `sidepulse service start` does.
            service_launch.ensure_service_running()
            install.assert_called_once_with(start=True)

    @patch("sidepulse.cli.sys.platform", "darwin")
    def test_settings_command_reuses_running_app(self):
        with (
            patch("sidepulse.ipc.request_settings_window", return_value=True),
            patch("sidepulse.status_bar_launch.install_launch_agent") as install,
        ):
            self.assertEqual(sidepulse_main(["settings"]), 0)
            install.assert_not_called()

    @patch("sidepulse.cli.sys.platform", "darwin")
    def test_settings_command_starts_app_when_needed(self):
        with (
            patch("sidepulse.ipc.request_settings_window", side_effect=[False, False, True]),
            patch("sidepulse.status_bar_launch.install_launch_agent") as install,
            patch("sidepulse.cli.time.sleep"),
        ):
            self.assertEqual(sidepulse_main(["settings"]), 0)
            install.assert_called_once_with(start=True)

    @patch("sidepulse.cli.sys.platform", "darwin")
    def test_settings_command_reports_startup_timeout(self):
        with (
            patch("sidepulse.ipc.request_settings_window", return_value=False),
            patch("sidepulse.status_bar_launch.install_launch_agent"),
            patch("sidepulse.cli.time.monotonic", side_effect=[0, 11]),
            patch("sys.stderr"),
        ):
            self.assertEqual(sidepulse_main(["settings"]), 1)


class PhoneSessionSyncSettingsTests(unittest.TestCase):
    def test_phone_sync_defaults_and_round_trip_are_independent_of_display(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            for display in ('agent', 'battery', 'custom'):
                path.write_text('{"led_display": "' + display + '"}')
                settings = load_settings(path)
                self.assertTrue(settings.sync_sessions_to_phone('phone'))
                settings = settings.with_phone_session_sync('phone', False)
                save_settings(settings, path)
                loaded = load_settings(path)
                self.assertFalse(loaded.sync_sessions_to_phone('phone'))
                self.assertTrue(loaded.sync_sessions_to_phone('other'))
                self.assertEqual(loaded.led_display, display)

    def test_malformed_phone_sync_settings_do_not_break_loading(self):
        import json
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            for value in (False, [], 'bad', {'phone': 'false'}):
                path.write_text(json.dumps({'phone_session_sync': value}))
                self.assertTrue(load_settings(path).sync_sessions_to_phone('phone'))
