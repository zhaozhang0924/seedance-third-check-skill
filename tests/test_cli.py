import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/check.py'
KEY = 'mock-key-do-not-store'
SIGNED_QUERY = '?signed=private-token-xyz'
sys.path.insert(0, str(ROOT / 'scripts'))
import check


class FakeProvider(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def reply(self, status, body, **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(body).encode('utf-8'))

    def reply_bytes(self, status, data: bytes, content_type='video/mp4'):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        # Media download does not require API Key
        if self.path.startswith('/media/'):
            return self.reply_bytes(200, b'\x00\x00\x00\x18ftypmp42mockvideo')

        if self.headers.get('Authorization') != 'Bearer ' + KEY:
            return self.reply(401, {'error': {'code': 'invalid_api_key', 'message': f'bad key {KEY}'}})

        if self.path in ('/api/v3/balance', '/v1/balance', '/account/balance') or self.path.startswith('/account/balance?'):
            if self.server.mode == 'unknown-balance':
                return self.reply(404, {})
            if self.server.mode == 'redirect':
                return self.reply(302, {}, Location='/redirected')
            return self.reply(200, {'data': {'available': self.server.balance, 'unit': self.server.unit}})

        if self.path == '/redirected':
            self.server.redirects += 1
            return self.reply(200, {})

        if self.path == '/v1/models':
            return self.reply(200, {'data': [{'id': 'mijing-seedance-2.5'}, {'id': 'other-model'}]})

        if self.path.startswith('/api/v3/contents/generations/tasks?'):
            self.server.probes += 1
            if self.server.mode == 'unauthorized-list':
                return self.reply(401, {'error': {'code': 'unauthorized'}})
            if self.server.mode == 'no-list':
                return self.reply(404, {'error': {'message': 'not found'}})
            items = [{'id': tid, 'status': 'succeeded'} for tid in self.server.created_ids]
            return self.reply(200, {'items': items})

        if self.path.startswith('/v1/videos/generations?'):
            self.server.probes += 1
            if self.server.mode == 'v1-third-party':
                return self.reply(404, {'error': {'message': 'list disabled'}})
            return self.reply(200, {'items': []})

        if self.path.startswith('/api/v3/contents/generations/tasks/') or self.path.startswith('/v1/videos/generations/'):
            with self.server.lock:
                self.server.queries += 1
                q_num = self.server.queries
            tid = self.path.rsplit('/', 1)[-1]
            media_url = f'http://127.0.0.1:{self.server.server_port}/media/{tid}.mp4{SIGNED_QUERY}'
            if self.server.mode == 'slow':
                return self.reply(200, {'status': 'running'})
            if self.server.mode == 'non-standard-status':
                if q_num % 2 == 1:
                    return self.reply(200, {'state': 'PROCESSING'})
                return self.reply(200, {
                    'state': 'SUCCESS',
                    'model': 'upstream-other-model',
                    'data': {'video_url': media_url},
                    'usage': {'total_tokens': 50000},
                })
            if self.server.mode == 'v1-third-party':
                return self.reply(200, {
                    'status': 'completed',
                    'model': 'mijing-seedance-2.5',
                    'video_url': media_url,
                    'usage': {'completion_tokens': 40000},
                })
            # Standard official Ark shape
            if q_num % 2 == 1 and not self.server.fast_complete:
                return self.reply(200, {'id': tid, 'status': 'queued'})
            return self.reply(200, {
                'id': tid,
                'model': self.server.last_model or check.MODEL,
                'status': 'succeeded',
                'content': {'video_url': media_url, 'last_frame_url': media_url},
                'duration': 4,
                'generate_audio': False,
                'usage': {'completion_tokens': 39000},
            })

        self.reply(404, {})

    def do_POST(self):
        if self.headers.get('Authorization') != 'Bearer ' + KEY:
            return self.reply(401, {'error': {'code': 'invalid_api_key'}})
        length = int(self.headers.get('Content-Length', '0'))
        body = json.loads(self.rfile.read(length))
        with self.server.lock:
            self.server.posts += 1
            post_num = self.server.posts
            self.server.payloads.append(body)
            self.server.last_model = body.get('model')

        # Negative param check
        if body.get('duration') == 999:
            if self.server.mode == 'silent-ignore-invalid':
                tid = f'mock-invalid-{post_num}'
                self.server.created_ids.append(tid)
                return self.reply(200, {'id': tid})
            if self.server.mode == 'precharge-402':
                return self.reply(402, {'error': {'code': 'insufficient_user_quota', 'message': '预扣费额度失败'}})
            return self.reply(400, {'error': {'code': 'InvalidParameter', 'message': f'duration out of range for {KEY}'}})

        # Asset probe check
        content_items = body.get('content') or []
        if any(isinstance(c, dict) and str((c.get('image_url') or {}).get('url', '')).startswith('asset://asset-probe-') for c in content_items):
            if self.server.mode == 'asset-unavailable':
                return self.reply(400, {'error': {'code': 'InvalidParameter', 'message': 'Asset references are unavailable for this model'}})
            return self.reply(400, {'error': {'code': 'InvalidParameter', 'message': 'The specified asset asset-probe-nonexistent-001 is not found.'}})

        # Standalone last_frame without first_frame
        roles = [c.get('role') for c in content_items if isinstance(c, dict) and c.get('role')]
        if 'last_frame' in roles and 'first_frame' not in roles and self.server.mode == 'reject-standalone-last-frame':
            return self.reply(400, {'error': {'code': 'InvalidParameter', 'message': 'last frame image content cannot be mixed'}})

        # 720p tri-modal combined audio+video rejection simulation
        if 'reference_audio' in roles and 'reference_video' in roles and self.server.mode == 'reject-audio-video-combo':
            return self.reply(400, {'error': {'code': 'InvalidParameter', 'message': 'Reference audio and reference video cannot be combined'}})

        if self.server.mode == 'partial-400' and body.get('generate_audio') is True:
            return self.reply(400, {'error': {'code': 'AudioNotSupported', 'message': f'audio unsupported for key {KEY}'}})

        if self.server.mode == 'broken':
            return self.reply(502, {'error': {'code': 'BadGateway', 'message': KEY}})

        tid = f'mock-task-{post_num}'
        with self.server.lock:
            self.server.created_ids.append(tid)
        if self.server.mode == 'non-standard-status':
            return self.reply(200, {'data': {'task_id': tid}})
        return self.reply(200, {'id': tid})

    def do_DELETE(self):
        if self.headers.get('Authorization') != 'Bearer ' + KEY:
            return self.reply(401, {})
        with self.server.lock:
            self.server.deletes += 1
        return self.reply(200, {})


@contextlib.contextmanager
def mocked(mode='ok', balance=50000, unit='CNY', fast_complete=False):
    server = ThreadingHTTPServer(('127.0.0.1', 0), FakeProvider)
    server.mode = mode
    server.balance = balance
    server.unit = unit
    server.fast_complete = fast_complete
    server.posts = server.queries = server.redirects = server.probes = server.deletes = 0
    server.payloads = []
    server.created_ids = []
    server.last_model = None
    server.lock = threading.Lock()
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def fake_ffprobe(width=832, height=480, duration=4.0, has_audio=False):
    def _probe(path):
        return {
            'decode_ok': True,
            'container': 'mov,mp4,m4a,3gp,3g2,mj2',
            'size_bytes': 123456,
            'width': width,
            'height': height,
            'video_codec': 'h264',
            'pix_fmt': 'yuv420p',
            'fps': 24.0,
            'actual_duration': duration,
            'has_audio': has_audio,
            'audio_codec': 'aac' if has_audio else None,
        }
    return _probe


class SeedanceCheckTests(unittest.TestCase):
    def invoke(self, argv, env_key=KEY):
        stdout, stderr = io.StringIO(), io.StringIO()
        env = dict(os.environ)
        if env_key is None:
            env.pop('SEEDANCE_API_KEY', None)
            env.pop('VIDEO_EVAL_API_KEY', None)
        else:
            env['SEEDANCE_API_KEY'] = env_key
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(check.sys, 'argv', [str(SCRIPT), *argv]), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = check.main()
        return subprocess.CompletedProcess(argv, code, stdout.getvalue(), stderr.getvalue())

    def make_config(self, directory, server, path_suffix='/api/v3', **extra):
        cfg = {
            'base_url': f'http://127.0.0.1:{server.server_port}{path_suffix}',
            'allow_local_http': True,
            'unit': 'CNY',
            'units_per_cny': 1,
            'poll_interval_seconds': 0.05,
            'poll_timeout_seconds': 2,
            **extra,
        }
        p = Path(directory) / 'config.local.json'
        p.write_text(json.dumps(cfg), encoding='utf-8')
        return str(p)

    def test_mode_and_style_detection(self):
        self.assertEqual(check.normalized_base('https://ark.cn-beijing.volces.com'), 'https://ark.cn-beijing.volces.com/api/v3')
        self.assertEqual(check.detect_mode('https://ark.cn-beijing.volces.com/api/v3', 'auto'), 'official')
        self.assertEqual(check.detect_mode('https://gmx.pengyoo.com/v1', 'auto'), 'third-party')
        self.assertEqual(check.detect_api_style('https://gmx.pengyoo.com/v1', 'third-party', 'auto'), 'v1_openai')
        self.assertEqual(check.detect_api_style('https://ark.cn-beijing.volces.com/api/v3', 'official', 'auto'), 'v3_ark')

    def test_low_balance_warns_but_does_not_block(self):
        with mocked(balance=0.5, fast_complete=True) as s, tempfile.TemporaryDirectory() as d, \
             mock.patch.object(check, 'probe_media_ffprobe', side_effect=fake_ffprobe(832, 480, 4.0, False)):
            cfg = self.make_config(d, s, balance={'path': '/balance', 'value_pointer': '/data/available', 'unit_pointer': '/data/unit'})
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'B02-F', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn('低于本次参考估算', res.stdout)
            self.assertEqual(s.posts, 1)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            self.assertTrue(any('低于本次参考估算' in n for n in state['notes']))

    def test_unknown_balance_proceeds_directly(self):
        with mocked(mode='unknown-balance', fast_complete=True) as s, tempfile.TemporaryDirectory() as d, \
             mock.patch.object(check, 'probe_media_ffprobe', side_effect=fake_ffprobe(832, 480, 4.0, False)):
            cfg = self.make_config(d, s)
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'B02-F', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(s.posts, 1)

    def test_preflight_only_never_creates_tasks(self):
        with mocked(balance=1) as s, tempfile.TemporaryDirectory() as d:
            cfg = self.make_config(d, s, balance={'path': '/balance', 'value_pointer': '/data/available'})
            res = self.invoke(['verify', '--config', cfg, '--preflight-only'])
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(s.posts, 0)

    def test_balance_redirect_not_followed(self):
        with mocked(mode='redirect') as s, tempfile.TemporaryDirectory() as d:
            cfg = self.make_config(d, s, balance={'path': '/balance', 'value_pointer': '/data/available'})
            res = self.invoke(['verify', '--config', cfg, '--preflight-only'])
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(s.redirects, 0)

    def test_official_mode_strict_check_and_list_consistency(self):
        with mocked() as s, tempfile.TemporaryDirectory() as d:
            def adaptive_probe(path):
                # B02-AUD gets audio, B02-F gets silent
                has_aud = 'B02-AUD' in str(path) or s.posts >= 3
                return fake_ffprobe(832, 480, 4.0, has_aud)(path)

            with mock.patch.object(check, 'probe_media_ffprobe', side_effect=adaptive_probe):
                cfg = self.make_config(d, s)
                out = Path(d) / 'run'
                res = self.invoke(['verify', '--config', cfg, '--mode', 'official', '--tier', '冒烟', '--out', str(out), '--html-only'])
                self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
                state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
                by_id = {r['id']: r for r in state['results']}
                self.assertEqual(by_id['N01']['status'], 'pass')
                self.assertEqual(by_id['B02-F']['status'], 'pass')
                self.assertTrue(by_id['B02-F']['evidence']['output_verified'])
                self.assertIn('token_ratio', by_id['B02-F']['evidence'])
                self.assertEqual(by_id['A01-LIST']['status'], 'pass')
                report_html = (out / 'acceptance-report.html').read_text(encoding='utf-8')
                self.assertIn('官方直连', report_html)
                self.assertIn('成片 ffprobe 实测规格', report_html)
                # Verify secret / signed URL / raw task ID never leak
                for blob in (report_html, (out / 'run.json').read_text(encoding='utf-8'), (out / 'events.jsonl').read_text(encoding='utf-8'), res.stdout):
                    self.assertNotIn(KEY, blob)
                    self.assertNotIn('private-token-xyz', blob)
                    self.assertNotIn('mock-task-2', blob)

    def test_official_mode_rejects_non_standard_status(self):
        with mocked(mode='non-standard-status') as s, tempfile.TemporaryDirectory() as d:
            cfg = self.make_config(d, s)
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--mode', 'official', '--cases', 'B02-F', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 1)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            row = next(r for r in state['results'] if r['id'] == 'B02-F')
            self.assertEqual(row['status'], 'fail')

    def test_third_party_v1_auto_model_provider_and_deviations(self):
        with mocked(mode='v1-third-party', fast_complete=True) as s, tempfile.TemporaryDirectory() as d, \
             mock.patch.object(check, 'probe_media_ffprobe', side_effect=fake_ffprobe(832, 480, 4.0, False)):
            cfg = self.make_config(d, s, path_suffix='/v1')
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--mode', 'third-party', '--provider', 'mijing', '--cases', 'B02-F', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(s.payloads[0]['provider'], 'mijing')
            self.assertEqual(s.payloads[0]['model'], 'mijing-seedance-2.5')
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            by_id = {r['id']: r for r in state['results']}
            self.assertEqual(by_id['B02-F']['status'], 'pass')
            devs = by_id['B02-F']['evidence'].get('protocol_deviations', [])
            self.assertTrue(any('completed' in item for item in devs))
            self.assertTrue(any('/video_url' in item for item in devs))
            self.assertEqual(by_id['A01-LIST']['status'], 'blocked')
            report_html = (out / 'acceptance-report.html').read_text(encoding='utf-8')
            self.assertIn('协议与回显差异汇总', report_html)

    def test_third_party_non_standard_status_normalized_and_recorded(self):
        with mocked(mode='non-standard-status') as s, tempfile.TemporaryDirectory() as d, \
             mock.patch.object(check, 'probe_media_ffprobe', side_effect=fake_ffprobe(832, 480, 4.0, False)):
            cfg = self.make_config(d, s)
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--mode', 'third-party', '--cases', 'B02-F', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            row = next(r for r in state['results'] if r['id'] == 'B02-F')
            self.assertEqual(row['status'], 'pass')
            devs = row['evidence']['protocol_deviations']
            self.assertTrue(any('SUCCESS' in d_item for d_item in devs))
            self.assertTrue(any('回显不一致' in d_item for d_item in devs))

    def test_third_party_400_redacts_key_and_continues_remaining_cases(self):
        with mocked(mode='partial-400', fast_complete=True) as s, tempfile.TemporaryDirectory() as d, \
             mock.patch.object(check, 'probe_media_ffprobe', side_effect=fake_ffprobe(832, 480, 4.0, False)):
            cfg = self.make_config(d, s)
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'B02-AUD,B02-F', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 1)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            by_id = {r['id']: r for r in state['results']}
            self.assertEqual(by_id['B02-AUD']['status'], 'fail')
            self.assertEqual(by_id['B02-AUD']['evidence']['error_code'], 'AudioNotSupported')
            self.assertNotIn(KEY, by_id['B02-AUD']['detail'])
            self.assertEqual(by_id['B02-F']['status'], 'pass')

    def test_resolution_downgrade_detected_by_ffprobe(self):
        with mocked(fast_complete=True) as s, tempfile.TemporaryDirectory() as d, \
             mock.patch.object(check, 'probe_media_ffprobe', side_effect=fake_ffprobe(832, 480, 4.0, False)):
            cfg = self.make_config(d, s)
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'B02-720', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 1)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            row = next(r for r in state['results'] if r['id'] == 'B02-720')
            self.assertEqual(row['status'], 'fail')
            self.assertIn('疑似降配', row['detail'])

    def test_silent_ignore_invalid_param_detected_and_cancelled(self):
        with mocked(mode='silent-ignore-invalid') as s, tempfile.TemporaryDirectory() as d:
            cfg = self.make_config(d, s)
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'N01', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 1)
            self.assertEqual(s.deletes, 1)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            row = next(r for r in state['results'] if r['id'] == 'N01')
            self.assertEqual(row['status'], 'fail')
            self.assertIn('未被拒收', row['detail'])

    def test_stress_concurrency_and_report_grouping(self):
        with mocked(fast_complete=True) as s, tempfile.TemporaryDirectory() as d:
            cfg = self.make_config(d, s)
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'N01', '--stress', '3', '--no-download', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            by_id = {r['id']: r for r in state['results']}
            self.assertEqual(by_id['G01-STRESS']['status'], 'pass')
            self.assertEqual(by_id['G01-STRESS']['evidence']['succeeded'], 3)
            # Rebuild report via `report` subcommand (tests UTF-8 read & group mapping)
            rebuild = Path(d) / 'rebuild'
            rep = self.invoke(['report', '--run-json', str(out / 'run.json'), '--out', str(rebuild), '--html-only'], env_key=None)
            self.assertEqual(rep.returncode, 0, rep.stderr)
            html_out = (rebuild / 'acceptance-report.html').read_text(encoding='utf-8')
            self.assertIn('3 路并发压测', html_out)
            self.assertIn('自动参数和固定参数的账单实际对账', html_out)
            self.assertIn('人工审片、试听、参考绑定与重复性', html_out)

    def test_stress_only_and_same_host_balance_url_with_query(self):
        with mocked(balance=1, fast_complete=True) as s, tempfile.TemporaryDirectory() as d:
            bal_url = f'http://127.0.0.1:{s.server_port}/account/balance?scope=video'
            cfg = self.make_config(d, s, balance={'path': bal_url, 'value_pointer': '/data/available'})
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--stress', '2', '--stress-only', '--no-download', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(s.posts, 2)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            by_id = {r['id']: r for r in state['results']}
            self.assertEqual(by_id['A00-BAL']['status'], 'pass')
            self.assertEqual(by_id['G01-STRESS']['status'], 'pass')
            self.assertEqual(by_id['G01-STRESS']['evidence']['succeeded'], 2)

    def test_watermark_cases_and_missing_echo_deviation(self):
        with mocked(fast_complete=True) as s, tempfile.TemporaryDirectory() as d, \
             mock.patch.object(check, 'probe_media_ffprobe', side_effect=fake_ffprobe(832, 480, 4.0, False)):
            cfg = self.make_config(d, s)
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'W01-F,W01-T', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual([p.get('watermark') for p in s.payloads], [False, True])
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            by_id = {r['id']: r for r in state['results']}
            self.assertEqual(by_id['W01-F']['status'], 'pass')
            self.assertEqual(by_id['W01-T']['status'], 'pass')
            self.assertTrue(any('watermark' in dev for dev in by_id['W01-F']['evidence'].get('protocol_deviations', [])))

    def test_asset_probe_and_standalone_last_frame_and_720p_trimodal(self):
        # 1) Asset lookup works (returns not found -> pass)
        with mocked(fast_complete=True) as s, tempfile.TemporaryDirectory() as d:
            cfg = self.make_config(d, s)
            out = Path(d) / 'run1'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'R03-S-PROBE', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            row = next(r for r in state['results'] if r['id'] == 'R03-S-PROBE')
            self.assertEqual(row['status'], 'pass')
            self.assertTrue(row['evidence']['asset_reference_supported'])

        # 2) Asset references unavailable -> fail
        with mocked(mode='asset-unavailable', fast_complete=True) as s, tempfile.TemporaryDirectory() as d:
            cfg = self.make_config(d, s)
            out = Path(d) / 'run2'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'R03-S-PROBE', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 1)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            row = next(r for r in state['results'] if r['id'] == 'R03-S-PROBE')
            self.assertEqual(row['status'], 'fail')
            self.assertFalse(row['evidence']['asset_reference_supported'])

        # 3) Standalone last_frame rejected & 720p tri-modal audio+video conflict
        fixtures = {
            'first_image': 'https://example.com/a.jpg',
            'last_image': 'https://example.com/b.jpg',
            'mp4': 'https://example.com/c.mp4',
            'mp3': 'https://example.com/d.mp3',
        }
        with mocked(mode='reject-standalone-last-frame', fast_complete=True) as s, tempfile.TemporaryDirectory() as d:
            cfg = self.make_config(d, s, fixtures=fixtures)
            out = Path(d) / 'run3'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'B03-L', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 1)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            self.assertEqual(next(r for r in state['results'] if r['id'] == 'B03-L')['status'], 'fail')

        with mocked(mode='reject-audio-video-combo', fast_complete=True) as s, tempfile.TemporaryDirectory() as d:
            cfg = self.make_config(d, s, fixtures=fixtures)
            out = Path(d) / 'run4'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'B05-720', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 1)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            row = next(r for r in state['results'] if r['id'] == 'B05-720')
            self.assertEqual(row['status'], 'fail')
            self.assertIn('cannot be combined', row['detail'])

    def test_n01_precharge_402_deviation_and_media_domain_report(self):
        with mocked(mode='precharge-402', fast_complete=True) as s, tempfile.TemporaryDirectory() as d:
            cfg = self.make_config(d, s)
            out = Path(d) / 'run'
            res = self.invoke(['verify', '--config', cfg, '--cases', 'N01', '--out', str(out), '--html-only'])
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            state = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            row = next(r for r in state['results'] if r['id'] == 'N01')
            self.assertTrue(any('预扣费不足 HTTP 402' in dev for dev in row['evidence'].get('protocol_deviations', [])))

        # Verify report renders official domain caveat AND non-official domain warning + issues summary
        with tempfile.TemporaryDirectory() as d:
            out_off = Path(d) / 'off'
            run_off = {
                'title': 'test', 'mode': 'third-party', 'api_style': 'v3_ark', 'base_host': 'provider.example',
                'model': 'doubao-seedance-2.5', 'stage': '完成',
                'results': [{
                    'id': 'B02-F', 'name': '480p', 'group': '生成能力', 'status': 'pass', 'detail': 'ok',
                    'evidence': {
                        'verified': True,
                        'video_url_host': 'ark-acg-cn-beijing.tos-cn-beijing.volces.com',
                        'video_url_is_official_domain': True,
                    },
                }],
            }
            check.render_report(run_off, out_off, html_only=True)
            html_off = (out_off / 'acceptance-report.html').read_text(encoding='utf-8')
            self.assertIn('是官方视频资源域名', html_off)
            self.assertIn('不能 100% 确定', html_off)
            self.assertIn('八、问题与风险汇总', html_off)

            out_non = Path(d) / 'non'
            run_non = {
                'title': 'test', 'mode': 'third-party', 'api_style': 'v3_ark', 'base_host': 'provider.example',
                'model': 'doubao-seedance-2.5', 'stage': '完成',
                'results': [{
                    'id': 'B02-F', 'name': '480p', 'group': '生成能力', 'status': 'pass', 'detail': 'ok',
                    'evidence': {
                        'verified': True,
                        'video_url_host': 'cdn.proxy-vendor.example',
                        'video_url_is_official_domain': False,
                        'protocol_deviations': ['产物视频资源域名非官方域名（实测：cdn.proxy-vendor.example）'],
                    },
                }],
            }
            check.render_report(run_non, out_non, html_only=True)
            html_non = (out_non / 'acceptance-report.html').read_text(encoding='utf-8')
            self.assertIn('检测到非官方视频资源域名', html_non)
            self.assertIn('cdn.proxy-vendor.example', html_non)


if __name__ == '__main__':
    unittest.main()
