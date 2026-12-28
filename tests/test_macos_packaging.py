from datetime import datetime, timedelta
import importlib.util
from pathlib import Path
import sys

import pytest

from sidepulse import sd_eject_guard_launch as guard

ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


store = load_script("package_app_store")
builder = load_script("build_macos")
entry = load_script("sidepulse_entry")


def test_app_without_local_install_starts_the_service_and_reuses_the_running_ui(monkeypatch, tmp_path):
    from sidepulse import ipc, service_launch
    monkeypatch.setenv("SIDEPULSE_INSTALL_ROOT", str(tmp_path / "absent"))
    started = []
    monkeypatch.setattr(service_launch, "ensure_service_running", lambda: started.append(True))
    monkeypatch.setattr(ipc, "request_status_menu", lambda: True)
    monkeypatch.setattr(ipc, "request_settings_window", lambda: pytest.fail("The menu already opened"))
    assert entry.launch_from_finder() == 0
    assert started == [True]

    # A running UI from before the menu request existed opens settings.
    monkeypatch.setattr(ipc, "request_status_menu", lambda: False)
    monkeypatch.setattr(ipc, "request_settings_window", lambda: True)
    assert entry.launch_from_finder() == 0


def test_app_restarts_existing_local_install_with_its_own_interpreter(tmp_path, monkeypatch):
    from sidepulse import ipc
    root = tmp_path / "custom install"
    venv = root / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").touch()
    python = venv / "bin/python"
    python.symlink_to(sys.executable)
    monkeypatch.setenv("SIDEPULSE_INSTALL_ROOT", str(root))
    monkeypatch.setattr(ipc, "request_status_menu", lambda: False)
    monkeypatch.setattr(ipc, "request_settings_window", lambda: False)
    calls = []
    codes = [0]
    def run(command, **kwargs):
        calls.append((command, kwargs))
        return entry.subprocess.CompletedProcess(command, codes.pop(0), "", "")
    monkeypatch.setattr(entry.subprocess, "run", run)
    assert entry.launch_from_finder() == 0
    assert calls[0][0] == [str(python), "-I", "-m", "sidepulse", "menu"]
    assert calls[0][1]["timeout"] == 30
    assert len(calls) == 1

    # An install from before the menu command still opens its settings.
    calls.clear()
    codes[:] = [2, 0]
    assert entry.launch_from_finder() == 0
    assert [call[0][-1] for call in calls] == ["menu", "settings"]


@pytest.mark.skipif(sys.platform != "darwin", reason="bundled UI requires AppKit")
def test_app_without_local_install_uses_bundle(tmp_path, monkeypatch):
    from sidepulse import ipc, status_bar
    monkeypatch.setenv("SIDEPULSE_INSTALL_ROOT", str(tmp_path / "absent"))
    from sidepulse import service_launch
    monkeypatch.setattr(service_launch, "ensure_service_running", lambda: None)
    monkeypatch.setattr(ipc, "request_status_menu", lambda: False)
    monkeypatch.setattr(ipc, "request_settings_window", lambda: False)
    calls = []
    monkeypatch.setattr(status_bar, "main", lambda **kwargs: calls.append(kwargs) or 0)
    assert entry.launch_from_finder() == 0
    assert calls == [{"show_menu": True}]


def test_damaged_local_install_is_not_mistaken_for_missing(tmp_path, monkeypatch):
    (tmp_path / "venv").mkdir()
    monkeypatch.setenv("SIDEPULSE_INSTALL_ROOT", str(tmp_path))
    with pytest.raises(RuntimeError, match="needs repair"):
        entry.local_install_python()


def test_external_python_environment_removes_bundle_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    for key in ("PYTHONHOME", "PYTHONPATH", "DYLD_LIBRARY_PATH", "_PYI_APPLICATION_HOME_DIR"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "certifi/cacert.pem"))
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/custom/certs.pem")
    monkeypatch.setenv("SIDEPULSE_INSTALL_ROOT", "/custom/sidepulse")
    env = entry.local_install_environment()
    for key in ("PYTHONHOME", "PYTHONPATH", "DYLD_LIBRARY_PATH", "_PYI_APPLICATION_HOME_DIR", "SSL_CERT_FILE"):
        assert key not in env
    assert env["REQUESTS_CA_BUNDLE"] == "/custom/certs.pem"
    assert env["SIDEPULSE_INSTALL_ROOT"] == "/custom/sidepulse"


def test_frozen_helper_install_preserves_binary_without_compiler(tmp_path, monkeypatch):
    source = tmp_path / "resources/sd_eject_guard.c"
    source.parent.mkdir()
    source.write_text("source")
    bundled = source.with_name("sd-eject-guard")
    bundled.write_bytes(b"signed-binary-fixture")
    destination = tmp_path / "installed-helper"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(guard, "packaged_sd_eject_guard_source", lambda: source)

    def no_compiler(*args, **kwargs):
        pytest.fail("Frozen installation must not invoke clang")

    monkeypatch.setattr(guard.subprocess, "run", no_compiler)
    assert guard.binary_needs_compile(destination, source)
    guard.compile_sd_eject_guard(source, destination)
    assert destination.read_bytes() == bundled.read_bytes()
    assert destination.stat().st_mode & 0o111
    assert not guard.binary_needs_compile(destination, source)
    bundled.write_bytes(b"new-signed-helper")
    assert guard.binary_needs_compile(destination, source)
    guard.compile_sd_eject_guard(source, destination)
    assert destination.read_bytes() == b"new-signed-helper"
    assert not destination.with_suffix(".tmp").exists()


def test_frozen_missing_helper_fails_without_compiler(tmp_path, monkeypatch):
    source = tmp_path / "sd_eject_guard.c"
    source.touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(guard, "packaged_sd_eject_guard_source", lambda: source)
    with pytest.raises(guard.SdEjectGuardInstallError, match="missing its prebuilt"):
        guard.compile_sd_eject_guard(source, tmp_path / "helper")


def test_explicit_custom_source_is_not_replaced_with_bundled_helper(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(guard, "packaged_sd_eject_guard_source", lambda: tmp_path / "packaged.c")
    assert guard.bundled_sd_eject_guard_binary(tmp_path / "custom.c") is None


@pytest.mark.parametrize("version", ["1.20261206.12345", "1.0.dev3", "1.0.0+g123", "1.2", "../1.0.0"])
def test_rejects_python_versions_and_path_components(version):
    with pytest.raises(builder.argparse.ArgumentTypeError):
        builder.apple_version(version)


def test_store_rejects_unsandboxed_or_debuggable_app():
    assert any("App Sandbox" in error for error in store.validate_entitlements({}))
    assert any("get-task-allow" in error for error in store.validate_entitlements({
        "com.apple.security.app-sandbox": True, "com.apple.security.get-task-allow": True,
    }))
    assert not store.validate_entitlements({"com.apple.security.app-sandbox": True})


def test_store_profile_must_match_bundle_team_and_distribution():
    info = {"CFBundleIdentifier": "io.sidepulse.cli"}
    signed = {"com.apple.developer.team-identifier": "TESTTEAM",
              "com.apple.application-identifier": "TESTTEAM.io.sidepulse.cli"}
    profile = {"ExpirationDate": datetime.now() + timedelta(days=1),
               "TeamIdentifier": ["TESTTEAM"], "Entitlements": signed}
    assert not store.validate_profile(profile, info, signed)
    assert store.validate_profile(profile, {"CFBundleIdentifier": "io.other.app"}, signed)
    assert store.validate_profile(profile | {"TeamIdentifier": ["OTHERTEAM"]}, info, signed)
    assert store.validate_profile(profile | {"ExpirationDate": datetime(2000, 1, 1)}, info, signed)
    assert store.validate_profile(profile | {"ProvisionedDevices": ["device"]}, info, signed)
