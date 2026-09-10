# Public GitHub Backup and Forgejo Repository Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Produce a locally committed, sanitized, reusable `github-backup-forgejo` project without changing CT 104 or publishing anything.

**Architecture:** Selectively copy executable source and tests from the live installation into a separate repository, generalize all machine-specific defaults behind environment configuration, and ship only example configuration. A tracked-file/history audit enforces the publication boundary before any future push.

**Tech Stack:** Python 3, POSIX shell/Bash, systemd, python-github-backup, GitHub CLI, restic, Forgejo, unittest.

**Spec:** `docs/superpowers/specs/2026-09-10-public-repository-design.md`

## Global Constraints

- CT 104 is a read-only source; do not change, restart, or stop it.
- Do not configure a Git remote, create a GitHub repository, or push.
- Do not copy runtime data, logs, credentials, repositories, metadata, snapshots, inventories, or generated state.
- Use neutral defaults: service user `backup`, install path `/opt/github-backup-forgejo`, data path `/srv/github-backup-forgejo`, example owner `example-owner`, and example port `48731`.
- Preserve the backup, activity-rating, restic, and read-only Forgejo behaviors described by the specification.
- Use the MIT license.

---

### Task 1: Import and Generalize the Tested Core

**Files:**
- Create: `scripts/activity_ratings.py`, `scripts/backup.sh`, `scripts/backup_lock.py`, `scripts/backup_scheduler.py`, `scripts/restore.sh`
- Create: `tests/test_activity_ratings.py`, `tests/test_scheduler.py`, `tests/test_backup.sh`, `tests/test_restore.sh`

**Interfaces:**
- Consumes: `GITHUB_BACKUP_BASE`, `GITHUB_BACKUP_BIN`, `GH_BIN`, and `RESTIC_BIN` environment variables.
- Produces: portable backup/rating/restore commands with `/opt/github-backup-forgejo` as the non-secret fallback base.

- [ ] Selectively import only the listed files through the patch tool.
- [ ] Update test imports and fixture paths for the public layout.
- [ ] Run imported tests and record the baseline result.
- [ ] Change hard-coded source-installation paths to configurable portable defaults.
- [ ] Run Python and shell tests and confirm all core tests pass.
- [ ] Commit the core and tests.

### Task 2: Import and Generalize Forgejo Integration

**Files:**
- Create: `scripts/forgejo_sync.py`, `scripts/forgejo-sync.sh`, `scripts/forgejo-user.sh`, `scripts/install-forgejo.sh`
- Create: `tests/test_forgejo_sync.py`, `tests/test_forgejo_assets.py`
- Create: `config/forgejo.conf.example`

**Interfaces:**
- Consumes: an authenticated local Forgejo endpoint, root-readable token file or systemd credential, configurable organization, and backed-up bare mirrors.
- Produces: private read-only Forgejo repositories and independently revocable read-only user credentials.

- [ ] Selectively import the Forgejo source and tests through the patch tool.
- [ ] Run Forgejo tests to expose source-installation assumptions.
- [ ] Replace real usernames, organization names, paths, addresses, and certificate locations with neutral configurable values.
- [ ] Adapt assertions to validate portable behavior rather than the old installation.
- [ ] Run all Forgejo tests and shell syntax checks.
- [ ] Commit the Forgejo integration.

### Task 3: Add Portable Configuration and Service Units

**Files:**
- Create: `config/settings.conf.example`, `config/owners.conf.example`, `config/rating-overrides.conf.example`, `config/github-backup-forgejo.env.example`
- Create: `systemd/forgejo.service`, `systemd/github-backup.service`, `systemd/github-backup.timer`, `systemd/github-backup-rating.service`, `systemd/github-backup-rating.timer`, `systemd/github-forgejo-sync.service`, `systemd/github-forgejo-sync.timer`

**Interfaces:**
- Consumes: `/etc/github-backup-forgejo/environment` derived from the supplied example.
- Produces: a daily 03:05 rating timer, five-minute backup timer, five-minute Forgejo sync timer, and hardened Forgejo service.

- [ ] Import generic timer/service behavior through the patch tool.
- [ ] Replace source-specific users and paths with systemd environment/specifier-based portable values.
- [ ] Add complete example runtime configurations with comments and non-sensitive placeholders.
- [ ] Verify units with `systemd-analyze verify` using temporary substitutions where the host lacks referenced executables.
- [ ] Commit configuration and service units.

### Task 4: Enforce the Publication Boundary

**Files:**
- Create: `.gitignore`
- Create: `scripts/audit-publication.py`
- Create: `tests/test_audit_publication.py`

**Interfaces:**
- Consumes: a repository path and optional forbidden literals supplied only at runtime.
- Produces: exit 0 for a clean tracked tree/history; nonzero with filename and rule category for suspicious public content.

- [ ] Write a failing unit test proving the audit rejects a token-shaped tracked file while not printing the secret itself.
- [ ] Run it and confirm the expected failure because the audit command is absent.
- [ ] Implement tracked-file scanning for credentials, private keys, unsafe absolute source paths, snapshot IDs, and private/LAN IP addresses.
- [ ] Run the test and confirm it passes.
- [ ] Write a failing test proving `--forbid` rejects a caller-supplied installation identifier across Git history.
- [ ] Implement full-history scanning using Git object contents and redacted findings.
- [ ] Run all audit tests.
- [ ] Add deny-by-default ignores for runtime configuration, state, logs, backup contents, restic data, databases, caches, restores, and credentials while explicitly allowing `.example` files.
- [ ] Test ignored runtime fixtures with `git check-ignore`.
- [ ] Commit publication safeguards.

### Task 5: Write Public Documentation and License

**Files:**
- Create: `README.md`, `docs/architecture.md`, `docs/security.md`, `SECURITY.md`, `CONTRIBUTING.md`, `LICENSE`

**Interfaces:**
- Consumes: the scripts, examples, and units produced by Tasks 1–4.
- Produces: a manual Debian LXC installation path and accurate operational/security guidance.

- [ ] Write the README with prerequisites, manual install, GitHub authentication, restic initialization, Forgejo setup, agent credentials, initial run, timer enablement, restore, upgrade, and troubleshooting commands.
- [ ] Document the activity formula, intervals, 1,500-request reserve, weekly full refresh, cold-repository delay, and dry-run behavior.
- [ ] Document trust boundaries, passwordless-restic implications, LAN/TLS guidance, and administrator-versus-agent credentials.
- [ ] Add MIT license, security reporting guidance, and focused contribution instructions.
- [ ] Manually check every command for neutral paths and explicit variables.
- [ ] Commit documentation.

### Task 6: Final Verification and Local Handoff

**Files:**
- Modify only files implicated by verification failures.

**Interfaces:**
- Consumes: complete candidate repository.
- Produces: verified local commits with no remote and no publication action.

- [ ] Run every Python unit test and shell regression test.
- [ ] Run Python compilation, Bash syntax checks, and systemd unit verification.
- [ ] Run the publication audit with source-specific forbidden literals supplied at runtime.
- [ ] Inspect `git ls-files`, `git status`, `git log --all`, and remote configuration.
- [ ] Confirm CT 104 service state was not altered.
- [ ] Commit any verification fixes, rerun the full suite, and report exact evidence without pushing.
