"""Entry point for the self-contained macOS SidePulse application."""

import os
from pathlib import Path
import subprocess
import sys


def local_install_python():
    """Find the setup.sh environment without following its Python symlink out of the venv."""
    root = Path(os.environ.get("SIDEPULSE_INSTALL_ROOT") or Path.home() / ".local/share/sidepulse").expanduser()
    venv = root / "venv"
    if not venv.exists():
        return None
    python = venv / "bin/python"
    if not (venv / "pyvenv.cfg").is_file() or not os.access(python, os.X_OK):
        raise RuntimeError(f"The existing SidePulse installation needs repair: {venv}. Run the SidePulse setup installer again.")
    return python


def local_install_environment():
    # The external interpreter must not inherit the frozen app's Python or
    # dynamic-library paths. Keep ordinary user configuration/environment.
    env = {key: value for key, value in os.environ.items()
           if key not in {"PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__"}
           and not key.startswith(("_PYI_", "DYLD_"))}
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        for key in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
            value = env.get(key)
            if value and Path(value).is_relative_to(Path(bundle)):
                env.pop(key)
    return env


def launch_from_finder():
    from sidepulse import ipc

    # Opening the app starts the background service and the menu-bar app if
    # either is stopped, then shows the menu-bar menu.
    try:
        python = local_install_python()
        if python is None:
            from sidepulse.service_launch import ensure_service_running

            ensure_service_running()
            # A UI whose icon is hidden opens settings instead.
            if ipc.request_status_menu() or ipc.request_settings_window():
                return 0
        else:
            # The installed CLI starts its own LaunchAgents and waits for the
            # menu to open. No hooks or services get pointed at this app.
            for command in ("menu", "settings"):  # An older install has no menu command.
                result = subprocess.run(
                    [str(python), "-I", "-m", "sidepulse", command],
                    cwd=Path.home(), env=local_install_environment(),
                    capture_output=True, text=True, timeout=30,
                )
                if not result.returncode:
                    return 0
            raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "The installed SidePulse could not start.")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        from AppKit import NSAlert, NSApplication

        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Couldn’t start your installed SidePulse")
        alert.setInformativeText_(str(exc))
        alert.addButtonWithTitle_("OK")
        alert.runModal()
        return 1
    from sidepulse.status_bar import main as status_bar_main

    return status_bar_main(show_menu=True)


def smoke_test():
    """Verify bundled imports/native code/resources without installing or opening UI."""
    import ctypes
    import json
    import re
    from importlib import resources
    from pathlib import Path
    import certifi
    import libusb_package
    import Cocoa
    import WebKit
    import ScriptingBridge
    from sidepulse import status_bar
    from sidepulse.led_wasm import SdLedWasmController
    from sidepulse import _build_info

    assert re.fullmatch(r"g[0-9a-f]{7,40}", _build_info.revision), "Missing source revision in build stamp"
    ctypes.CDLL(libusb_package.get_library_path())
    assert Path(certifi.where()).is_file(), "Missing bundled TLS certificates"
    data = resources.files("sidepulse.resources")
    for name in ("SidePulse.icns", "sdled.wasm", "sd_eject_guard.c", "sd-eject-guard", "open_antigravity.js"):
        assert data.joinpath(name).is_file(), f"Missing resource: {name}"
    assert list(data.joinpath("animations").iterdir()), "Missing animations"
    engine = SdLedWasmController(8)
    assert len(engine.step(0)) == 8, "Bundled WebAssembly engine did not run"
    print(json.dumps({"bundle_smoke_test": "passed", "usb": True, "wasm": True, "ui_imports": True}))
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--packaging-smoke-test"]:
        raise SystemExit(smoke_test())
    from sidepulse.cli import sidepulse_main
    # Finder launches the app without arguments. The same executable is exposed
    # as /usr/local/bin/sidepulse by the installer for command-line use.
    raise SystemExit(
        sidepulse_main() if len(sys.argv) > 1 else launch_from_finder()
    )
