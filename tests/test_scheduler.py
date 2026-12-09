#!/usr/bin/env python3
"""Exercise the backup entrypoint with real files/Git and isolated API boundaries."""
import csv
from contextlib import redirect_stdout
import fcntl
import json
import io
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import backup_scheduler
CLOCK = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
STAMP = "2026-09-08T12:00:00Z"
OLD = "2026-09-01T00:00:00Z"

FAKE = r'''#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
base = pathlib.Path(os.environ['FIXTURE'])
control = json.loads((base/'control.json').read_text())
kind = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with (base/'calls.jsonl').open('a') as stream:
    stream.write(json.dumps([kind, *args])+'\n')
if kind == 'gh':
    for word, count in control.get('transient_gh', {}).items():
        if word in args:
            counter = base/('gh-failures-'+word)
            seen = int(counter.read_text()) if counter.exists() else 0
            if seen < count:
                counter.write_text(str(seen+1)); sys.exit(1)
    for word, message in control.get('gh_error', {}).items():
        if any(word in a for a in args):
            sys.stderr.write(message+'\n'); sys.exit(1)
    if args[0] == 'auth': sys.exit(0)
    if 'user' in args: print('alice')
    elif 'rate_limit' in args:
        if control.get('remove_backup'):
            pathlib.Path(os.environ['GITHUB_BACKUP_BIN']).unlink(missing_ok=True)
        counter = base/'quota-counter'
        index = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(index+1))
        quotas = control.get('quotas', [5000])
        resets = control.get('resets', [1790000000])
        print(str(quotas[min(index, len(quotas)-1)])+'\t'+str(resets[min(index, len(resets)-1)]))
    else:
        endpoint = next(a for a in args if '/repos?' in a)
        if 'affiliation=collaborator' in endpoint:
            if control.get('fail_accessible'): sys.exit(1)
            for row in control.get('accessible', []): print('\t'.join(map(str,row)))
            sys.exit(0)
        owner = endpoint.split('/')[2] if endpoint.startswith('/orgs/') else 'alice'
        if owner == control.get('fail_discovery'): sys.exit(1)
        for row in control['repos'].get(owner, []): print('\t'.join(map(str,row)))
elif kind == 'restic':
    if 'pre-update' in args and control.get('fail_pre'): sys.exit(1)
    if 'post-success' in args and control.get('fail_post'): sys.exit(1)
    for config in pathlib.Path(os.environ['GITHUB_BACKUP_BASE']).glob('data/**/config'):
        if config.is_file() and 'ghp_' in config.read_text():
            tag = args[args.index('--tag')+1]
            (base/('unsanitized-'+tag+'-snapshot')).touch()
            if tag.startswith('post-'):
                (base/'unsanitized-post-snapshot').touch()
            sys.exit(91)
    if any(a.startswith('post-') for a in args):
        import fcntl
        with (pathlib.Path(os.environ['GITHUB_BACKUP_BASE'])/'.backup.lock').open() as lock:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                (base/'post-snapshot-unlocked').touch()
            except BlockingIOError:
                pass
    snapshot_id = control.get('restic_snapshot_id')
    if snapshot_id and 'backup' in args:
        directory = pathlib.Path(os.environ['GITHUB_BACKUP_BASE'])/'snapshots'/'snapshots'
        directory.mkdir(parents=True, exist_ok=True)
        (directory/snapshot_id).touch()
        print('snapshot '+snapshot_id[:8]+' saved')
elif kind == 'github-backup':
    owner = args[0]
    output = pathlib.Path(args[args.index('--output-directory')+1])
    selected = args[args.index('--name-regex')+1] if '--name-regex' in args else '.*'
    import re
    for repo in control['repos'].get(owner, []):
        if not re.match(selected, repo[0]): continue
        if '--repository' in args and args[args.index('--repository')+1] != owner+'/'+repo[0]: continue
        mirror = output/'repositories'/repo[0]/'repository'
        mirror.mkdir(parents=True, exist_ok=True)
        subprocess.run(['git','init','--bare','-q',str(mirror)],check=True)
        token = 'ghp_'+'TESTCREDENTIAL123'
        subprocess.run(['git',f'--git-dir={mirror}','config','remote.origin.url',f'https://{token}:x-oauth-basic@github.com/{owner}/{repo[0]}.git'],check=True)
        for number in range(control.get('requests', {}).get(repo[0], 0)):
            # Paginated follow-ups use /repositories/{id}/ URLs.
            path = f'repos/{owner}/{repo[0]}/issues' if number % 2 == 0 else 'repositories/7/issues?page=2'
            print('2026-09-08T12:00:00.000: Requesting https://api.github.com/'+path)
    if control.get('requests'):
        print('2026-09-08T12:00:00.000: Requesting https://api.github.com/user/repos?per_page=100')
        print('2026-09-08T12:00:00.000: Requesting https://api.github.com/graphql (cross-references)')
    if control.get('leak_token'): print('failure token='+'ghp_'+'TESTCREDENTIAL123')
    if control.get('warning'): print('2026-09-08T12:00:00.000: '+control['warning'])
    if control.get('fail_state_write'):
        path = pathlib.Path(os.environ['GITHUB_BACKUP_BASE'])/'config/repository-inventory.tsv'
        path.unlink()
        path.mkdir()
    if control.get('fail_result_write'):
        (pathlib.Path(os.environ['GITHUB_BACKUP_BASE'])/'config/last-result.env').mkdir()
    if control.get('remove_gh'):
        pathlib.Path(os.environ['GH_BIN']).unlink()
    if control.get('finished_time'):
        (base/'current-time').write_text(control['finished_time'])
    if control.get('stall'):
        import time
        time.sleep(60)
    if owner == control.get('fail_owner'): sys.exit(1)
'''


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fixture = Path(self.tmp.name)
        self.base = self.fixture / 'base'
        for name in ('config', 'data', 'snapshots', 'scripts', 'logs'):
            (self.base / name).mkdir(parents=True)
        (self.base / 'README.md').write_text('fixture\n')
        (self.base / '.backup.lock').touch()
        for marker in ('last-full-success', 'first-backup-complete'):
            path = self.base / 'config' / marker
            path.touch()
            os.utime(path, (CLOCK.timestamp(), CLOCK.timestamp()))
        self.control = {'repos': {'alice': [['demo', 1, OLD, OLD]]}}
        self.env = os.environ | {'FIXTURE': str(self.fixture), 'GITHUB_BACKUP_BASE': str(self.base),
                                 'GIT_LFS_BIN': '/usr/bin/true', 'GH_RETRY_DELAYS': '0 0 0'}
        for kind, key in (('gh', 'GH_BIN'), ('restic', 'RESTIC_BIN'), ('github-backup', 'GITHUB_BACKUP_BIN')):
            path = self.fixture / kind
            path.write_text(FAKE)
            path.chmod(0o700)
            self.env[key] = str(path)
        self.seed([('alice', 'demo', 1, 0)])

    def tearDown(self):
        self.tmp.cleanup()

    def tsv(self, name, header, rows):
        path = self.base / 'config' / name
        with path.open('w') as stream:
            writer = csv.writer(stream, delimiter='\t', lineterminator='\n')
            writer.writerow(header)
            writer.writerows(rows)
        path.chmod(0o600)
        os.utime(path, (CLOCK.timestamp(), CLOCK.timestamp()))

    def seed(self, rows):
        self.tsv('activity-ratings.tsv', ['owner','repository','rating','decayed_points','commits_1d','commits_7d','commits_30d','last_activity_utc','calculated_utc'],
                 [(o,n,r,0,0,0,0,'',STAMP) for o,n,r,age in rows])
        self.tsv('repository-state.tsv', ['owner','repository','last_success_utc'],
                 [(o,n,(CLOCK-timedelta(seconds=age)).strftime('%Y-%m-%dT%H:%M:%SZ')) for o,n,r,age in rows])
        self.tsv('repository-inventory.tsv', ['owner','repository','pushed_at','updated_at'],
                 [(o,n,OLD,OLD) for o,n,r,age in rows])

    def run_backup(self, *args):
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        return subprocess.run([str(ROOT/'scripts/backup.sh'), '--clock', STAMP, *args],
                              env=self.env, text=True, capture_output=True)

    def calls(self, kind):
        path = self.fixture/'calls.jsonl'
        return [row for row in map(json.loads, path.read_text().splitlines()) if row[0] == kind] if path.exists() else []

    def selected(self):
        result = []
        for call in self.calls('github-backup'):
            pattern = call[call.index('--name-regex')+1]
            result.extend((call[1], row[0]) for row in self.control['repos'][call[1]] if re.match(pattern,row[0]))
        return result

    def state(self, name):
        with (self.base/'config'/name).open() as stream:
            return list(csv.DictReader(stream, delimiter='\t'))

    def contaminated_mirror(self, owner='alice', repository='demo'):
        mirror = self.base/'data'/owner/'repositories'/repository/'repository'
        subprocess.run(['git','init','--bare','-q',str(mirror)],check=True)
        subprocess.run(['git',f'--git-dir={mirror}','config','remote.origin.url',
                        'https://ghp_TESTCREDENTIAL123:x-oauth-basic@github.com/'+owner+'/demo.git'],check=True)
        return mirror

    def tree(self):
        return {str(p.relative_to(self.base)): (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
                for p in self.base.rglob('*') if p.is_file()}

    def test_accessible_private_user_repositories_use_explicit_endpoints(self):
        self.control['accessible'] = [['bob','User','private-demo',1,OLD,OLD],
                                      ['bob','User','second',1,OLD,OLD]]
        self.control['repos']['bob'] = [['private-demo',1,OLD,OLD], ['second',1,OLD,OLD]]
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        calls = self.calls('github-backup')
        self.assertEqual({c[c.index('--repository')+1] for c in calls},
                         {'bob/private-demo', 'bob/second'})
        self.assertTrue(all('--organization' not in c for c in calls))
        self.assertEqual(len(self.state('repository-state.tsv')),3)

    def test_accessible_discovery_failure_defers_full_refresh(self):
        self.control['fail_accessible'] = True
        result = self.run_backup('--full')
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertEqual(self.calls('github-backup'),[])

    def test_quiet_run_retries_previous_failed_snapshot(self):
        self.seed([('alice','demo',1,0)])
        (self.base/'config/completed-run.json').write_text(json.dumps({'exit_code':1,'snapshot_ok':False}))
        result=self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.calls('github-backup'),[])
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))
        marker=json.loads((self.base/'config/completed-run.json').read_text())
        self.assertEqual(marker['status'],'no-op');self.assertTrue(marker['snapshot_ok'])

    def test_coordinator_ceiling_outside_command_takes_error_snapshot(self):
        self.seed([('alice','demo',10,600)])
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        original=backup_scheduler.Scheduler.quota
        calls=0
        armed=[]
        def stalled(instance):
            nonlocal calls
            calls+=1
            if calls==2:
                # Deterministic on a loaded host: the patched ceiling is armed
                # by main(); shorten it here so it fires during the quota
                # recheck, outside any child command, after data changed.
                armed.append(signal.alarm(1))
                import time
                time.sleep(10)
            return original(instance)
        with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler,'COORDINATOR_SECONDS',600,create=True), mock.patch.object(backup_scheduler.Scheduler,'quota',stalled), redirect_stdout(io.StringIO()):
            status=backup_scheduler.main(['--base',str(self.base),'--clock',STAMP])
        self.assertEqual(status,124)
        self.assertEqual(len(armed),1);self.assertTrue(0<armed[0]<=600,armed)
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))
        marker=json.loads((self.base/'config/completed-run.json').read_text())
        self.assertEqual(marker['exit_code'],124)
        self.assertTrue(marker['cleanup_ok']);self.assertTrue(marker['snapshot_ok'])

    def test_coordinator_ceiling_during_credential_cleanup_is_not_swallowed(self):
        # Broad cleanup handlers once caught the ceiling/watchdog signal, so
        # the pass continued (quota recheck etc.) and reported exit 1.
        self.seed([('alice','demo',10,600)])
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        before=(self.base/'config/repository-state.tsv').read_bytes()
        original=backup_scheduler.Scheduler.sanitize
        calls=0
        def interrupted(instance,owner):
            nonlocal calls
            calls+=1
            if calls==1:
                signal.raise_signal(signal.SIGTERM)
            return original(instance,owner)
        output=io.StringIO()
        with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler.Scheduler,'sanitize',interrupted), redirect_stdout(output):
            status=backup_scheduler.main(['--base',str(self.base),'--clock',STAMP])
        self.assertEqual(status,124,output.getvalue())
        self.assertEqual(len([c for c in self.calls('gh') if 'rate_limit' in c]),1,'pass must stop at the signal')
        self.assertNotIn('Owner completed',output.getvalue())
        self.assertEqual((self.base/'config/repository-state.tsv').read_bytes(),before)
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))
        self.assertFalse((self.fixture/'unsanitized-post-snapshot').exists())
        marker=json.loads((self.base/'config/completed-run.json').read_text())
        self.assertEqual(marker['exit_code'],124)
        self.assertTrue(marker['cleanup_ok']);self.assertTrue(marker['snapshot_ok'])

    def test_transient_gh_failures_are_retried_before_failing_the_pass(self):
        self.control['transient_gh'] = {'auth': 1, 'user': 2, 'rate_limit': 3}
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(result.stdout.count('request failed (exit 1); retrying'),6)
        self.assertNotIn('Could not detect',result.stdout)
        self.assertEqual(len([c for c in self.calls('gh') if 'rate_limit' in c]),4)

    def test_persistent_gh_failure_is_still_reported_after_retries(self):
        self.seed([('alice','demo',10,600)])
        self.control['transient_gh'] = {'rate_limit': 99}
        result = self.run_backup()
        self.assertEqual(result.returncode,16,result.stdout+result.stderr)
        self.assertIn('Unable to read REST core quota',result.stdout)
        self.assertEqual(len([c for c in self.calls('gh') if 'rate_limit' in c]),4)
        self.assertEqual(self.calls('github-backup'),[])
        self.control.pop('transient_gh'); self.control['fail_discovery'] = 'alice'
        (self.fixture/'calls.jsonl').unlink()
        result = self.run_backup()
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertIn('ERROR unable to discover repositories for alice',result.stdout)
        self.assertEqual(len([c for c in self.calls('gh') if any('affiliation=owner' in a for a in c)]),4)

    def test_definitive_gh_client_errors_are_not_retried(self):
        self.seed([('alice','demo',10,600)])
        for message, attempts in (('gh: Not Found (HTTP 404)', 1),
                                  ('gh: Bad credentials (HTTP 401)', 1),
                                  ('gh: Resource not accessible by integration (HTTP 403)', 1),
                                  ('gh: API rate limit exceeded for user ID 1. (HTTP 403)', 4),
                                  ('gh: You have exceeded a secondary rate limit. (HTTP 403)', 4),
                                  ('gh: Too Many Requests (HTTP 429)', 4),
                                  ('gh: HTTP 499 (HTTP 499)', 4),
                                  ('gh: Bad Gateway (HTTP 502)', 4),
                                  ('error connecting to api.github.com', 4)):
            with self.subTest(message=message):
                self.control['gh_error'] = {'affiliation=owner': message}
                (self.fixture/'calls.jsonl').unlink(missing_ok=True)
                result = self.run_backup()
                self.assertEqual(result.returncode,1,result.stdout+result.stderr)
                self.assertIn('ERROR unable to discover repositories for alice',result.stdout)
                self.assertNotIn(message,result.stdout,'gh stderr stays hidden')
                self.assertEqual(len([c for c in self.calls('gh') if any('affiliation=owner' in a for a in c)]),attempts)
                self.assertEqual('not retried' in result.stdout,attempts == 1)

    def test_unusable_absent_repository_state_does_not_abort_the_pass(self):
        (self.base/'data/alice/repositories/gone').mkdir(parents=True)
        tracking = self.base/'config/absent-repositories.tsv'
        warning = 'WARNING preserving local repository absent from discovery since 2026-09-08T12:00:00Z (repeated daily): alice/gone'
        for content in (b'owner\trepository\nalice\tgone\nalice\tgone\n', b'\xff\xfe\x00broken'):
            with self.subTest(content=content):
                tracking.write_bytes(content)
                result = self.run_backup()
                self.assertEqual(result.returncode,0,result.stdout+result.stderr)
                self.assertIn('WARNING ignoring unreadable absent-repositories.tsv',result.stdout)
                self.assertIn(warning,result.stdout)
                self.assertEqual([(r['owner'],r['repository']) for r in self.state('absent-repositories.tsv')],[('alice','gone')])
        # A row with unexpected extra fields, or an unwritable file, cannot abort it either.
        tracking.write_text('owner\trepository\tabsent_since_utc\tlast_warning_utc\n'
                            'alice\tgone\t2026-09-08T11:00:00Z\t2026-09-08T11:00:00Z\textra\n')
        (self.base/'data/alice/repositories/other').mkdir()
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn('WARNING unable to record absent-repositories.tsv',result.stdout)
        tracking.unlink(); tracking.mkdir()
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn('WARNING ignoring unreadable absent-repositories.tsv',result.stdout)
        self.assertIn('WARNING unable to record absent-repositories.tsv',result.stdout)
        self.assertIn(warning,result.stdout)

    def test_absent_local_repository_warns_on_disappearance_then_daily(self):
        (self.base/'data/alice/repositories/gone').mkdir(parents=True)
        warning = 'WARNING preserving local repository absent from discovery since 2026-09-08T12:00:00Z (repeated daily): alice/gone'
        tracking = self.base/'config/absent-repositories.tsv'
        result = self.run_backup('--dry-run')
        self.assertIn(warning,result.stdout)
        self.assertFalse(tracking.exists())
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(result.stdout.count(warning),1)
        self.assertEqual(tracking.stat().st_mode & 0o777,0o600)
        result = self.run_backup('--clock','2026-09-09T11:59:59Z')
        self.assertNotIn('alice/gone',result.stdout)
        result = self.run_backup('--clock','2026-09-09T12:00:00Z')
        self.assertIn(warning,result.stdout)
        self.assertTrue((self.base/'data/alice/repositories/gone').is_dir(),'local copy must be preserved')
        self.control['repos']['alice'].append(['gone',1,OLD,OLD])
        result = self.run_backup('--clock','2026-09-09T12:10:00Z')
        self.assertIn('Repository no longer absent from discovery (or local copy removed): alice/gone',result.stdout)
        self.assertEqual(self.state('absent-repositories.tsv'),[])

    def test_previous_snapshot_is_passed_as_restic_parent(self):
        self.seed([('alice','demo',10,600)])
        snapshot_id = 'ab'*32
        self.control['restic_snapshot_id'] = snapshot_id
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        backups = [c for c in self.calls('restic') if 'backup' in c]
        self.assertEqual(len(backups),2)
        self.assertNotIn('--parent',backups[0])
        self.assertEqual(backups[1][backups[1].index('--parent')+1],snapshot_id)
        self.assertEqual((self.base/'config/restic-parent').read_text(),snapshot_id+'\n')
        # A parent missing from the repository is never passed to restic.
        (self.base/'snapshots/snapshots'/snapshot_id).unlink()
        (self.fixture/'calls.jsonl').unlink()
        result = self.run_backup('--clock','2026-09-08T12:10:00Z')
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertNotIn('--parent',[c for c in self.calls('restic') if 'backup' in c][0])
        # A failed snapshot forgets the parent so it cannot fail later runs.
        self.control['fail_pre'] = True
        result = self.run_backup('--clock','2026-09-08T12:20:00Z')
        self.assertEqual(result.returncode,20,result.stdout+result.stderr)
        self.assertFalse((self.base/'config/restic-parent').exists())

    def test_missing_installed_timeout_patch_aborts_before_data_changes(self):
        directory=self.base/'venv/bin'
        directory.mkdir(parents=True)
        (directory/'github-backup').symlink_to(self.env['GITHUB_BACKUP_BIN'])
        (directory/'python').symlink_to('/usr/bin/false')
        self.env['GITHUB_BACKUP_BIN']=str(directory/'github-backup')
        before=self.tree()
        result=self.run_backup()
        self.assertEqual(result.returncode,10,result.stdout+result.stderr)
        self.assertIn('HTTP timeout patch missing',result.stdout)
        self.assertEqual(self.calls('restic'),[])
        self.assertEqual(self.calls('github-backup'),[])
        self.assertEqual((self.base/'config/repository-state.tsv').read_bytes(),before['config/repository-state.tsv'][0])

    def test_deadline_sanitizes_and_snapshots_without_success(self):
        self.seed([('alice','demo',10,600)])
        self.control['stall'] = True
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        before = (self.base/'config/repository-state.tsv').read_bytes()
        marker = (self.base/'config/last-full-success').stat().st_mtime_ns
        original = backup_scheduler.Scheduler.command
        def bounded(instance,args,**kwargs):
            if args[0] == instance.backup:
                kwargs['timeout'] = .3
            return original(instance,args,**kwargs)
        with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler.Scheduler,'command',bounded), redirect_stdout(io.StringIO()):
            result = backup_scheduler.main(['--base',str(self.base),'--clock',STAMP])
        self.assertEqual(result,1)
        self.assertEqual((self.base/'config/repository-state.tsv').read_bytes(),before)
        self.assertEqual((self.base/'config/last-full-success').stat().st_mtime_ns,marker)
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))
        self.assertFalse((self.fixture/'unsanitized-post-snapshot').exists())
        self.assertEqual(self.state('repository-state.tsv')[0]['last_success_utc'],(CLOCK-timedelta(seconds=600)).strftime('%Y-%m-%dT%H:%M:%SZ'))

    def test_all_ten_intervals_at_exact_boundary_and_one_second_before(self):
        # Wrong interval/comparison admits the early item or omits the boundary item.
        intervals = [(10,600),(9,1200),(8,1800),(7,2400),(6,3600),(5,7200),(4,14400),(3,21600),(2,28800),(1,43200)]
        rows = [("alice", f'r{rating}-{suffix}', rating, seconds-offset)
                for rating,seconds in intervals for suffix,offset in [('due',0),('early',1)]]
        self.control['repos']['alice'] = [[n,1,OLD,OLD] for o,n,r,age in rows]
        self.seed(rows)
        result = self.run_backup()
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        self.assertEqual(set(self.selected()), {('alice',f'r{r}-due') for r,_ in intervals})

    def test_new_and_timestamp_changes_promoted_without_waiting_for_cold_interval(self):
        self.control['repos']['alice'] = [['new',1,OLD,OLD],['push',1,STAMP,OLD],['metadata',1,OLD,STAMP],['cold',1,OLD,OLD]]
        self.seed([('alice',n,1,60) for n in ('push','metadata','cold')])
        result = self.run_backup()
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        self.assertEqual(set(self.selected()), {('alice','new'),('alice','push'),('alice','metadata')})

    def test_quota_prioritizes_most_overdue_relative_to_interval_and_keeps_reserve(self):
        # Urgency is elapsed time over the repository's own interval, so a cold
        # repository twice overdue beats a hot one that just became due: under a
        # budget below demand no rating starves.
        self.control['repos']['alice'] = [[n,1,OLD,OLD] for n in ('cold','hot','older','newer')]
        self.seed([('alice','cold',1,99999),('alice','hot',10,600),('alice','older',9,1600),('alice','newer',9,1400)])
        self.control['quotas'] = [1550]  # 1550 - 20 - 2*15 == 1500
        result = self.run_backup()
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        self.assertEqual(set(self.selected()), {('alice','cold'),('alice','older')})
        self.assertIn('defer', result.stdout.lower())
        self.assertEqual(next(r for r in self.state('repository-state.tsv') if r['repository']=='hot')['last_success_utc'], '2026-09-08T11:50:00Z')

    def test_exact_escaped_regex_and_complete_backup_flags(self):
        self.control['repos']['alice'] = [[n,1,OLD,OLD] for n in ('lib.py','libXpy','other','lib.py-extra')]
        self.seed([('alice',n,10 if n in ('lib.py','other') else 1,600) for n in ('lib.py','libXpy','other','lib.py-extra')])
        result = self.run_backup()
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        calls = self.calls('github-backup')
        self.assertEqual(len(calls),1)
        pattern = calls[0][calls[0].index('--name-regex')+1]
        self.assertEqual(pattern, r'^(?:lib\.py|other)$')
        self.assertIsNone(re.match(pattern, 'other-extra'))
        flags = 'token-from-gh repositories private fork bare no-prune lfs wikis issues issue-comments issue-events issue-timeline pulls pull-comments pull-reviews pull-commits pull-details labels milestones discussions releases assets attachments incremental'.split()
        self.assertTrue(all('--'+flag in calls[0] for flag in flags))
        self.assertEqual(calls[0][calls[0].index('--retries')+1], '5')

    def test_nothing_due_creates_no_snapshots(self):
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.calls('restic'), [])
        self.assertEqual(self.calls('github-backup'), [])

    def test_dry_run_missing_ratings_never_mutates_live_tree_or_snapshots(self):
        (self.base/'config/activity-ratings.tsv').unlink()
        before = self.tree()
        result = self.run_backup('--dry-run')
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls('restic'), [])
        self.assertEqual(self.calls('github-backup'), [])
        for word in ('rating','due','cost','quota','defer'):
            self.assertIn(word,result.stdout.lower())

    def test_pre_snapshot_failure_aborts_backup_and_success_state(self):
        self.seed([('alice','demo',10,600)])
        before = (self.base/'config/repository-state.tsv').read_bytes()
        self.control['fail_pre'] = True
        result = self.run_backup()
        self.assertEqual(result.returncode,20,result.stdout+result.stderr)
        self.assertEqual(self.calls('github-backup'), [])
        self.assertEqual((self.base/'config/repository-state.tsv').read_bytes(),before)

    def test_overlap_returns_75_and_standalone_rater_uses_same_lock(self):
        with (self.base/'.backup.lock').open('r') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.assertEqual(self.run_backup().returncode,75)
            result = subprocess.run(['python3',str(ROOT/'scripts/activity_ratings.py'),'--base',str(self.base)],capture_output=True)
            self.assertEqual(result.returncode,75)

    def test_owner_failure_does_not_advance_any_batch_state_and_retries_next_pass(self):
        (self.base/'config/owners.conf').write_text('org\n')
        self.control['repos'] = {'alice':[['a',1,STAMP,OLD],['b',1,OLD,STAMP]],'org':[['ok',1,OLD,OLD]]}
        self.seed([('alice','a',1,60),('alice','b',1,60),('org','ok',10,600)])
        self.control['fail_owner'] = 'alice'
        result = self.run_backup()
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))
        self.assertEqual({r['last_success_utc'] for r in self.state('repository-state.tsv') if r['owner']=='alice'}, {'2026-09-08T11:59:00Z'})
        self.assertEqual({r['pushed_at'] for r in self.state('repository-inventory.tsv') if r['owner']=='alice'}, {OLD})
        self.control.pop('fail_owner')
        self.run_backup()
        self.assertEqual(self.selected().count(('alice','a')),2)
        self.assertEqual(self.selected().count(('alice','b')),2)
        self.assertTrue(all(r['last_success_utc']==STAMP for r in self.state('repository-state.tsv')))

    def test_quota_rechecked_after_owner_and_changed_deferred_repo_stays_promoted(self):
        (self.base/'config/owners.conf').write_text('org\n')
        self.control['repos'] = {'alice':[['first',1,STAMP,OLD]],'org':[['later',1,STAMP,OLD]]}
        self.seed([('alice','first',1,120),('org','later',1,60)])
        self.control['quotas'] = [1550,1500]
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(), [('alice','first')])
        self.assertEqual(next(r for r in self.state('repository-inventory.tsv') if r['owner']=='org')['pushed_at'],OLD)
        self.control['quotas'] = [5000]
        self.run_backup()
        self.assertIn(('org','later'),self.selected())

    def test_deferred_owner_resumes_full_refresh_without_redoing_completed_owner(self):
        (self.base/'config/owners.conf').write_text('org\n')
        self.control['repos'] = {'alice':[['demo',1,OLD,OLD],['second',1,OLD,OLD]],'org':[['later',1,OLD,OLD]]}
        self.seed([('alice','demo',1,0),('alice','second',1,0),('org','later',1,0)])
        marker = self.base/'config/last-full-success'
        os.utime(marker,(CLOCK.timestamp()-604800,CLOCK.timestamp()-604800))
        before = marker.stat().st_mtime_ns
        # The first chunk uses this window's budget; the recheck defers org.
        self.control['quotas'] = [5000,4500]
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(set(self.selected()), {('alice','demo'),('alice','second')})
        self.assertNotIn('--incremental',self.calls('github-backup')[0])
        self.assertIn('STATUS=deferred\n',(self.base/'config/last-result.env').read_text())
        self.assertEqual(marker.stat().st_mtime_ns,before)
        self.assertEqual({(r['owner'],r['repository']) for r in self.state('full-refresh-progress.tsv')},
                         {('alice','demo'),('alice','second')})
        # A later run in a new window refreshes only org, then ends the cycle.
        (self.fixture/'calls.jsonl').unlink()
        (self.fixture/'quota-counter').unlink()
        self.control.update(quotas=[5000], resets=[1790003600])
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(), [('org','later')])
        self.assertNotIn('--incremental',self.calls('github-backup')[0])
        self.assertEqual(marker.stat().st_mtime,int(CLOCK.timestamp()))
        self.assertIn('STATUS=success\n',(self.base/'config/last-result.env').read_text())
        # The next cycle needs every repository again.
        self.assertIn('Backup mode: incremental',self.run_backup().stdout)

    def test_hourly_budget_stops_before_overshoot_and_holds_across_runs_in_window(self):
        (self.base/'config/settings.conf').write_text('API_RESERVE=100\nAPI_HOURLY_BUDGET=500\n')
        (self.base/'config/owners.conf').write_text('org\n')
        self.control['repos'] = {'alice':[['first',1,STAMP,OLD]],'org':[['later',1,STAMP,OLD]]}
        self.seed([('alice','first',1,120),('org','later',1,60)])
        # 490 requests measured after the first chunk: 10 left < next estimate 15.
        self.control['quotas'] = [5000,4510]
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(), [('alice','first')])
        self.assertIn('used by remaining=490',result.stdout)
        # Same window, later run: the window start persists, so nothing runs.
        (self.fixture/'quota-counter').unlink()
        self.control['quotas'] = [4505]
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(), [('alice','first')])
        self.assertIn('budget_left=5',result.stdout)
        # A new window brings a new budget.
        (self.fixture/'quota-counter').unlink()
        self.control.update(quotas=[4800], resets=[1790003600])
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn(('org','later'), self.selected())

    def test_launcher_receives_window_budget(self):
        self.seed([('alice','demo',10,600)])
        (self.base/'config/settings.conf').write_text('API_RESERVE=2500\nAPI_HOURLY_BUDGET=400\n')
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        seen = []
        original = backup_scheduler.Scheduler.command
        def spy(instance,args,**kwargs):
            if args[0] == instance.backup:
                seen.append(os.environ.get('GITHUB_BACKUP_API_BUDGET'))
            return original(instance,args,**kwargs)
        with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler.Scheduler,'command',spy), redirect_stdout(io.StringIO()):
            status = backup_scheduler.main(['--base',str(self.base),'--clock',STAMP])
        self.assertEqual(status,0)
        self.assertEqual(seen,[f'{self.base}/config/api-budget.json:400:2500'])
        window = json.loads((self.base/'config/api-budget.json').read_text())
        self.assertEqual(window,{'reset':1790000000,'start':5000})

    def test_measured_requests_replace_estimates_for_planning(self):
        self.control['repos']['alice'] = [['demo',1,OLD,OLD],['heavy',1,OLD,OLD]]
        self.seed([('alice','demo',10,600),('alice','heavy',10,600)])
        self.control['requests'] = {'demo': 7, 'heavy': 300}
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        costs = {r['repository']: r for r in self.state('repository-cost.tsv')}
        self.assertEqual(costs['demo']['incremental_requests'],'7')
        self.assertEqual(costs['heavy']['incremental_requests'],'300')
        self.assertEqual(costs['demo']['full_requests'],'')
        # Next window: 20 overhead + 300 + 7 does not fit 300, so only demo runs
        # although heavy is just as urgent.
        (self.fixture/'calls.jsonl').unlink()
        (self.fixture/'quota-counter').unlink()
        self.control.update(quotas=[4800], resets=[1790003600])
        (self.base/'config/settings.conf').write_text('API_RESERVE=100\nAPI_HOURLY_BUDGET=300\n')
        self.seed([('alice','demo',10,600),('alice','heavy',10,600)])
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(), [('alice','demo')])
        self.assertIn('cost=27',result.stdout)

    def test_repository_larger_than_any_window_runs_alone_when_most_urgent(self):
        self.control['repos']['alice'] = [['huge',1,OLD,OLD],['small',1,OLD,OLD]]
        self.tsv('repository-cost.tsv',['owner','repository','full_requests','incremental_requests'],
                 [('alice','huge','1300','5'),('alice','small','10','5')])
        marker = self.base/'config/last-full-success'
        os.utime(marker,(CLOCK.timestamp()-604800,CLOCK.timestamp()-604800))
        # small is more urgent: it runs and huge waits.
        self.seed([('alice','huge',10,600),('alice','small',10,1200)])
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(), [('alice','small')])
        # Once huge is the most urgent it runs alone; the launcher paces it.
        (self.fixture/'calls.jsonl').unlink()
        (self.fixture/'quota-counter').unlink()
        self.control.update(quotas=[5000], resets=[1790003600])
        self.seed([('alice','huge',10,7200),('alice','small',10,600)])
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(), [('alice','huge')])
        self.assertIn('estimated_requests=1300',result.stdout)

    def test_count_requests_attributes_pagination_and_skips_overhead(self):
        output = '\n'.join([
            'x: Requesting https://api.github.com/user/repos?per_page=100',
            'x: Requesting https://api.github.com/repos/Alice/Demo/issues?per_page=100',
            'x: Requesting https://api.github.com/repositories/7/issues?page=2',
            'x: Requesting https://api.github.com/graphql (cross-references Alice/Demo issues page 1)',
            'x: Requesting https://api.github.com/repos/alice/other/pulls/3',
            'x: Updating other in /x/repositories/other/repository',
        ])
        self.assertEqual(backup_scheduler.count_requests(output), {('alice','demo'):2, ('alice','other'):1})

    def test_weekly_full_refresh_due_at_seven_days(self):
        marker = self.base/'config/last-full-success'
        os.utime(marker,(CLOCK.timestamp()-604800,CLOCK.timestamp()-604800))
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(), [('alice','demo')])
        self.assertNotIn('--incremental',self.calls('github-backup')[0])

    def test_credentials_removed_from_git_and_redacted_from_logs_before_snapshot(self):
        self.control['leak_token'] = True
        self.seed([('alice','demo',10,600)])
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertNotIn('TESTCREDENTIAL123',result.stdout+result.stderr)
        for path in (self.base/'logs').glob('*'):
            self.assertNotIn('TESTCREDENTIAL123',path.read_text())
        mirror = self.base/'data/alice/repositories/demo/repository'
        remote = subprocess.check_output(['git',f'--git-dir={mirror}','config','remote.origin.url'],text=True).strip()
        self.assertEqual(remote,'https://github.com/alice/demo.git')

    def test_pre_snapshot_sanitizes_prior_process_credentials_in_inactive_owner(self):
        # A fresh process must check even an owner absent from current discovery.
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror('retired-owner')
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertFalse((self.fixture/'unsanitized-pre-update-snapshot').exists())
        self.assertNotIn('TESTCREDENTIAL123',(mirror/'config').read_text())
        self.assertEqual(sum('pre-update' in c for c in self.calls('restic')),1)

    def test_broken_git_config_blocks_pre_snapshot_and_all_updates(self):
        # rev-parse failure must not turn a discovered Git config into a skip.
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror()
        (mirror/'config').write_text((mirror/'config').read_text()+'\n[broken\n')
        before = (self.base/'config/repository-state.tsv').read_bytes()
        result = self.run_backup()
        self.assertEqual(result.returncode,20,result.stdout+result.stderr)
        self.assertEqual(self.calls('restic'),[])
        self.assertEqual(self.calls('github-backup'),[])
        self.assertEqual((self.base/'config/repository-state.tsv').read_bytes(),before)

    def test_repository_named_config_does_not_block_safe_snapshots(self):
        self.control['repos']['alice'] = [['config',1,OLD,OLD]]
        self.seed([('alice','config',10,600)])
        mirror = self.contaminated_mirror(repository='config')
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(),[('alice','config')])
        self.assertEqual([c[c.index('--tag')+1] for c in self.calls('restic')],
                         ['pre-update','post-success'])
        self.assertNotIn('TESTCREDENTIAL123',(mirror/'config').read_text())

    def test_non_git_release_asset_named_config_is_preserved_and_ignored(self):
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror()
        asset = mirror.parent/'releases/v1/assets/config'
        asset.parent.mkdir(parents=True)
        content = b'non-Git asset\n[not valid Git configuration\n'
        asset.write_bytes(content)
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(),[('alice','demo')])
        self.assertEqual([c[c.index('--tag')+1] for c in self.calls('restic')],
                         ['pre-update','post-success'])
        self.assertEqual(asset.read_bytes(),content)
        self.assertNotIn('TESTCREDENTIAL123',(mirror/'config').read_text())

    def test_missing_git_config_blocks_pre_snapshot_and_all_updates(self):
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror()
        (mirror/'config').unlink()
        result = self.run_backup()
        self.assertEqual(result.returncode,20,result.stdout+result.stderr)
        self.assertEqual(self.calls('restic'),[])
        self.assertEqual(self.calls('github-backup'),[])

    def test_non_git_asset_directory_named_config_is_preserved_and_ignored(self):
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror()
        asset = mirror.parent/'releases/v1/assets/config'
        asset.mkdir(parents=True)
        payload = asset/'settings.txt'
        content = b'ordinary downloaded configuration directory\n'
        payload.write_bytes(content)
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(),[('alice','demo')])
        self.assertEqual([c[c.index('--tag')+1] for c in self.calls('restic')],
                         ['pre-update','post-success'])
        self.assertEqual(payload.read_bytes(),content)
        self.assertNotIn('TESTCREDENTIAL123',(mirror/'config').read_text())

    def test_populated_bare_mirror_reflogs_do_not_block_safe_snapshots(self):
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror()
        git = ['git',f'--git-dir={mirror}']
        tree = subprocess.check_output(git+['mktree'],input='',text=True).strip()
        commit = subprocess.check_output(git+['-c','user.name=Fixture','-c',
            'user.email=fixture@example.invalid','commit-tree',tree],
            input='Fixture commit\n',text=True).strip()
        subprocess.run(git+['symbolic-ref','HEAD','refs/heads/main'],check=True)
        subprocess.run(git+['-c','core.logAllRefUpdates=true','update-ref',
                           'refs/heads/main',commit],check=True)
        reflogs = {path:path.read_bytes() for path in (mirror/'logs').rglob('*') if path.is_file()}
        self.assertIn(mirror/'logs/HEAD',reflogs)
        self.assertIn(mirror/'logs/refs/heads/main',reflogs)
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(),[('alice','demo')])
        self.assertEqual([c[c.index('--tag')+1] for c in self.calls('restic')],
                         ['pre-update','post-success'])
        self.assertNotIn('TESTCREDENTIAL123',(mirror/'config').read_text())
        self.assertEqual(subprocess.check_output(git+['rev-parse','HEAD'],text=True).strip(),commit)
        self.assertEqual({path:path.read_bytes() for path in reflogs},reflogs)

    def test_wiki_credentials_are_cleaned_before_snapshot(self):
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror('retired-owner')
        wiki = mirror.with_name('wiki')
        mirror.rename(wiki)
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertNotIn('TESTCREDENTIAL123',(wiki/'config').read_text())
        self.assertEqual([c[c.index('--tag')+1] for c in self.calls('restic')],
                         ['pre-update','post-success'])

    def test_damaged_wiki_config_blocks_snapshot(self):
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror('retired-owner')
        wiki = mirror.with_name('wiki')
        mirror.rename(wiki)
        config = wiki/'config'
        original = config.read_text()
        for damage in ('broken','missing','symlink','directory'):
            with self.subTest(damage=damage):
                self.seed([('alice','demo',10,600)])
                (self.fixture/'calls.jsonl').unlink(missing_ok=True)
                config.unlink(missing_ok=True)
                if damage == 'broken':
                    config.write_text(original+'\n[broken\n')
                elif damage == 'symlink':
                    config.symlink_to('HEAD')
                elif damage == 'directory':
                    config.mkdir()
                result = self.run_backup()
                self.assertEqual(result.returncode,20,result.stdout+result.stderr)
                self.assertEqual(self.calls('restic'),[])
                self.assertEqual(self.calls('github-backup'),[])

    def test_git_markers_detect_missing_config_outside_standard_layout(self):
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror('retired-owner')
        legacy = self.base/'data/retired-owner/legacy-mirror'
        mirror.rename(legacy)
        (legacy/'config').unlink()
        result = self.run_backup()
        self.assertEqual(result.returncode,20,result.stdout+result.stderr)
        self.assertEqual(self.calls('restic'),[])
        self.assertEqual(self.calls('github-backup'),[])

    def test_known_mirror_layout_without_git_markers_fails_closed(self):
        self.seed([('alice','demo',10,600)])
        (self.base/'data/retired-owner/repositories/demo/repository').mkdir(parents=True)
        result = self.run_backup()
        self.assertEqual(result.returncode,20,result.stdout+result.stderr)
        self.assertEqual(self.calls('restic'),[])
        self.assertEqual(self.calls('github-backup'),[])

    def test_unreadable_git_config_blocks_pre_snapshot_without_logging_credentials(self):
        # Inject EACCES at the file read boundary; tests run as root, so chmod
        # alone cannot reproduce the runtime user's permission failure.
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror()
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        original_read = Path.read_text

        def unreadable(path, *args, **kwargs):
            if path == mirror/'config':
                raise PermissionError('fixture config unreadable')
            return original_read(path,*args,**kwargs)

        output = io.StringIO()
        with mock.patch.dict(os.environ,self.env), mock.patch.object(Path,'read_text',unreadable), redirect_stdout(output):
            result = backup_scheduler.main(['--clock',STAMP])
        self.assertEqual(result,20,output.getvalue())
        self.assertEqual(self.calls('restic'),[])
        self.assertEqual(self.calls('github-backup'),[])
        self.assertNotIn('TESTCREDENTIAL123',output.getvalue())

    def test_unreadable_mirror_directory_cannot_be_silently_skipped_by_snapshot_gate(self):
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror()
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        original_scandir = os.scandir

        def unreadable(path):
            if Path(path) == mirror.parent:
                raise PermissionError('fixture directory unreadable')
            return original_scandir(path)

        with mock.patch.dict(os.environ,self.env), mock.patch.object(os,'scandir',unreadable), redirect_stdout(io.StringIO()):
            result = backup_scheduler.main(['--clock',STAMP])
        self.assertEqual(result,20)
        self.assertEqual(self.calls('restic'),[])
        self.assertEqual(self.calls('github-backup'),[])

    def test_broken_config_symlink_cannot_be_silently_skipped_by_snapshot_gate(self):
        self.seed([('alice','demo',10,600)])
        mirror = self.contaminated_mirror()
        (mirror/'config').unlink()
        (mirror/'config').symlink_to('missing-config')
        result = self.run_backup()
        self.assertEqual(result.returncode,20,result.stdout+result.stderr)
        self.assertEqual(self.calls('restic'),[])
        self.assertEqual(self.calls('github-backup'),[])

    def assert_cleanup_failure_recovers(self, failure):
        self.seed([('alice','demo',10,600)])
        before = (self.base/'config/repository-state.tsv').read_bytes()
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        original_sanitize = backup_scheduler.Scheduler.sanitize
        failed = False

        def fail_once(scheduler,owner):
            nonlocal failed
            configs = list((scheduler.data/owner).rglob('config'))
            if not failed and any('ghp_' in p.read_text() for p in configs):
                failed = True
                if isinstance(failure,Exception):
                    raise failure
                return False
            return original_sanitize(scheduler,owner)

        with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler.Scheduler,'sanitize',fail_once), redirect_stdout(io.StringIO()):
            result = backup_scheduler.main(['--clock',STAMP])
        self.assertEqual(result,1)
        self.assertEqual(sum('post-errors' in c for c in self.calls('restic')),1)
        self.assertFalse((self.fixture/'unsanitized-post-snapshot').exists())
        self.assertEqual((self.base/'config/repository-state.tsv').read_bytes(),before)
        self.assertIn('STATUS=errors\n',(self.base/'config/last-result.env').read_text())

    def test_normal_cleanup_failure_retries_before_single_safe_error_snapshot(self):
        self.assert_cleanup_failure_recovers(False)

    def test_normal_cleanup_exception_retries_before_single_safe_error_snapshot(self):
        self.assert_cleanup_failure_recovers(PermissionError('fixture cleanup denied'))

    def test_persistent_cleanup_failure_blocks_post_and_next_process_pre_snapshot(self):
        self.seed([('alice','demo',10,600)])
        before = (self.base/'config/repository-state.tsv').read_bytes()
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        original_sanitize = backup_scheduler.Scheduler.sanitize

        def denied_when_contaminated(scheduler,owner):
            if any('ghp_' in p.read_text() for p in (scheduler.data/owner).rglob('config')):
                return False
            return original_sanitize(scheduler,owner)

        with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler.Scheduler,'sanitize',denied_when_contaminated), redirect_stdout(io.StringIO()):
            first = backup_scheduler.main(['--clock',STAMP])
            second = backup_scheduler.main(['--clock',STAMP])
        self.assertEqual((first,second),(1,20))
        self.assertEqual(len(self.calls('restic')),1)  # Only the initial safe pre.
        self.assertEqual(len(self.calls('github-backup')),1)
        self.assertFalse((self.fixture/'unsanitized-post-snapshot').exists())
        self.assertFalse((self.fixture/'unsanitized-pre-update-snapshot').exists())
        self.assertEqual((self.base/'config/repository-state.tsv').read_bytes(),before)
        # Restoring cleanup availability lets a new process sanitize and retry.
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(len(self.calls('github-backup')),2)
        self.assertFalse((self.fixture/'unsanitized-pre-update-snapshot').exists())

    def test_finalizer_retries_snapshot_gate_if_normal_gate_cleanup_was_unavailable(self):
        # Disarming fallback when a gate refused (without a restic attempt)
        # would lose the required safe post-errors snapshot after recovery.
        self.seed([('alice','demo',10,600)])
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        original_sanitize = backup_scheduler.Scheduler.sanitize
        failures = 0

        def fail_twice(scheduler,owner):
            nonlocal failures
            if failures < 2 and any('ghp_' in p.read_text() for p in (scheduler.data/owner).rglob('config')):
                failures += 1
                return False
            return original_sanitize(scheduler,owner)

        with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler.Scheduler,'sanitize',fail_twice), redirect_stdout(io.StringIO()):
            result = backup_scheduler.main(['--clock',STAMP])
        self.assertEqual(result,1)
        self.assertEqual(sum('post-errors' in c for c in self.calls('restic')),1)
        self.assertFalse((self.fixture/'unsanitized-post-snapshot').exists())

    def test_startup_refresh_missing_and_stale_ratings_under_held_lock(self):
        for missing in (True,False):
            with self.subTest(missing=missing):
                path = self.base/'config/activity-ratings.tsv'
                if missing: path.unlink()
                else:
                    self.seed([('alice','demo',1,0)])
                    os.utime(path,(CLOCK.timestamp()-86401,CLOCK.timestamp()-86401))
                result = self.run_backup()
                self.assertEqual(result.returncode,0,result.stdout+result.stderr)
                self.assertEqual(path.stat().st_mode & 0o777,0o600)
                self.assertIn('rating',result.stdout.lower())

    def test_discovery_once_per_owner_and_persistent_tsvs_private(self):
        self.seed([('alice','demo',10,600)])
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        discovery = [c for c in self.calls('gh') if any('/repos?' in arg for arg in c)]
        self.assertEqual(len(discovery),2)
        self.assertTrue(any("affiliation=collaborator,organization_member" in arg for arg in discovery[1]))
        self.assertIn('pushed_at',discovery[0][-1])
        self.assertIn('updated_at',discovery[0][-1])
        for path in (self.base/'config').glob('*.tsv'):
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.assertFalse(list((self.base/'config').glob('.*.tsv.*')))

    def test_zero_exit_partial_metadata_failures_keep_entire_batch_due(self):
        # The installed CLI catches these failures and can still exit zero.
        warnings = [
            'Unable to retrieve discussions for alice/demo, skipping: denied',
            'Unable to retrieve discussion alice/demo#1, skipping: denied',
            'Unable to retrieve reviews for pull request alice/demo#1, skipping reviews: denied',
            'Unable to check alice/demo for new cross-references, issues referenced since the last backup may be missed: denied',
            'Unable to refresh cross-references for issue 1: stored issue data is unreadable',
            'Skipping download of asset https://example.invalid/file due to HTTPError: denied',
            'Skipping download of attachment https://example.invalid/file due to HTTPError: denied',
            'Skipping attachment https://example.invalid/file: Markdown API workaround failed',
            'Repository alice/demo is unavailable: denied',
        ]
        self.seed([('alice','demo',10,600)])
        before = (self.base/'config/repository-state.tsv').read_bytes()
        for warning in warnings:
            with self.subTest(warning=warning):
                self.seed([('alice','demo',10,600)])
                self.control['warning'] = warning
                result = self.run_backup()
                self.assertEqual(result.returncode,1,result.stdout+result.stderr)
                self.assertEqual((self.base/'config/repository-state.tsv').read_bytes(),before)
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))

    def test_successful_retry_warning_does_not_mark_batch_incomplete(self):
        self.seed([('alice','demo',10,600)])
        self.control['warning'] = 'HTTP 502 (Bad Gateway), retrying in 1.0s (attempt 1/6)'
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.state('repository-state.tsv')[0]['last_success_utc'],STAMP)

    def test_zero_exit_terminal_git_failures_keep_whole_owner_batch_and_full_refresh_due(self):
        # The installed logging_subprocess reports terminal clone/fetch/LFS
        # failures without raising; a zero CLI exit must not advance any state.
        messages = [
            'git returned 128:\n\t git fetch --all --force --tags',
            'git returned 2:\n\t git lfs fetch --all',
            'git returned 1:\n\t git clone --mirror https://github.com/alice/demo.git',
            'git returned -9:\n\t git fetch --all --force --tags',
            'Skipping demo (repository not accessible - may be empty, private, or credentials invalid)',
        ]
        self.control['repos']['alice'] = [['demo',1,STAMP,OLD],['second',1,OLD,STAMP]]
        marker = self.base/'config/last-full-success'
        for message in messages:
            with self.subTest(message=message.splitlines()[0]):
                self.seed([('alice','demo',10,600),('alice','second',10,600)])
                os.utime(marker,(CLOCK.timestamp()-604800,CLOCK.timestamp()-604800))
                before_marker = marker.stat().st_mtime_ns
                before = {name:(self.base/'config'/name).read_bytes()
                          for name in ('repository-state.tsv','repository-inventory.tsv')}
                post_before = sum('post-errors' in c for c in self.calls('restic'))
                self.control['warning'] = message
                result = self.run_backup()
                self.assertEqual(result.returncode,1,result.stdout+result.stderr)
                self.assertEqual({name:(self.base/'config'/name).read_bytes() for name in before},before)
                self.assertEqual(marker.stat().st_mtime_ns,before_marker)
                self.assertEqual(sum('post-errors' in c for c in self.calls('restic')),post_before+1)
        self.control.pop('warning')
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected().count(('alice','demo')),6)
        self.assertEqual(self.selected().count(('alice','second')),6)
        self.assertTrue(all(row['last_success_utc']==STAMP for row in self.state('repository-state.tsv')))
        self.assertEqual(marker.stat().st_mtime,int(CLOCK.timestamp()))

    def test_enabled_wiki_with_no_content_does_not_mark_owner_incomplete(self):
        self.seed([('alice','demo',10,600)])
        self.control['warning'] = 'Skipping demo wiki (wiki is enabled but has no content)'
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.state('repository-state.tsv')[0]['last_success_utc'],STAMP)
        self.assertEqual(sum('post-success' in c for c in self.calls('restic')),1)
        self.assertFalse(any('post-errors' in c for c in self.calls('restic')))

    def test_new_large_repository_estimate_blocks_growth_even_after_initial_backup(self):
        self.control['repos']['alice'].append(['huge',999999999999,OLD,OLD])
        result = self.run_backup()
        self.assertEqual(result.returncode,15,result.stdout+result.stderr)
        self.assertEqual(self.calls('github-backup'),[])
        self.assertEqual(self.calls('restic'),[])

    def test_full_refresh_discovery_failure_defers_all_owners(self):
        (self.base/'config/owners.conf').write_text('org\n')
        self.control['fail_discovery'] = 'org'
        result = self.run_backup('--full')
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertEqual(self.calls('github-backup'),[])
        self.assertEqual(self.calls('restic'),[])

    def test_full_refresh_quota_drop_never_marks_partial_run_full_success(self):
        (self.base/'config/owners.conf').write_text('org\n')
        self.control['repos']['org'] = [['later',1,OLD,OLD]]
        self.seed([('alice','demo',10,600),('org','later',1,0)])
        self.control['quotas'] = [1550,1500]
        marker = self.base/'config/last-full-success'
        before = marker.stat().st_mtime_ns
        result = self.run_backup('--full')
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.selected(),[('alice','demo')])
        self.assertEqual(marker.stat().st_mtime_ns,before)

    def test_dry_run_without_preexisting_lock_does_not_create_files(self):
        (self.base/'.backup.lock').unlink()
        before = self.tree()
        result = self.run_backup('--dry-run')
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.tree(),before)

    def test_state_write_failure_still_attempts_error_snapshot_after_data_changed(self):
        self.seed([('alice','demo',10,600)])
        self.control['fail_state_write'] = True
        result = self.run_backup()
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))

    def test_copied_rating_file_with_stale_calculation_time_is_recalculated(self):
        path = self.base/'config/activity-ratings.tsv'
        path.write_text(path.read_text().replace(STAMP,'2026-09-07T11:59:59Z'))
        os.utime(path,(CLOCK.timestamp(),CLOCK.timestamp()))
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn('Refreshing missing/stale',result.stdout)

    def test_ratings_exactly_24_hours_old_are_reused(self):
        path = self.base/'config/activity-ratings.tsv'
        path.write_text(path.read_text().replace(STAMP,'2026-09-07T12:00:00Z'))
        os.utime(path,(CLOCK.timestamp()-86400,CLOCK.timestamp()-86400))
        before = path.read_bytes()
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(path.read_bytes(),before)

    def test_backup_launch_failure_still_creates_error_snapshot(self):
        self.seed([('alice','demo',10,600)])
        self.control['remove_backup'] = True
        result = self.run_backup()
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))

    def test_runtime_success_commits_pass_start_and_is_due_on_next_timer_tick(self):
        # Exercise the production no---clock branch with a clock that advances
        # while the real child backup runs, including crossing a five-minute tick.
        for finished, next_tick in [('2026-09-08T12:00:05Z','2026-09-08T12:10:00Z'),
                                    ('2026-09-08T12:10:01Z','2026-09-08T12:20:00Z')]:
            with self.subTest(finished=finished):
                self.seed([('alice','demo',10,600)])
                self.control['finished_time'] = finished
                (self.fixture/'control.json').write_text(json.dumps(self.control))
                time_file = self.fixture/'current-time'
                time_file.write_text(STAMP)
                output = io.StringIO()
                with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler,'datetime') as clock, redirect_stdout(output):
                    clock.now.side_effect = lambda tz: datetime.fromisoformat(time_file.read_text().replace('Z','+00:00'))
                    result = backup_scheduler.main([])
                self.assertEqual(result,0,output.getvalue())
                self.assertEqual(self.state('repository-state.tsv')[0]['last_success_utc'],STAMP)
                before = len(self.calls('github-backup'))
                result = self.run_backup('--clock',next_tick)
                self.assertEqual(result.returncode,0,result.stdout+result.stderr)
                self.assertEqual(len(self.calls('github-backup')),before+1)

    def test_result_write_failure_after_update_still_attempts_error_snapshot(self):
        self.seed([('alice','demo',10,600)])
        self.control['fail_result_write'] = True
        result = self.run_backup()
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))

    def test_quota_launch_failure_after_update_still_attempts_error_snapshot(self):
        self.seed([('alice','demo',10,600)])
        self.control['remove_gh'] = True
        result = self.run_backup()
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))
        self.assertFalse((self.fixture/'post-snapshot-unlocked').exists())

    def test_failed_success_snapshot_attempts_error_snapshot_and_reports_failure(self):
        self.seed([('alice','demo',10,600)])
        self.control['fail_post'] = True
        result = self.run_backup()
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))

    def test_idle_pass_replaces_stale_result_without_snapshots(self):
        result_path = self.base/'config/last-result.env'
        result_path.write_text('RUN_ID=old\nSTATUS=errors\n')
        result = self.run_backup()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn('RUN_ID=20260908T120000Z\n',result_path.read_text())
        self.assertIn('STATUS=no-op\n',result_path.read_text())
        self.assertEqual(result_path.stat().st_mode & 0o777,0o600)
        self.assertEqual(self.calls('restic'),[])

    def test_wholly_deferred_pass_writes_current_result_without_snapshots(self):
        result_path = self.base/'config/last-result.env'
        result_path.write_text('RUN_ID=old\nSTATUS=success\n')
        self.control['quotas'] = [1500]
        result = self.run_backup('--full')
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn('RUN_ID=20260908T120000Z\n',result_path.read_text())
        self.assertIn('STATUS=deferred\n',result_path.read_text())
        self.assertIn('DEFERRED_REPOSITORIES=1\n',result_path.read_text())
        self.assertEqual(self.calls('restic'),[])

    def test_failed_child_output_and_error_logging_sanitizes_before_fallback_snapshot(self):
        self.seed([('alice','demo',10,600)])
        self.control['leak_token'] = True
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        original_log = backup_scheduler.Scheduler.log
        broken = False

        def failed_log(scheduler, message):
            nonlocal broken
            if 'failure token=' in message:
                broken = True
            if broken:
                raise OSError('fixture log destination unavailable')
            original_log(scheduler,message)

        with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler.Scheduler,'log',failed_log), redirect_stdout(io.StringIO()):
            try:
                result = backup_scheduler.main(['--clock',STAMP])
            except OSError:
                result = 1
        self.assertEqual(result,1)
        self.assertTrue(any('post-errors' in c for c in self.calls('restic')))
        self.assertFalse((self.fixture/'unsanitized-post-snapshot').exists())
        mirror = self.base/'data/alice/repositories/demo/repository'
        remote = subprocess.check_output(['git',f'--git-dir={mirror}','config','remote.origin.url'],text=True).strip()
        self.assertEqual(remote,'https://github.com/alice/demo.git')
        self.assertFalse((self.fixture/'post-snapshot-unlocked').exists())

    def test_summary_log_failure_after_error_snapshot_does_not_duplicate_snapshot(self):
        self.seed([('alice','demo',10,600)])
        self.control['fail_owner'] = 'alice'
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        original_log = backup_scheduler.Scheduler.log

        def failed_summary(scheduler,message):
            if message.startswith('Run summary:'):
                raise OSError('fixture summary log failure')
            original_log(scheduler,message)

        with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler.Scheduler,'log',failed_summary), redirect_stdout(io.StringIO()):
            result = backup_scheduler.main(['--clock',STAMP])
        self.assertEqual(result,1)
        self.assertEqual(sum('post-errors' in c for c in self.calls('restic')),1)

    def test_fallback_refuses_snapshot_when_credentials_cannot_be_sanitized(self):
        self.seed([('alice','demo',10,600)])
        self.control['leak_token'] = True
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        original_log = backup_scheduler.Scheduler.log

        def failed_log(scheduler,message):
            if 'failure token=' in message or message.startswith('ERROR'):
                raise OSError('fixture log unavailable')
            original_log(scheduler,message)

        with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler.Scheduler,'log',failed_log), mock.patch.object(backup_scheduler.Scheduler,'sanitize',side_effect=PermissionError('fixture Git config unavailable')), redirect_stdout(io.StringIO()):
            try:
                result = backup_scheduler.main(['--clock',STAMP])
            except OSError:
                result = 1
        self.assertEqual(result,1)
        self.assertEqual(sum('post-errors' in c for c in self.calls('restic')),0)
        self.assertFalse((self.fixture/'unsanitized-post-snapshot').exists())

    def test_finalization_failure_does_not_resanitize_already_safe_owner(self):
        self.seed([('alice','demo',10,600)])
        self.control['fail_result_write'] = True
        (self.fixture/'control.json').write_text(json.dumps(self.control))
        original_sanitize = backup_scheduler.Scheduler.sanitize
        cleaned = set()

        def sanitizer_unavailable_after_success(scheduler,owner):
            if owner in cleaned:
                raise FileNotFoundError('fixture Git became unavailable after successful cleanup')
            result = original_sanitize(scheduler,owner)
            if result:
                cleaned.add(owner)
            return result

        with mock.patch.dict(os.environ,self.env), mock.patch.object(backup_scheduler.Scheduler,'sanitize',sanitizer_unavailable_after_success), redirect_stdout(io.StringIO()):
            result = backup_scheduler.main(['--clock',STAMP])
        self.assertEqual(result,1)
        self.assertEqual(sum('post-errors' in c for c in self.calls('restic')),1)
        self.assertFalse((self.fixture/'unsanitized-post-snapshot').exists())
        self.assertFalse((self.fixture/'post-snapshot-unlocked').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
