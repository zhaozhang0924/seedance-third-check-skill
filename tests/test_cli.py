import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT/'scripts/check.py'
KEY='mock-key-do-not-store'
SIGNED='https://cdn.example/clip.mp4?signed=private-example'
sys.path.insert(0,str(ROOT/'scripts'))
import check


class Fake(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def reply(self, status, body, **headers):
        self.send_response(status)
        for name,value in headers.items():
            self.send_header(name,value)
        self.send_header('Content-Type','application/json');self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        if self.headers.get('Authorization')!='Bearer '+KEY:
            return self.reply(401,{})
        if self.path=='/api/v3/balance':
            if self.server.mode=='unknown': return self.reply(404,{})
            if self.server.mode=='redirect': return self.reply(302,{},Location='/redirected')
            return self.reply(200,{'data':{'available':self.server.balance,'unit':self.server.unit}})
        if self.path=='/api/v3/contents/generations/tasks?page_size=1':
            self.server.probes+=1
            if self.server.mode=='unauthorized-list': return self.reply(401,{})
            return self.reply(200,{'items':[]})
        if self.path=='/redirected':
            self.server.redirects+=1;return self.reply(200,{})
        if self.path.startswith('/api/v3/contents/generations/tasks/'):
            self.server.queries+=1
            if self.server.mode=='slow': return self.reply(200,{'status':'running'})
            if self.server.queries==1: return self.reply(200,{'status':'queued'})
            return self.reply(200,{'status':'succeeded','content':{'video_url':SIGNED},'usage':{'completion_tokens':1234}})
        self.reply(404,{})

    def do_POST(self):
        if self.headers.get('Authorization')!='Bearer '+KEY:
            return self.reply(401,{})
        self.server.posts+=1
        body=self.rfile.read(int(self.headers.get('Content-Length','0')))
        self.server.payloads.append(json.loads(body))
        if self.server.mode=='broken': return self.reply(502,{'error':KEY})
        self.reply(200,{'id':f'mock-task-{self.server.posts}'})


@contextlib.contextmanager
def mocked(mode='ok', balance=50000, unit='积分'):
    server=ThreadingHTTPServer(('127.0.0.1',0),Fake)
    server.mode=mode; server.balance=balance; server.unit=unit
    server.posts=server.queries=server.redirects=server.probes=0;server.payloads=[]
    worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
    try: yield server
    finally:server.shutdown();server.server_close();worker.join()


class Acceptance(unittest.TestCase):
    def command(self, server, directory, *args):
        cfg=dict(base_url=f'http://127.0.0.1:{server.server_port}/api/v3',allow_local_http=True,unit='积分',units_per_cny=100,flash_model='doubao-seedance-2-5-flash-261115',balance=dict(path='/balance',value_pointer='/data/available',unit_pointer='/data/unit'),poll_interval_seconds=.05,poll_timeout_seconds=1)
        path=Path(directory)/'config.local.json';path.write_text(json.dumps(cfg),encoding='utf-8')
        argv=[str(SCRIPT),args[0],'--config',str(path),*args[1:]]
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(check.sys,'argv',argv), mock.patch.object(check,'secret',return_value=KEY), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code=check.main()
        return subprocess.CompletedProcess(argv,code,stdout.getvalue(),stderr.getvalue())

    def run_args(self, directory, tier='冒烟'):
        return ('run','--tier',tier,'--max-spend','50000','--out',str(Path(directory)/'run'),'--html-only')

    def test_preflight_never_creates(self):
        with mocked(balance=800) as s,tempfile.TemporaryDirectory() as d:
            x=self.command(s,d,'preflight'); self.assertEqual(x.returncode,0,x.stderr)
            self.assertIn('推荐：冒烟',x.stdout);self.assertEqual(s.posts,0)

    def test_insufficient_balance_does_not_create(self):
        with mocked(balance=1) as s,tempfile.TemporaryDirectory() as d:
            x=self.command(s,d,*self.run_args(d),'--confirm'); self.assertEqual(x.returncode,2,x.stdout)
            self.assertIn('余额不足',x.stderr);self.assertEqual(s.posts,0)

    def test_missing_confirmation_does_not_create(self):
        with mocked() as s,tempfile.TemporaryDirectory() as d:
            x=self.command(s,d,*self.run_args(d)); self.assertEqual(x.returncode,2,x.stdout)
            self.assertIn('缺少本次付费确认',x.stderr);self.assertEqual(s.posts,0)

    def test_mismatched_balance_unit_does_not_create(self):
        with mocked(unit='USD') as s,tempfile.TemporaryDirectory() as d:
            x=self.command(s,d,*self.run_args(d),'--confirm');self.assertEqual(x.returncode,2,x.stdout)
            self.assertEqual(s.posts,0);self.assertIn('余额：未知',x.stdout)

    def test_balance_redirect_not_followed(self):
        with mocked(mode='redirect') as s,tempfile.TemporaryDirectory() as d:
            x=self.command(s,d,'preflight');self.assertEqual(x.returncode,2,x.stdout)
            self.assertEqual(s.posts,0);self.assertEqual(s.redirects,0)

    def test_create_ambiguity_stops_future_spend(self):
        with mocked(mode='broken') as s,tempfile.TemporaryDirectory() as d:
            x=self.command(s,d,*self.run_args(d,'核心'),'--confirm'); self.assertEqual(x.returncode,1,x.stderr)
            self.assertEqual(s.posts,1);self.assertNotIn(KEY,x.stdout)
            log=(Path(d)/'run'/'events.jsonl').read_text(encoding='utf-8')
            self.assertIn('停止后续付费任务',log);self.assertIn('skipped',log);self.assertNotIn(KEY,log)

    def test_run_records_terminal_transition_and_no_secrets(self):
        with mocked() as s,tempfile.TemporaryDirectory() as d:
            x=self.command(s,d,*self.run_args(d),'--confirm');self.assertEqual(x.returncode,0,x.stderr)
            self.assertEqual(s.posts,1);self.assertGreaterEqual(s.queries,2)
            run=Path(d)/'run'; report=(run/'acceptance-report.html').read_text(encoding='utf-8')
            self.assertIn('Seedance 2.5 验收报告',report);self.assertIn('未证实',report)
            log=(run/'events.jsonl').read_text(encoding='utf-8')
            self.assertIn('queued',log);self.assertIn('succeeded',log)
            state=json.loads((run/'run.json').read_text()); row=next(r for r in state['results'] if r['id']=='B02-F')
            self.assertEqual(row['status'],'pass');self.assertEqual(row['evidence']['usage_tokens'],1234)
            for output in [report,log,x.stdout,(run/'run.json').read_text()]:
                for secret in [KEY,SIGNED,'mock-task-1']:self.assertNotIn(secret,output)

    def test_timeout_is_not_success(self):
        with mocked(mode='slow') as s,tempfile.TemporaryDirectory() as d:
            x=self.command(s,d,*self.run_args(d,'核心'),'--confirm');self.assertEqual(x.returncode,1,x.stderr)
            self.assertEqual(s.posts,1); self.assertIn('可能仍在执行',x.stdout)


class QuickConnect(unittest.TestCase):
    def options(self,d,server=None,**overrides):
        if server is None:
            cfg=None; base='https://provider.example/api/v3'
        else:
            base=f'http://127.0.0.1:{server.server_port}/api/v3'
            path=Path(d)/'provider.json'
            path.write_text(json.dumps(dict(base_url=base,allow_local_http=True,unit='积分',units_per_cny=100,poll_interval_seconds=.05,poll_timeout_seconds=2)),encoding='utf-8')
            cfg=str(path)
        params=dict(base_url=base,config=cfg,model=None,out=str(Path(d)/'run'),html_only=True,preflight_only=False)
        return argparse.Namespace(**{**params,**overrides})

    def test_new_user_needs_no_config_for_readonly_check(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(check,'secret',return_value=KEY), \
             mock.patch.object(check.sys.stdin,'isatty',return_value=False), mock.patch('builtins.input') as confirm, \
             mock.patch.object(check.Client,'request',return_value=(200,{'items':[]})) as req, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(check.connect(self.options(d,preflight_only=True)),0)
            req.assert_called_once_with('GET','/contents/generations/tasks',query={'page_size':1})
            confirm.assert_not_called()
            self.assertIn('4.37 CNY',output.getvalue());self.assertIn('余额未知',output.getvalue())
            self.assertFalse((Path(d)/'run').exists())

    def test_confirmation_uses_same_secret_and_runs_only_one_smoke(self):
        with mocked() as server,tempfile.TemporaryDirectory() as d, mock.patch.object(check.getpass,'getpass',return_value=KEY) as credentials, \
             mock.patch.object(check.sys.stdin,'isatty',return_value=True), mock.patch('builtins.input',return_value='确认') as confirm, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check.connect(self.options(d,server,model='supplier/test-model')),0)
            confirm.assert_called_once();credentials.assert_called_once()
            self.assertEqual(server.payloads[0]['model'],'supplier/test-model')
            self.assertEqual(server.probes,1);self.assertEqual(server.posts,1)
            self.assertTrue((Path(d)/'run'/'acceptance-report.html').is_file())

    def test_no_terminal_does_not_send_requests_or_read_key(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(check,'terminal_input',return_value=contextlib.nullcontext(None)), \
             mock.patch.object(check.getpass,'getpass') as getkey, mock.patch.object(check.Client,'request') as req:
            with self.assertRaisesRegex(check.KeyRequired,'当前没有交互终端'):
                check.connect(self.options(d))
            getkey.assert_not_called();req.assert_not_called()

    def test_key_input_never_falls_back_to_echo(self):
        def unavailable(prompt):
            import warnings
            warnings.warn('hidden input unavailable',check.getpass.GetPassWarning)
            raise AssertionError('must stop before echoed input')
        with mock.patch.object(check.sys.stdin,'isatty',return_value=True), \
             mock.patch.object(check.getpass,'getpass',side_effect=unavailable):
            with self.assertRaisesRegex(check.KeyRequired,'未能安全读取'):
                check.secret()

    def test_user_declines_never_pays(self):
        with mocked() as server,tempfile.TemporaryDirectory() as d, mock.patch.object(check,'secret',return_value=KEY), \
             mock.patch.object(check.sys.stdin,'isatty',return_value=True), mock.patch('builtins.input',return_value='取消'), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check.connect(self.options(d,server)),0)
            self.assertEqual(server.probes,1);self.assertEqual(server.posts,0)

    def test_known_low_balance_does_not_offer_paid_confirmation(self):
        with mocked(balance=1) as server,tempfile.TemporaryDirectory() as d, mock.patch.object(check,'secret',return_value=KEY), \
             mock.patch.object(check.sys.stdin,'isatty',return_value=True), mock.patch('builtins.input') as confirm, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            options=self.options(d,server)
            cfg=Path(options.config); data=json.loads(cfg.read_text(encoding='utf-8'))
            data['balance']={'path':'/balance','value_pointer':'/data/available','unit_pointer':'/data/unit'}
            cfg.write_text(json.dumps(data),encoding='utf-8')
            self.assertEqual(check.connect(options),2)
            self.assertIn('余额不足',output.getvalue());confirm.assert_not_called();self.assertEqual(server.posts,0)

    def test_http_401_does_not_offer_paid_confirmation(self):
        with mocked(mode='unauthorized-list') as server,tempfile.TemporaryDirectory() as d, mock.patch.object(check,'secret',return_value=KEY), \
             mock.patch('builtins.input') as confirm, contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(check.Problem,'HTTP 401'):
                check.connect(self.options(d,server))
            confirm.assert_not_called();self.assertEqual(server.posts,0)

    def test_wrong_config_target_is_rejected_without_key_or_requests(self):
        with mocked() as server,tempfile.TemporaryDirectory() as d, mock.patch.object(check,'secret') as credentials:
            with self.assertRaisesRegex(check.Problem,'Base URL 与本次地址不同'):
                check.connect(self.options(d,server,base_url='https://different.example'))
            credentials.assert_not_called();self.assertEqual(server.probes,0);self.assertEqual(server.posts,0)


if __name__=='__main__': unittest.main()
