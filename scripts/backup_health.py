#!/usr/bin/env python3
"""Local, nonsecret health and bounded recovery for CT104's backup jobs."""
import csv
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import signal
import subprocess
import sys
import tempfile
import time

BASE = Path(os.environ.get('GITHUB_BACKUP_BASE', '/opt/github-backup-forgejo'))
TIMERS = ('github-backup.timer','github-forgejo-sync.timer','github-backup-rating.timer')
BACKUP = 'github-backup.service'
SYNC = 'github-forgejo-sync.service'
GRACE = 1800
# The backup timer is hourly: tolerate one missed tick before calling it overdue.
BACKUP_OVERDUE = 2*3600+GRACE
# A github-backup child paused for the hourly API budget logs once per window;
# an old child counts as stalled only when the run log has also gone quiet.
RUN_LOG_QUIET = 2*3600
COOLDOWN = 1800
WINDOW = 21600
MAX_RECOVERIES = 3
BACKUP_CEILING = 86400
SYNC_CEILING = 21600
MAINTENANCE_MAX_AGE = 15*86400  # weekly restic check, one missed week tolerated
PROPERTIES = ('LoadState','ActiveState','SubState','UnitFileState','MainPID','Result','ControlGroup','TimeoutStartUSec','TimeoutStopUSec','KillMode')

def atomic_json(path, values):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w',dir=path.parent,prefix='.health-',delete=False) as f:
            temporary=Path(f.name);os.fchmod(f.fileno(),0o600)
            if os.geteuid()==0:
                user=pwd.getpwnam(os.environ.get('GITHUB_BACKUP_USER', 'backup'));os.fchown(f.fileno(),user.pw_uid,user.pw_gid)
            json.dump(values,f,sort_keys=True);f.write('\n');f.flush();os.fsync(f.fileno())
        os.replace(temporary,path)
    finally:
        if temporary is not None and temporary.exists():temporary.unlink()

def read_json(path):
    try:
        data=json.loads(path.read_text())
        return data if isinstance(data,dict) else {}
    except (OSError,ValueError):return {}

def process_info(pid):
    """Read PID identity/ownership only. Never inspect cmdline or environments."""
    try:
        path=Path('/proc')/str(int(pid))
        stat=(path/'stat').read_text()
        fields=stat.rsplit(')',1)[1].split()
        name=stat.split('(',1)[1].rsplit(')',1)[0]
        ticks=int(fields[19]);uptime=float(Path('/proc/uptime').read_text().split()[0])
        return {'pid':int(pid),'name':name,'ppid':int(fields[1]),'pgid':int(fields[2]),
                'start_ticks':ticks,'age':uptime-ticks/os.sysconf('SC_CLK_TCK'),
                'cgroup':(path/'cgroup').read_text().strip(),'uid':path.stat().st_uid}
    except (OSError,ValueError,IndexError):return None

def signal_owned(system, unit, identity, sig):
    """Re-check unit, identity, ancestry and cgroup immediately before signaling."""
    if unit not in (BACKUP,SYNC) or not identity:return False
    job=system.unit(unit)
    main=process_info(job.get('MainPID',0));candidate=process_info(identity['pid'])
    if (job.get('ActiveState') not in ('activating','active','deactivating') or not main or not candidate
            or candidate['start_ticks']!=identity['start_ticks']
            or candidate['uid']!=main['uid'] or candidate['cgroup']!=main['cgroup']
            or candidate['pid']!=main['pid'] and candidate['ppid']!=main['pid']):
        return False
    # Production cgroup must correspond to the unit systemd just returned.
    group=job.get('ControlGroup','')
    if not group or not any(line.split(':',2)[-1]==group for line in main['cgroup'].splitlines()):return False
    try:
        if candidate['pgid']==candidate['pid']:
            os.killpg(candidate['pid'],sig)
        elif candidate['pid']!=main['pid']:
            os.kill(candidate['pid'],sig)
        else:
            return False
    except ProcessLookupError:return False
    return True

class System:
    def unit(self,name):
        command=['/usr/bin/systemctl','show',name,*['-p'+p for p in PROPERTIES]]
        result=subprocess.run(command,text=True,capture_output=True,timeout=15)
        if result.returncode:return {'LoadState':'unknown','ActiveState':'unknown','MainPID':'0'}
        return dict(line.split('=',1) for line in result.stdout.splitlines() if '=' in line)
    def command(self,args):
        try:
            result=subprocess.run(['/usr/bin/systemctl',*args],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=15)
            return result.returncode==0
        except subprocess.TimeoutExpired:return False

def busy_lock(base):
    descriptors=[]
    try:
        descriptors.append(os.open(base,os.O_RDONLY|os.O_DIRECTORY))
        if (base/'.backup.lock').exists():descriptors.append(os.open(base/'.backup.lock',os.O_RDONLY))
        for fd in descriptors:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        return False
    except BlockingIOError:return True
    finally:
        for fd in descriptors:os.close(fd)

def states(path,field):
    if not path.exists():return None
    with path.open() as f:
        rows=list(csv.DictReader(f,delimiter='\t'))
    result={}
    for row in rows:
        key=row['owner'],row['repository'];value=row[field]
        if not all(key) or key in result or not value:raise ValueError('invalid state')
        result[key]=value
    return result

def protection_available(base):
    try:
        return subprocess.run([str(base/'venv/bin/python'),'-B',str(base/'scripts/github_backup_launcher.py'),'--check'],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=20).returncode==0
    except (OSError,subprocess.TimeoutExpired):return False

def duration(value):
    if not value or value == 'infinity':return None
    if str(value).isdigit():return int(value)/1000000
    units={'d':86400,'h':3600,'min':60,'s':1,'ms':.001,'us':.000001}
    pattern=r'(\d+(?:\.\d+)?)\s*(min|ms|us|d|h|s)'
    matches=re.findall(pattern,str(value))
    if not matches or re.sub(pattern,'',str(value)).strip():return None
    return sum(float(number)*units[unit] for number,unit in matches)

def maintenance_issues(base,now,seen=False):
    """Weekly restic check/compaction result; absent only until its first run."""
    path=base/'config/restic-maintenance.json'
    if not path.exists():return ['restic-maintenance-missing'] if seen else []
    record=read_json(path)
    if not record:return ['restic-maintenance-unreadable']
    if record.get('ok') is not True:return ['restic-maintenance-failed']
    finished=record.get('finished_epoch')
    if not isinstance(finished,(int,float)) or now-finished>MAINTENANCE_MAX_AGE:return ['restic-maintenance-overdue']
    return []

def run_log_quiet(base,now):
    try:
        newest=max((base/'logs').glob('run-*.log'),key=lambda p:p.name,default=None)
        return newest is None or now-newest.stat().st_mtime>RUN_LOG_QUIET
    except OSError:
        return True

def check(base,system,now=None,boot_age=None,protector=None):
    now=time.time() if now is None else now
    boot_age=float(Path('/proc/uptime').read_text().split()[0]) if boot_age is None else boot_age
    path=base/'config/health-status.json';prior=read_json(path)
    first_seen=prior.get('first_seen',now)
    in_grace=boot_age<GRACE or now-first_seen<GRACE and not read_json(base/'config/completed-run.json')
    issues=[];actions=[];history=prior.get('recoveries',{})
    jobs={name:system.unit(name) for name in (BACKUP,SYNC)}
    lock=busy_lock(base)
    for name, job in jobs.items():
        start=duration(job.get('TimeoutStartUSec'));stop=duration(job.get('TimeoutStopUSec'))
        low, high, grace=(86400,100800,10800) if name==BACKUP else (21600,28800,600)
        if start is None or stop is None:
            issues.append('service-ceiling-missing:'+name)
        elif not low<=start<=high or not 0<stop<=grace:
            issues.append('service-ceiling-unsafe:'+name)
    def active(job):return job.get('ActiveState') in ('activating','active','deactivating') and int(job.get('MainPID',0))>0
    def age(job):
        info=process_info(job.get('MainPID',0))
        return job.get('age',info['age'] if info else 0)
    def recover(target,operation):
        records=[entry for entry in history.get(target,[]) if 0<=now-entry['at']<WINDOW]
        history[target]=records
        if records and now-records[-1]['at']<COOLDOWN:return
        if len(records)>=MAX_RECOVERIES:
            issues.append('recovery-exhausted:'+target);return
        ok=operation()
        records.append({'at':now,'accepted':bool(ok)})
        actions.append({'target':target,'accepted':bool(ok),'count_in_window':len(records)})
        if not ok:issues.append('recovery-failed:'+target)
    for name in TIMERS:
        unit=system.unit(name)
        missing=unit.get('LoadState')!='loaded'
        unhealthy=missing or unit.get('UnitFileState')!='enabled' or unit.get('ActiveState')!='active'
        if unhealthy:
            issues.append(('timer-missing:' if missing else 'timer-disabled-or-stopped:')+name)
            if not in_grace:
                def enable(name=name):
                    fresh=system.unit(name)
                    if fresh.get('LoadState')=='not-found':
                        definition=base/'systemd'/name
                        if not definition.is_file() or not system.command(['link',str(definition)]):return False
                    elif fresh.get('LoadState')!='loaded':
                        return False  # Do not replace masks/unknown user unit files.
                    return system.command(['enable','--now',name])
                recover(name,enable)
    protected=(protector or (lambda:protection_available(base)))()
    if not protected:issues.append('timeout-protection-unavailable')
    completed=read_json(base/'config/completed-run.json')
    finished=completed.get('finished_epoch',0)
    # Nonsecret status records require finite numeric timestamps.
    if not isinstance(finished,(int,float)) or finished>now+300 or finished<0:
        finished=0;issues.append('completed-marker-invalid')
    backup_active=active(jobs[BACKUP]);sync_active=active(jobs[SYNC])
    if not backup_active and not in_grace:
        if now-finished>BACKUP_OVERDUE:issues.append('backup-overdue')
        if completed.get('exit_code',0) not in (0,75) or jobs[BACKUP].get('Result') not in ('success',None):issues.append('backup-failed')
    if completed.get('snapshot_ok') is False or (base/'config/snapshot-retry-required').exists():issues.append('snapshot-failed')
    if completed.get('cleanup_ok') is False:issues.append('cleanup-failed')
    issues.extend(maintenance_issues(base,now,prior.get('maintenance_seen') is True))
    maintenance_seen=prior.get('maintenance_seen') is True or (base/'config/restic-maintenance.json').exists()
    lock_since=prior.get('unowned_lock_since') if lock and not (backup_active or sync_active) else None
    if lock and not (backup_active or sync_active):
        lock_since=now if lock_since is None else lock_since
        if now-lock_since>=GRACE:issues.append('unowned-lock')
    # Recover only owned job processes. A held CLI/unknown lock is never killed.
    for name,job in jobs.items():
        if not active(job):continue
        runtime=age(job);ceiling=BACKUP_CEILING if name==BACKUP else SYNC_CEILING
        info=process_info(job.get('MainPID',0))
        if not info:issues.append('job-identity-unavailable:'+name);continue
        # The coordinator already enforces command limits; this independently
        # catches their removal. Identify only direct children via proc metadata.
        children=[]
        try:
            child_ids=(Path('/proc')/str(info['pid'])/'task'/str(info['pid'])/'children').read_text().split()
            children=[c for c in (process_info(pid) for pid in child_ids) if c]
        except OSError:pass
        def child_limit(child):
            if name==SYNC:return SYNC_CEILING
            if child['name']=='restic':return 7200+300
            if child['name'] in ('gh','git','git-lfs'):return 300+300
            return 21600+300
        quiet=name!=BACKUP or run_log_quiet(base,now)
        overdue=[c for c in children if c['age']>child_limit(c) and (quiet or c['name'] in ('restic','gh','git','git-lfs'))]
        if overdue:
            child=max(overdue,key=lambda c:c['age']);issues.append('child-overdue:'+name)
            target=name+':child'
            records=history.get(target,[])
            sig=signal.SIGKILL if records and records[-1].get('pid')==child['pid'] and records[-1].get('start_ticks')==child['start_ticks'] else signal.SIGTERM
            before=len(actions)
            recover(target,lambda:signal_owned(system,name,child,sig))
            if len(actions)>before:history[target][-1].update(pid=child['pid'],start_ticks=child['start_ticks'])
        if runtime>ceiling:
            issues.append('coordinator-overdue:'+name)
            # Main TERM invokes backup's graceful sanitization/error finalizer.
            # systemd is the independent hard bound if graceful recovery stalls.
            recover(name+':ceiling',lambda:signal_owned(system,name,info,signal.SIGTERM))
    stale_since=None;stale_count=0
    try:
        source=states(base/'config/repository-state.tsv','last_success_utc')
        synced=states(base/'config/forgejo-sync-state.tsv','source_success_utc')
        if source is None or synced is None:
            if not in_grace:issues.append('forgejo-state-missing')
        else:
            stale_count=sum((synced.get(key)!=stamp) for key,stamp in source.items())
            if stale_count and not backup_active:
                stale_since=prior.get('forgejo_stale_since')
                stale_since=now if stale_since is None else stale_since
                if now-stale_since>=GRACE and not sync_active:issues.append('forgejo-stale')
    except (OSError,ValueError,KeyError,csv.Error):issues.append('forgejo-state-invalid')
    if jobs[SYNC].get('Result') not in ('success',None) and not sync_active and not in_grace:issues.append('forgejo-failed')
    # Timer ticks handle genuine transient failures. Watchdog starts a job only
    # when freshness is overdue and it is idle, not on every failed tick.
    for name,problem in [(BACKUP,'backup-overdue'),(SYNC,'forgejo-stale')]:
        if problem in issues and not lock and not in_grace and (name!=BACKUP or protected):
            def start(name=name):
                fresh=system.unit(name)
                if active(fresh) or busy_lock(base):return False
                return system.command(['start','--no-block',name])
            recover(name,start)
    status='warning' if issues else ('grace' if in_grace else 'healthy')
    values={'schema':1,'checked_epoch':now,'first_seen':first_seen,'status':status,
            'issues':sorted(set(issues)),'lock_busy':lock,'backup_active':backup_active,
            'sync_active':sync_active,'completed_epoch':finished,'completed_status':completed.get('status'),
            'forgejo_stale_count':stale_count,'forgejo_stale_since':stale_since,
            'unowned_lock_since':lock_since,'recoveries':history,'actions':actions,
            'timeout_protection':protected,'maintenance_seen':maintenance_seen}
    fingerprint=hashlib.sha256(json.dumps([status,values['issues']],sort_keys=True).encode()).hexdigest()
    values['fingerprint']=fingerprint
    if fingerprint!=prior.get('fingerprint'):
        print(('WARNING' if issues else 'INFO')+' backup health '+status+': '+(', '.join(values['issues']) or 'completed runs and Forgejo state healthy'),flush=True)
    for action in actions:
        print(('WARNING' if action['accepted'] else 'ERROR')+' bounded recovery '+action['target']+
              ' accepted='+str(action['accepted'])+' count='+str(action['count_in_window']),flush=True)
    atomic_json(path,values)
    return values

def main():
    os.umask(0o077)
    # Independent monitor lock; never seize or replace the backup lock.
    with (BASE/'config/.health.lock').open('a') as f:
        if os.geteuid()==0:
            user=pwd.getpwnam(os.environ.get('GITHUB_BACKUP_USER', 'backup'));os.fchown(f.fileno(),user.pw_uid,user.pw_gid)
        try:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return 0
        try:check(BASE,System())
        except Exception:
            print('ERROR backup health inspection/status write failed (nonsecret)',file=sys.stderr)
            return 1
    return 0

if __name__=='__main__':sys.exit(main())
