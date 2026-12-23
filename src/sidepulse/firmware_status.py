"""Firmware checks used by the tray's background worker."""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from . import firmware


@dataclass(frozen=True)
class FirmwareStatus:
    device: firmware.FirmwareDevice | None = None
    latest: str | None = None
    error: str = ""

    @property
    def outdated(self) -> bool:
        if self.device is None or self.latest is None or self.error:
            return False
        try:
            self.device.target.check_supported()
            return firmware.version_key(self.device.version) < firmware.version_key(self.latest)
        except firmware.FirmwareError:
            return False


class FirmwareStatusReader:
    """Read devices afresh; cache successful release checks for six hours."""

    def __init__(self):
        self.latest: dict[firmware.FirmwareTarget, str] = {}
        self.error = ""
        self.retry_at = 0.0
        self.targets: set[firmware.FirmwareTarget] = set()

    def read(self, roots: tuple[Path, ...], *, check_updates: bool = True) -> dict[Path, FirmwareStatus]:
        result = {}
        targets = set()
        for root in roots:
            device = None
            try:
                device = firmware.read_device(root)
                device.target.check_supported()
                targets.add(device.target)
                result[root] = FirmwareStatus(device=device)
            except (firmware.FirmwareError, OSError) as exc:
                result[root] = FirmwareStatus(device=device, error=str(exc))
        # Keep the installed version visible without consulting GitHub or cached releases.
        if not check_updates:
            return result
        if targets and (not targets <= self.targets or time.monotonic() >= self.retry_at):
            try:
                self.latest = firmware.latest_versions(targets)
                self.error = ""
                delay = 6 * 60 * 60
            except (firmware.FirmwareError, OSError) as exc:
                # An unsuccessful check must never label a device up to date.
                self.latest = {}
                self.error = str(exc)
                delay = 5 * 60
            self.targets = targets
            self.retry_at = time.monotonic() + delay
        statuses = {}
        for root, status in result.items():
            latest = self.latest.get(status.device.target) if status.device else None
            error = status.error or self.error
            if status.device and latest is None and not error:
                error = f"No release available for {status.device.target.name}."
            statuses[root] = FirmwareStatus(
                device=status.device,
                latest=latest,
                error=error,
            )
        return statuses


def install_update(device: firmware.FirmwareDevice, version: str) -> None:
    """Install only the offered, newer version on the same connected device."""
    if firmware.read_device(device.root) != device:
        raise firmware.FirmwareError("The connected device changed. Check for updates again.")
    if firmware.version_key(version) <= firmware.version_key(device.version):
        raise firmware.FirmwareError("This firmware is no longer newer than the installed version.")
    package = firmware.load_package(device.target, version, None)
    package.check_target(device.target)
    if package.version != firmware.normalize_version(version):
        raise firmware.FirmwareError("The firmware package does not match the selected update.")
    firmware.write_firmware(device, package)
