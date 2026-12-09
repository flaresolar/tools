# Bitcoin Core upgrade for sisko

`upgrade.py` queries the official recommended stable release, downloads the Linux
x86_64 archive if it is not cached, authenticates its signed checksums, and optionally
installs it. This is an upgrade tool: selecting an older version for installation is
rejected. A specific version may still be downloaded and verified without deployment.

## Commands

Query the latest version only (no archive download or service changes):

```bash
python3 /opt/tools/bitcoin-upgrade/upgrade.py --check-latest
```

Download and verify the latest release, without installing it:

```bash
python3 /opt/tools/bitcoin-upgrade/upgrade.py latest
```

Install the latest release when ready:

```bash
sudo python3 /opt/tools/bitcoin-upgrade/upgrade.py latest --apply
```

Select a particular stable release instead:

```bash
python3 /opt/tools/bitcoin-upgrade/upgrade.py 32.1
sudo python3 /opt/tools/bitcoin-upgrade/upgrade.py 32.1 --apply
```

The version argument defaults to `latest`. Existing `upgrade.py` and
`upgrade.py --apply` invocations therefore continue to work. Pre-release names and
malformed versions are rejected. `--check-latest` cannot be combined with `--apply`
or an explicit version. Network access is required for fresh metadata and keys,
even when the archive is cached.

Every command and download prints progress. To save a deployment log in Bash:

```bash
set -o pipefail
sudo python3 -u /opt/tools/bitcoin-upgrade/upgrade.py latest --apply 2>&1 | tee /opt/tools/bitcoin-upgrade/upgrade.log
```

## Authentication

`latest` comes from the Linux release link on the
[official download page](https://bitcoincore.org/en/download/), rather than the most
recently dated directory, which might be an older maintenance branch. The chosen
version is resolved once per invocation. Explicit versions use their corresponding
[official release directory](https://bitcoincore.org/bin/).

Every verification/install invocation fetches that release's `SHA256SUMS` and
`SHA256SUMS.asc`, plus the public keys from the official
[guix.sigs repository](https://github.com/bitcoin-core/guix.sigs/tree/main/builder-keys).
It checks the checksum signatures in a temporary isolated GPG keyring and requires
valid signatures matching **both** of these pinned primary fingerprints:

| Builder | Primary fingerprint |
| --- | --- |
| Ava Chow | `152812300785C96444D3334D17565732E08E5E41` |
| Michael Ford | `E777299FC265DD04793070EB944D35F9AC3DB76A` |

It then computes the archive's SHA-256 and compares it with the authenticated entry
for that exact filename. Cached archives are rechecked every time. Bad, missing,
revoked or expired signatures, missing/duplicate checksums, and hash mismatches abort
before any service stop. Other signatures with unavailable keys are allowed; this
can make GPG return nonzero despite both required signatures being valid.
The script uses GPG's machine-readable signature status to make that distinction.

The trusted fingerprints are fixed; key rotation or a release without both required
signers requires reviewing/updating the trusted keys. A changed key is never silently
trusted. This validates the distributed binaries; it does not reproduce their build.

## Deployment behavior

With `--apply`, root is required. The script checks the existing systemd unit against
its recorded checksum and refuses an unexpected unit change. It preserves
`User=bitcoin`, `Group=bitcoin`, the service account, `/venus/Data/BTC_DATA/bitcoin.conf`,
foreground operation, pruning configuration and existing blockchain data. RPC checks
run through `runuser -u bitcoin` and require wallet RPCs to be disabled.

The script installs the complete release, including `bin/` and `libexec/`, under
`/opt/bitcoin/bitcoin-VERSION`. It waits for systemd shutdown and checks that MainPID
is zero before switching the existing `bitcoind`, `bitcoin-cli`, `bitcoin-tx`,
`bitcoin-util`, and `bitcoin-wallet` symlinks in `/usr/local/bin`. It also maintains the
requested `bitcon-cli` alias. It keeps old release directories and does not replace
regular files at these link destinations.

If the target version is already running from the expected release directory,
`--apply` checks wallet-disabled operation and repairs tool links as needed without
restarting. Otherwise it starts the existing service and checks systemd state,
RPC version, blockchain RPC health and wallet-disabled operation.

Shutdown uses the existing unit's 600-second timeout. RPC checks wait up to 180
seconds. A startup timeout does not necessarily mean startup has stopped; inspect
the journal. No configuration, index or blockchain migration is requested by the
script, although a new Bitcoin Core release may update its own data during startup.
No blockchain snapshot or backup is made.

Afterwards:

```bash
sudo -u bitcoin bitcoin-cli -datadir=/venus/Data/BTC_DATA getblockchaininfo
sudo -u bitcoin bitcon-cli -datadir=/venus/Data/BTC_DATA getnetworkinfo
systemctl status bitcoind.service --no-pager
```

## Interruption and recovery

Ctrl-C exits 130. Incomplete download files are removed; complete archives remain
in adjacent `release/` and are revalidated on the next run. Signature/checksum files
and imported keys are temporary. A failed hash check leaves the cached archive in
place for inspection; remove that specific archive before retrying its download.

There is one release per invocation, so there is no bulk batching or deployment
checkpoint. There is no automatic deployment resume, rollback, downgrade or deletion.
A systemd job may continue after interruption. Failure after shutdown may leave the
node stopped; interruption while switching links may leave tools on different versions.
Inspect before recovery:

```bash
systemctl status bitcoind.service --no-pager
journalctl -u bitcoind.service -n 60 --no-pager
ls -l /usr/local/bin/bitcoind /usr/local/bin/bitcoin-cli /usr/local/bin/bitcon-cli
```

Make the links consistent before starting a stopped service. An existing target
directory is refused unless it is the release already running. Inspect it before
retrying; do not blindly delete it. Review data compatibility before any manual downgrade.

## Verification

The tests use temporary directories and simulated service/RPC/network responses:

```bash
python3 -m unittest discover -s /opt/tools/bitcoin-upgrade/tests -v
```

On 2026-12-09, `--check-latest` returned 32.1. Verification-only mode also authenticated
the cached 32.1 archive using fresh official checksum/signature/key downloads.
The live links already pointed to 32.1 before this script update. No live deployment
or restart was performed while making this update.
