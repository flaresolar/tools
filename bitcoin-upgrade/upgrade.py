#!/usr/bin/env python3
# Download, authenticate and optionally install a Bitcoin Core release on sisko.
# Parameters: [latest|VERSION] (default latest), --check-latest (query only),
# --apply (install/restart as root). Default downloads/verifies without deployment.
# Uses official HTTPS downloads, two pinned signing keys and signed SHA-256 sums.
# Caches complete archives in adjacent release/; prints steps/download progress.
# Preserves bitcoin:bitcoin, the unit, bitcoin.conf and blockchain; rejects downgrades.
# Ctrl-C exits 130; partial downloads are removed, completed archives are reusable.
# No automatic deployment resume/rollback; inspect service/links after interruption.
# Examples: upgrade.py --check-latest; upgrade.py latest; sudo ./upgrade.py 32.1 --apply
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tarfile
import tempfile
from urllib.request import urlopen

ROOT = Path('/opt/bitcoin')
BIN = Path('/usr/local/bin')
UNIT = Path('/etc/systemd/system/bitcoind.service')
CACHE = Path(__file__).resolve().parent / 'release'
UNIT_SHA256 = 'a76fd1e5e0498ecdcd2345cb54646e5dec80c38358e6fccb52f7a1ad734a19ba'
NAMES = ('bitcoind', 'bitcoin-cli', 'bitcoin-tx', 'bitcoin-util', 'bitcoin-wallet')
SIGNERS = {
    'achow101': '152812300785C96444D3334D17565732E08E5E41',
    'fanquake': 'E777299FC265DD04793070EB944D35F9AC3DB76A',
}


def run(*args, check=True, timeout=60, capture=True):
    args = list(map(str, args))
    print('+ ' + shlex.join(args), flush=True)
    result = subprocess.run(args, capture_output=capture, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f'{shlex.join(args)}: exit {result.returncode}: {result.stderr or ""} {result.stdout or ""}')
    return result


def version_number(version):
    if not re.fullmatch(r'(0|[1-9]\d*)\.(0|[1-9]\d?)(?:\.(0|[1-9]\d?))?(?:\.(0|[1-9]\d?))?', version):
        raise ValueError(f'Invalid stable release version: {version!r}')
    parts = list(map(int, version.split('.')))
    if parts[0] and len(parts) > 3:
        raise ValueError(f'Invalid stable release version: {version!r}')
    major, minor, patch, revision = (parts + [0] * 4)[:4]
    return minor * 10000 + patch * 100 + revision if major == 0 else major * 10000 + minor * 100 + patch


def read_url(url):
    try:
        with urlopen(url, timeout=30) as response:
            if not response.geturl().startswith('https://bitcoincore.org/'):
                raise RuntimeError(f'Unexpected redirect for {url}: {response.geturl()}')
            return response.read()
    except OSError as exc:
        raise RuntimeError(f'Query {url} failed: {exc}') from exc


def latest_version():
    page = read_url('https://bitcoincore.org/en/download/').decode('utf-8')
    versions = set(re.findall(r'''href=["'](?:https://bitcoincore\.org)?/bin/bitcoin-core-([0-9.]+)/bitcoin-\1-x86_64-linux-gnu\.tar\.gz["']''', page))
    if len(versions) != 1:
        raise RuntimeError('Cannot determine a unique latest stable Linux release from the official download page')
    version = versions.pop()
    version_number(version)
    return version


def download(url, path):
    print(f'Downloading {url} -> {path}', flush=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + '.', suffix='.part', delete=False) as stream:
        partial = Path(stream.name)
    try:
        run('curl', '--fail', '--location', '--show-error', '--progress-bar',
            '--proto', '=https', '--proto-redir', '=https', '--connect-timeout', '20',
            '--max-time', '300', '--output', partial, url, capture=False, timeout=330)
        partial.chmod(0o644)
        partial.replace(path)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f'Download {url} -> {path} failed: {exc}') from exc
    finally:
        partial.unlink(missing_ok=True)


def prepare_release(version, directory):
    directory = Path(directory)
    base = f'https://bitcoincore.org/bin/bitcoin-core-{version}/'
    for name in ('SHA256SUMS', 'SHA256SUMS.asc'):
        download(base + name, directory / name)
    keys = []
    for signer in SIGNERS:
        key = directory / f'{signer}.gpg'
        download(f'https://raw.githubusercontent.com/bitcoin-core/guix.sigs/main/builder-keys/{signer}.gpg', key)
        keys.append(key)
    keyring = directory / 'gnupg'
    keyring.mkdir(mode=0o700)
    run('gpg', '--homedir', keyring, '--batch', '--import', *keys)
    result = run('gpg', '--homedir', keyring, '--batch', '--status-fd', '1', '--verify',
                 directory / 'SHA256SUMS.asc', directory / 'SHA256SUMS', check=False)
    status = result.stdout
    valid = {line.split()[-1] for line in status.splitlines() if line.startswith('[GNUPG:] VALIDSIG ')}
    invalid = any(f'[GNUPG:] {event} ' in status for event in ('BADSIG', 'REVKEYSIG', 'EXPKEYSIG', 'EXPSIG'))
    if invalid or not set(SIGNERS.values()) <= valid:
        raise RuntimeError(f'Checksum signature verification failed: {directory / "SHA256SUMS.asc"}: {result.stderr}')
    print('Verified checksum signatures: ' + ', '.join(SIGNERS), flush=True)
    name = f'bitcoin-{version}-x86_64-linux-gnu.tar.gz'
    checksums = [parts[0].lower() for line in (directory / 'SHA256SUMS').read_text().splitlines()
                 if len(parts := line.split()) == 2 and parts[1].lstrip('*') == name]
    if len(checksums) != 1 or not re.fullmatch('[0-9a-f]{64}', checksums[0]):
        raise RuntimeError(f'Expected one signed checksum for {name}')
    CACHE.mkdir(exist_ok=True)
    archive = CACHE / name
    if not archive.exists():
        download(base + name, archive)
    with archive.open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    if actual != checksums[0]:
        raise RuntimeError(f'SHA-256 mismatch: {archive}; expected {checksums[0]}, got {actual}')
    print(f'Verified SHA-256: {archive}: {actual}', flush=True)
    return archive


def rpc(method):
    return run('runuser', '-u', 'bitcoin', '--', BIN / 'bitcoin-cli',
               '-datadir=/venus/Data/BTC_DATA', '-conf=/venus/Data/BTC_DATA/bitcoin.conf',
               '-rpcwait', '-rpcwaittimeout=180', method, check=False, timeout=200)


def wallet_disabled():
    result = rpc('listwallets')
    if not result.returncode or 'error code: -32601' not in result.stderr:
        raise RuntimeError(f'Expected wallet RPC to be disabled: {result.stderr.strip()} {result.stdout.strip()}')


def rpc_info(method):
    result = rpc(method)
    if result.returncode:
        raise RuntimeError(f'{method}: {result.stderr.strip()} {result.stdout.strip()}')
    return json.loads(result.stdout)


def update_links(dest):
    for name in NAMES:
        if not (dest / 'bin' / name).is_file():
            raise FileNotFoundError(f'Missing release tool: {dest / "bin" / name}')
    for name in (*NAMES, 'bitcon-cli'):
        target = dest / 'bin' / ('bitcoin-cli' if name == 'bitcon-cli' else name)
        link = BIN / name
        if link.is_symlink() and link.resolve() == target:
            continue
        print(f'Linking {link} -> {target}', flush=True)
        temporary = BIN / f'.{name}.upgrade-{os.getpid()}'
        try:
            temporary.symlink_to(target)
            temporary.replace(link)
        finally:
            temporary.unlink(missing_ok=True)


def upgrade(version='latest', apply=False):
    version = latest_version() if version == 'latest' else version
    expected = version_number(version)
    print(f'Selected Bitcoin Core {version}', flush=True)
    if hashlib.sha256(UNIT.read_bytes()).hexdigest() != UNIT_SHA256:
        raise RuntimeError(f'service definition changed: {UNIT}; review before upgrading')
    if apply and os.geteuid() != 0:
        raise RuntimeError('--apply requires root (sudo)')
    if apply:
        for name in (*NAMES, 'bitcon-cli'):
            link = BIN / name
            if link.exists() and not link.is_symlink():
                raise RuntimeError(f'Refusing to replace a non-symlink: {link}')
        run('systemctl', 'is-active', '--quiet', 'bitcoind.service')
        wallet_disabled()
        current = rpc_info('getnetworkinfo')['version']
        if current > expected:
            raise RuntimeError(f'Refusing downgrade: running RPC version {current}, requested {version} ({expected})')
    with tempfile.TemporaryDirectory(prefix='bitcoin-verify-') as verification:
        archive_path = prepare_release(version, verification)
        if not apply:
            print(f'Verification only. Install/restart with: sudo python3 {Path(__file__).resolve()} {version} --apply', flush=True)
            return
        dest = ROOT / f'bitcoin-{version}'
        if dest.exists():
            if current == expected and (BIN / 'bitcoind').resolve() == dest / 'bin/bitcoind':
                update_links(dest)
                print(f'Bitcoin Core {version} already running; wallet disabled; no restart needed', flush=True)
                return
            raise FileExistsError(f'{dest}: already exists; inspect the previous installation before retrying')
        with tempfile.TemporaryDirectory(prefix='.upgrade-', dir=ROOT) as staging:
            print(f'Extracting complete release into {staging}', flush=True)
            with tarfile.open(archive_path) as archive:
                archive.extractall(staging, filter='data')
            extracted = Path(staging) / dest.name
            for name in NAMES:
                if not (extracted / 'bin' / name).is_file():
                    raise FileNotFoundError(f'Missing release tool: {extracted / "bin" / name}')
            output = run(extracted / 'bin/bitcoind', '--version').stdout
            match = re.search(r'version v([0-9.]+)(?:\s|$)', output)
            if not match or version_number(match[1]) != expected:
                raise RuntimeError(f'Unexpected staged bitcoind version: {output}')
            print('Stopping bitcoind.service; waiting for complete shutdown', flush=True)
            run('systemctl', 'stop', 'bitcoind.service', timeout=660)
            if run('systemctl', 'show', 'bitcoind.service', '-p', 'MainPID', '--value').stdout.strip() != '0':
                raise RuntimeError('bitcoind is still running; release links have not changed')
            extracted.rename(dest)
            update_links(dest)
        run('systemctl', 'start', 'bitcoind.service', timeout=120)
        info = rpc_info('getnetworkinfo')
        if info['version'] != expected:
            raise RuntimeError(f'Unexpected running RPC version: {info["version"]}; expected {expected}')
        print('getblockchaininfo: ' + json.dumps(rpc_info('getblockchaininfo')), flush=True)
        wallet_disabled()
        run('systemctl', 'is-active', '--quiet', 'bitcoind.service')
        print(f'Bitcoin Core {version} healthy; wallet disabled; old releases retained', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Query, verify or install an official Bitcoin Core Linux release')
    parser.add_argument('version', nargs='?', default='latest', help='latest (default) or an explicit stable version, e.g. 32.1')
    parser.add_argument('--check-latest', action='store_true', help='print the latest version without downloading or installing')
    parser.add_argument('--apply', action='store_true', help='install and restart bitcoind as needed (requires root)')
    args = parser.parse_args(argv)
    if args.check_latest and (args.apply or args.version != 'latest'):
        parser.error('--check-latest cannot be combined with --apply or an explicit version')
    if args.check_latest:
        print(latest_version())
    else:
        upgrade(args.version, args.apply)


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, tarfile.TarError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        print(f'FAILED: {exc or "interrupted"}. Inspect systemctl status bitcoind.service and release links before retrying; see README.md.', flush=True)
        raise SystemExit(130 if isinstance(exc, KeyboardInterrupt) else 1)
