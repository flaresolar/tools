import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('upgrade', Path(__file__).parents[1] / 'upgrade.py')
upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upgrade)


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root, self.bin = base / 'bitcoin', base / 'bin'
        self.root.mkdir()
        self.bin.mkdir()
        self.archive, self.unit = base / 'release.tar.gz', base / 'bitcoind.service'
        self.unit.write_text('existing systemd unit\n')
        with tarfile.open(self.archive, 'w:gz') as tar:
            for name in ('bitcoind', 'bitcoin-cli', 'bitcoin-tx', 'bitcoin-util', 'bitcoin-wallet'):
                entry = tarfile.TarInfo(f'bitcoin-32.1/bin/{name}')
                entry.mode, entry.size = 0o755, 4
                tar.addfile(entry, io.BytesIO(b'test'))
            entry = tarfile.TarInfo('bitcoin-32.1/libexec/bitcoin-node')
            entry.size = 4
            tar.addfile(entry, io.BytesIO(b'node'))
        for name in upgrade.NAMES:
            (self.bin / name).symlink_to('/opt/bitcoin/bitcoin-31.1/bin/' + name)
        for key, value in {
            'ROOT': self.root, 'BIN': self.bin, 'CACHE': base / 'cache', 'UNIT': self.unit,
            'UNIT_SHA256': hashlib.sha256(self.unit.read_bytes()).hexdigest(),
        }.items():
            p = patch.object(upgrade, key, value)
            p.start()
            self.addCleanup(p.stop)
        self.calls = []
        self.fail_stop = False
        self.wallet_enabled = False
        self.wrong_version = False
        self.current_version = 310100
        self.selected = '32.1'
        self.prepared_versions = []
        self.fail_start = False
        self.pid = '0'

    def fake_run(self, *args, **kwargs):
        args = tuple(map(str, args))
        self.calls.append(args)
        if args[:2] == ('systemctl', 'stop') and self.fail_stop:
            raise RuntimeError('systemctl stop bitcoind.service: stop failed')
        if args[:2] == ('systemctl', 'start') and self.fail_start:
            raise RuntimeError('systemctl start bitcoind.service: start failed')
        if 'MainPID' in args:
            out = self.pid
        elif args[-1] == '--version':
            out = 'Bitcoin Core daemon version v' + self.selected + '.0 bitcoind'
        elif args[-1] == 'listwallets':
            return subprocess.CompletedProcess(args, 0 if self.wallet_enabled else 89,
                                               '[]' if self.wallet_enabled else '',
                                               '' if self.wallet_enabled else 'error code: -32601\nerror message:\nMethod not found')
        elif args[-1] == 'getnetworkinfo':
            started = ('systemctl', 'start', 'bitcoind.service') in self.calls
            version = upgrade.version_number(self.selected) if started and not self.wrong_version else self.current_version
            out = json.dumps({'version': version})
        elif args[-1] == 'getblockchaininfo':
            out = json.dumps({'blocks': 979424, 'initialblockdownload': False, 'pruned': True})
        else:
            out = ''
        return subprocess.CompletedProcess(args, 0, out, '')

    def prepared_release(self, version, directory):
        self.prepared_versions.append(version)
        return self.archive

    def execute(self, apply=True, version='32.1'):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(upgrade.os, 'geteuid', return_value=0), patch.object(upgrade, 'run', side_effect=self.fake_run), patch.object(upgrade, 'prepare_release', side_effect=self.prepared_release):
            upgrade.upgrade(version, apply)
        return output.getvalue()

    def test_verification_only_does_not_touch_service_or_release_links(self):
        self.assertIn('Verification only', self.execute(False))
        self.assertEqual(self.calls, [])
        self.assertFalse((self.root / 'bitcoin-32.1').exists())

    def test_success_keeps_unit_and_installs_complete_release_and_both_cli_links(self):
        before = self.unit.read_bytes()
        output = self.execute()
        dest = self.root / 'bitcoin-32.1'
        self.assertEqual((dest / 'libexec/bitcoin-node').read_bytes(), b'node')
        for name in upgrade.NAMES:
            self.assertEqual((self.bin / name).resolve(), dest / 'bin' / name)
        self.assertEqual((self.bin / 'bitcon-cli').resolve(), dest / 'bin/bitcoin-cli')
        self.assertEqual(self.unit.read_bytes(), before)
        self.assertLess(self.calls.index(('systemctl', 'stop', 'bitcoind.service')), self.calls.index(('systemctl', 'start', 'bitcoind.service')))
        self.assertIn('Stopping', output)
        self.assertIn('wallet disabled', output)

    def test_changed_unit_aborts_before_stop(self):
        self.unit.write_text('different unit')
        with self.assertRaisesRegex(RuntimeError, 'service.*changed'):
            self.execute()
        self.assertEqual(self.calls, [])

    def test_enabled_wallet_aborts_before_stop(self):
        self.wallet_enabled = True
        with self.assertRaisesRegex(RuntimeError, 'wallet'):
            self.execute()
        self.assertNotIn(('systemctl', 'stop', 'bitcoind.service'), self.calls)

    def test_stop_failure_does_not_change_links_or_start_service(self):
        self.fail_stop = True
        with self.assertRaisesRegex(RuntimeError, 'stop failed'):
            self.execute()
        self.assertIn('31.1', str((self.bin / 'bitcoind').readlink()))
        self.assertNotIn(('systemctl', 'start', 'bitcoind.service'), self.calls)

    def test_process_must_exit_before_switch(self):
        self.pid = '1234'
        with self.assertRaisesRegex(RuntimeError, 'still running'):
            self.execute()
        self.assertIn('31.1', str((self.bin / 'bitcoind').readlink()))

    def test_wrong_rpc_version_is_not_success(self):
        self.wrong_version = True
        with self.assertRaisesRegex(RuntimeError, 'version'):
            self.execute()

    def test_start_failure_does_not_automatically_downgrade(self):
        self.fail_start = True
        with self.assertRaisesRegex(RuntimeError, 'start failed'):
            self.execute()
        self.assertEqual((self.bin / 'bitcoind').resolve(), self.root / 'bitcoin-32.1/bin/bitcoind')
        self.assertEqual(self.calls.count(('systemctl', 'start', 'bitcoind.service')), 1)

    def test_latest_is_resolved_once_and_exact_target_is_used(self):
        with patch.object(upgrade, 'latest_version', return_value='32.1') as latest:
            self.execute(False, 'latest')
        latest.assert_called_once_with()
        self.assertEqual(self.prepared_versions, ['32.1'])

    def test_explicit_version_controls_installation_and_rpc_check(self):
        self.selected = '33.2'
        with tarfile.open(self.archive, 'w:gz') as tar:
            for name in upgrade.NAMES:
                entry = tarfile.TarInfo(f'bitcoin-33.2/bin/{name}')
                entry.mode, entry.size = 0o755, 4
                tar.addfile(entry, io.BytesIO(b'test'))
        self.execute(version='33.2')
        self.assertEqual(self.prepared_versions, ['33.2'])
        self.assertEqual((self.bin / 'bitcoind').resolve(), self.root / 'bitcoin-33.2/bin/bitcoind')

    def test_current_version_is_noop_without_restart_and_repairs_cli_alias(self):
        self.execute()
        self.calls.clear()
        self.current_version = 320100
        (self.bin / 'bitcon-cli').unlink()
        self.assertIn('already running', self.execute())
        self.assertNotIn(('systemctl', 'stop', 'bitcoind.service'), self.calls)
        self.assertNotIn(('systemctl', 'start', 'bitcoind.service'), self.calls)
        self.assertEqual((self.bin / 'bitcon-cli').resolve(), self.root / 'bitcoin-32.1/bin/bitcoin-cli')

    def test_older_target_is_rejected_before_stop(self):
        self.current_version = 330000
        with self.assertRaisesRegex(RuntimeError, 'downgrade'):
            self.execute()
        self.assertNotIn(('systemctl', 'stop', 'bitcoind.service'), self.calls)
        self.assertEqual(self.prepared_versions, [])

    def test_unverified_release_cannot_stop_service(self):
        with patch.object(self, 'prepared_release', side_effect=RuntimeError('signature verification failed')):
            with self.assertRaisesRegex(RuntimeError, 'signature'):
                self.execute()
        self.assertNotIn(('systemctl', 'stop', 'bitcoind.service'), self.calls)

    def test_interruption_during_stop_keeps_old_links(self):
        original = self.fake_run
        def interrupted(*args, **kwargs):
            if args[:2] == ('systemctl', 'stop'):
                raise KeyboardInterrupt()
            return original(*args, **kwargs)
        with patch.object(self, 'fake_run', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.execute()
        self.assertIn('31.1', str((self.bin / 'bitcoind').readlink()))
        self.assertNotIn(('systemctl', 'start', 'bitcoind.service'), self.calls)

    def test_command_failure_surfaces_operation_and_stderr(self):
        result = subprocess.CompletedProcess(['systemctl', 'stop', 'bitcoind.service'], 1, '', 'underlying stop error')
        with contextlib.redirect_stdout(io.StringIO()), patch.object(upgrade.subprocess, 'run', return_value=result):
            with self.assertRaisesRegex(RuntimeError, 'systemctl stop bitcoind.service.*underlying stop error'):
                upgrade.run('systemctl', 'stop', 'bitcoind.service')


class ReleaseTests(unittest.TestCase):
    def test_latest_comes_from_official_linux_release_link(self):
        page = b'<a href="/bin/bitcoin-core-32.1/bitcoin-32.1-x86_64-linux-gnu.tar.gz">Linux</a><a href="/bin/bitcoin-core-33.0rc1/">test</a>'
        with patch.object(upgrade, 'read_url', return_value=page) as fetch:
            self.assertEqual(upgrade.latest_version(), '32.1')
        fetch.assert_called_once_with('https://bitcoincore.org/en/download/')

    def test_ambiguous_or_missing_latest_fails_closed(self):
        for page in (b'no release', b'<a href="/bin/bitcoin-core-32.1/bitcoin-32.1-x86_64-linux-gnu.tar.gz">x</a><a href="/bin/bitcoin-core-33.0/bitcoin-33.0-x86_64-linux-gnu.tar.gz">y</a>'):
            with self.subTest(page=page), patch.object(upgrade, 'read_url', return_value=page):
                with self.assertRaisesRegex(RuntimeError, 'latest'):
                    upgrade.latest_version()

    def test_version_validation_and_rpc_numbers(self):
        for version, number in [('32.1', 320100), ('33.2.1', 330201), ('0.21.2', 210200)]:
            self.assertEqual(upgrade.version_number(version), number)
        for version in ('../32.1', '-1.0', '32.1rc1', '32.1;reboot', '32.1/other', '032.1', '32', '32.100', '32.1.0.1'):
            with self.subTest(version=version), self.assertRaises(ValueError):
                upgrade.version_number(version)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.cache = self.work / 'cache'
        self.cache.mkdir()
        self.archive = self.cache / 'bitcoin-32.1-x86_64-linux-gnu.tar.gz'
        self.archive.write_bytes(b'archive fixture')
        self.digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.status = ''.join('[GNUPG:] VALIDSIG subkey date timestamp 0 4 0 1 8 00 ' + key + '\n' for key in upgrade.SIGNERS.values())
        self.downloads = []
        self.bad_checksum = False
        self.missing_checksum = False

    def fake_download(self, url, path):
        self.downloads.append(url)
        if path.name == 'SHA256SUMS':
            checksum = '0' * 64 if self.bad_checksum else self.digest
            name = 'other-file.tar.gz' if self.missing_checksum else self.archive.name
            path.write_text(checksum + '  ' + name + '\n')
        elif path.name == self.archive.name:
            path.write_bytes(b'archive fixture')
        else:
            path.write_text('fixture')

    def prepare(self):
        with tempfile.TemporaryDirectory(dir=self.work) as verification, contextlib.redirect_stdout(io.StringIO()), patch.object(upgrade, 'CACHE', self.cache), patch.object(upgrade, 'download', side_effect=self.fake_download), patch.object(upgrade, 'run', side_effect=self.fake_gpg):
            return upgrade.prepare_release('32.1', verification)

    def fake_gpg(self, *args, **kwargs):
        return subprocess.CompletedProcess(args, 1 if '--verify' in args else 0, self.status if '--verify' in args else '', 'additional keys unavailable')

    def test_valid_two_signatures_and_cached_archive_pass(self):
        self.assertEqual(self.prepare(), self.archive)
        self.assertFalse(any(url.endswith('.tar.gz') for url in self.downloads))

    def test_uncached_archive_is_downloaded_and_verified(self):
        self.archive.unlink()
        self.assertEqual(self.prepare().read_bytes(), b'archive fixture')
        self.assertIn('https://bitcoincore.org/bin/bitcoin-core-32.1/' + self.archive.name, self.downloads)

    def test_missing_or_unpinned_or_bad_signature_aborts(self):
        for status in ('', self.status.splitlines()[0] + '\n', '[GNUPG:] VALIDSIG unknown date timestamp 0 4 0 1 8 00 UNKNOWN\n', self.status + '[GNUPG:] BADSIG key invalid\n', self.status + '[GNUPG:] EXPKEYSIG key expired\n'):
            with self.subTest(status=status):
                self.status = status
                with self.assertRaisesRegex(RuntimeError, 'signature'):
                    self.prepare()

    def test_corrupt_archive_aborts_with_path(self):
        self.bad_checksum = True
        with self.assertRaisesRegex(RuntimeError, 'SHA-256.*bitcoin-32.1-x86_64-linux-gnu.tar.gz'):
            self.prepare()

    def test_missing_checksum_aborts(self):
        self.missing_checksum = True
        with self.assertRaisesRegex(RuntimeError, 'checksum'):
            self.prepare()

    def test_download_failure_keeps_existing_file_and_removes_partial(self):
        path = self.work / 'download'
        path.write_bytes(b'existing')
        with contextlib.redirect_stdout(io.StringIO()), patch.object(upgrade, 'run', side_effect=RuntimeError('network failure')):
            with self.assertRaisesRegex(RuntimeError, 'network failure'):
                upgrade.download('https://bitcoincore.org/failure', path)
        self.assertEqual(path.read_bytes(), b'existing')
        self.assertEqual(list(self.work.glob('*.part')), [])


class CliTests(unittest.TestCase):
    def test_check_latest_only_prints_version_without_download_or_apply(self):
        with patch.object(upgrade, 'latest_version', return_value='33.0'), patch.object(upgrade, 'upgrade') as apply, contextlib.redirect_stdout(io.StringIO()) as output:
            upgrade.main(['--check-latest'])
        self.assertEqual(output.getvalue().strip(), '33.0')
        apply.assert_not_called()

    def test_check_latest_rejects_apply(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            upgrade.main(['--check-latest', '--apply'])


if __name__ == '__main__':
    unittest.main()
