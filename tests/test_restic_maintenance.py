"""Weekly restic check/compaction script and its health reporting."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'restic-maintenance.sh'
sys.path.insert(0, str(ROOT / 'scripts'))
import backup_health as health  # noqa: E402

CLEAN_PLAN = '''loading indexes...
to repack:       1053201 blobs / 1.097 GiB
this removes:          0 blobs / 0 B
to delete:             0 blobs / 0 B
total prune:           0 blobs / 0 B
remaining:       1105412 blobs / 3.766 GiB
'''

# Fake restic: logs its arguments, prints $FAKE_PLAN for prune --dry-run and
# fails the subcommand named in $FAKE_FAIL. A real prune rewrites the index
# and, when $FAKE_DROP_SNAPSHOT is set, (wrongly) deletes a snapshot file.
FAKE = r'''#!/bin/bash
echo "$*" >> "$FAKE_LOG"
repo=$2
for arg; do case $arg in check|prune|forget) cmd=$arg;; esac; done
[[ " $* " == *" --dry-run "* ]] && cmd=$cmd-dry
[[ $cmd == "$FAKE_FAIL" ]] && exit 1
case $cmd in
  prune-dry) printf '%s' "$FAKE_PLAN";;
  prune) rm -f "$repo"/index/*; touch "$repo/index/merged"
         [[ -n ${FAKE_DROP_SNAPSHOT:-} ]] && rm -f "$repo/snapshots/s1";;
esac
exit 0
'''


class MaintenanceScriptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / 'base'
        for sub in ('config', 'snapshots/index', 'snapshots/snapshots'):
            (self.base / sub).mkdir(parents=True)
        for i in range(3):
            (self.base / 'snapshots/index' / f'i{i}').touch()
            (self.base / 'snapshots/snapshots' / f's{i}').touch()
        self.fake = Path(self.temp.name) / 'restic'
        self.fake.write_text(FAKE)
        self.fake.chmod(0o700)
        self.log = Path(self.temp.name) / 'calls.log'
        self.log.touch()

    def run_script(self, **env):
        values = dict(os.environ, GITHUB_BACKUP_BASE=str(self.base), RESTIC_BIN=str(self.fake),
                      FAKE_LOG=str(self.log), FAKE_PLAN=CLEAN_PLAN, FAKE_FAIL='',
                      COMPACT_MIN_INDEX_FILES='2', LOCK_WAIT='1', TMPDIR=self.temp.name)
        values.update(env)
        return subprocess.run(['bash', str(SCRIPT)], env=values, capture_output=True, text=True, timeout=30)

    def calls(self):
        return self.log.read_text().splitlines()

    def status(self):
        return json.loads((self.base / 'config/restic-maintenance.json').read_text())

    def test_check_then_guarded_compaction(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 4)
        self.assertIn('check --read-data-subset=', calls[0])
        self.assertTrue(calls[1].endswith('prune --dry-run'))
        self.assertTrue(calls[2].endswith('prune'))
        self.assertTrue(calls[3].endswith('check'))
        self.assertTrue(all('--insecure-no-password' in c for c in calls))
        status = self.status()
        self.assertEqual((status['ok'], status['step'], status['index_files'], status['snapshot_files']),
                         (True, 'compacted', 1, 3))

    def test_small_index_is_only_checked(self):
        result = self.run_script(COMPACT_MIN_INDEX_FILES='500')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual((self.status()['ok'], self.status()['step']), (True, 'check'))

    def test_failed_check_never_prunes(self):
        result = self.run_script(FAKE_FAIL='check')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual((self.status()['ok'], self.status()['step']), (False, 'check'))

    def test_unexpected_plan_is_refused(self):
        for plan in (CLEAN_PLAN.replace('to delete:             0 blobs / 0 B\n', ''),
                     CLEAN_PLAN.replace('this removes:          0 blobs / 0 B\n', ''),
                     'unexpected output\n'):
            with self.subTest(plan=plan[-60:]):
                self.log.write_text('')
                result = self.run_script(FAKE_PLAN=plan)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(any(c.endswith(' prune') for c in self.calls()), self.calls())
                self.assertEqual((self.status()['ok'], self.status()['step']), (False, 'prune-guard'))
                self.assertEqual(len(list((self.base / 'snapshots/index').iterdir())), 3)

    def test_unreferenced_packs_are_deleted_and_logged(self):
        # restic 0.18 output after a backup was killed mid-upload (scratch repo),
        # and a partly used pack whose unused blobs are dropped while repacking.
        for removes, amount in (('0 blobs / 0 B', '0 blobs / 186.888 MiB'),
                                ('0 blobs / 0 B', '7 blobs / 25.726 KiB'),
                                ('5 blobs / 1.000 KiB', '0 blobs / 0 B')):
            with self.subTest(removes=removes, amount=amount):
                self.log.write_text('')
                for i in range(3):
                    (self.base / 'snapshots/index' / f'i{i}').touch()
                plan = (CLEAN_PLAN.replace('to delete:             0 blobs / 0 B', 'to delete:             ' + amount)
                        .replace('this removes:          0 blobs / 0 B', 'this removes:          ' + removes))
                result = self.run_script(FAKE_PLAN=plan)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f'Prune drops unreferenced data: repack removes {removes}; deletes {amount}\n',
                              result.stdout)
                calls = self.calls()
                self.assertEqual(len(calls), 4)
                self.assertTrue(calls[2].endswith('prune') and calls[3].endswith('check'), calls)
                self.assertEqual((self.status()['ok'], self.status()['step']), (True, 'compacted'))

    def test_changed_snapshot_files_fail(self):
        result = self.run_script(FAKE_DROP_SNAPSHOT='1')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.status()['step'], 'snapshot-files-changed')

    def test_never_forgets(self):
        self.run_script()
        self.assertFalse(any('forget' in c for c in self.calls()))
        self.assertNotIn('forget', SCRIPT.read_text().replace('never runs "forget"', ''))

    def test_busy_lock_fails_without_running_restic(self):
        with open(self.base / '.backup.lock', 'a') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls(), [])
        self.assertEqual((self.status()['ok'], self.status()['step']), (False, 'lock'))


class MaintenanceHealthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        (self.base / 'config').mkdir()

    def issues(self, record, now=2000000.0):
        if record is not None:
            (self.base / 'config/restic-maintenance.json').write_text(json.dumps(record))
        return health.maintenance_issues(self.base, now)

    def test_reporting(self):
        now = 2000000.0
        self.assertEqual(self.issues(None), [])
        self.assertEqual(self.issues({'ok': True, 'finished_epoch': now - 86400}), [])
        self.assertEqual(self.issues({'ok': False, 'finished_epoch': now - 60}), ['restic-maintenance-failed'])
        self.assertEqual(self.issues({'ok': True, 'finished_epoch': now - 16 * 86400}), ['restic-maintenance-overdue'])
        self.assertEqual(self.issues({'ok': True, 'finished_epoch': 'bad'}), ['restic-maintenance-overdue'])

    def test_corrupt_unreadable_or_vanished_status_is_reported(self):
        path = self.base / 'config/restic-maintenance.json'
        self.assertEqual(health.maintenance_issues(self.base, 2000000.0, seen=True), ['restic-maintenance-missing'])
        for text in ('{"ok": tru', '[]', '{}', ''):
            with self.subTest(text=text):
                path.write_text(text)
                self.assertEqual(health.maintenance_issues(self.base, 2000000.0), ['restic-maintenance-unreadable'])
        path.unlink()
        path.mkdir()  # exists, but reading it raises OSError
        self.assertEqual(health.maintenance_issues(self.base, 2000000.0), ['restic-maintenance-unreadable'])

    def health_fixture(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import test_hardening
        fixture = test_hardening.HealthTests('test_healthy_noop_and_state_change_logging')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_check_surfaces_failure(self):
        fixture = self.health_fixture()
        (fixture.base / 'config/restic-maintenance.json').write_text(json.dumps({'ok': False, 'finished_epoch': fixture.now}))
        with mock.patch('builtins.print'):
            result = fixture.check()
        self.assertEqual(result['status'], 'warning')
        self.assertIn('restic-maintenance-failed', result['issues'])

    def test_check_reports_status_file_missing_after_first_run(self):
        fixture = self.health_fixture()
        path = fixture.base / 'config/restic-maintenance.json'
        with mock.patch('builtins.print'):
            self.assertFalse(fixture.check()['maintenance_seen'])  # never ran: not an issue
            path.write_text(json.dumps({'ok': True, 'finished_epoch': fixture.now}))
            first = fixture.check()
            path.unlink()
            second = fixture.check()
        self.assertTrue(first['maintenance_seen'])
        self.assertNotIn('restic-maintenance-missing', first['issues'])
        self.assertIn('restic-maintenance-missing', second['issues'])
        self.assertTrue(second['maintenance_seen'])


if __name__ == '__main__':
    unittest.main()
