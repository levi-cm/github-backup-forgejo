#!/usr/bin/env python3
"""Activity-aware, quota-budgeted GitHub backup coordinator."""
import argparse
import csv
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from activity_ratings import GitReadError, calculate_ratings, parse_utc, read_overrides, utc_text, write_ratings
from backup_lock import backup_lock

INTERVALS = {10: 300, 9: 600, 8: 900, 7: 1200, 6: 1800, 5: 3600,
             4: 7200, 3: 10800, 2: 14400, 1: 21600}
STATE_HEADER = ('owner', 'repository', 'last_success_utc')
INVENTORY_HEADER = ('owner', 'repository', 'pushed_at', 'updated_at')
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


def redact(message):
    message = re.sub(r'https://[^\s/]*@github\.com/', 'https://github.com/', str(message))
    return TOKEN.sub('[REDACTED]', message)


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
        self.gh = os.environ.get('GH_BIN', '/usr/bin/gh')
        self.restic = os.environ.get('RESTIC_BIN', '/usr/bin/restic')
        self.backup = os.environ.get('GITHUB_BACKUP_BIN', str(self.base / 'venv/bin/github-backup'))
        self.git = os.environ.get('GIT_BIN', '/usr/bin/git')

    def log(self, message):
        line = f'{utc_text(datetime.now(timezone.utc))} {redact(message)}'
        print(line, flush=True)
        if self.log_stream:
            self.log_stream.write(line + '\n')
            self.log_stream.flush()

    def command(self, args, *, visible=False, cwd=None, detect_incomplete=False):
        if visible:
            incomplete = False
            with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors='replace', cwd=cwd) as process:
                for line in process.stdout:
                    if detect_incomplete and INCOMPLETE.search(line):
                        incomplete = True
                    self.log(line.rstrip())
                status = process.wait()
                return status or int(incomplete), ''
        result = subprocess.run(args, capture_output=True, text=True, errors='replace', cwd=cwd)
        # API errors can contain credentials. Do not print raw stderr.
        return result.returncode, result.stdout

    def settings(self):
        values = {}
        path = self.config / 'settings.conf'
        if path.exists():
            for line in path.read_text().splitlines():
                line = line.split('#', 1)[0].strip()
                if '=' in line:
                    key, value = line.split('=', 1)
                    values.setdefault(key.strip(), value.strip())
        defaults = {'LOW_FREE_PERCENT': 15, 'FULL_REFRESH_DAYS': 7,
                    'API_RESERVE': 1500, 'API_PASS_COST': 20, 'API_REPOSITORY_COST': 15}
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
        status, output = self.command([self.gh, 'api', 'rate_limit', '--jq',
                                       '.resources.core | [.remaining, .reset] | @tsv'])
        fields = output.strip().split('\t')
        if status or len(fields) != 2 or not all(re.fullmatch(r'[0-9]+', f) for f in fields):
            raise Abort(16, 'Unable to read REST core quota; deferring repository updates')
        remaining, reset = map(int, fields)
        self.log(f'REST core quota remaining={remaining} reset={reset} reserve={self.options["API_RESERVE"]}')
        return remaining

    def snapshot(self, tag):
        if tag == 'post-errors' and self.error_snapshot_attempted:
            return self.error_snapshot_completed
        if not self.credentials_safe_for_snapshot():
            try:
                self.log(f'ERROR refusing {tag} snapshot: Git credential cleanup failed')
            except Exception:
                pass
            return False
        if tag == 'post-errors':
            self.error_snapshot_attempted = True
        status, _ = self.command([self.restic, '--repo', str(self.snapshots), '--insecure-no-password',
                                  'backup', 'data', 'config', 'scripts', 'README.md',
                                  '--tag', tag, '--tag', f'run-{self.run_id}'], visible=True, cwd=self.base)
        if tag == 'post-errors':
            self.error_snapshot_completed = status == 0
        return status == 0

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
            try:
                ratings = calculate_ratings(self.base, self.clock)
            except GitReadError as error:
                self.log(f'WARNING activity ratings refresh failed: {error}')
            else:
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
        for owner, organization in owners.items():
            endpoint = f'/orgs/{owner}/repos?type=all&per_page=100' if organization else '/user/repos?affiliation=owner&per_page=100'
            status, output = self.command([self.gh, 'api', '--paginate', endpoint, '--jq',
                                           '.[] | [.name, .size, (.pushed_at // ""), (.updated_at // "")] | @tsv'])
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
            if local.exists():
                for path in local.iterdir():
                    if path.is_dir() and (owner, path.name) not in discovered:
                        self.log(f'WARNING preserving local repository absent from current discovery: {owner}/{path.name}')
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
        status, _ = self.command([self.gh, 'auth', 'status', '--hostname', 'github.com'])
        if status:
            raise Abort(11, 'GitHub CLI is not authenticated; run gh auth login --hostname github.com --git-protocol https --web')
        status, owner = self.command([self.gh, 'api', 'user', '--jq', '.login'])
        owner = owner.strip()
        if status or not OWNER.fullmatch(owner):
            raise Abort(12, 'Could not detect a valid authenticated GitHub owner')
        self.log(f'Authenticated GitHub owner: {owner}')
        self.options = self.settings()
        disk = shutil.disk_usage(self.base)
        free_percent = disk.free * 100 // disk.total
        self.log(f'Filesystem: {disk.free // 1048576} MiB available ({free_percent}% free)')
        if free_percent < self.options['LOW_FREE_PERCENT'] and not self.options['ALLOW_LOW_SPACE']:
            raise Abort(14, f'Free space below {self.options["LOW_FREE_PERCENT"]}% threshold; refusing growth')
        ratings = self.ratings()
        overrides = read_overrides(self.base)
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
        full_marker = self.config / 'last-full-success'
        full = (self.force_full or not full_marker.exists()
                or self.clock.timestamp() - full_marker.stat().st_mtime >= self.options['FULL_REFRESH_DAYS'] * 86400)
        mode = 'full' if full else 'incremental'
        self.log(f'Backup mode: {mode}')
        due = []
        for key, repo in repositories.items():
            rating = max(ratings.get(key, 1), overrides.get(key, 1))
            previous = inventory.get(key, {})
            last = parse_utc(state.get(key, {}).get('last_success_utc'))
            changed = any(parse_utc(repo[field]) and (not parse_utc(previous.get(field))
                          or parse_utc(repo[field]) > parse_utc(previous[field])) for field in ('pushed_at', 'updated_at'))
            promoted = key not in inventory or last is None or changed
            effective = 10 if promoted else rating
            overdue = (self.clock - last).total_seconds() - INTERVALS[effective] if last else float('inf')
            is_due = full or promoted or overdue >= 0
            self.log(f'Rating {key[0]}/{key[1]} rating={rating} effective={effective} due={str(is_due).lower()} reason={"new/changed" if promoted else "interval"}')
            if is_due:
                due.append((key, effective, overdue))
        due.sort(key=lambda item: (-item[1], -item[2], item[0]))
        quota = self.quota()
        reserve, overhead, per_repo = (self.options[k] for k in ('API_RESERVE', 'API_PASS_COST', 'API_REPOSITORY_COST'))
        capacity = max(0, (quota - reserve - overhead) // per_repo)
        if full and (len(due) > capacity or failed):
            self.log(f'Defer whole full refresh: repositories={len(due)} cost={overhead + per_repo * len(due)} quota={quota} discovery_failures={failed}')
            selected = []
        else:
            selected = due[:capacity]
        selected_keys = {item[0] for item in selected}
        for key, _, _ in due:
            if key not in selected_keys:
                self.log(f'Defer {key[0]}/{key[1]}: quota reserve or incomplete full inventory')
        self.log(f'Plan due={len(due)} selected={len(selected)} cost={overhead + per_repo * len(selected)} deferrals={len(due)-len(selected)} quota={quota}')
        if self.dry_run:
            return 1 if failed else 0
        if not selected:
            status = 'errors' if failed else ('deferred' if due else 'no-op')
            self.write_result(status, mode, len(repositories), 0, failed, len(due))
            return 1 if failed else 0
        initial = not (self.config / 'first-backup-complete').exists()
        new_keys = [key for key in selected_keys if not (self.data / key[0] / 'repositories' / key[1] / 'repository').is_dir()]
        if initial or new_keys:
            estimate = sum(repositories[key]['size'] for key in (repositories if initial else new_keys)) * 2048
            remaining = disk.free - estimate
            self.log(f'Initial known-size estimate: at least {estimate // 1048576} MiB for live mirrors and restic; projected remaining={remaining // 1048576} MiB; LFS/assets/attachments/metadata additional')
            if remaining < disk.total * self.options['LOW_FREE_PERCENT'] // 100 and not self.options['ALLOW_LOW_SPACE']:
                raise Abort(15, 'Known initial size would cross the free-space threshold; no repository data updated')
        self.log('Creating mandatory pre-update restic snapshot')
        if not self.snapshot('pre-update'):
            raise Abort(20, 'Pre-update snapshot failed; GitHub backup data was not updated')
        # Remain armed through state/result writes, quota rechecks, the post
        # snapshot and success markers. main() always attempts an error snapshot
        # if any of those operations escape or fail before finalization completes.
        self.needs_error_snapshot = True
        self.result_values = (mode, len(repositories), 0, failed, len(due) - len(selected))
        batches = {}
        for key, _, _ in selected:
            batches.setdefault(key[0], []).append(key)
        succeeded = 0
        deferred = len(due) - len(selected)
        budget = quota - reserve - overhead
        for owner, keys in batches.items():
            if len(keys) * per_repo > budget:
                deferred += len(keys)
                self.log(f'Defer owner batch {owner}: cost={len(keys)*per_repo} remaining budget={budget}')
                continue
            pattern = '^(?:' + '|'.join(re.escape(key[1]) for key in sorted(keys)) + ')$'
            output = self.data / owner
            output.mkdir(parents=True, exist_ok=True)
            args = [self.backup, owner, '--token-from-gh', '--output-directory', str(output), *FLAGS,
                    '--name-regex', pattern]
            if owners[owner]:
                args.append('--organization')
            if not full:
                args.append('--incremental')
            self.log(f'Updating {owner}: repositories={len(keys)} name-regex={pattern}')
            self.pending_sanitization.add(owner)
            try:
                status, _ = self.command(args, visible=True, detect_incomplete=True)
            except OSError as error:
                status = 1
                self.log(f'ERROR could not run backup for {owner}: {error}')
            sanitized = self.cleanup_owner(owner)
            if status == 0 and sanitized:
                # Commit only after success, but schedule from this pass's start.
                # Completion-time scheduling misses the next five-minute tick.
                completed = utc_text(self.clock)
                for key in keys:
                    state[key] = {'owner': key[0], 'repository': key[1], 'last_success_utc': completed}
                    inventory[key] = {field: repositories[key][field] for field in INVENTORY_HEADER}
                # If the later inventory replacement fails, stale inventory
                # promotes a safe retry instead of hiding remote changes.
                try:
                    atomic_tsv(self.config / 'repository-state.tsv', STATE_HEADER, [state[k] for k in sorted(state)])
                    atomic_tsv(self.config / 'repository-inventory.tsv', INVENTORY_HEADER, [inventory[k] for k in sorted(inventory)])
                except (OSError, ValueError) as error:
                    failed += 1
                    self.log(f'ERROR unable to persist successful owner state for {owner}: {error}')
                    # Further writes cannot be trusted; still create a post snapshot.
                    budget = 0
                else:
                    succeeded += 1
                    self.log(f'Owner completed: {owner}')
            else:
                failed += 1
                self.log(f'ERROR owner backup failed or is incomplete: {owner}; entire batch remains due for retry')
                if not sanitized:
                    self.log(f'ERROR credential-bearing Git remote remained after sanitizing {owner}')
            budget -= len(keys) * per_repo
            self.result_values = (mode, len(repositories), succeeded, failed, deferred)
            try:
                # Never increase the original projection mid-pass.
                budget = min(budget, self.quota() - reserve)
            except Abort as error:
                self.log(error)
                budget = 0
                failed += 1
        status = 'errors' if failed else ('deferred' if deferred else 'success')
        post_tag = 'post-errors' if failed else 'post-success'
        self.write_result(status, mode, len(repositories), succeeded, failed, deferred)
        self.log(f'Creating post-run restic snapshot tagged {post_tag}')
        post_ok = self.snapshot(post_tag)
        if not failed and not deferred and post_ok:
            for name in ('first-backup-complete', 'last-full-success') if full else ('first-backup-complete',):
                path = self.config / name
                path.touch()
                os.utime(path, (self.clock.timestamp(), self.clock.timestamp()))
        self.log(f'Run summary: status={status} mode={mode} discovered={len(repositories)} owners_succeeded={succeeded} owners_failed={failed} deferred={deferred}')
        if post_ok or self.error_snapshot_attempted:
            self.needs_error_snapshot = False
        return 1 if failed or not post_ok else 0

    def write_result(self, status, mode, discovered, succeeded, failed, deferred):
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
    try:
        with backup_lock(args.base, args.dry_run):
            try:
                return scheduler.run()
            finally:
                # Finalize while still holding the shared backup/rating lock.
                if scheduler.needs_error_snapshot:
                    scheduler.finalize_error()
    except BlockingIOError:
        print('ERROR another backup or rating run holds .backup.lock', file=sys.stderr)
        return 75
    except Abort as error:
        scheduler.log(f'ERROR {error}')
        return error.code
    except Exception as error:
        scheduler.log(f'ERROR {error}')
        return 1
    finally:
        if scheduler.log_stream:
            scheduler.log_stream.close()


if __name__ == '__main__':
    raise SystemExit(main())
