# github-backup-forgejo

Back up GitHub repositories and metadata into local bare mirrors, snapshot them with restic, and browse or clone the successful backups through an authenticated, read-only Forgejo interface.

This project is designed for a dedicated Debian LXC. Forgejo is a presentation layer: the mirrors under `data/` and their restic snapshots remain authoritative. It is not a bidirectional GitHub mirror.

## What it provides

- Complete bare Git mirrors, refs, history, wikis, LFS objects, metadata, releases, assets, and attachments supported by `python-github-backup`.
- Hourly activity-aware scheduling within an hourly GitHub API budget, and a weekly full refresh spread over as many hours as it needs.
- A 1,500-request GitHub REST quota reserve by default.
- Mandatory restic snapshots before and after selected updates.
- A GitHub-like Forgejo browser with private repositories and authenticated HTTPS clone access.
- Individually revocable, read-only credentials for people and agents.
- A no-write backup dry-run and a publication safety audit.

## Important trust boundaries

- The GitHub CLI credential can read everything you authorize. Keep its store private.
- The Forgejo synchronization account is an administrator because it creates and updates mirrors. Never give that credential to an agent.
- Agent accounts are restricted and receive only read scopes.
- The included restic commands use `--insecure-no-password` for compatibility with the original deployment. Anyone who can read that restic repository can read the backups. Put the container and its storage behind an appropriate host/storage trust boundary.
- The generated Forgejo certificate is signed by a local CA. Import its public CA certificate into clients; do not disable TLS verification.
- The installer adds a Forgejo-specific nftables rule that accepts its port from RFC1918 networks and rejects other sources. Review it if your LAN uses different ranges or the container already has firewall policy.

See [docs/security.md](docs/security.md) before exposing the service.

## Requirements

- A Debian LXC with systemd and enough storage for the live backup plus restic history.
- Root access during installation.
- A dedicated unprivileged user named `backup`.
- GitHub CLI authentication with access to the repositories being archived.
- Python 3, Git, Git LFS, restic, nftables, curl, GnuPG, and OpenSSL.

The supplied units use these paths:

```text
/opt/github-backup-forgejo       project, configuration, backup data, snapshots
/var/lib/github-backup-forgejo   service user's home and GitHub CLI store
/etc/github-backup-forgejo       environment, Forgejo CA, synchronization credential
```

To use a different service user or installation path, edit the copied systemd units before enabling them. Script-level paths can also be changed with `GITHUB_BACKUP_BASE`.

## Manual installation

Run these commands inside the dedicated Debian container. Set `SOURCE_DIR` to the local checkout you reviewed.

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git git-lfs gh gnupg nftables openssl python3 python3-venv restic util-linux

sudo useradd --system --create-home \
  --home-dir /var/lib/github-backup-forgejo \
  --shell /bin/bash backup

SOURCE_DIR=/path/to/github-backup-forgejo
sudo install -d -o root -g root -m 0755 /opt/github-backup-forgejo
sudo cp -a "$SOURCE_DIR"/. /opt/github-backup-forgejo/
sudo chown -R root:root /opt/github-backup-forgejo
sudo install -d -o backup -g backup -m 0700 \
  /opt/github-backup-forgejo/data \
  /opt/github-backup-forgejo/logs \
  /opt/github-backup-forgejo/snapshots \
  /opt/github-backup-forgejo/restore
sudo chown backup:backup /opt/github-backup-forgejo/config

sudo python3 -m venv /opt/github-backup-forgejo/venv
sudo /opt/github-backup-forgejo/venv/bin/pip install --requirement \
  /opt/github-backup-forgejo/requirements.txt
```

Copy the runtime examples. Replace `example-owner` with each additional GitHub organization to back up. The user authenticated by `gh` is discovered automatically, so do not add that personal owner to `owners.conf`.

```bash
sudo -u backup cp /opt/github-backup-forgejo/config/settings.conf.example \
  /opt/github-backup-forgejo/config/settings.conf
sudo -u backup cp /opt/github-backup-forgejo/config/owners.conf.example \
  /opt/github-backup-forgejo/config/owners.conf
sudo -u backup cp /opt/github-backup-forgejo/config/rating-overrides.conf.example \
  /opt/github-backup-forgejo/config/rating-overrides.conf

sudo install -d -o root -g root -m 0755 /etc/github-backup-forgejo
sudo install -o root -g root -m 0644 \
  /opt/github-backup-forgejo/config/github-backup-forgejo.env.example \
  /etc/github-backup-forgejo/environment
```

Authenticate GitHub CLI as the service user. Choose the minimum GitHub scopes that still expose all repositories and metadata you intend to archive.

```bash
sudo -u backup -H gh auth login
sudo -u backup -H gh auth status
```

Initialize the local restic repository:

```bash
sudo -u backup restic --repo /opt/github-backup-forgejo/snapshots \
  --insecure-no-password init
sudo -u backup restic --repo /opt/github-backup-forgejo/snapshots \
  --insecure-no-password check
```

Install the backup services, but do not enable the timers yet:

```bash
sudo install -o root -g root -m 0644 \
  /opt/github-backup-forgejo/systemd/github-backup.service \
  /opt/github-backup-forgejo/systemd/github-backup.timer \
  /opt/github-backup-forgejo/systemd/github-backup-rating.service \
  /opt/github-backup-forgejo/systemd/github-backup-rating.timer \
  /etc/systemd/system/
sudo systemctl daemon-reload
```

## Initial rating and backup

The first dry-run validates GitHub authentication, storage, repository discovery, quota, ratings, and selection without changing backup data or creating snapshots:

```bash
sudo -u backup -H /opt/github-backup-forgejo/scripts/backup.sh --dry-run
sudo -u backup -H /opt/github-backup-forgejo/scripts/backup.sh --full
```

Inspect the result and validate the mirrors before adding Forgejo:

```bash
sudo -u backup sed -n '1,40p' /opt/github-backup-forgejo/config/last-result.env
sudo -u backup find /opt/github-backup-forgejo/data -type d -name repository \
  -exec git --git-dir={} fsck --full \;
sudo -u backup restic --repo /opt/github-backup-forgejo/snapshots \
  --insecure-no-password check
```

## Forgejo setup

Copy and edit the Forgejo settings. Keep the pinned version, digest, and signing fingerprint together; changing only one makes verification fail.

```bash
sudo install -o root -g root -m 0600 \
  /opt/github-backup-forgejo/config/forgejo.conf.example \
  /etc/github-backup-forgejo/forgejo.conf
sudoedit /etc/github-backup-forgejo/forgejo.conf

sudo env FORGEJO_INSTALL_CONFIG=/etc/github-backup-forgejo/forgejo.conf \
  /opt/github-backup-forgejo/scripts/install-forgejo.sh \
  --public-host backup.example.test
```

Use a resolvable hostname or the container's current LAN address in place of `backup.example.test`. The installer downloads the pinned Forgejo binary, verifies its digest and signature, creates a local CA and HTTPS configuration, installs the Forgejo/sync units, creates the private organization and Readers team, and stores bootstrap credentials in root-only files. It does not print credentials.

After importing `/etc/github-backup-forgejo/forgejo-ca.crt` into your browser trust store, open:

```text
https://backup.example.test:48731/
```

Run and verify the initial synchronization:

```bash
sudo -u backup -H /opt/github-backup-forgejo/scripts/forgejo-sync.sh --dry-run
sudo systemctl start github-forgejo-sync.service
sudo systemctl status forgejo.service github-forgejo-sync.service --no-pager
```

## Read-only users and agent cloning

Create one account per person or agent. The command stores the password and read-only token in a root-only file and prints only its location.

```bash
sudo /opt/github-backup-forgejo/scripts/forgejo-user.sh create agent-one
sudo ls -l /root/.config/forgejo/readers/agent-one.env
```

Give the agent only that account's credential. With the local CA trusted, it can browse branches, tags, commits, and files or clone over authenticated HTTPS:

```bash
git clone https://agent-one@backup.example.test:48731/example-owner/REPOSITORY.git
```

The Readers team is organization-specific. If backups cover multiple owners, repeat the idempotent create command with each Forgejo organization so the same account is added to every Readers team:

```bash
sudo env FORGEJO_ORGANIZATION=another-owner \
  /opt/github-backup-forgejo/scripts/forgejo-user.sh create agent-one
```

Revoke a compromised or retired account independently:

```bash
sudo /opt/github-backup-forgejo/scripts/forgejo-user.sh revoke agent-one
```

## Enable scheduled operation

Only after the initial backup and synchronization succeed:

```bash
sudo systemctl enable --now \
  github-backup.timer \
  github-backup-rating.timer \
  github-forgejo-sync.timer
sudo systemctl list-timers \
  github-backup.timer github-backup-rating.timer github-forgejo-sync.timer
```

The activity ratings recalculate daily at 03:05 in `Europe/Berlin`. The scheduler starts hourly at 20 minutes past the hour, and Forgejo synchronization starts five minutes after each ten-minute boundary. All timers use `Persistent=true`.

## Activity scheduling

Every unique event contributes its weight, decayed with a seven-day half-life; events older than 180 days are ignored. Commits are worth 4 points, pull requests and reviews 3, discussions and releases 2, and issues/comments/tags 1. Duplicate events are removed by type, identifier, and timestamp.

| Rating | Decayed points | Backup interval |
|---:|---:|---:|
| 10 | at least 32, or 14 commits in 7 days | 10 minutes |
| 9 | 16 to less than 32 | 20 minutes |
| 8 | 8 to less than 16 | 30 minutes |
| 7 | 4 to less than 8 | 40 minutes |
| 6 | 2 to less than 4 | 60 minutes |
| 5 | 1 to less than 2 | 120 minutes |
| 4 | 0.50 to less than 1 | 240 minutes |
| 3 | 0.25 to less than 0.50 | 360 minutes |
| 2 | 0.10 to less than 0.25 | 480 minutes |
| 1 | less than 0.10 | 720 minutes |

New repositories and repositories whose remote timestamps advance are promoted immediately. Activity that does not change those timestamps can remain unseen until a rating-1 repository's next twelve-hour pass. Put quiet but critical repositories in `rating-overrides.conf` with a minimum rating.

The backup is a fail-safe and spends at most `API_HOURLY_BUDGET` (default 500) authenticated REST requests per rate-limit window. The budget is measured from GitHub's remaining counter, so requests by other clients during a run count against it too, and it holds across runs in the same window. The backup never spends below `API_RESERVE` (default 1,500) remaining requests. The coordinator checks the budget before every chunk; the github-backup launcher checks it after every API response it receives (release-asset downloads take a separate path) and pauses until the window resets when it is used up. A single large repository is therefore spread across hours instead of overshooting; budget pauses extend the coordinator's command deadline, and the health watchdog treats a paused child as alive while its run log keeps advancing.

Plans use each repository's measured REST requests from its last pass (`config/repository-cost.tsv`, counted from the tool's request log) or the `API_REPOSITORY_COST`/`API_FULL_REPOSITORY_COST` estimates. When demand exceeds the budget, the repositories most overdue relative to their own interval go first, so intervals stretch alike and no rating starves; the rest are deferred to the next run.

The weekly full refresh is tracked per repository in `config/full-refresh-progress.tsv`. A repository's pending full refresh replaces its next pass, and before that it only uses budget left over. `last-full-success` is written once every discovered repository has been refreshed in the cycle, so deferred work never restarts completed work.

## Restore

Restores always go below the dedicated restore directory and refuse to overwrite an existing destination:

```bash
sudo -u backup /opt/github-backup-forgejo/scripts/restore.sh \
  SNAPSHOT_ID example-owner REPOSITORY
```

The script checks that the restored mirror is bare, runs `git fsck --full`, counts refs and commits, and checks LFS objects when present.

## Operations and troubleshooting

```bash
sudo journalctl -u github-backup.service -n 200 --no-pager
sudo journalctl -u github-forgejo-sync.service -n 200 --no-pager
sudo -u backup -H /opt/github-backup-forgejo/scripts/backup.sh --dry-run
sudo -u backup -H /opt/github-backup-forgejo/scripts/forgejo-sync.sh --dry-run
sudo systemctl stop github-backup.timer github-backup-rating.timer github-forgejo-sync.timer
```

Stopping timers does not delete data. Do not run `restic forget`, `prune`, or remove backup directories as a troubleshooting step.

For upgrades, stop the three timers, preserve runtime config and data, replace only the root-owned project source, reinstall Python requirements and units, run all tests and both dry-runs, then start the timers again. Upgrading Forgejo requires a newly verified version/digest/signing policy; do not point the installer at an unverified binary.

## Tests and publication audit

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
bash tests/test-backup.sh
bash tests/test-restore.sh
python3 scripts/audit-publication.py --repo .
```

Before making a fork public, also pass every local username, private owner name, hostname, IP address, source path, and known snapshot identifier through repeated `--forbid` arguments. The audit reports categories and blob paths but never matched values.

## License

MIT. See [LICENSE](LICENSE).
