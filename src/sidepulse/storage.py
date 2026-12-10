"""Persistent Pro and Dot storage control, including safe Dot host ejection."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

from . import usb_control as usb
from .firmware import _usb_address, read_device, FirmwareError
from .device_writer import discover_mounted_devices, device_write_lock
from ._vendor.read2me import Channel
from .readonly_control import _plist_command, usb_address_for_volume


def find_dots():
    from .usb_discovery import dots

    return [dict(info, device=str(info['root'])) for info in dots(force=True) if 'storage_active' in info]


def select_dots(dots, selector):
    if selector is None:
        return dots
    if selector.startswith('SPD-'):
        return [dot for dot in dots if dot['serial'] == selector]
    root = Path(selector).expanduser()
    address = _usb_address(root)
    if address is None:
        address = usb_address_for_volume(root)
    return [dot for dot in dots if (dot['bus'], dot['address']) == address]


def find_pros():
    devices = []
    for candidate in discover_mounted_devices():
        try:
            device = read_device(candidate.root)
        except FirmwareError:
            continue
        if device.product == 'pro':
            devices.append(dict(serial=device.serial, device=str(device.root), product='pro'))
    return devices


def select_devices(dots, pros, selector):
    if selector is None:
        return dots + pros
    if selector.startswith(('SPP-', 'SPD-')):
        return [device for device in dots + pros if device['serial'] == selector]
    root = Path(selector).expanduser().resolve()
    selected = [pro for pro in pros if Path(pro['device']).resolve() == root]
    return selected or select_dots(dots, selector)


def pro_storage(pro, action):
    root = Path(pro['device'])
    # Serialize with the daemon's LED writes and firmware uploads, even when
    # the host volume is mounted read-only. No filesystem writes are needed.
    with device_write_lock(root), Channel(root / 'setup.html') as channel:
        status = channel.status()
        if not status.get('storage_supported'):
            command = shlex.join(['sidepulse', 'firmware', 'upgrade', '--device', str(root)])
            raise RuntimeError(
                'This Pro firmware does not support storage switching.\n'
                f'Check for a firmware update with:\n  {command}\n'
                'For a supplied Pro firmware ZIP, add --file /path/to/firmware.zip.\n'
                'Safely eject and reinsert after updating.'
            )
        if action != 'status':
            try:
                status = channel.upload(action.encode('ascii'), 'STORAGE.CFG')
            except (OSError, ValueError, RuntimeError) as exc:
                raise RuntimeError('Pro storage change could not be confirmed. '
                                   'Check sidepulse storage status before retrying: ' + str(exc)) from exc
            if status.get('storage_saved') != action:
                raise RuntimeError('The Pro did not confirm the saved storage mode; check sidepulse storage status.')
    return dict(serial=pro['serial'], device=pro['device'],
                saved=status['storage_saved'], active=status['storage_active'],
                state='READY', product='pro',
                reinsert_required=status['storage_saved'] != status['storage_active'])


def eject_storage(bus, address):
    """Eject only media belonging to the selected USB connection, without force."""
    if sys.platform == 'darwin':
        tree = _plist_command([
            '/usr/sbin/ioreg', '-a', '-l', '-p', 'IOService', '-r', '-c', 'IOUSBHostDevice',
        ])
        disks = set()

        def visit(node, selected=False):
            if node.get('IOObjectClass') == 'IOUSBHostDevice':
                selected = ((node.get('idVendor'), node.get('idProduct')) == (0x1a86, 0xfe10)
                            and node.get('locationID', 0) >> 24 == bus
                            and node.get('USB Address') == address)
            name = node.get('BSD Name', '')
            if selected and re.fullmatch(r'disk\d+', name):
                disks.add(name)
            for child in node.get('IORegistryEntryChildren', []):
                visit(child, selected)

        for node in tree:
            visit(node)
        for disk in sorted(disks):
            subprocess.run(['/usr/sbin/diskutil', 'eject', '/dev/' + disk],
                           check=True, capture_output=True, timeout=15)
    elif sys.platform.startswith('linux'):
        # Match the USB parent, then unmount any mounted block children.
        mounted = {line.split()[2] for line in Path('/proc/self/mountinfo').read_text().splitlines()}
        for node in Path('/sys/bus/usb/devices').iterdir():
            if not (node / 'busnum').exists() or not (node / 'devnum').exists():
                continue
            if (int((node / 'busnum').read_text()), int((node / 'devnum').read_text())) != (bus, address):
                continue
            for block in node.glob('**/block/*'):
                for media in [*block.iterdir(), block]:
                    if (media / 'dev').is_file() and (media / 'dev').read_text().strip() in mounted:
                        subprocess.run(['udisksctl', 'unmount', '-b', '/dev/' + media.name],
                                       check=True, capture_output=True, timeout=15)
    else:
        raise RuntimeError('Automatic storage ejection requires macOS or Linux.')


def wait_for_storage(original, enabled):
    deadline = time.monotonic() + 10
    # The firmware intentionally detaches for two seconds. Allow the host to
    # observe removal before looking for the same serial at its new address.
    time.sleep(2.1)
    while True:
        matches = [dot for dot in find_dots() if dot['serial'] == original['serial']]
        if len(matches) == 1:
            dot = matches[0]
            try:
                with usb.Device(bus=dot['bus'], address=dot['address']) as device:
                    status = device.storage_status()
                if status == dict(saved=enabled, active=enabled, state='READY'):
                    return dict(dot, **status)
            except (OSError, ValueError):
                pass
        if time.monotonic() >= deadline:
            raise RuntimeError('USB reconnect could not be verified. The setting is saved; '
                               'run sidepulse storage status or unplug and reconnect the Dot.')
        time.sleep(0.2)


def cmd_storage(args):
    try:
        devices = select_devices(find_dots(), find_pros(), args.device)
        if not devices:
            raise RuntimeError('No matching SidePulse found. Connect a Pro or a Dot with storage-control firmware; '
                               'use --device SERIAL, mounted drive, or Dot USB selector.')
        if args.storage_action != 'status' and len(devices) != 1:
            choices = ', '.join(f"{device['serial']} ({device['device']})" for device in devices)
            raise RuntimeError(f'Multiple devices found: {choices}. Select one with --device.')
        if args.storage_action == 'off' and any(d.get('product') == 'pro' for d in devices):
            raise RuntimeError('Pro supports on or readonly, not off. Use sidepulse storage readonly.')
        if args.storage_action == 'readonly' and any(d.get('product') != 'pro' for d in devices):
            raise RuntimeError('Readonly is supported by Pro only; Dot supports on or off.')
        results = []
        for dot in devices:
            if dot.get('product') == 'pro':
                results.append(pro_storage(dot, args.storage_action))
                continue
            with usb.Device(bus=dot['bus'], address=dot['address']) as device:
                status = device.storage_status()
                if args.storage_action != 'status':
                    enabled = args.storage_action == 'on'
                    if status['state'] == 'BUSY':
                        raise RuntimeError('The Dot is saving a setting; try again after it finishes.')
                    reconnect = status['active'] != enabled
                    if reconnect and status['active']:
                        eject_storage(dot['bus'], dot['address'])
                    if status['saved'] != enabled or status['state'] == 'FAILED':
                        status = device.set_storage(enabled)
                    if reconnect:
                        device.reconnect()
            result = dict(dot, **status)
            if args.storage_action != 'status' and reconnect:
                result = wait_for_storage(dot, enabled)
            results.append({key: result[key] for key in ('serial', 'device', 'saved', 'active', 'state')})
        if args.json:
            print(json.dumps(results, indent=2))
        else:
            for result in results:
                if result.get('product') == 'pro':
                    print(f"{result['serial']}: Pro storage {result['active']} "
                          f"(saved: {result['saved']}) — {result['device']}"
                          + (' — safely eject and reinsert to apply' if result['reinsert_required'] else ''))
                else:
                    mode = lambda value: 'on' if value else 'off'
                    print(f"{result['serial']}: USB storage {mode(result['active'])} "
                          f"(saved: {mode(result['saved'])}, {result['state'].lower()})"
                          + (f" — {result['device']}" if args.storage_action == 'status' else ''))
        return 0
    except (ImportError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        detail = exc.stderr.decode(errors='replace').strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
        print(f'SidePulse storage failed: {detail}', file=sys.stderr)
        return 1


def add_storage_parser(subparsers: argparse._SubParsersAction):
    storage = subparsers.add_parser('storage', help='Set Pro storage on/readonly or Dot USB storage on/off, or show settings.')
    commands = storage.add_subparsers(dest='storage_action', required=True)
    for action, help_text in [('on', 'Make Pro storage writable after reinsertion, or enable Dot USB storage.'),
                              ('off', 'Dot only: safely eject, disable USB storage, and reconnect automatically.'),
                              ('readonly', 'Pro only: advertise read-only storage after reinsertion.'),
                              ('status', 'Show saved and active storage settings.')]:
        command = commands.add_parser(action, help=help_text)
        command.add_argument('--device', help='Device serial, mounted drive, or Dot USB selector; required to change one of multiple devices.')
        command.add_argument('--json', action='store_true', help='Print storage settings as JSON.')
        command.set_defaults(func=cmd_storage)
