#!/usr/bin/env python3
"""Activity-aware, quota-budgeted GitHub backup coordinator."""
import argparse
import csv
import json
import os
from pathlib import Path
import re
import shutil
import selectors
import signal
import time
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from activity_ratings import calculate_ratings, parse_utc, read_overrides, utc_text, write_ratings
from api_budget import ENV as BUDGET_ENV, SAME_WINDOW_SECONDS, WindowBudget
from backup_lock import backup_lock

INTERVALS = {10: 600, 9: 1200, 8: 1800, 7: 2400, 6: 3600, 5: 7200,
             4: 14400, 3: 21600, 2: 28800, 1: 43200}
COORDINATOR_SECONDS = 24 * 3600
CLEANUP_SECONDS = 3 * 3600

STATE_HEADER = ('owner', 'repository', 'last_success_utc')
INVENTORY_HEADER = ('owner', 'repository', 'pushed_at', 'updated_at')
ABSENT_HEADER = ('owner', 'repository', 'absent_since_utc', 'last_warning_utc')
ABSENT_WARNING_SECONDS = 86400
# Per-repository full refreshes of the current cycle. A cycle ends, and
# last-full-success is written, only once every discovered repository has a
# refresh newer than the previous marker, so deferred work never restarts it.
PROGRESS_HEADER = ('owner', 'repository', 'full_refresh_utc')
# REST requests the last successful pass of each kind used per repository.
COST_HEADER = ('owner', 'repository', 'full_requests', 'incremental_requests')
REQUEST = re.compile(r'Requesting https://api\.github\.com/(\S+)')
REPOSITORY_PATH = re.compile(r'repos/([^/?\s]+)/([^/?\s]+)')
# Logged by the github-backup launcher when the hourly budget is used up.
BUDGET_PAUSE = re.compile(r'API budget reached: .* pausing ([0-9]+)s')
TOKEN = re.compile(r'gh[pousr]_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+')
OWNER = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}')
REPOSITORY = re.compile(r'[A-Za-z0-9_.-]+')
# The installed CLI logs these incomplete operations but may exit zero. Ordinary
# retry warnings are deliberately excluded: a recovered attempt is successful.
INCOMPLETE = re.compile(
    r'Unable to (?:retrieve discussion|retrieve reviews for pull request|check .* for new cross-references|refresh cross-references)'
    r'|Skipping download of (?:asset|attachment) '
    r'|Skipping attachment .*: '
    r'|Repository .*is unavailable:'
    r'|\bgit returned -?[1-9][0-9]*:'
    r'|Skipping [^\r\n]+ \(repository not accessible - may be empty, private, or credentials invalid\)'
)
FLAGS = '''--repositories --private --fork --bare --no-prune --lfs --wikis
--issues --issue-comments --issue-events --issue-timeline
--pulls --pull-comments --pull-reviews --pull-commits --pull-details
--labels --milestones --discussions --releases --assets --attachments --retries 5'''.split()


class Abort(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Deadline(BaseException):
    """Coordinator ceiling/recovery signal. Not an Exception, so the broad
    cleanup handlers (cleanup_owner, the snapshot gate) cannot swallow it and
    let the pass continue."""
    code = 124


def redact(message):
    message = re.sub(r'https://[^\s/]*@github\.com/', 'https://github.com/', str(message))
    return TOKEN.sub('[REDACTED]', message)


def count_requests(output):
    """REST requests per (owner, repository) in github-backup output.

    Paginated follow-ups use /repositories/{id}/ URLs and belong to the
    repository being processed. GraphQL has its own quota; account-level calls
    (/user, /user/repos) are pass overhead. Keys are case-folded."""
    counts = {}
    current = None
    for match in REQUEST.finditer(output):
        path = match[1]
        repository = REPOSITORY_PATH.match(path)
        if repository:
            current = (repository[1].casefold(), repository[2].casefold())
        elif not path.startswith('repositories/'):
            continue
        if current:
            counts[current] = counts.get(current, 0) + 1
    return counts


def read_tsv(path):
    if not path.exists():
        return {}
    with path.open(encoding='utf-8', newline='') as stream:
        result = {}
        for row in csv.DictReader(stream, delimiter='\t'):
            key = row.get('owner'), row.get('repository')
            if not all(key) or key in result:
                raise ValueError(f'Invalid or duplicate repository in {path.name}')
            result[key] = row
        return result


def atomic_tsv(path, header, rows):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', newline='', dir=path.parent,
                                         prefix=f'.{path.name}.', delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            writer = csv.DictWriter(stream, fieldnames=header, delimiter='\t', lineterminator='\n')
            writer.writeheader()
            writer.writerows(rows)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


class Scheduler:
    def __init__(self, args):
        self.base = args.base
        self.config = self.base / 'config'
        self.data = self.base / 'data'
        self.snapshots = self.base / 'snapshots'
        self.clock = parse_utc(args.clock) if args.clock else datetime.now(timezone.utc)
        self.dry_run = args.dry_run
        self.force_full = args.full
        self.run_id = self.clock.strftime('%Y%m%dT%H%M%SZ')
        self.log_path = self.base / 'logs' / f'run-{self.run_id}.log'
        self.log_stream = None
        self.needs_error_snapshot = False
        self.error_snapshot_attempted = False
        self.error_snapshot_completed = False
        self.pending_sanitization = set()
        self.sanitized_owners = set()
        self.result_values = None
        self.last_status = None
        self.snapshot_ok = None
        self.gh = os.environ.get('GH_BIN', '/usr/bin/gh')
        self.restic = os.environ.get('RESTIC_BIN', '/usr/bin/restic')
        self.backup = os.environ.get('GITHUB_BACKUP_BIN', str(self.base / 'venv/bin/github-backup'))
        self.git = os.environ.get('GIT_BIN', '/usr/bin/git')
        # Pauses between attempts of the coordinator's own read-only gh calls,
        # so a short DNS/connection outage does not fail the pass.
        self.gh_retry_delays = [float(d) for d in os.environ.get('GH_RETRY_DELAYS', '5 15 30').split()]

    def log(self, message):
        line = f'{utc_text(datetime.now(timezone.utc))} {redact(message)}'
        print(line, flush=True)
        if self.log_stream:
            self.log_stream.write(line + '\n')
            self.log_stream.flush()

    def command(self, args, *, visible=False, cwd=None, detect_incomplete=False, timeout=None,
                capture=False, stderr=None):
        # Wall deadlines include EOF: descendants can inherit pipes after the
        # direct child exits. Every command owns an isolated process group.
        # Visible output is logged; it is also returned only with capture=True.
        # A hidden command's stderr is collected only into a given bytearray.
        if timeout is None:
            timeout = 21600 if args[0] == self.backup else (7200 if args[0] == self.restic else 300)
        paced = args[0] == self.backup  # Before the launcher rewrite below.
        if args[0] == self.backup and self.backup == str(self.base / 'venv/bin/github-backup'):
            args = [str(self.base / 'venv/bin/python'), '-B',
                    str(self.base / 'scripts/github_backup_launcher.py'), *args[1:]]
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT if visible else subprocess.PIPE,
                                   cwd=cwd, start_new_session=True)
        deadline = time.monotonic() + timeout
        output = bytearray()
        pending = bytearray()
        incomplete = False
        selector = selectors.DefaultSelector()
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ)
        def emit(raw):
            nonlocal incomplete, deadline
            line = raw.decode('utf-8', errors='replace')
            if detect_incomplete and INCOMPLETE.search(line):
                incomplete = True
            pause = BUDGET_PAUSE.search(line) if paced else None
            if pause:
                # Budget pauses are not stalls; the coordinator ceiling still bounds the run.
                deadline += int(pause[1])
            self.log(line.rstrip())
        def terminate():
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(process.pid, sig)
                except ProcessLookupError:
                    break
                if sig == signal.SIGTERM:
                    time.sleep(1)
            process.wait(timeout=5)
        try:
            while selector.get_map() or process.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    terminate()
                    self.log(f'ERROR command deadline exceeded ({timeout}s); process group terminated')
                    return 124, ''
                if not selector.get_map():
                    # Both pipes are at EOF: wait for the exit itself. An empty
                    # select() would sleep its full timeout on almost every
                    # short command (hundreds of git calls per snapshot gate).
                    try:
                        process.wait(timeout=min(remaining, .2))
                    except subprocess.TimeoutExpired:
                        pass
                    continue
                for key, _ in selector.select(min(remaining, .2)):
                    raw = os.read(key.fileobj.fileno(), 65536)
                    if not raw:
                        selector.unregister(key.fileobj)
                        continue
                    if visible:
                        if capture:
                            output.extend(raw)
                        pending.extend(raw)
                        while b'\n' in pending:
                            line, _, rest = pending.partition(b'\n')
                            pending[:] = rest
                            emit(line)
                        if len(pending) > 65536:
                            emit(bytes(pending)); pending.clear()
                    elif key.fileobj is process.stdout:
                        output.extend(raw)
                    elif stderr is not None:
                        stderr.extend(raw)
                # stderr is drained but deliberately never displayed.
            if visible and pending:
                emit(bytes(pending))
            return process.wait() or int(incomplete), output.decode('utf-8', errors='replace')
        finally:
            if process.poll() is None or selector.get_map():
                terminate()
            selector.close()
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()

    def gh_read(self, *args):
        """Run a read-only gh command, retrying failed attempts (gh itself does
        not retry name-resolution or connection errors). Deadline expiry (124)
        and definitive HTTP 4xx responses are not retried; a persistent
        failure is returned to the caller."""
        for delay in (*self.gh_retry_delays, None):
            errors = bytearray()
            status, output = self.command([self.gh, *args], stderr=errors)
            if status in (0, 124) or delay is None:
                return status, output
            # gh reports API failures as "gh: <message> (HTTP nnn)". Rate
            # limiting and GitHub's transient 499 can still recover.
            message = errors.decode('utf-8', errors='replace')
            client_error = re.search(r'\(HTTP (4(?!29|99)[0-9][0-9])\)', message)
            if client_error and 'rate limit' not in message.lower():
                self.log(f'WARNING GitHub CLI {args[0]} request failed (HTTP {client_error[1]}); not retried')
                return status, output
            self.log(f'WARNING GitHub CLI {args[0]} request failed (exit {status}); retrying in {delay}s')
            time.sleep(delay)

    def settings(self):
        values = {}
        path = self.config / 'settings.conf'
        if path.exists():
            for line in path.read_text().splitlines():
                line = line.split('#', 1)[0].strip()
                if '=' in line:
                    key, value = line.split('=', 1)
                    values.setdefault(key.strip(), value.strip())
        # API_HOURLY_BUDGET caps the backup's REST use per rate-limit window,
        # measured from GitHub's remaining counter. The *_REPOSITORY_COST values
        # are planning estimates for repositories without a measured pass yet.
        defaults = {'LOW_FREE_PERCENT': 15, 'FULL_REFRESH_DAYS': 7,
                    'API_RESERVE': 1500, 'API_HOURLY_BUDGET': 500, 'API_PASS_COST': 20,
                    'API_REPOSITORY_COST': 15, 'API_FULL_REPOSITORY_COST': 30}
        for key, default in defaults.items():
            value = values.get(key, str(default))
            if not re.fullmatch(r'[0-9]+', value) or int(value) < 1:
                raise Abort(13, f'{key} must be a positive integer')
            defaults[key] = int(value)
        if defaults['LOW_FREE_PERCENT'] > 99:
            raise Abort(13, 'LOW_FREE_PERCENT must be between 1 and 99')
        defaults['ALLOW_LOW_SPACE'] = values.get('ALLOW_LOW_SPACE', '0') == '1'
        return defaults

    def quota(self):
        status, output = self.gh_read('api', 'rate_limit', '--jq',
                                      '.resources.core | [.remaining, .reset] | @tsv')
        fields = output.strip().split('\t')
        if status or len(fields) != 2 or not all(re.fullmatch(r'[0-9]+', f) for f in fields):
            raise Abort(16, 'Unable to read REST core quota; deferring repository updates')
        remaining, reset = map(int, fields)
        left = self.budget.left(remaining, reset)
        self.log(f'REST core quota remaining={remaining} reset={reset} reserve={self.options["API_RESERVE"]} '
                 f'hourly_budget={self.options["API_HOURLY_BUDGET"]} budget_left={left}')
        return remaining, reset, left

    def optional_tsv(self, name):
        """Read a bookkeeping TSV whose loss only costs extra work."""
        try:
            return read_tsv(self.config / name)
        except (OSError, ValueError, csv.Error) as error:
            self.log(f'WARNING ignoring unreadable {name}: {error}')
            return {}

    def estimate(self, costs, key, full):
        field, default = (('full_requests', 'API_FULL_REPOSITORY_COST') if full
                          else ('incremental_requests', 'API_REPOSITORY_COST'))
        value = costs.get(key, {}).get(field) or ''
        return int(value) if re.fullmatch(r'[0-9]+', value) and int(value) > 0 else self.options[default]

    def record_snapshot_outcome(self, tag, ok):
        self.snapshot_ok = ok
        retry = self.config / 'snapshot-retry-required'
        if not ok:
            retry.touch(mode=0o600)
        elif tag.startswith('post-'):
            retry.unlink(missing_ok=True)

    def snapshot(self, tag):
        if tag == 'post-errors' and self.error_snapshot_attempted:
            return self.error_snapshot_completed
        if not self.credentials_safe_for_snapshot():
            self.record_snapshot_outcome(tag, False)
            try:
                self.log(f'ERROR refusing {tag} snapshot: Git credential cleanup failed')
            except Exception:
                pass
            return False
        if tag == 'post-errors':
            self.error_snapshot_attempted = True
        status, output = self.command([self.restic, '--repo', str(self.snapshots), '--insecure-no-password',
                                       'backup', 'data', 'config', 'scripts', 'README.md', *self.parent_args(),
                                       '--tag', tag, '--tag', f'run-{self.run_id}'],
                                      visible=True, cwd=self.base, capture=True)
        self.record_snapshot_outcome(tag, status == 0)
        self.remember_parent(output if status == 0 else '')
        if tag == 'post-errors':
            self.error_snapshot_completed = status == 0
        return status == 0

    def parent_args(self):
        # Without --parent, restic reads every snapshot file to find the latest
        # one; with keep-all retention that cost grows with every run.
        try:
            parent = (self.config / 'restic-parent').read_text().strip()
        except OSError:
            return []
        if re.fullmatch(r'[0-9a-f]{64}', parent) and (self.snapshots / 'snapshots' / parent).is_file():
            return ['--parent', parent]
        return []

    def remember_parent(self, output):
        """Record the snapshot just saved as the next parent; forget it after a
        failure so a bad parent cannot fail every later snapshot."""
        path = self.config / 'restic-parent'
        try:
            match = re.search(r'^snapshot ([0-9a-f]{8,64}) saved$', output, re.M)
            names = ([name for name in os.listdir(self.snapshots / 'snapshots') if name.startswith(match[1])]
                     if match else [])
            if len(names) == 1 and re.fullmatch(r'[0-9a-f]{64}', names[0]):
                temporary = path.with_name('.restic-parent.tmp')
                temporary.write_text(names[0] + '\n')
                os.replace(temporary, path)
            else:
                path.unlink(missing_ok=True)
        except OSError as error:
            self.log(f'WARNING unable to record restic parent snapshot: {error}')

    def cleanup_owner(self, owner):
        """Keep failed cleanup pending, even when logging or Git is unavailable."""
        self.pending_sanitization.add(owner)
        self.sanitized_owners.discard(owner)
        try:
            if not self.sanitize(owner):
                return False
        except Exception:
            return False
        self.pending_sanitization.discard(owner)
        self.sanitized_owners.add(owner)
        return True

    def credentials_safe_for_snapshot(self):
        # Every process checks all stored owners, including removed/undiscovered
        # ones. Under the shared lock, successful cleanup remains valid until
        # another backup batch adds that owner to pending_sanitization.
        try:
            owners = {path.name for path in self.data.iterdir() if path.is_dir()}
            self.pending_sanitization.update(owners - self.sanitized_owners)
            for owner in sorted(self.pending_sanitization):
                self.cleanup_owner(owner)
        except Exception:
            return False
        return not self.pending_sanitization

    def sanitize(self, owner):
        def traversal_error(error):
            raise error

        good = True
        owner_root = self.data / owner
        # Path.rglob suppresses directory-read errors, which is unsafe here.
        for directory, folders, files in os.walk(owner_root, onerror=traversal_error):
            path = Path(directory)
            parts = path.relative_to(owner_root).parts
            # Select Git directories independently of config: repository names
            # and downloaded assets can themselves be named "config". Known
            # mirror/wiki paths remain candidates even when Git is damaged.
            known_layout = (len(parts) == 3 and parts[0] == 'repositories'
                            and parts[2] in ('repository', 'wiki'))
            entries = set(files) | set(folders)
            # Reflogs also have HEAD and refs, but are not Git directories.
            git_markers = 'HEAD' in entries and 'objects' in folders
            if not (known_layout or git_markers):
                continue
            config = path / 'config'
            if config.is_symlink() or not config.is_file():
                good = False
                continue
            git = [self.git, f'--git-dir={config.parent}']
            status, _ = self.command(git + ['rev-parse', '--git-dir'])
            if status:
                good = False
                continue
            status, keys = self.command(git + ['config', '--name-only', '--get-regexp', r'^remote\..*\.url$'])
            if status not in (0, 1):  # 1 means no remote URLs are configured.
                good = False
                continue
            for key in keys.splitlines():
                status, remote = self.command(git + ['config', '--get', key])
                if status:
                    good = False
                    continue
                remote = remote.strip()
                clean = re.sub(r'^https://.*@github\.com/', 'https://github.com/', remote)
                if clean != remote:
                    status, _ = self.command(git + ['config', key, clean])
                    good = good and status == 0
            content = config.read_text(errors='replace')
            if TOKEN.search(content) or re.search(r'https://[^\s/]*@github\.com/', content):
                good = False
        return good

    def ratings(self):
        path = self.config / 'activity-ratings.tsv'
        rows = read_tsv(path)
        stale = (not path.exists() or self.clock.timestamp() - path.stat().st_mtime > 86400
                 or any(not parse_utc(row.get('calculated_utc'))
                        or (self.clock - parse_utc(row['calculated_utc'])).total_seconds() > 86400
                        for row in rows.values()))
        if stale:
            self.log('Refreshing missing/stale activity ratings' + (' in memory for dry-run' if self.dry_run else ''))
            ratings = calculate_ratings(self.base, self.clock)
            if not self.dry_run:
                # This process already holds the lock; do not invoke the locking CLI.
                write_ratings(self.base, ratings, self.clock)
            return {(r.owner, r.repository): r.rating for r in ratings}
        ratings = {}
        for key, row in rows.items():
            value = int(row['rating'])
            if value not in INTERVALS:
                raise ValueError('Rating must be from 1 through 10')
            ratings[key] = value
        return ratings

    def discover(self, owners):
        repositories = {}
        failed = 0
        # Local copies absent from discovery are always preserved. Warn when one
        # disappears and then once a day, not on every ten-minute pass.
        absent_path = self.config / 'absent-repositories.tsv'
        try:
            absent = read_tsv(absent_path)
        except (OSError, ValueError, csv.Error) as error:
            self.log(f'WARNING ignoring unreadable {absent_path.name}: {error}')
            absent = {}
        recorded = dict(absent)
        for owner, organization in owners.items():
            endpoint = f'/orgs/{owner}/repos?type=all&per_page=100' if organization else '/user/repos?affiliation=owner&per_page=100'
            status, output = self.gh_read('api', '--paginate', endpoint, '--jq',
                                          '.[] | [.name, .size, (.pushed_at // ""), (.updated_at // "")] | @tsv')
            discovered = {}
            for line in output.splitlines():
                fields = line.split('\t')
                if (len(fields) != 4 or not REPOSITORY.fullmatch(fields[0]) or fields[0] in ('.', '..')
                        or not re.fullmatch(r'[0-9]+', fields[1])
                        or any(value and parse_utc(value) is None for value in fields[2:])):
                    status = 1
                    break
                name, size, pushed, updated = fields
                discovered[(owner, name)] = {'owner': owner, 'repository': name, 'size': int(size),
                                              'pushed_at': pushed, 'updated_at': updated}
            if status:
                failed += 1
                self.log(f'ERROR unable to discover repositories for {owner}; preserving existing local data')
                continue
            repositories.update(discovered)
            self.log(f'Discovered {len(discovered)} repositories for {owner} (Git size {sum(r["size"] for r in discovered.values()) // 1024} MiB)')
            local = self.data / owner / 'repositories'
            missing = ({(owner, path.name) for path in local.iterdir()
                        if path.is_dir() and (owner, path.name) not in discovered} if local.exists() else set())
            for key in sorted(missing):
                row = absent.get(key, {})
                warned = parse_utc(row.get('last_warning_utc'))
                if warned and (self.clock - warned).total_seconds() < ABSENT_WARNING_SECONDS:
                    continue
                since = row.get('absent_since_utc') or utc_text(self.clock)
                absent[key] = {'owner': owner, 'repository': key[1], 'absent_since_utc': since,
                               'last_warning_utc': utc_text(self.clock)}
                self.log(f'WARNING preserving local repository absent from discovery since {since} '
                         f'(repeated daily): {owner}/{key[1]}')
            for key in sorted(k for k in absent if k[0] == owner and k not in missing):
                del absent[key]
                self.log(f'Repository no longer absent from discovery (or local copy removed): {owner}/{key[1]}')
        # Discover collaborator and organization memberships separately so each
        # repository retains its real owner and private user repositories do not
        # depend on the public /users/{owner}/repos endpoint.
        status, output = self.gh_read('api', '--paginate',
            '/user/repos?affiliation=collaborator,organization_member&per_page=100', '--jq',
            '.[] | [.owner.login, .owner.type, .name, .size, (.pushed_at // ""), (.updated_at // "")] | @tsv')
        accessible = {}
        additional_owners = {}
        for line in output.splitlines():
            fields = line.split('\t')
            if (len(fields) != 6 or not OWNER.fullmatch(fields[0])
                    or fields[1] not in ('User', 'Organization')
                    or not REPOSITORY.fullmatch(fields[2]) or fields[2] in ('.', '..')
                    or not re.fullmatch(r'[0-9]+', fields[3])
                    or any(value and parse_utc(value) is None for value in fields[4:])):
                status = 1
                break
            owner, kind, name, size, pushed, updated = fields
            accessible[(owner, name)] = {'owner': owner, 'repository': name,
                'size': int(size), 'pushed_at': pushed, 'updated_at': updated}
            additional_owners[owner] = kind == 'Organization'
        if status:
            failed += 1
            self.log('ERROR unable to discover accessible repositories; preserving existing local data')
        else:
            repositories.update(accessible)
            owners.update(additional_owners)
            self.log(f'Discovered {len(accessible)} collaborator/organization-accessible repositories')
        if absent != recorded and not self.dry_run:
            try:
                atomic_tsv(absent_path, ABSENT_HEADER, [absent[k] for k in sorted(absent)])
            except (OSError, ValueError) as error:
                self.log(f'WARNING unable to record {absent_path.name}: {error}')
        return repositories, failed

    def run(self):
        if not self.dry_run:
            for path in (self.config, self.data, self.snapshots, self.base / 'logs'):
                path.mkdir(parents=True, exist_ok=True)
            self.log_stream = self.log_path.open('a', encoding='utf-8')
        for executable in (self.gh, self.restic, self.backup, self.git,
                           os.environ.get('GIT_LFS_BIN', '/usr/bin/git-lfs')):
            if not os.access(executable, os.X_OK):
                raise Abort(10, f'Required executable is missing: {executable}')
        if self.backup == str(self.base / 'venv/bin/github-backup'):
            status, _ = self.command([str(self.base / 'venv/bin/python'), '-B',
                                      str(self.base / 'scripts/github_backup_launcher.py'), '--check'])
            if status:
                raise Abort(10, 'HTTP timeout patch missing or maintained overlay unavailable; package/interface requires review')
        status, _ = self.gh_read('auth', 'status', '--hostname', 'github.com')
        if status:
            raise Abort(11, 'GitHub CLI is not authenticated; run gh auth login --hostname github.com --git-protocol https --web')
        status, owner = self.gh_read('api', 'user', '--jq', '.login')
        owner = owner.strip()
        if status or not OWNER.fullmatch(owner):
            raise Abort(12, 'Could not detect a valid authenticated GitHub owner')
        self.log(f'Authenticated GitHub owner: {owner}')
        self.options = self.settings()
        self.budget = WindowBudget(self.config / 'api-budget.json', self.options['API_HOURLY_BUDGET'],
                                   self.options['API_RESERVE'], readonly=self.dry_run)
        if not self.dry_run:
            # The github-backup launcher enforces the same window budget per request.
            os.environ[BUDGET_ENV] = self.budget.env()
        disk = shutil.disk_usage(self.base)
        free_percent = disk.free * 100 // disk.total
        self.log(f'Filesystem: {disk.free // 1048576} MiB available ({free_percent}% free)')
        if free_percent < self.options['LOW_FREE_PERCENT'] and not self.options['ALLOW_LOW_SPACE']:
            raise Abort(14, f'Free space below {self.options["LOW_FREE_PERCENT"]}% threshold; refusing growth')
        ratings = self.ratings()
        overrides = read_overrides(self.base)
        self.authenticated_owner = owner
        owners = {owner: False}
        owner_file = self.config / 'owners.conf'
        if owner_file.exists():
            for line in owner_file.read_text().splitlines():
                organization = ''.join(line.split('#', 1)[0].split())
                if not organization:
                    continue
                if not OWNER.fullmatch(organization):
                    self.log(f'ERROR ignoring invalid organization name: {organization}')
                elif organization.casefold() not in {o.casefold() for o in owners}:
                    owners[organization] = True
        repositories, failed = self.discover(owners)
        state = read_tsv(self.config / 'repository-state.tsv')
        inventory = read_tsv(self.config / 'repository-inventory.tsv')
        progress = self.optional_tsv('full-refresh-progress.tsv')
        costs = self.optional_tsv('repository-cost.tsv')
        full_marker = self.config / 'last-full-success'
        cycle_start = full_marker.stat().st_mtime if full_marker.exists() else None
        full = (self.force_full or cycle_start is None
                or self.clock.timestamp() - cycle_start >= self.options['FULL_REFRESH_DAYS'] * 86400)

        def refreshed(key):
            # Only refreshes newer than the previous cycle's marker count.
            stamp = parse_utc(progress.get(key, {}).get('full_refresh_utc'))
            return stamp is not None and (cycle_start is None or stamp.timestamp() > cycle_start)

        mode = 'full' if full else 'incremental'
        self.log(f'Backup mode: {mode}')
        if full:
            self.log(f'Full refresh progress: {sum(map(refreshed, repositories))}/{len(repositories)} '
                     'repositories refreshed this cycle')
        due = []
        for key, repo in repositories.items():
            rating = max(ratings.get(key, 1), overrides.get(key, 1))
            previous = inventory.get(key, {})
            last = parse_utc(state.get(key, {}).get('last_success_utc'))
            changed = any(parse_utc(repo[field]) and (not parse_utc(previous.get(field))
                          or parse_utc(repo[field]) > parse_utc(previous[field])) for field in ('pushed_at', 'updated_at'))
            promoted = key not in inventory or last is None or changed
            effective = 10 if promoted else rating
            elapsed = (self.clock - last).total_seconds() if last else float('inf')
            needs_full = full and not refreshed(key)
            # A pending full refresh replaces the repository's next pass; before
            # that pass is due it only uses budget no overdue repository needs.
            is_due = needs_full or promoted or elapsed >= INTERVALS[effective]
            self.log(f'Rating {key[0]}/{key[1]} rating={rating} effective={effective} due={str(is_due).lower()} '
                     f'reason={"new/changed" if promoted else "interval"} pass={"full" if needs_full else "incremental"}')
            if is_due:
                due.append({'key': key, 'full': needs_full, 'urgency': elapsed / INTERVALS[effective],
                            'cost': self.estimate(costs, key, needs_full)})
        # Most overdue relative to its own interval first. When the hourly
        # budget is below demand, every interval stretches alike; none starves.
        due.sort(key=lambda item: (-item['urgency'], item['key']))
        remaining, reset, left = self.quota()
        overhead, hourly = self.options['API_PASS_COST'], self.options['API_HOURLY_BUDGET']
        selected, planned = [], overhead
        if full and failed:
            self.log(f'Defer whole full-refresh pass: incomplete inventory, discovery_failures={failed}')
        else:
            for item in due:
                if planned + item['cost'] <= left:
                    selected.append(item)
                    planned += item['cost']
                elif not selected and item['cost'] > hourly - overhead and left > overhead:
                    # More than any window allows: run it alone once it is the
                    # most urgent. The launcher pauses it across windows.
                    selected.append(item)
                    planned += item['cost']
                    break
        selected_keys = {item['key'] for item in selected}
        for item in due:
            if item['key'] not in selected_keys:
                self.log(f'Defer {item["key"][0]}/{item["key"][1]}: hourly API budget, quota reserve or incomplete full inventory')
        self.log(f'Plan due={len(due)} selected={len(selected)} cost={planned} deferrals={len(due)-len(selected)} '
                 f'quota={remaining} budget_left={left}')
        if self.dry_run:
            return 1 if failed else 0
        if not selected:
            previous = self.config / 'completed-run.json'
            retry_snapshot = (self.config / 'snapshot-retry-required').exists()
            if previous.exists():
                retry_snapshot = retry_snapshot or json.loads(previous.read_text()).get('snapshot_ok') is False
            if retry_snapshot:
                self.log('Retrying previous failed snapshot on quiet run; credential safety gate remains mandatory')
                self.result_values = (mode, len(repositories), 0, failed, len(due))
                if not self.snapshot('post-errors'):
                    self.write_result('errors', mode, len(repositories), 0, failed + 1, len(due))
                    return 1
            status = 'errors'  if failed else ('deferred' if due else 'no-op')
            self.write_result(status, mode, len(repositories), 0, failed, len(due))
            return 1 if failed else 0
        initial = not (self.config / 'first-backup-complete').exists()
        new_keys = [key for key in selected_keys if not (self.data / key[0] / 'repositories' / key[1] / 'repository').is_dir()]
        if initial or new_keys:
            estimate = sum(repositories[key]['size'] for key in (repositories if initial else new_keys)) * 2048
            projected = disk.free - estimate
            self.log(f'Initial known-size estimate: at least {estimate // 1048576} MiB for live mirrors and restic; projected remaining={projected // 1048576} MiB; LFS/assets/attachments/metadata additional')
            if projected < disk.total * self.options['LOW_FREE_PERCENT'] // 100 and not self.options['ALLOW_LOW_SPACE']:
                raise Abort(15, 'Known initial size would cross the free-space threshold; no repository data updated')
        self.log('Creating mandatory pre-update restic snapshot')
        if not self.snapshot('pre-update'):
            raise Abort(20, 'Pre-update snapshot failed; GitHub backup data was not updated')
        # Remain armed through state/result writes, quota rechecks, the post
        # snapshot and success markers. main() always attempts an error snapshot
        # if any of those operations escape or fail before finalization completes.
        self.needs_error_snapshot = True
        self.result_values = (mode, len(repositories), 0, failed, len(due) - len(selected))
        # One github-backup invocation per owner and pass kind, split so each
        # chunk fits one window's budget; the quota is rechecked between chunks.
        chunks = []
        for item in selected:
            group = (item['key'][0], item['full'])
            chunk = next((c for c in chunks if c['group'] == group and c['cost'] + item['cost'] <= hourly), None)
            if chunk is None:
                chunk = {'group': group, 'keys': [], 'cost': 0}
                chunks.append(chunk)
            chunk['keys'].append(item['key'])
            chunk['cost'] += item['cost']
        succeeded = 0
        deferred = len(due) - len(selected)
        halted = False
        for chunk in chunks:
            (owner, chunk_full), keys = chunk['group'], chunk['keys']
            alone = len(keys) == 1 and chunk['cost'] > hourly - overhead
            if left <= 0 or (chunk['cost'] > left and not alone):
                deferred += len(keys)
                self.log(f'Defer {owner} chunk: repositories={len(keys)} cost={chunk["cost"]} budget_left={left}')
                continue
            pattern = '^(?:' + '|'.join(re.escape(key[1]) for key in sorted(keys)) + ')$'
            output = self.data / owner
            output.mkdir(parents=True, exist_ok=True)
            args = [self.backup, owner, '--token-from-gh', '--output-directory', str(output), *FLAGS,
                    '--name-regex', pattern]
            if owners[owner]:
                args.append('--organization')
            if not chunk_full:
                args.append('--incremental')
            self.log(f'Updating {owner}: pass={"full" if chunk_full else "incremental"} repositories={len(keys)} '
                     f'estimated_requests={chunk["cost"]} name-regex={pattern}')
            self.pending_sanitization.add(owner)
            before = (remaining, reset)
            outputs = []
            try:
                if owner.casefold() != self.authenticated_owner.casefold() and not owners[owner]:
                    # Explicit repository requests also support private repositories
                    # belonging to another user. Keep all-or-retry batch semantics.
                    status = 0
                    for key in keys:
                        result, text = self.command(args + ['--repository', f'{owner}/{key[1]}'],
                                                    visible=True, detect_incomplete=True, capture=True)
                        outputs.append(text)
                        status = status or result
                else:
                    status, text = self.command(args, visible=True, detect_incomplete=True, capture=True)
                    outputs.append(text)
            except OSError as error:
                status = 1
                self.log(f'ERROR could not run backup for {owner}: {error}')
            sanitized = self.cleanup_owner(owner)
            counts = count_requests('\n'.join(outputs))
            if status == 0 and sanitized:
                # Commit only after success, but schedule from this pass's start.
                # Completion-time scheduling misses the next timer tick.
                completed = utc_text(self.clock)
                for key in keys:
                    state[key] = {'owner': key[0], 'repository': key[1], 'last_success_utc': completed}
                    inventory[key] = {field: repositories[key][field] for field in INVENTORY_HEADER}
                    if chunk_full:
                        progress[key] = {'owner': key[0], 'repository': key[1], 'full_refresh_utc': completed}
                # If the later inventory replacement fails, stale inventory
                # promotes a safe retry instead of hiding remote changes.
                try:
                    atomic_tsv(self.config / 'repository-state.tsv', STATE_HEADER, [state[k] for k in sorted(state)])
                    atomic_tsv(self.config / 'repository-inventory.tsv', INVENTORY_HEADER, [inventory[k] for k in sorted(inventory)])
                    if chunk_full:
                        atomic_tsv(self.config / 'full-refresh-progress.tsv', PROGRESS_HEADER,
                                   [progress[k] for k in sorted(progress)])
                except (OSError, ValueError) as error:
                    failed += 1
                    self.log(f'ERROR unable to persist successful owner state for {owner}: {error}')
                    # Further writes cannot be trusted; still create a post snapshot.
                    halted = True
                else:
                    succeeded += 1
                    self.log(f'Owner completed: {owner}')
                    self.record_costs(costs, keys, counts, chunk_full)
            else:
                failed += 1
                self.log(f'ERROR owner backup failed or is incomplete: {owner}; entire batch remains due for retry')
                if not sanitized:
                    self.log(f'ERROR credential-bearing Git remote remained after sanitizing {owner}')
            self.result_values = (mode, len(repositories), succeeded, failed, deferred)
            try:
                remaining, reset, current = self.quota()
            except Abort as error:
                self.log(error)
                left = 0
                failed += 1
            else:
                left = 0 if halted else current
                used = (f'{before[0] - remaining}' if abs(reset - before[1]) <= SAME_WINDOW_SECONDS
                        else 'unknown (window reset)')
                self.log(f'Measured {owner} chunk: REST requests used by remaining={used} '
                         f'attributed_to_repositories={sum(counts.values())}')
        cycle_complete = full and not failed and all(map(refreshed, repositories))
        if full:
            self.log(f'Full refresh progress: {sum(map(refreshed, repositories))}/{len(repositories)} '
                     'repositories refreshed this cycle')
        status = 'errors' if failed else ('deferred' if deferred else 'success')
        post_tag = 'post-errors' if failed else 'post-success'
        self.write_result(status, mode, len(repositories), succeeded, failed, deferred)
        self.log(f'Creating post-run restic snapshot tagged {post_tag}')
        post_ok = self.snapshot(post_tag)
        if not failed and post_ok:
            # A full cycle ends once every repository has been refreshed in it,
            # even when other repositories' incremental passes were deferred.
            names = (('first-backup-complete',) if not deferred else ()) + (('last-full-success',) if cycle_complete else ())
            for name in names:
                path = self.config / name
                path.touch()
                os.utime(path, (self.clock.timestamp(), self.clock.timestamp()))
        self.log(f'Run summary: status={status} mode={mode} discovered={len(repositories)} owners_succeeded={succeeded} owners_failed={failed} deferred={deferred}')
        if post_ok or self.error_snapshot_attempted:
            self.needs_error_snapshot = False
        return 1 if failed or not post_ok else 0

    def record_costs(self, costs, keys, counts, full):
        """Remember each repository's measured REST requests for planning."""
        field = 'full_requests' if full else 'incremental_requests'
        measured = 0
        for key in keys:
            used = counts.get((key[0].casefold(), key[1].casefold()))
            if used:
                row = costs.setdefault(key, {'owner': key[0], 'repository': key[1],
                                             'full_requests': '', 'incremental_requests': ''})
                row[field] = str(used)
                measured += 1
        if not measured:
            self.log('WARNING no REST requests attributed to repositories; planning keeps previous estimates')
            return
        try:
            atomic_tsv(self.config / 'repository-cost.tsv', COST_HEADER, [costs[k] for k in sorted(costs)])
        except (OSError, ValueError) as error:
            self.log(f'WARNING unable to record repository-cost.tsv: {error}')

    def write_result(self, status, mode, discovered, succeeded, failed, deferred):
        self.last_status = status
        self.result_values = (mode, discovered, succeeded, failed, deferred)
        values = {'RUN_ID': self.run_id, 'FINISHED_UTC': utc_text(datetime.now(timezone.utc)),
                  'STATUS': status, 'MODE': mode, 'DISCOVERED_REPOSITORIES': discovered,
                  'OWNERS_SUCCEEDED': succeeded, 'OWNERS_FAILED': failed,
                  'DEFERRED_REPOSITORIES': deferred, 'LOG_FILE': self.log_path}
        with tempfile.NamedTemporaryFile('w', dir=self.config, prefix='.last-result.env.', delete=False) as stream:
            os.fchmod(stream.fileno(), 0o600)
            for key, value in values.items():
                stream.write(f'{key}={value}\n')
            name = stream.name
        os.replace(name, self.config / 'last-result.env')

    def finalize_error(self):
        """Best-effort error record; result/log failures cannot skip the snapshot."""
        try:
            mode, discovered, succeeded, failed, deferred = self.result_values
            self.write_result('errors', mode, discovered, succeeded, failed + 1, deferred)
        except Exception as error:
            try:
                self.log(f'ERROR unable to write error result: {error}')
            except Exception:
                pass
        finally:
            try:
                if not self.error_snapshot_attempted:
                    # snapshot() owns the safety gate and pending cleanup retry.
                    # Do not log first: logging itself may be broken.
                    self.snapshot('post-errors')
            except Exception as error:
                try:
                    self.log(f'ERROR post-errors snapshot failed: {error}')
                except Exception:
                    pass
            self.needs_error_snapshot = False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', type=Path, default=Path(os.environ.get('GITHUB_BACKUP_BASE', '/opt/github-backup-forgejo')))
    parser.add_argument('--full', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--clock', help='Timezone-aware ISO-8601 clock for reproducible runs')
    args = parser.parse_args(argv)
    if args.clock and parse_utc(args.clock) is None:
        parser.error('--clock must be a timezone-aware ISO-8601 timestamp')
    os.umask(0o077)
    scheduler = Scheduler(args)
    acquired = False
    code = 1
    previous_handlers = {}
    recovering = False
    def deadline(signum, frame):
        nonlocal recovering
        if recovering and signum == signal.SIGTERM:
            return  # Repeated watchdog TERM must not interrupt cleanup.
        if recovering:
            # A second finite alarm is the last-resort cleanup bound. Never
            # fabricate a completed/success marker after a forced exit.
            os.write(2, b'ERROR coordinator cleanup deadline exhausted; no success recorded\n')
            os._exit(124)
        recovering = True
        signal.alarm(CLEANUP_SECONDS)
        raise Deadline('Coordinator ceiling/recovery signal reached; sanitizing and finalizing errors')
    try:
        with backup_lock(args.base, args.dry_run):
            acquired = True
            for signum in (signal.SIGALRM, signal.SIGTERM):
                previous_handlers[signum] = signal.signal(signum, deadline)
            signal.alarm(COORDINATOR_SECONDS)
            try:
                code = scheduler.run()
                return code
            finally:
                # Finalize while still holding the shared backup/rating lock.
                if scheduler.needs_error_snapshot:
                    scheduler.finalize_error()
    except BlockingIOError:
        print('SKIP another backup or rating run holds .backup.lock', file=sys.stderr)
        return 75
    except (Abort, Deadline) as error:
        scheduler.log(f'ERROR {error}')
        code = error.code
        return code
    except Exception as error:
        scheduler.log(f'ERROR {error}')
        return 1
    finally:
        if acquired:
            signal.alarm(0)
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)
            if not args.dry_run:
                # Written only after the coordinator's cleanup/finalization
                # finishes, unlike last-result (written before post snapshot).
                values = {'run_id': scheduler.run_id, 'finished_epoch': time.time(),
                          'finished_utc': utc_text(datetime.now(timezone.utc)),
                          'exit_code': code, 'status': scheduler.last_status if code == 0 else 'errors',
                          'snapshot_ok': scheduler.snapshot_ok,
                          'cleanup_ok': not scheduler.pending_sanitization}
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile('w', dir=scheduler.config, prefix='.completed-', delete=False) as stream:
                        temporary = Path(stream.name)
                        os.fchmod(stream.fileno(), 0o600)
                        json.dump(values, stream); stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
                    os.replace(temporary, scheduler.config / 'completed-run.json')
                except OSError:
                    print('ERROR completed-run marker write failed', file=sys.stderr)
                finally:
                    if temporary is not None and temporary.exists(): temporary.unlink()
        if scheduler.log_stream:
            scheduler.log_stream.close()


if __name__ == '__main__':
    raise SystemExit(main())
