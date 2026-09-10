# Public GitHub Backup and Forgejo Repository Design

## Purpose

Create a public, reusable project named `github-backup-forgejo` from an existing Debian LXC installation. The project backs up GitHub repositories and metadata, protects backup data with restic snapshots, and publishes the locally backed-up Git mirrors through an authenticated, read-only Forgejo interface.

The public project must be useful on a fresh Debian LXC while containing no credentials, private repository names, live state, personal identifiers, LAN addresses, snapshot identifiers, or backup contents from the source installation.

## Scope

The repository will contain:

- Python and shell scripts for GitHub backup scheduling, activity ratings, restic coordination, restoration, Forgejo synchronization, Forgejo installation, and read-only account management.
- Generic systemd service and timer units.
- Example configuration files with neutral placeholder values.
- Existing automated tests adapted to the portable layout, plus publication-safety tests.
- An MIT license, README, security policy, and contribution guidance.
- Manual installation and upgrade instructions for a Debian LXC.

The repository will not contain:

- An automatic LXC or operating-system provisioner.
- GitHub Actions or another hosted CI integration in the initial release.
- Any live backup data, restic repository, Forgejo database, Git mirror, metadata archive, restored data, log, lock, cache, inventory, rating output, state file, authentication store, token, password, or private key.
- Any GitHub repository creation, remote configuration, or push during preparation.

## Publication Architecture

The publishable project will be built as a new Git repository at `/root/github-backup-forgejo`. Source files will be copied selectively from the running installation and then generalized; the live installation will not become the public repository and will not be modified.

The project layout will separate source from runtime data:

```text
github-backup-forgejo/
├── config/
│   ├── forgejo.conf.example
│   ├── owners.conf.example
│   ├── rating-overrides.conf.example
│   └── settings.conf.example
├── docs/
│   ├── architecture.md
│   ├── security.md
│   └── superpowers/
├── scripts/
│   ├── activity_ratings.py
│   ├── backup.sh
│   ├── backup_lock.py
│   ├── backup_scheduler.py
│   ├── forgejo-sync.sh
│   ├── forgejo-user.sh
│   ├── forgejo_sync.py
│   ├── install-forgejo.sh
│   └── restore.sh
├── systemd/
├── tests/
├── .gitignore
├── CONTRIBUTING.md
├── LICENSE
├── README.md
└── SECURITY.md
```

Runtime paths will remain configurable. Documentation examples will use a dedicated non-root service account named `backup`, an installation directory of `/opt/github-backup-forgejo`, and data below `/srv/github-backup-forgejo`. These are examples, not hard-coded requirements. Systemd units will use environment files so operators can choose their own service account and locations without editing Python source.

## Backup and Rating Behavior

The reusable scripts will retain the installed system's functional behavior:

- Discover repositories through an authenticated GitHub CLI session.
- Maintain bare mirrors with complete Git refs and history, plus supported GitHub metadata and release assets.
- Calculate local activity ratings daily using a seven-day half-life and a 180-day cutoff.
- Run the scheduler every five minutes, with intervals from five minutes for rating 10 to six hours for rating 1.
- Detect new or remotely changed repositories and schedule them immediately.
- Reserve 1,500 GitHub REST requests by default, estimate selected work before starting, and defer lower-priority work when required.
- Batch due repositories by owner.
- Perform weekly full refreshes.
- Take required pre-update and post-update restic snapshots only when repositories are selected.
- Update repository success state only after the corresponding owner batch succeeds.
- Support a no-write dry-run that reports ratings, selected repositories, quota projections, and deferrals.

Values such as API reserve, paths, intervals, and Forgejo port will be documented and configurable. Defaults that materially protect data or credentials will remain conservative.

## Forgejo Interface

Forgejo will provide the GitHub-like browser and authenticated Git clone interface. Synchronization will import or update repositories only after successful local backup work. The backup data remains authoritative; Forgejo is a read-only presentation layer and is not a second source of truth.

The supplied configuration and instructions will enforce:

- Sign-in required for web browsing and Git access.
- Self-registration disabled.
- Private repositories by default.
- Restricted users and disabled repository creation, migration, forks, webhooks, actions, and other write-oriented features where Forgejo supports those controls.
- Separate read-only accounts or access tokens for human users and agents.
- A configurable high TCP port, with `48731` used only as a neutral example.
- No bundled TLS termination; documentation will recommend LAN-only firewall exposure or a trusted reverse proxy when access crosses an untrusted network.

The documentation will state that an authenticated Forgejo administrator is powerful and must not be used as an agent credential. Agent credentials must have read-only scope and must be independently revocable.

## Authentication and Secret Handling

GitHub access will be established interactively with `gh auth login` under the service account. The project will neither request tokens in committed configuration nor copy GitHub CLI authentication between machines.

Forgejo's generated secrets, database, administrator password, user passwords, and API tokens will remain outside Git. Example files will contain unmistakable placeholders rather than working credentials. Documentation will recommend a unique administrator password and will not reproduce any password from the source system.

Restic invocations will preserve the source system's explicitly passwordless repository mode where required for compatibility, while the README will explain its security implications: filesystem access to that restic repository grants access to its contents. The public project will not imply that passwordless restic encryption protects data from a storage-level attacker.

## Redaction and Repository Hygiene

Only allow-listed source and documentation files will be copied. Generated directories and sensitive file classes will be denied by `.gitignore`, including:

- GitHub CLI and Forgejo authentication/configuration state.
- Bare mirrors, metadata, releases, attachments, wikis, LFS data, and restores.
- Restic repositories and restic caches.
- Logs, locks, PID files, Python caches, test caches, temporary files, and database files.
- Activity ratings, repository inventories, success timestamps, last-result files, synchronization state, and first-run markers.
- Private keys, common token files, `.env` files, and untemplated configuration.

A repository-local audit script will inspect all tracked files and every local commit before publication. It will fail on likely credentials and source-installation identifiers, including token-shaped strings, private keys, literal passwords, private/LAN IP addresses, real snapshot IDs, source usernames, source owner/repository names, and source absolute paths. Findings that are required technical examples must be replaced with neutral reserved examples rather than allow-listed casually.

The audit will complement, not replace, manual review of `git diff --cached`, `git ls-files`, and the complete local history. If sensitive content ever enters a commit, the unpublished local repository will be rebuilt from the clean working tree rather than relying only on a later deletion commit.

## Manual Installation Experience

The README will provide a shortest-safe-path installation sequence:

1. Create or choose a Debian LXC and dedicated service user.
2. Install documented Debian packages, GitHub CLI, restic, Python dependencies, and Forgejo.
3. Copy the project to the chosen installation directory.
4. Copy `.example` configurations to runtime configuration outside version control and fill in owner/path values.
5. Authenticate GitHub CLI interactively as the service user.
6. Initialize and validate the restic repository.
7. Install the generic systemd units and environment file.
8. Install and initialize Forgejo, create the administrator, then create separate read-only users or tokens.
9. Run rating, backup dry-run, initial backup, Forgejo synchronization, and integrity checks.
10. Enable the daily rating timer, five-minute backup scheduler, and Forgejo synchronization timer.

Commands will use variables introduced explicitly at the start of each section and will avoid embedding details from the source environment. Destructive or downtime-causing operations will be labeled clearly.

## Error Handling and Safety

- The existing global lock will prevent overlapping backup operations and return the documented temporary-failure status.
- Authentication, storage availability, and quota checks will occur before GitHub-data mutation.
- A failed pre-snapshot will abort repository updates.
- Failed owner batches will preserve existing data, retain prior success timestamps, and create an error-tagged post-snapshot when possible.
- Restore tooling will reject destinations that could overwrite live data.
- Git credential material will be sanitized before restic snapshots.
- Forgejo synchronization failures will not alter backup success state and will be retried by the next timer pass.
- Installation documentation will tell operators how to inspect logs and disable timers without deleting data.

## Testing and Acceptance

The local repository is ready for the user to authenticate and publish only when all of the following pass:

- Python unit tests for activity scoring, scheduling, quota selection, owner batching, state handling, and Forgejo synchronization.
- Shell regression tests for snapshot failure, lock contention, credential sanitization, failed-owner handling, and safe restores.
- Python compilation and shell syntax checks.
- Tests that every systemd unit and documented example refers only to configurable or portable paths.
- A fresh-temporary-directory fixture proving generated runtime files are ignored.
- A tracked-file and full-history secret/identity audit with zero findings.
- Manual inspection of the staged diff and tracked file list.
- No Git remote configured and no GitHub repository created or pushed.

Tests that require a running Forgejo, GitHub account, or restic repository will be documented as integration tests and must avoid using the source installation's live data.

## Licensing and Publication Boundary

The project will use the MIT license. Before eventual publication, the user will authenticate GitHub CLI in the LXC or another chosen environment. Creating the public GitHub repository, adding a remote, and pushing are separate external actions that require an explicit later request after the user reviews the sanitized local repository and audit results.
