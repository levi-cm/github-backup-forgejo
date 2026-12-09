"""Isolated watchdog recovery and maintained-launcher contracts."""
import csv
import fcntl
import importlib.util
import io
import json
import os
import pwd
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
# Pristine (unpatched) github-backup module the overlay tests load as a scratch
# copy. Deployments keep one in a rollback venv; otherwise use the installed one.
def _pristine_module():
 configured=os.environ.get('GITHUB_BACKUP_PRISTINE_MODULE')
 if configured:return Path(configured)
 rollback=ROOT/'repair-agent/rollback/venv/lib/python3.13/site-packages/github_backup/github_backup.py'
 if rollback.is_file():return rollback
 spec=importlib.util.find_spec('github_backup.github_backup') if importlib.util.find_spec('github_backup') else None
 return Path(spec.origin) if spec and spec.origin else None
PRISTINE=_pristine_module()
sys.path.insert(0,str(ROOT/'scripts'))
try:
 import backup_health as health
except ImportError:
 health=None
try:
 import github_backup_launcher as overlay
except ImportError:
 overlay=None

class FixtureSystem:
 def __init__(self,base):
  self.base=base;self.records={};self.fail=False;self.actions=[]
  for name in ['github-backup.timer','github-forgejo-sync.timer','github-backup-rating.timer']:
   self.records[name]={'LoadState':'loaded','ActiveState':'active','UnitFileState':'enabled','MainPID':'0','Result':'success'}
  for name in ['github-backup.service','github-forgejo-sync.service']:
   self.records[name]={'LoadState':'loaded','ActiveState':'inactive','UnitFileState':'static','MainPID':'0','Result':'success','ControlGroup':'','TimeoutStartUSec':'100800000000','TimeoutStopUSec':'10800000000'}
  self.records['github-forgejo-sync.service'].update(TimeoutStartUSec='28800000000',TimeoutStopUSec='600000000')
 def unit(self,name):return dict(self.records[name])
 def command(self,args):
  self.actions.append(args)
  if self.fail:return False
  name=Path(args[-1]).name
  if args[0]=='link':self.records[name]['LoadState']='loaded'
  elif args[0]=='enable':self.records[name].update(ActiveState='active',UnitFileState='enabled')
  elif args[0]=='start':
   # A recovered fixture job actually executes, completes and releases its lock.
   code="import json,sys,fcntl; from pathlib import Path; p=Path(sys.argv[1]); f=(p/'.backup.lock').open('a'); fcntl.flock(f,fcntl.LOCK_EX); (p/'config/completed-run.json').write_text(json.dumps({'finished_epoch':float(sys.argv[2]),'status':'no-op','exit_code':0})); f.close()"
   subprocess.run([sys.executable,'-c',code,str(self.base),str(self.now)],check=True,timeout=3)
   self.records[name]['Result']='success'
  return True

class HealthTests(unittest.TestCase):
 def setUp(self):
  self.assertIsNotNone(health,'watchdog behavior is not implemented')
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
  self.base=Path(self.temp.name);(self.base/'config').mkdir();(self.base/'.backup.lock').touch()
  self.now=1000000.;self.system=FixtureSystem(self.base);self.system.now=self.now
  self.completed(self.now)
  self.state('repository-state.tsv',[['alice','demo','2026-10-13T12:00:00Z']])
  self.state('forgejo-sync-state.tsv',[['alice','demo','2026-10-13T12:00:00Z']])
 def state(self,name,rows):
  field='last_success_utc' if name.startswith('repository') else 'source_success_utc'
  with (self.base/'config'/name).open('w') as f:
   w=csv.writer(f,delimiter='\t');w.writerow(['owner','repository',field]);w.writerows(rows)
 def completed(self,stamp,status='no-op',code=0,**extra):
  (self.base/'config/completed-run.json').write_text(json.dumps(dict(finished_epoch=stamp,status=status,exit_code=code,**extra)))
 def reap(self,process):
  if process.poll() is None:os.killpg(process.pid,signal.SIGKILL)
  process.wait(timeout=3)
 def check(self,**kw):
  self.system.now=self.now
  return health.check(self.base,self.system,self.now,boot_age=kw.pop('boot_age',100000),protector=kw.pop('protector',lambda:True),**kw)
 def test_healthy_noop_and_state_change_logging(self):
  with mock.patch('builtins.print') as log:
   a=self.check();self.now+=600;b=self.check()
  self.assertEqual(a['status'],'healthy');self.assertEqual(b['status'],'healthy')
  self.assertEqual(self.system.actions,[])
  self.assertEqual(log.call_count,1)
  self.assertEqual(json.loads((self.base/'config/health-status.json').read_text())['status'],'healthy')
 def test_disabled_and_stopped_timers_recover(self):
  self.system.records['github-backup.timer'].update(ActiveState='inactive',UnitFileState='disabled')
  self.system.records['github-forgejo-sync.timer']['ActiveState']='failed'
  self.check();self.now+=600;a=self.check()
  self.assertEqual(a['status'],'healthy')
  self.assertEqual(self.system.records['github-backup.timer']['UnitFileState'],'enabled')
  self.assertEqual(len(self.system.actions),2)
 def test_missing_known_timer_is_relinked_and_enabled(self):
  (self.base/'systemd').mkdir();(self.base/'systemd/github-backup.timer').write_text('[Timer]\nOnCalendar=*:0/10\n')
  self.system.records['github-backup.timer'].update(LoadState='not-found',ActiveState='inactive',UnitFileState='disabled')
  self.check();self.now+=600;result=self.check()
  self.assertEqual(result['status'],'healthy')
  self.assertEqual(self.system.records['github-backup.timer']['UnitFileState'],'enabled')

 def test_transient_failure_eventually_runs_without_resetting_lock(self):
  inode=(self.base/'.backup.lock').stat().st_ino
  self.completed(self.now-health.BACKUP_OVERDUE-600,'errors',1);self.system.records['github-backup.service']['Result']='exit-code'
  self.system.fail=True;self.check();self.now+=600;self.check()
  self.assertEqual(len(self.system.actions),1)
  self.now+=1800;self.system.fail=False;self.check();self.now+=600;a=self.check()
  self.assertEqual(a['status'],'healthy')
  self.assertEqual((self.base/'.backup.lock').stat().st_ino,inode)
  self.assertEqual(json.loads((self.base/'config/completed-run.json').read_text())['status'],'no-op')
 def test_recovery_budget_and_cooldown(self):
  self.system.fail=True;self.system.records['github-backup.timer']['ActiveState']='failed'
  for offset in [0,600,1800,3600,5400,7200]:
   self.now=1000000+offset;result=self.check()
  self.assertEqual(sum(a[-1]=='github-backup.timer' for a in self.system.actions),3)
  self.assertIn('recovery-exhausted:github-backup.timer',result['issues'])
 def test_initial_state_and_boot_grace(self):
  for p in (self.base/'config').iterdir():p.unlink()
  a=self.check(boot_age=100)
  self.assertEqual(a['status'],'grace');self.assertEqual(self.system.actions,[])
  self.now+=3600;a=self.check(boot_age=3600)
  self.assertIn('backup-overdue',a['issues'])
 def test_hourly_timer_gap_is_not_overdue(self):
  # The backup timer is hourly: the gap between two runs is not staleness.
  self.completed(self.now-4200)
  a=self.check()
  self.assertNotIn('backup-overdue',a['issues']);self.assertEqual(self.system.actions,[])
  self.now+=health.BACKUP_OVERDUE;a=self.check()
  self.assertIn('backup-overdue',a['issues'])
 def test_budget_paused_child_with_advancing_log_is_not_stalled(self):
  (self.base/'logs').mkdir(exist_ok=True)
  log=self.base/'logs/run-20261209T100000Z.log';log.write_text('x\n')
  self.assertFalse(health.run_log_quiet(self.base,log.stat().st_mtime+600))
  self.assertTrue(health.run_log_quiet(self.base,log.stat().st_mtime+health.RUN_LOG_QUIET+1))
  self.assertTrue(health.run_log_quiet(self.base/'missing',0))
 def test_long_running_backup_is_not_stale(self):
  self.completed(self.now-20000)
  self.system.records['github-backup.service'].update(ActiveState='activating',MainPID=str(os.getpid()),age=20000)
  a=self.check()
  self.assertNotIn('backup-overdue',a['issues']);self.assertEqual(self.system.actions,[])
 def test_busy_unknown_lock_never_signals_or_starts_job(self):
  self.completed(self.now-3600)
  with (self.base/'.backup.lock').open() as f:
   fcntl.flock(f,fcntl.LOCK_EX)
   a=self.check();self.now+=2400;a=self.check()
  self.assertTrue(a['lock_busy']);self.assertEqual(self.system.actions,[])
  self.assertIn('unowned-lock',a['issues'])
 def test_stale_forgejo_eventually_warns_then_clears(self):
  self.state('forgejo-sync-state.tsv',[['alice','demo','2026-10-12T12:00:00Z']])
  self.check();self.now+=2400;a=self.check()
  self.assertIn('forgejo-stale',a['issues'])
  self.state('forgejo-sync-state.tsv',[['alice','demo','2026-10-13T12:00:00Z']]);self.now+=600;a=self.check()
  self.assertNotIn('forgejo-stale',a['issues'])
 def test_root_monitor_files_remain_readable_to_backup_user(self):
  if subprocess.run(['sudo','-n','true'],capture_output=True).returncode:self.skipTest('needs passwordless sudo')
  # Reproduce the real service UID boundary using only this private fixture.
  code="import os, sys; from pathlib import Path; os.environ['GITHUB_BACKUP_USER']=sys.argv[4]; sys.path[:0]=[sys.argv[1],sys.argv[2]]; import backup_health as h; from test_hardening import FixtureSystem; h.BASE=Path(sys.argv[3]); s=FixtureSystem(h.BASE); s.now=1000000; h.System=lambda:s; h.protection_available=lambda base:True; sys.exit(h.main())"
  result=subprocess.run(['sudo','-n','/usr/bin/python3','-B','-c',code,str(ROOT/'scripts'),str(Path(__file__).resolve().parent),str(self.base),pwd.getpwuid(os.getuid()).pw_name],capture_output=True,timeout=10)
  self.assertEqual(result.returncode,0)
  with (self.base/'config/.health.lock').open('rb') as f:self.assertEqual(f.read(),b'')
  with (self.base/'config/health-status.json').open() as f:self.assertIn('status',json.load(f))

 def test_removed_systemd_ceiling_is_visible(self):
  self.system.records['github-backup.service']['TimeoutStartUSec']='infinity'
  result=self.check()
  self.assertIn('service-ceiling-missing:github-backup.service',result['issues'])

 def test_snapshot_cleanup_and_removed_protection_visible(self):
  self.completed(self.now,'errors',1,snapshot_ok=False,cleanup_ok=False)
  a=self.check(protector=lambda:False)
  self.assertIn('timeout-protection-unavailable',a['issues'])
  self.assertIn('snapshot-failed',a['issues']);self.assertIn('cleanup-failed',a['issues'])
 def test_watchdog_ceiling_signals_only_owned_coordinator(self):
  ready=self.base/'ready';clean=self.base/'ceiling-clean'
  code="import signal,time; from pathlib import Path; signal.signal(signal.SIGTERM,lambda *a:(Path(%r).write_text('cleaned'),exit(1))); Path(%r).touch(); time.sleep(60)" %(str(clean),str(ready))
  coordinator=subprocess.Popen([sys.executable,'-c',code],start_new_session=True)
  self.addCleanup(self.reap,coordinator)
  limit=time.monotonic()+3
  while not ready.exists() and time.monotonic()<limit:time.sleep(.02)
  self.system.records['github-backup.service'].update(MainPID=str(coordinator.pid),ControlGroup=health.process_info(coordinator.pid)['cgroup'].split(':',2)[-1],ActiveState='activating',age=90000)
  result=self.check()
  coordinator.wait(timeout=3)
  self.assertEqual(clean.read_text(),'cleaned')
  self.assertIn('coordinator-overdue:github-backup.service',result['issues'])
  self.assertEqual(len(result['actions']),1)

 def test_rechecked_pid_identity_prevents_wrong_process_signal(self):
  child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(10)'],start_new_session=True)
  self.addCleanup(self.reap,child)
  job=dict(MainPID=str(child.pid),ControlGroup=health.process_info(child.pid)['cgroup'].split(':',2)[-1],ActiveState='activating')
  self.system.records['github-backup.service']=job
  identity=health.process_info(child.pid);identity['start_ticks']+=1
  self.assertFalse(health.signal_owned(self.system,'github-backup.service',identity,signal.SIGTERM))
  self.assertIsNone(child.poll())
 def test_stalled_child_terminates_descendants_and_coordinator_cleans(self):
  pidfile=self.base/'child';clean=self.base/'clean'
  childcode="import os,subprocess,sys,time; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); Path(%r).write_text(str(os.getpid())+' '+str(p.pid)); time.sleep(60)" % str(pidfile)
  code="import subprocess,sys; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c',%r],start_new_session=True); p.wait(); Path(%r).write_text('post-errors; sanitized');" %(childcode,str(clean))
  coordinator=subprocess.Popen([sys.executable,'-c',code],start_new_session=True)
  self.addCleanup(self.reap,coordinator)
  deadline=time.monotonic()+3
  while not pidfile.exists() and time.monotonic()<deadline:time.sleep(.02)
  pid,descendant=map(int,pidfile.read_text().split());job=dict(MainPID=str(coordinator.pid),ControlGroup=health.process_info(coordinator.pid)['cgroup'].split(':',2)[-1],ActiveState='activating')
  self.system.records['github-backup.service']=job
  self.assertTrue(health.signal_owned(self.system,'github-backup.service',health.process_info(pid),signal.SIGTERM))
  coordinator.wait(timeout=3);self.assertEqual(clean.read_text(),'post-errors; sanitized')
  info=Path('/proc')/str(descendant)/'status'
  if info.exists():self.assertIn('State:\tZ',info.read_text())

class OverlayTests(unittest.TestCase):
 def setUp(self):self.assertIsNotNone(overlay,'maintained launcher is missing')
 def test_unknown_version_preserves_original_function(self):
  from types import SimpleNamespace
  original=lambda *a:None;gb=SimpleNamespace(make_request_with_retry=original)
  with self.assertRaisesRegex(RuntimeError,'unsupported'):
   overlay.install(gb,'99.0')
  self.assertIs(gb.make_request_with_retry,original)
 def test_reinstall_scratch_module_stalled_body_then_success(self):
  # Scratch copy of the actual pristine 0.65.1 module: no live reinstall/auth.
  original=PRISTINE
  if not (original and original.is_file()):self.skipTest('github-backup 0.65.1 module not available')
  spec=importlib.util.spec_from_file_location('github_backup.scratch_backup',original);gb=importlib.util.module_from_spec(spec);spec.loader.exec_module(gb)
  overlay.install(gb,'0.65.1',timeout=.05)
  import http.server,threading
  class Handler(http.server.BaseHTTPRequestHandler):
   requests=0
   def do_GET(self):
    Handler.requests+=1;self.send_response(200);self.send_header('Content-Length','2');self.end_headers()
    if Handler.requests==1:threading.Event().wait(.3)
    else:self.wfile.write(b'{}')
   def log_message(self,*a):pass
  server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler);threading.Thread(target=server.serve_forever,daemon=True).start()
  try:
   with mock.patch.object(gb.time,'sleep'):
    response=gb.make_request_with_retry(gb.Request(f'http://127.0.0.1:{server.server_port}/'),None,1)
   self.assertEqual(response.read(),b'{}');self.assertEqual(Handler.requests,2)
  finally:server.shutdown();server.server_close()
 def test_github_499_is_retried_like_a_server_error(self):
  original=PRISTINE
  if not (original and original.is_file()):self.skipTest('github-backup 0.65.1 module not available')
  spec=importlib.util.spec_from_file_location('github_backup.scratch_499',original);gb=importlib.util.module_from_spec(spec);spec.loader.exec_module(gb)
  overlay.install(gb,'0.65.1',timeout=5)
  import http.server,threading
  class Handler(http.server.BaseHTTPRequestHandler):
   requests=0
   def do_GET(self):
    Handler.requests+=1
    if Handler.requests==1:self.send_response(499);self.send_header('Content-Length','0');self.end_headers()
    else:self.send_response(200);self.send_header('Content-Length','2');self.end_headers();self.wfile.write(b'{}')
   def log_message(self,*a):pass
  server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler);threading.Thread(target=server.serve_forever,daemon=True).start()
  try:
   with mock.patch.object(gb.time,'sleep'):
    response=gb.make_request_with_retry(gb.Request(f'http://127.0.0.1:{server.server_port}/'),None,1)
   self.assertEqual(response.read(),b'{}');self.assertEqual(Handler.requests,2)
  finally:server.shutdown();server.server_close()
 def test_connection_errors_survive_two_minute_outage_without_raising_http_retries(self):
  original=PRISTINE
  if not (original and original.is_file()):self.skipTest('github-backup 0.65.1 module not available')
  spec=importlib.util.spec_from_file_location('github_backup.scratch_dns',original);gb=importlib.util.module_from_spec(spec);spec.loader.exec_module(gb)
  overlay.install(gb,'0.65.1',timeout=5)
  import socket
  from urllib.error import HTTPError,URLError
  class Response:
   def read(self):return b'{}'
   def close(self):pass
  dns=URLError(socket.gaierror(-3,'Temporary failure in name resolution'))
  clock=[0.0]
  def run(failures):
   sleeps=[];clock[0]=0.0
   def sleep(delay):sleeps.append(delay);clock[0]+=delay
   with mock.patch.object(gb,'urlopen',side_effect=failures) as opened,mock.patch.object(gb.time,'sleep',sleep),\
        mock.patch.object(gb.time,'monotonic',lambda:clock[0]):
    try:result=gb.make_request_with_retry(gb.Request('https://api.github.com/'),None,5)
    except Exception as error:result=error
   return result,opened.call_count,sleeps
  # Scheduler passes --retries 5; DNS failures alone now outlast ~2 minutes.
  result,calls,sleeps=run([dns]*7+[Response()])
  self.assertEqual(result.read(),b'{}');self.assertEqual(calls,8)
  self.assertGreaterEqual(sum(sleeps),120);self.assertLessEqual(sum(sleeps),overlay.CONNECTION_RETRY_SECONDS)
  # A persistent outage still ends after one bounded budget per request.
  result,calls,sleeps=run([dns]*50)
  self.assertIs(result,dns);self.assertEqual(calls,8);self.assertLessEqual(sum(sleeps),overlay.CONNECTION_RETRY_SECONDS)
  # HTTP status retries keep the --retries bound.
  busy=[HTTPError('https://api.github.com/',503,'busy',{},None) for _ in range(50)]
  result,calls,sleeps=run(busy)
  self.assertIs(result,busy[5]);self.assertEqual(calls,6)
  # Timeouts count toward the wall-clock budget: 60 s hangs stop after 4 attempts.
  def hang(*args,**kwargs):clock[0]+=60;raise socket.timeout('timed out')
  result,calls,sleeps=run(hang)
  self.assertIsInstance(result,socket.timeout);self.assertEqual(calls,4)
  self.assertLessEqual(clock[0],overlay.CONNECTION_RETRY_SECONDS+2*60)
  # Each kind keeps its own backoff: HTTP retries after a DNS outage start at ~1 s,
  # and a DNS outage after HTTP retries still gets the full connection budget.
  busy=[HTTPError('https://api.github.com/',503,'busy',{},None) for _ in range(6)]
  result,calls,sleeps=run([dns]*7+busy)
  self.assertIs(result,busy[5]);self.assertEqual(calls,13);self.assertLess(max(sleeps[7:]),18)
  busy=[HTTPError('https://api.github.com/',503,'busy',{},None) for _ in range(5)]
  result,calls,sleeps=run(busy+[dns]*50)
  self.assertIs(result,dns);self.assertEqual(calls,13);self.assertGreaterEqual(sum(sleeps[5:]),120)
