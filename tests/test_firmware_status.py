from pathlib import Path
from unittest.mock import patch

import pytest

from sidepulse import firmware
from sidepulse.firmware_status import FirmwareStatus, FirmwareStatusReader, install_update


ROOT = Path("/Volumes/SidePulse")
REV2 = firmware.FirmwareTarget("dot", 2)
REV5 = firmware.FirmwareTarget("dot", 5)
PRO = firmware.FirmwareTarget("pro")
DEVICE = firmware.FirmwareDevice(ROOT, "pro", "1.0.5", "SP-123")


def test_latest_versions_uses_each_models_latest_package_without_images():
    manifests = [
        f'{"a" * 64}  sidepulse-dot-1.1.14-rev2-ota.zip\n'.encode(),
        f'{"b" * 64}  sidepulse-pro-1.1.0-ota.zip\n'.encode(),
    ]
    with patch.object(firmware, "published_versions", return_value=["1.1.14", "1.1.0"]), patch.object(
        firmware, "download", side_effect=manifests,
    ) as download:
        assert firmware.latest_versions({REV2, REV5, PRO}) == {REV2: "1.1.14", PRO: "1.1.0"}
    assert all(call.args[0].endswith("/SHA256SUMS.txt") for call in download.call_args_list)


@pytest.mark.parametrize("current,latest,outdated", [
    ("1.9.0", "1.10.0", True), ("1.1.0", "1.1.0", False),
    ("1.2.0", "1.1.0", False), ("unknown", "1.1.0", False),
])
def test_only_known_older_versions_offer_upgrades(current, latest, outdated):
    device = firmware.FirmwareDevice(ROOT, "pro", current, "SP-123")
    assert FirmwareStatus(device, latest).outdated is outdated


def test_reader_caches_releases_but_rereads_device_version():
    reader = FirmwareStatusReader()
    newer = firmware.FirmwareDevice(ROOT, "pro", "1.1.0", "SP-123")
    with patch.object(firmware, "read_device", side_effect=[DEVICE, newer]), patch.object(
        firmware, "latest_versions", return_value={PRO: "1.1.0"},
    ) as latest:
        assert reader.read((ROOT,))[ROOT].outdated
        assert not reader.read((ROOT,))[ROOT].outdated
        latest.assert_called_once_with({PRO})


def test_reader_keeps_installed_version_offline_and_retries_after_backoff():
    reader = FirmwareStatusReader()
    with patch.object(firmware, "read_device", return_value=DEVICE), patch.object(
        firmware, "latest_versions", side_effect=[firmware.FirmwareError("offline"), {PRO: "1.1.0"}],
    ) as latest, patch("sidepulse.firmware_status.time.monotonic", return_value=100) as clock:
        first = reader.read((ROOT,))[ROOT]
        assert first.device.version == "1.0.5"
        assert first.error == "offline"
        assert not first.outdated
        reader.read((ROOT,))
        assert latest.call_count == 1
        clock.return_value = 401
        assert reader.read((ROOT,))[ROOT].outdated


def test_reader_queries_new_model_even_with_cached_releases():
    reader = FirmwareStatusReader()
    dot_root = Path("/Volumes/PulseDot")
    dot = firmware.FirmwareDevice(dot_root, "dot", "1.1.0", "SPD-123", 2)
    with patch.object(firmware, "read_device", side_effect=[DEVICE, DEVICE, dot]), patch.object(
        firmware, "latest_versions", side_effect=[{PRO: "1.1.0"}, {PRO: "1.1.0", REV2: "1.1.14"}],
    ) as latest:
        reader.read((ROOT,))
        assert reader.read((ROOT, dot_root))[dot_root].outdated
        assert latest.call_count == 2


def test_reader_checks_and_caches_releases_by_board_revision():
    reader = FirmwareStatusReader()
    rev2 = firmware.FirmwareDevice(ROOT, "dot", "1.1.0", "SPD-123", 2)
    rev5 = firmware.FirmwareDevice(ROOT, "dot", "1.1.0", "SPD-123", 5)
    with patch.object(firmware, "read_device", side_effect=[rev2, rev5, rev5]), patch.object(
        firmware, "latest_versions", side_effect=[{REV2: "1.1.17"}, {}],
    ) as latest:
        assert reader.read((ROOT,))[ROOT].outdated
        for _ in range(2):
            status = reader.read((ROOT,))[ROOT]
            assert not status.outdated and status.latest is None
            assert "rev5" in status.error
        assert latest.call_count == 2
        latest.assert_called_with({REV5})


@pytest.mark.parametrize("revision", [None, 3])
def test_reader_preserves_version_but_never_offers_an_unverified_update(revision):
    device = firmware.FirmwareDevice(ROOT, "dot", "1.1.0", "SPD-123", revision)
    with patch.object(firmware, "read_device", return_value=device), patch.object(firmware, "latest_versions") as latest:
        status = FirmwareStatusReader().read((ROOT,))[ROOT]
        assert status.device == device and status.error and not status.outdated
        latest.assert_not_called()


def test_install_rechecks_dot_revision_and_refuses_other_board_with_same_version():
    device = firmware.FirmwareDevice(ROOT, "dot", "1.1.0", "SPD-123", 5)
    changed = firmware.FirmwareDevice(ROOT, "dot", "1.1.0", "SPD-123", 2)
    wrong = firmware.FirmwarePackage("dot", "1.2.0", b"payload", 2)
    with patch.object(firmware, "read_device", side_effect=[changed, device]), patch.object(
        firmware, "load_package", return_value=wrong,
    ) as load, patch.object(firmware, "write_firmware") as write:
        with pytest.raises(firmware.FirmwareError, match="changed"):
            install_update(device, "1.2.0")
        load.assert_not_called()
        with pytest.raises(firmware.FirmwareError, match="does not match"):
            install_update(device, "1.2.0")
        load.assert_called_once_with(REV5, "1.2.0", None)
        write.assert_not_called()


def test_unreadable_device_never_queries_releases():
    with patch.object(firmware, "read_device", side_effect=OSError("disconnected")), patch.object(
        firmware, "latest_versions",
    ) as latest:
        status = FirmwareStatusReader().read((ROOT,))[ROOT]
        assert status.device is None
        assert status.error == "disconnected"
        latest.assert_not_called()


@pytest.mark.parametrize("current", ["1.1.0", "1.2.0", "unknown"])
def test_install_rejects_equal_newer_or_unknown_versions_before_download(current):
    device = firmware.FirmwareDevice(ROOT, "pro", current, "SP-123")
    with patch.object(firmware, "read_device", return_value=device), patch.object(firmware, "load_package") as load:
        with pytest.raises(firmware.FirmwareError):
            install_update(device, "1.1.0")
        load.assert_not_called()


def test_install_rechecks_identity_and_pins_offered_version():
    package = firmware.FirmwarePackage("pro", "1.1.0", b"payload")
    with patch.object(firmware, "read_device", return_value=DEVICE), patch.object(
        firmware, "load_package", return_value=package,
    ) as load, patch.object(firmware, "write_firmware") as write:
        install_update(DEVICE, "1.1.0")
        load.assert_called_once_with(PRO, "1.1.0", None)
        write.assert_called_once_with(DEVICE, package)
    changed = firmware.FirmwareDevice(ROOT, "pro", "1.0.5", "OTHER")
    with patch.object(firmware, "read_device", return_value=changed), patch.object(firmware, "load_package") as load:
        with pytest.raises(firmware.FirmwareError, match="changed"):
            install_update(DEVICE, "1.1.0")
        load.assert_not_called()


@pytest.mark.parametrize("product,version", [("dot", "1.1.0"), ("pro", "1.2.0")])
def test_install_refuses_mismatched_package(product, version):
    with patch.object(firmware, "read_device", return_value=DEVICE), patch.object(
        firmware, "load_package", return_value=firmware.FirmwarePackage(product, version, b"payload"),
    ), patch.object(firmware, "write_firmware") as write:
        with pytest.raises(firmware.FirmwareError, match="does not match"):
            install_update(DEVICE, "1.1.0")
        write.assert_not_called()


def test_disabled_checks_read_local_version_and_ignore_cached_release(monkeypatch):
    """Local version discovery stays available across preference changes."""
    requests = []
    monkeypatch.setattr(firmware, "read_device", lambda root: DEVICE)

    def releases(targets):
        requests.append(targets)
        return {PRO: "1.1.0"}

    monkeypatch.setattr(firmware, "latest_versions", releases)
    reader = FirmwareStatusReader()
    assert reader.read((ROOT,), check_updates=False)[ROOT] == FirmwareStatus(device=DEVICE)
    assert not requests
    assert reader.read((ROOT,))[ROOT].outdated
    assert requests == [{PRO}]
    assert reader.read((ROOT,), check_updates=False)[ROOT] == FirmwareStatus(device=DEVICE)
