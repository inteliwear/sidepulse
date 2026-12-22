from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
import pytest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sidepulse.cli import sidepulse_main
from sidepulse import firmware


PRO = firmware.FirmwareTarget('pro')
REV2 = firmware.FirmwareTarget('dot', 2)
REV5 = firmware.FirmwareTarget('dot', 5)


def package_bytes(product='pro', version='1.1.0', *, nested=True, tamper=False, revision=None,
                  payload=b'encrypted firmware payload'):
    title = firmware.PRODUCT_NAMES[product]
    note = f'For Dot hardware revision {revision} only.\n' if revision else ''
    files = {
        'FIRMWARE.BIN': payload,
        'README.txt': f'{title} firmware update - version {version}\n{note}'.encode(),
        'RELEASE_NOTES.txt': f'# {title} {version}\n'.encode(),
    }
    files['SHA256SUMS.txt'] = ''.join(
        f'{hashlib.sha256(data).hexdigest()}  {name}\n' for name, data in files.items()
    ).encode()
    if tamper:
        files['FIRMWARE.BIN'] = b'corrupt firmware'
    output = io.BytesIO()
    suffix = f'-rev{revision}' if revision else ''
    prefix = f'sidepulse-{product}-{version}{suffix}-ota/' if nested else ''
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(prefix + name, data)
    return output.getvalue()


class FirmwareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.device = self.make_device('pro')
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        self.addCleanup(patch.stopall)
        patch('sys.stdout', self.stdout).start()
        patch('sys.stderr', self.stderr).start()

    def make_device(self, product, version='1.0.5', revision=2):
        device = self.root / product
        device.mkdir(exist_ok=True)
        field = 'app_version' if product == 'dot' else 'release_version'
        board = f'board_revision {revision}\n' if product == 'dot' and revision else ''
        (device / 'STATUS.TXT').write_bytes(f'{field} {version}\nserial SP-123\n{board}'.encode() + b'\0' * 100)
        return device

    def make_package(self, product='pro', version='1.1.0', revision=2, **kwargs):
        revision = revision if product == 'dot' else None
        suffix = f'-rev{revision}' if revision else ''
        path = self.root / f'sidepulse-{product}-{version}{suffix}-ota.zip'
        path.write_bytes(package_bytes(product, version, revision=revision, **kwargs))
        return path

    def upgrade(self, package, *args):
        return sidepulse_main(['firmware', 'upgrade', '--device', str(self.device), '--file', str(package), *args])

    def test_version_reports_both_models_and_json(self):
        self.make_device('dot', '1.1.0')
        with patch.dict('os.environ', {'SIDEPULSE_MOUNT_ROOTS': str(self.root)}):
            self.assertEqual(sidepulse_main(['firmware', 'version', '--json']), 0)
        output = json.loads(self.stdout.getvalue())
        self.assertEqual([(d['model'], d['version']) for d in output], [('SidePulse Dot', '1.1.0'), ('SidePulse Pro', '1.0.5')])
        self.assertEqual(output[0]['serial'], 'SP-123')
        self.assertEqual(output[0]['board_revision'], 2)

    def test_explicit_renamed_drive_uses_status_not_volume_name(self):
        self.assertEqual(sidepulse_main(['firmware', 'version', '--device', str(self.device)]), 0)
        self.assertIn('SidePulse Pro: 1.0.5', self.stdout.getvalue())

    def test_version_uses_uncached_status_reader(self):
        status = b'release_version 1.1.0\nserial SP-123\n'
        with patch.object(firmware, 'read_status_bytes', return_value=status) as read:
            self.assertEqual(sidepulse_main(['firmware', 'version', '--device', str(self.device)]), 0)
        read.assert_called_once_with(self.device.resolve() / 'STATUS.TXT', max_bytes=65536)
        self.assertIn('SidePulse Pro: 1.1.0', self.stdout.getvalue())

    def test_version_fails_if_cache_invalidation_fails(self):
        with patch.object(firmware, 'read_status_bytes', side_effect=OSError('invalidation failed')):
            self.assertEqual(sidepulse_main(['firmware', 'version', '--device', str(self.device)]), 1)
        self.assertIn('invalidation failed', self.stderr.getvalue())

    def test_missing_device_fails_without_download(self):
        with patch.dict('os.environ', {'SIDEPULSE_MOUNT_ROOTS': str(self.root / 'missing')}), patch.object(firmware, 'download') as download:
            self.assertEqual(sidepulse_main(['firmware', 'upgrade']), 1)
            download.assert_not_called()
        self.assertIn('No mounted SidePulse', self.stderr.getvalue())

    def test_multiple_devices_require_selection_before_download(self):
        self.make_device('dot')
        with patch.dict('os.environ', {'SIDEPULSE_MOUNT_ROOTS': str(self.root)}), patch.object(firmware, 'download') as download:
            self.assertEqual(sidepulse_main(['firmware', 'upgrade']), 1)
            download.assert_not_called()
        self.assertIn('--device', self.stderr.getvalue())

    def test_all_selects_one_package_per_model_and_revision_and_writes_each_drive(self):
        dot = self.make_device('dot')
        other_dot = self.root / 'Dot 2'
        other_dot.mkdir()
        (other_dot / 'STATUS.TXT').write_text('app_version 1.0.5\nserial SPD-2\nboard_revision 2\n')
        rev5 = self.root / 'Dot 5'
        rev5.mkdir()
        (rev5 / 'STATUS.TXT').write_text('app_version 1.0.5\nserial SPD-5\nboard_revision 5\n')
        packages = {
            'sidepulse-dot-1.1.0-rev2-ota.zip': package_bytes('dot', revision=2, payload=b'rev2'),
            'sidepulse-dot-1.1.0-rev5-ota.zip': package_bytes('dot', revision=5, payload=b'rev5'),
            'sidepulse-pro-1.1.0-ota.zip': package_bytes(payload=b'pro'),
        }
        sums = ''.join(f'{hashlib.sha256(data).hexdigest()}  {name}\n' for name, data in packages.items())

        def download(url, **kwargs):
            self.assertIn('/v1.1.0/', url)
            return sums.encode() if url.endswith('/SHA256SUMS.txt') else packages[url.split('/')[-1]]

        with patch.dict('os.environ', {'SIDEPULSE_MOUNT_ROOTS': str(self.root)}), \
             patch.object(firmware, 'download', side_effect=download) as downloads:
            self.assertEqual(sidepulse_main(['firmware', 'upgrade', '--all', '--version', '1.1.0']), 0)
        self.assertCountEqual([call.args[0].split('/')[-1] for call in downloads.call_args_list
                               if call.args[0].endswith('.zip')], packages.keys())
        for drive, payload in ((dot, b'rev2'), (other_dot, b'rev2'), (rev5, b'rev5'), (self.device, b'pro')):
            self.assertEqual((drive / 'FIRMWARE.BIN').read_bytes(), payload)

    def test_all_continues_after_wrong_model_and_returns_failure(self):
        dot = self.make_device('dot')
        with patch.dict('os.environ', {'SIDEPULSE_MOUNT_ROOTS': str(self.root)}):
            self.assertEqual(sidepulse_main(['firmware', 'upgrade', '--all', '--file', str(self.make_package())]), 1)
        self.assertIn(str(dot.resolve()), self.stderr.getvalue())
        self.assertFalse((dot / 'FIRMWARE.BIN').exists())
        self.assertEqual((self.device / 'FIRMWARE.BIN').read_bytes(), b'encrypted firmware payload')

    def test_all_and_device_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit) as error:
            sidepulse_main(['firmware', 'upgrade', '--all', '--device', str(self.device)])
        self.assertEqual(error.exception.code, 2)

    def test_readonly_pro_uses_firmware_channel_and_dot_reports_write_requirement(self):
        open_path = Path.open

        def readonly_open(path, mode='r', *args, **kwargs):
            if path.name == 'FIRMWARE.BIN' and mode == 'wb':
                raise OSError(errno.EROFS, 'Read-only file system')
            return open_path(path, mode, *args, **kwargs)

        pro_package = self.make_package()
        dot_package = self.make_package('dot')
        dot = self.make_device('dot')
        with patch.object(Path, 'open', readonly_open), patch('sidepulse._vendor.read2me.Channel') as channel:
            self.assertEqual(self.upgrade(pro_package), 0)
            channel.assert_called_once_with(self.device.resolve() / 'setup.html')
            channel.return_value.__enter__.return_value.upload.assert_called_once_with(
                b'encrypted firmware payload', 'FIRMWARE.BIN')
            self.assertEqual(sidepulse_main(['firmware', 'upgrade', '--device', str(dot), '--file', str(dot_package)]), 1)
            self.assertEqual(channel.call_count, 1)
            self.assertIn('writable drive', self.stderr.getvalue())

    @unittest.skipUnless(hasattr(os, 'statvfs'), 'POSIX mount flags')
    def test_dry_run_detects_readonly_dot_drive(self):
        dot = self.make_device('dot')
        package = self.make_package('dot')
        with patch.object(os, 'statvfs', return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
            self.assertEqual(sidepulse_main(['firmware', 'upgrade', '--device', str(dot),
                                            '--file', str(package), '--dry-run']), 1)
        self.assertIn('writable drive', self.stderr.getvalue())
        self.assertFalse((dot / 'FIRMWARE.BIN').exists())

    def test_read_only_option_uses_pro_channel_even_on_writable_drive(self):
        package = self.make_package()
        with patch('sidepulse._vendor.read2me.Channel') as channel:
            receiver = channel.return_value.__enter__.return_value
            receiver.status.return_value = dict(state='IDLE', capacity=65536)
            self.assertEqual(self.upgrade(package, '--read-only', '--dry-run'), 0)
            receiver.upload.assert_not_called()
            self.assertEqual(self.upgrade(package, '--read-only'), 0)
            receiver.upload.assert_called_once_with(b'encrypted firmware payload', 'FIRMWARE.BIN')
        self.assertFalse((self.device / 'FIRMWARE.BIN').exists())

    def test_invalid_or_ambiguous_status_is_rejected(self):
        for status in ('hello\n', 'release_version 1.0.5\napp_version 1.0.5\n'):
            (self.device / 'STATUS.TXT').write_text(status)
            with self.assertRaises(firmware.FirmwareError):
                firmware.read_device(self.device)

    def test_older_pro_status_shows_unknown_release(self):
        (self.device / 'STATUS.TXT').write_text('firmware_version 12345\nfirmware_slot A\n')
        self.assertEqual(firmware.read_device(self.device).version, 'unknown')

    def test_copy_preserves_payload_and_existing_programs(self):
        for name in ('LEDS.LED', 'INIT.LED'):
            (self.device / name).write_text('existing program')
        (self.device / 'FIRMWARE.BIN').write_bytes(b'old firmware with a longer payload' * 100)
        with patch.object(firmware.os, 'fsync', wraps=firmware.os.fsync) as sync:
            self.assertEqual(self.upgrade(self.make_package()), 0)
            self.assertGreaterEqual(sync.call_count, 1)
        self.assertEqual((self.device / 'FIRMWARE.BIN').read_bytes(), b'encrypted firmware payload')
        for name in ('LEDS.LED', 'INIT.LED'):
            self.assertEqual((self.device / name).read_text(), 'existing program')
        self.assertIn('transferred', self.stdout.getvalue())
        self.assertIn('confirm installation', self.stdout.getvalue())

    def test_dry_run_verifies_without_writing(self):
        self.assertEqual(self.upgrade(self.make_package(), '--dry-run'), 0)
        self.assertFalse((self.device / 'FIRMWARE.BIN').exists())
        self.assertIn('Would upgrade', self.stdout.getvalue())

    def test_wrong_product_or_corrupt_package_never_writes(self):
        for package in (self.make_package('dot'), self.make_package(tamper=True)):
            self.assertEqual(self.upgrade(package), 1)
            self.assertFalse((self.device / 'FIRMWARE.BIN').exists())

    def test_wrong_dot_revision_is_refused_even_for_dry_runs_and_installed_versions(self):
        for board, package_board in ((2, 5), (5, 2)):
            self.device = self.make_device('dot', revision=board)
            for version in ('1.0.5', '1.1.0'):
                package = self.make_package('dot', version, revision=package_board)
                self.assertEqual(self.upgrade(package, '--dry-run'), 1)
                self.assertEqual(self.upgrade(package), 1)
                self.assertFalse((self.device / 'FIRMWARE.BIN').exists())
        self.assertIn('rev2', self.stderr.getvalue())
        self.assertIn('rev5', self.stderr.getvalue())

    def test_unverified_or_unsupported_dot_is_visible_but_cannot_upgrade(self):
        for revision in (None, 1, 3, 'bad', '5\nboard_revision 2'):
            self.device = self.make_device('dot', '1.1.14', revision=revision)
            with patch.object(firmware, 'download') as download:
                self.assertEqual(sidepulse_main(['firmware', 'version', '--device', str(self.device)]), 0)
                self.assertEqual(sidepulse_main(['firmware', 'upgrade', '--device', str(self.device)]), 1)
                self.assertEqual(self.upgrade(self.make_package('dot', '1.1.20')), 1)
                download.assert_not_called()
            self.assertFalse((self.device / 'FIRMWARE.BIN').exists())

    def test_dot_zip_needs_consistent_revision_in_filename_and_readme(self):
        for revision in (None, 2):
            data = package_bytes('dot', nested=False, revision=revision)
            with self.assertRaisesRegex(firmware.FirmwareError, 'revision'):
                firmware.read_package(data, 'sidepulse-dot-1.1.0-rev5-ota.zip')
        data = package_bytes('dot', nested=False)
        with self.assertRaisesRegex(firmware.FirmwareError, 'revision'):
            firmware.read_package(data, 'sidepulse-dot-1.1.0-ota.zip')

    def test_only_published_legacy_zips_are_accepted_for_rev2_and_never_for_rev5(self):
        for version in ('1.1.0', '1.1.14', '1.1.17'):
            folder = Path(__file__).resolve().parents[1] / 'firmware' / f'v{version}'
            path = folder / f'sidepulse-dot-{version}-ota.zip'
            sums = (folder / 'SHA256SUMS.txt').read_bytes()
            with patch.object(firmware, 'download', side_effect=[sums, path.read_bytes()]):
                package = firmware.load_package(REV2, version, None)
            self.assertEqual(package.board_revision, 2)
            self.assertEqual(firmware.load_package(REV2, None, path), package)
            with self.assertRaisesRegex(firmware.FirmwareError, 'rev5'):
                firmware.load_package(REV5, None, path)
            for target, manifest in ((REV5, sums), (REV2, b'0' * 64 + b'  ' + path.name.encode())):
                with patch.object(firmware, 'download', return_value=manifest) as download:
                    with self.assertRaisesRegex(firmware.FirmwareError, 'No published'):
                        firmware.load_package(target, version, None)
                    self.assertEqual(download.call_count, 1)

    def test_same_version_is_noop_and_downgrade_is_rejected(self):
        self.assertEqual(self.upgrade(self.make_package(version='1.0.5')), 0)
        self.assertEqual(self.upgrade(self.make_package(version='1.0.4')), 1)
        self.assertFalse((self.device / 'FIRMWARE.BIN').exists())

    def test_status_identity_is_rechecked_after_download(self):
        package = firmware.FirmwarePackage('pro', '1.1.0', b'payload')
        def load(*args):
            (self.device / 'STATUS.TXT').write_text('release_version 1.0.5\nserial DIFFERENT\n')
            return package
        with patch.object(firmware, 'load_package', side_effect=load):
            self.assertEqual(self.upgrade(self.make_package()), 1)
        self.assertFalse((self.device / 'FIRMWARE.BIN').exists())

    def test_failed_flush_is_not_reported_as_success(self):
        with patch.object(firmware.os, 'fsync', side_effect=OSError(errno.EROFS, 'write failed')), \
             patch('sidepulse._vendor.read2me.Channel') as channel:
            self.assertEqual(self.upgrade(self.make_package()), 1)
            channel.assert_not_called()
        self.assertNotIn('transferred', self.stdout.getvalue())
        self.assertIn('did not finish', self.stderr.getvalue())

    def test_symlink_target_is_rejected(self):
        outside = self.root / 'unrelated'
        outside.write_bytes(b'keep me')
        try:
            (self.device / 'FIRMWARE.BIN').symlink_to(outside)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows account cannot create symlinks")
            raise
        self.assertEqual(self.upgrade(self.make_package()), 1)
        self.assertEqual(outside.read_bytes(), b'keep me')

    def test_flat_and_nested_packages_are_supported(self):
        for nested in (True, False):
            parsed = firmware.read_package(package_bytes(nested=nested), 'sidepulse-pro-1.1.0-ota.zip')
            self.assertEqual(parsed.version, '1.1.0')
            self.assertEqual(parsed.payload, b'encrypted firmware payload')

    def test_extra_and_traversal_entries_are_rejected(self):
        for extra in ('../outside', 'sidepulse-pro-1.1.0-ota/extra.txt'):
            data = io.BytesIO(package_bytes())
            with zipfile.ZipFile(data, 'a') as archive:
                archive.writestr(extra, 'unwanted')
            with self.assertRaises(firmware.FirmwareError):
                firmware.read_package(data.getvalue(), 'sidepulse-pro-1.1.0-ota.zip')

    def test_renamed_model_and_version_are_rejected(self):
        for filename in ('sidepulse-dot-1.1.0-ota.zip', 'sidepulse-pro-2.0.0-ota.zip'):
            with self.assertRaises(firmware.FirmwareError):
                firmware.read_package(package_bytes(nested=False), filename)

    def test_latest_release_is_selected_numerically(self):
        entries = [{'name': name, 'type': 'dir'} for name in ('v1.9.0', 'v1.10.0', 'v2.0.0-beta')]
        with patch.object(firmware, 'download', return_value=json.dumps(entries).encode()):
            self.assertEqual(firmware.published_versions(), ['1.10.0', '1.9.0'])

    def test_latest_release_is_selected_for_the_connected_model(self):
        data = package_bytes('dot', revision=5)
        sums = f'{hashlib.sha256(data).hexdigest()}  sidepulse-dot-1.1.0-rev5-ota.zip\n'.encode()
        other = f'{"0" * 64}  sidepulse-dot-1.2.0-rev2-ota.zip\n{"1" * 64}  sidepulse-pro-1.2.0-ota.zip\n'.encode()
        with patch.object(firmware, 'published_versions', return_value=['1.2.0', '1.1.0']), \
             patch.object(firmware, 'download', side_effect=[other, sums, data]):
            self.assertEqual(firmware.load_package(REV5, None, None).version, '1.1.0')

    def test_requested_version_never_falls_back_to_another_release(self):
        sums = f'{"0" * 64}  sidepulse-dot-1.2.0-rev5-ota.zip\n'.encode()
        with patch.object(firmware, 'download', return_value=sums) as download:
            with self.assertRaisesRegex(firmware.FirmwareError, 'rev2'):
                firmware.load_package(REV2, '1.2.0', None)
        self.assertEqual(download.call_count, 1)

    def test_remote_package_is_verified_against_outer_checksum(self):
        data = package_bytes()
        sums = f'{hashlib.sha256(data).hexdigest()}  sidepulse-pro-1.1.0-ota.zip\n'.encode()
        with patch.object(firmware, 'download', side_effect=[sums, data]) as download:
            package = firmware.load_package(PRO, '1.1', None)
        self.assertEqual(package.version, '1.1.0')
        self.assertIn('/v1.1.0/SHA256SUMS.txt', download.call_args_list[0].args[0])
        with patch.object(firmware, 'download', side_effect=[sums, data + b'corruption']):
            with self.assertRaises(firmware.FirmwareError):
                firmware.load_package(PRO, '1.1.0', None)

    def test_network_failure_and_invalid_zip_have_friendly_errors(self):
        with patch.object(firmware.urllib.request, 'urlopen', side_effect=OSError('offline')):
            self.assertEqual(sidepulse_main(['firmware', 'upgrade', '--device', str(self.device)]), 1)
        self.assertIn('--file', self.stderr.getvalue())
        with self.assertRaises(firmware.FirmwareError):
            firmware.read_package(b'not a zip', 'sidepulse-pro-1.1.0-ota.zip')

    def test_download_size_is_bounded(self):
        with patch.object(firmware.urllib.request, 'urlopen', return_value=io.BytesIO(b'0123456789')):
            with self.assertRaises(firmware.FirmwareError):
                firmware.download('https://example.com', limit=3)

    def test_invalid_version_does_not_download(self):
        with patch.object(firmware, 'download') as download:
            with self.assertRaises(firmware.FirmwareError):
                firmware.load_package(PRO, '../other', None)
            download.assert_not_called()
