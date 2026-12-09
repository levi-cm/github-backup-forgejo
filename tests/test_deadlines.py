import argparse
import http.server
import socket
import sys
import threading
import tempfile
import os
import time
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import backup_scheduler as scheduler

class Deadlines(unittest.TestCase):
    def instance(self):
        return scheduler.Scheduler(argparse.Namespace(base=Path('/tmp'),clock=None,dry_run=True,full=False))
    def test_doubled(self):
        self.assertEqual(scheduler.INTERVALS,{10:600,9:1200,8:1800,7:2400,6:3600,5:7200,4:14400,3:21600,2:28800,1:43200})
    def test_budget_pause_extends_backup_deadline(self):
        # Production path: the default github-backup is rewritten to the launcher.
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base/'venv/bin').mkdir(parents=True); (base/'scripts').mkdir()
            (base/'venv/bin/python').symlink_to(sys.executable)
            (base/'scripts/github_backup_launcher.py').write_text(
                "import time; print('x: API budget reached: 1 REST requests remain at floor 1; pausing 2s until reset', flush=True); time.sleep(1); print('done')\n")
            with mock.patch.dict(os.environ):
                os.environ.pop('GITHUB_BACKUP_BIN', None)
                s = scheduler.Scheduler(argparse.Namespace(base=base,clock=None,dry_run=True,full=False))
            self.assertEqual(s.backup, str(base/'venv/bin/github-backup'))
            status,_ = s.command([s.backup,'owner'],visible=True,timeout=.5)
            self.assertEqual(status,0)
            # Other commands printing the same line keep their deadline.
            status,_ = s.command([sys.executable,'-B',str(base/'scripts/github_backup_launcher.py')],visible=True,timeout=.5)
            self.assertEqual(status,124)
    def test_stalled_pipe_grandchild(self):
        with tempfile.TemporaryDirectory() as directory:
            pidfile=Path(directory)/'pid'
            child="import os,signal,time; from pathlib import Path; signal.signal(signal.SIGTERM,signal.SIG_IGN); Path(%r).write_text(str(os.getpid())); time.sleep(60)" % str(pidfile)
            code="import subprocess,sys; subprocess.Popen([sys.executable,'-c',%r]); print('ready',flush=True)" % child
            for visible in (True,False):
                pidfile.unlink(missing_ok=True)
                s=self.instance(); start=time.monotonic()
                status,_=s.command([sys.executable,'-c',code],visible=visible,timeout=.4)
                self.assertEqual(status,124); self.assertLess(time.monotonic()-start,4)
                pid=int(pidfile.read_text())
                statusfile=Path('/proc')/str(pid)/'status'
                if statusfile.exists():
                    self.assertIn('State:\tZ',statusfile.read_text())

    def test_rating_git_deadline_and_success(self):
        import activity_ratings
        self.assertEqual(activity_ratings.git_output([sys.executable,'-c',"print('ok')"],timeout=2),'ok\n')
        code="import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])"
        start=time.monotonic()
        with self.assertRaisesRegex(RuntimeError,'finite deadline'):
            activity_ratings.git_output([sys.executable,'-c',code],timeout=.2)
        self.assertLess(time.monotonic()-start,4)

    def test_closed_pipes_wait_for_exit_instead_of_idle_select(self):
        # The child closes both pipes but is still running: the loop must wait
        # on the process, not sleep in select() with nothing registered.
        empty=[]
        class Recording(scheduler.selectors.DefaultSelector):
            def select(self,timeout=None):
                if not self.get_map(): empty.append(timeout)
                return super().select(timeout)
        s=self.instance()
        with mock.patch.object(scheduler.selectors,'DefaultSelector',Recording):
            for visible in (True,False):
                status,_=s.command(['/bin/sh','-c','exec >&- 2>&-; sleep .3; exit 3'],visible=visible,timeout=5)
                self.assertEqual(status,3)
                status,_=s.command(['/bin/sh','-c','exec >&- 2>&-; sleep 30'],visible=visible,timeout=.5)
                self.assertEqual(status,124)
        self.assertEqual(empty,[])
    def test_success_and_incomplete(self):
        s=self.instance()
        self.assertEqual(s.command([sys.executable,'-c',"print('ok')"],visible=True,timeout=2),(0,''))
        self.assertEqual(s.command([sys.executable,'-c',"print('ok')"],visible=True,capture=True,timeout=2),(0,'ok\n'))
        errors=bytearray()
        code="import sys; print('out'); sys.stderr.write('gh: Not Found (HTTP 404)')"
        self.assertEqual(s.command([sys.executable,'-c',code],stderr=errors,timeout=2),(0,'out\n'))
        self.assertEqual(bytes(errors),b'gh: Not Found (HTTP 404)')
        self.assertEqual(s.command([sys.executable,'-c',"print('Unable to retrieve discussion')"],visible=True,detect_incomplete=True,timeout=2)[0],1)
    def test_http_connection_timeout_and_success(self):
        from github_backup import github_backup as gb
        import io
        response=mock.Mock()
        response.read=io.BytesIO(b'{"ok":true}').read
        with mock.patch.object(gb,'urlopen',return_value=response) as opener:
            result=gb.make_request_with_retry(gb.Request('https://example.test/'),None,0)
            self.assertEqual(result.read(),b'{"ok":true}')
            self.assertEqual(opener.call_args.kwargs['timeout'],60)
        with mock.patch.object(gb,'urlopen',side_effect=TimeoutError),mock.patch.object(gb.time,'sleep'),mock.patch.object(gb.logger,'warning') as warning:
            with self.assertRaises(TimeoutError):
                gb.make_request_with_retry(gb.Request('https://example.test/'),None,1)
            self.assertEqual(warning.call_count,1)

    def test_http_stalled_read_and_retry(self):
        from github_backup import github_backup as gb
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.send_header('Content-Length','100'); self.end_headers(); self.wfile.flush(); threading.Event().wait(.5)
            def log_message(self,*args): pass
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with mock.patch.object(gb,'HTTP_TIMEOUT',.05),mock.patch.object(gb.time,'sleep'),mock.patch.object(gb.logger,'warning') as warning:
                with self.assertRaises((TimeoutError,socket.timeout)):
                    gb.make_request_with_retry(gb.Request(f'http://127.0.0.1:{server.server_port}/'),None,1)
                self.assertEqual(warning.call_count,1)
        finally: server.shutdown();server.server_close()
