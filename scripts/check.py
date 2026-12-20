#!/usr/bin/env python3
"""Verify official (Volcengine Ark) and third-party Seedance video APIs."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import datetime as dt
import decimal as dec
import getpass
import http.client
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import warnings

from report import render_report

D = dec.Decimal
LEVELS = ('冒烟', '核心', '扩展')
MODES = ('auto', 'official', 'third-party')
API_STYLES = ('auto', 'v3_ark', 'v1_openai')

OFFICIAL_TERMINAL = {'succeeded', 'failed', 'expired', 'cancelled'}
OFFICIAL_STATES = OFFICIAL_TERMINAL | {'queued', 'running'}
STATUS_ALIASES = {
    'queued': 'queued', 'pending': 'queued', 'submitted': 'queued',
    'created': 'queued', 'waiting': 'queued', 'not_start': 'queued', 'init': 'queued',
    'running': 'running', 'processing': 'running', 'in_progress': 'running',
    'generating': 'running', 'started': 'running', 'inprogress': 'running',
    'succeeded': 'succeeded', 'success': 'succeeded', 'completed': 'succeeded',
    'done': 'succeeded', 'finished': 'succeeded',
    'failed': 'failed', 'fail': 'failed', 'error': 'failed',
    'errored': 'failed', 'rejected': 'failed',
    'expired': 'expired', 'timeout': 'expired', 'timed_out': 'expired',
    'cancelled': 'cancelled', 'canceled': 'cancelled', 'aborted': 'cancelled',
}

MODEL = 'doubao-seedance-2-5-260628'
FLASH = 'doubao-seedance-2-5-flash-261115'
CORE_TEXT = '固定机位。白色桌上的木质积木轻微转动，背景简洁，无对白。'
AUDIO_TEXT = '固定机位。木质八音盒在白色桌上缓缓旋转，发出清脆轻柔的八音盒音乐声。'

OFFICIAL_HOST_RE = re.compile(r'^ark(?:\.[a-z0-9-]+)?\.(?:volces\.com|bytepluses\.com)$', re.I)
OFFICIAL_MEDIA_HOST_RE = re.compile(r'(?:^|\.)(?:volces\.com|bytepluses\.com)$', re.I)

STYLE_DEFAULTS = {
    'v3_ark': {
        'create_path': '/contents/generations/tasks',
        'query_path': '/contents/generations/tasks/{id}',
        'list_path': '/contents/generations/tasks',
        'delete_path': '/contents/generations/tasks/{id}',
        'models_path': None,
    },
    'v1_openai': {
        'create_path': '/videos/generations',
        'query_path': '/videos/generations/{id}',
        'list_path': '/videos/generations',
        'delete_path': '/videos/generations/{id}',
        'models_path': '/models',
    },
}

FALLBACK_POINTERS = {
    'id': ('/id', '/task_id', '/data/id', '/data/task_id'),
    'status': ('/status', '/state', '/data/status', '/data/state', '/task_status'),
    'video_url': (
        '/content/video_url', '/video_url', '/output/video_url', '/output/url',
        '/data/content/video_url', '/data/video_url', '/result/video_url', '/videos/0/url',
    ),
    'last_frame_url': (
        '/content/last_frame_url', '/last_frame_url',
        '/data/content/last_frame_url', '/data/last_frame_url',
    ),
    'usage_tokens': (
        '/usage/completion_tokens', '/usage/total_tokens',
        '/data/usage/completion_tokens', '/data/usage/total_tokens',
    ),
    'model_echo': ('/model', '/data/model'),
}

_IO_LOCK = threading.Lock()


class Problem(Exception):
    pass


class KeyRequired(Problem):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def decimal(value, label: str, positive: bool = False) -> D:
    try:
        v = D(str(value))
    except (dec.InvalidOperation, ValueError):
        raise Problem(f'{label}不是有效数字') from None
    if not v.is_finite() or v < 0 or (positive and not v):
        raise Problem(f'{label}超出有效范围')
    return v


def pointer(obj, path: str):
    if path == '':
        return obj
    if not isinstance(path, str) or not path.startswith('/'):
        raise Problem('JSON Pointer 必须为空或以 / 开头')
    for key in path[1:].split('/'):
        key = key.replace('~1', '/').replace('~0', '~')
        try:
            obj = obj[int(key)] if isinstance(obj, list) and key.isdecimal() else obj[key]
        except (IndexError, KeyError, TypeError, ValueError):
            raise Problem('响应没有配置的字段') from None
    return obj


def optional(obj, path: str):
    if obj is None or not path:
        return None
    try:
        return pointer(obj, path)
    except Problem:
        return None


def first_pointer(obj, primary: str | None, fallbacks: tuple[str, ...], strict: bool):
    """Return (value, matched_pointer, used_fallback)."""
    if primary:
        val = optional(obj, primary)
        if val is not None:
            return val, primary, False
    if strict:
        return None, None, False
    for fb in fallbacks:
        if fb == primary:
            continue
        val = optional(obj, fb)
        if val is not None:
            return val, fb, True
    return None, None, False


def redact_text(text_val: str, key: str | None = None, limit: int = 240) -> str:
    if not isinstance(text_val, str):
        text_val = str(text_val)
    if key and len(key) >= 4:
        text_val = text_val.replace(key, '[REDACTED]')
    text_val = re.sub(r'https?://[^\s"\'<>]+', '[URL_REDACTED]', text_val)
    text_val = ' '.join(text_val.split())
    return text_val[:limit] + ('...' if len(text_val) > limit else '')


def extract_error_summary(obj, key: str | None = None) -> dict:
    """Safely extract structured error code/type/redacted message."""
    if not isinstance(obj, dict):
        return {}
    err = obj.get('error')
    summary = {}
    if isinstance(err, dict):
        if err.get('code') is not None:
            summary['error_code'] = str(err['code'])[:80]
        if err.get('type') is not None:
            summary['error_type'] = str(err['type'])[:80]
        if err.get('param') is not None:
            summary['error_param'] = str(err['param'])[:80]
        if err.get('message') is not None:
            summary['error_message'] = redact_text(str(err['message']), key)
    elif isinstance(err, str) and err.strip():
        summary['error_message'] = redact_text(err, key)
    else:
        for k in ('code', 'error_code'):
            if obj.get(k) is not None:
                summary['error_code'] = str(obj[k])[:80]
                break
        for k in ('message', 'msg', 'detail', 'error_msg'):
            if obj.get(k) is not None:
                summary['error_message'] = redact_text(str(obj[k]), key)
                break
    return summary


def format_error_brief(summary: dict) -> str:
    if not summary:
        return ''
    parts = []
    if summary.get('error_code'):
        parts.append(f"code={summary['error_code']}")
    if summary.get('error_type'):
        parts.append(f"type={summary['error_type']}")
    if summary.get('error_message'):
        parts.append(summary['error_message'])
    return ' | '.join(parts)


def normalized_base(base: str) -> str:
    base = base.strip().rstrip('/')
    uri = urllib.parse.urlsplit(base)
    if uri.hostname and OFFICIAL_HOST_RE.match(uri.hostname) and uri.path in ('', '/'):
        return base + '/api/v3'
    return base


def detect_mode(base: str, requested: str = 'auto') -> str:
    if requested in ('official', 'third-party'):
        return requested
    uri = urllib.parse.urlsplit(base)
    if uri.hostname and OFFICIAL_HOST_RE.match(uri.hostname):
        return 'official'
    return 'third-party'


def detect_api_style(base: str, mode: str, requested: str = 'auto', cfg: dict | None = None) -> str:
    if requested in ('v3_ark', 'v1_openai'):
        return requested
    if cfg and cfg.get('api_style') in ('v3_ark', 'v1_openai'):
        return cfg['api_style']
    if mode == 'official':
        return 'v3_ark'
    path = urllib.parse.urlsplit(base).path.rstrip('/').lower()
    if path.endswith('/v1') or '/v1/' in path:
        return 'v1_openai'
    if path.endswith('/v3') or path.endswith('/api/v3') or '/api/v3/' in path:
        return 'v3_ark'
    if cfg and cfg.get('create_path', '').startswith('/videos'):
        return 'v1_openai'
    return 'v3_ark'


def apply_style_paths(cfg: dict, style: str, force: bool = False) -> None:
    defaults = STYLE_DEFAULTS[style]
    for field in ('create_path', 'query_path', 'list_path', 'delete_path', 'models_path'):
        if force or field not in cfg or cfg[field] is None:
            if defaults[field] is not None:
                cfg[field] = defaults[field]
    cfg['api_style'] = style


class Client:
    def __init__(self, config: dict, key: str):
        base = config['base_url'].rstrip('/')
        uri = urllib.parse.urlsplit(base)
        local = uri.hostname in ('localhost', '127.0.0.1', '::1')
        if (not uri.hostname or uri.username or uri.password or uri.query or uri.fragment
                or uri.scheme != 'https' and not (uri.scheme == 'http' and local and config.get('allow_local_http') is True)):
            raise Problem('Base URL 必须使用 HTTPS，且不能包含账号、查询串或片段')
        self.base = base
        self.origin = f'{uri.scheme}://{uri.netloc}'
        self.host = uri.hostname
        self.allow_local_http = bool(config.get('allow_local_http') is True)
        self.key = key
        self.auth_header = config.get('auth_header', 'Authorization')
        self.auth_prefix = config.get('auth_prefix', 'Bearer ')
        self.extra_headers = dict(config.get('extra_headers') or {})
        self.opener = urllib.request.build_opener(NoRedirect())

    def _build_url(self, route: str, query=None, from_origin: bool = False) -> str:
        if not re.fullmatch(r'/[A-Za-z0-9._~/%:-]*', route) or route.startswith('//') or any(
                segment in ('.', '..') for segment in urllib.parse.unquote(route).split('/')):
            raise Problem('接口路径无效；必须为当前主机下的相对路径')
        suffix = '?' + urllib.parse.urlencode(query) if query else ''
        prefix = self.origin if from_origin else self.base
        return prefix + route + suffix

    def request(self, method: str, route: str, payload=None, timeout: float = 20, query=None, from_origin: bool = False):
        url = self._build_url(route, query=query, from_origin=from_origin)
        headers = {'Accept': 'application/json'}
        if self.auth_header:
            headers[self.auth_header] = f'{self.auth_prefix}{self.key}'
        for k, v in self.extra_headers.items():
            headers[str(k)] = str(v)
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        if body is not None:
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as response:
                status, raw = response.status, response.read(1_048_577)
        except urllib.error.HTTPError as exc:
            code = exc.code
            raw_err = b''
            try:
                raw_err = exc.read(65_536)
            except OSError:
                pass
            finally:
                exc.close()
            err_obj = None
            if raw_err:
                try:
                    err_obj = json.loads(raw_err.decode('utf-8', errors='replace'))
                except ValueError:
                    err_obj = {'message': raw_err.decode('utf-8', errors='replace')[:300]}
            return code, err_obj
        except (OSError, ValueError, http.client.HTTPException):
            raise Problem('请求超时或连接失败；未自动重试') from None
        if len(raw) > 1_048_576:
            raise Problem('响应超过本工具读取上限')
        try:
            return status, json.loads(raw)
        except (ValueError, UnicodeError):
            return status, None

    def download_media(self, url: str, dest: Path, timeout: float = 60, max_bytes: int = 200 * 1024 * 1024) -> int:
        uri = urllib.parse.urlsplit(url)
        local = uri.hostname in ('localhost', '127.0.0.1', '::1')
        if not uri.hostname or (uri.scheme != 'https' and not (uri.scheme == 'http' and local and self.allow_local_http)):
            raise Problem('产物 URL 协议不安全（非 HTTPS）')
        req = urllib.request.Request(url, headers={'User-Agent': 'seedance-check/2.0'}, method='GET')
        total = 0
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp, dest.open('wb') as out:
                while True:
                    chunk = resp.read(65_536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise Problem('成片文件超过下载大小上限')
                    out.write(chunk)
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            raise Problem(f'成片下载失败 HTTP {code}') from None
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise Problem(f'成片下载连接失败：{type(exc).__name__}') from None
        if total == 0:
            raise Problem('成片文件为空（0 字节）')
        return total


@contextmanager
def terminal_input():
    if sys.stdin.isatty():
        yield sys.stdin
        return
    try:
        terminal = open('/dev/tty', encoding='utf-8')
    except OSError:
        yield None
        return
    with terminal:
        yield terminal


def secret() -> str:
    for env_name in ('SEEDANCE_API_KEY', 'VIDEO_EVAL_API_KEY'):
        env_key = os.environ.get(env_name, '').strip()
        if env_key:
            if not re.fullmatch(r'[!-~]+', env_key):
                raise KeyRequired(f'环境变量 {env_name} 包含无效字符；未发送请求。')
            return env_key
    with terminal_input() as terminal:
        if terminal is None:
            raise KeyRequired('未提供 API Key 且当前没有交互终端；请通过环境变量 SEEDANCE_API_KEY 传入或在交互终端运行。')
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error', getpass.GetPassWarning)
                key = getpass.getpass('本次测试的 API Key（不回显、不保存）: ').strip()
        except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
            raise KeyRequired('未能安全读取 API Key；未发送请求。请通过 SEEDANCE_API_KEY 或交互终端重试。') from None
    if not key or not re.fullmatch(r'[!-~]+', key):
        raise KeyRequired('没有收到有效的 API Key；未发送请求。')
    return key


def read_balance(client: Client, cfg: dict):
    options = cfg.get('balance')
    if not options:
        return None, '未配置供应商余额 API（无通用 Seedance 查余额接口；余额仅作提醒，不阻断测试）'
    try:
        from_origin = bool(options.get('from_origin', False))
        path = options['path']
        query = None
        if path.startswith(('http://', 'https://')):
            parsed = urllib.parse.urlsplit(path)
            if parsed.hostname != client.host:
                return None, '余额 URL 与目标主机不一致，为防止凭证外泄已跳过查询'
            path = parsed.path or '/'
            if parsed.query:
                query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            from_origin = True
        status, obj = client.request('GET', path, query=query, from_origin=from_origin)
        if not 200 <= status < 300:
            brief = format_error_brief(extract_error_summary(obj, client.key))
            return None, f'余额查询 HTTP {status}' + (f'（{brief}）' if brief else '')
        amount = decimal(pointer(obj, options['value_pointer']), '余额')
        if options.get('unit_pointer') and pointer(obj, options['unit_pointer']) != cfg['unit']:
            return None, '余额返回单位与预算单位不一致（仅提醒，不阻断测试）'
        return amount * decimal(options.get('multiplier', 1), '余额倍率', positive=True), '余额读取成功'
    except (Problem, KeyError, TypeError):
        return None, '余额请求失败或余额映射不匹配（仅提醒，不阻断测试）'


def probe_media_ffprobe(media_path: Path) -> dict | None:
    ffprobe = shutil.which('ffprobe')
    if not ffprobe:
        return None
    cmd = [
        ffprobe, '-v', 'error', '-print_format', 'json',
        '-show_format', '-show_streams', str(media_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return {'decode_ok': False, 'error': 'ffprobe 解码失败'}
    try:
        info = json.loads(proc.stdout.decode('utf-8', errors='replace'))
    except ValueError:
        return {'decode_ok': False, 'error': 'ffprobe 输出无法解析'}
    fmt = info.get('format') or {}
    streams = info.get('streams') or []
    v_stream = next((s for s in streams if s.get('codec_type') == 'video'), None)
    a_stream = next((s for s in streams if s.get('codec_type') == 'audio'), None)
    if v_stream is None:
        return {'decode_ok': False, 'error': '文件中未检测到视频轨'}
    fps = None
    for rate_key in ('avg_frame_rate', 'r_frame_rate'):
        rate = v_stream.get(rate_key, '')
        if isinstance(rate, str) and '/' in rate:
            num, den = rate.split('/', 1)
            try:
                if float(den) > 0:
                    fps = round(float(num) / float(den), 2)
                    break
            except ValueError:
                pass
    duration = None
    for src in (fmt.get('duration'), v_stream.get('duration')):
        if src is not None:
            try:
                duration = round(float(src), 2)
                break
            except ValueError:
                pass
    size_bytes = None
    if fmt.get('size') is not None:
        try:
            size_bytes = int(fmt['size'])
        except ValueError:
            pass
    result = {
        'decode_ok': True,
        'container': fmt.get('format_name'),
        'size_bytes': size_bytes or media_path.stat().st_size,
        'width': v_stream.get('width'),
        'height': v_stream.get('height'),
        'video_codec': v_stream.get('codec_name'),
        'pix_fmt': v_stream.get('pix_fmt'),
        'fps': fps,
        'actual_duration': duration,
        'has_audio': a_stream is not None,
    }
    if a_stream is not None:
        result['audio_codec'] = a_stream.get('codec_name')
        result['audio_sample_rate'] = a_stream.get('sample_rate')
        result['audio_channels'] = a_stream.get('channels')
    return result


def verify_media_specs(media: dict, payload: dict) -> tuple[list[str], list[str]]:
    """Return (failures, warnings) comparing actual ffprobe media against requested payload."""
    failures, warnings_list = [], []
    if not media.get('decode_ok'):
        failures.append(media.get('error', '视频文件无法正常解码'))
        return failures, warnings_list
    w, h = media.get('width'), media.get('height')
    short_edge = min(w, h) if isinstance(w, int) and isinstance(h, int) else None
    req_res = str(payload.get('resolution', '')).lower()
    if short_edge is not None:
        if req_res == '720p' and short_edge < 600:
            failures.append(f'疑似降配：请求 720p，实际分辨率 {w}x{h}')
        elif req_res == '1080p' and short_edge < 900:
            failures.append(f'疑似降配：请求 1080p，实际分辨率 {w}x{h}')
        elif req_res == '4k' and max(w, h) < 3000:
            failures.append(f'疑似降配：请求 4k，实际分辨率 {w}x{h}')
    req_dur = payload.get('duration')
    act_dur = media.get('actual_duration')
    if isinstance(req_dur, int) and req_dur > 0 and isinstance(act_dur, (int, float)):
        if abs(act_dur - req_dur) > max(1.5, req_dur * 0.3):
            warnings_list.append(f'时长偏差较大：请求 {req_dur}s，实际 {act_dur}s')
    req_audio = payload.get('generate_audio')
    if req_audio is True and not media.get('has_audio'):
        failures.append('请求有声生成（generate_audio=true），但实际成片无音轨')
    elif req_audio is False and media.get('has_audio'):
        warnings_list.append('请求无声生成（generate_audio=false），但成片仍包含音轨（需核对是否为静音轨）')
    req_fmt = str(payload.get('output_format', '')).lower()
    container = str(media.get('container', '')).lower()
    if req_fmt == 'mov' and 'mov' not in container and 'quicktime' not in container:
        warnings_list.append(f'容器不一致：请求 mov，实际 {container}')
    return failures, warnings_list


def text(value: str = CORE_TEXT) -> dict:
    return {'type': 'text', 'text': value}


def media_item(kind: str, role: str, fixture: str) -> dict:
    return {'type': kind, kind: {'url': {'fixture': fixture}}, 'role': role}


def task(id_: str, name: str, level: int, cost: str, contents: list, group: str = '生成能力', **params) -> dict:
    return {
        'id': id_, 'name': name, 'level': level, 'cost': cost,
        'contents': contents, 'params': params, 'group': group,
    }


TASKS = [
    # Tier 0: 冒烟（快速验证接口可用、有声/无声、负向参数校验）
    task('N01', '越界参数负向校验（duration=999）', 0, '0', [text()], group='接口一致性', duration=999, negative_expect_reject=True),
    task('B02-F', '固定 4 秒 480p 无声文生', 0, '3.36', [text()]),
    task('B02-AUD', '固定 4 秒 480p 有声文生', 0, '3.36', [text(AUDIO_TEXT)], generate_audio=True),
    # Tier 1: 核心（防降配 720p、2.5 智能时长、尾帧、首帧图生、视频编辑）
    task('B02-720', '720p 分辨率防降配核验', 1, '7.56', [text()], resolution='720p'),
    task('B02-A', '智能时长文生（duration=-1）', 1, '12', [text()], duration=-1),
    task('P13', '尾帧返回校验（return_last_frame）', 1, '3.36', [text()], return_last_frame=True),
    task('B03-I', '首帧图生', 1, '3.36', [text(), media_item('image_url', 'first_frame', 'first_image')], ratio='adaptive'),
    task('B08', '视频编辑（edit）', 1, '36', [text('将桌面背景换为淡蓝色，保留主体与原有动作。'), media_item('video_url', 'reference_video', 'mp4')], duration=-1, ratio='adaptive', omni_reference_task_type='edit'),
    # Tier 2: 扩展（2.5 专属 MOV、水印开关、Flash、首尾帧/独立尾帧、720p 三模态、真人、延长、样片转正、素材 ID 探测）
    task('P22-MOV', 'MOV 容器高保真输出', 2, '3.36', [text()], output_format='mov'),
    task('W01-F', '水印开关显式关闭（watermark=false）', 2, '3.36', [text()], watermark=False),
    task('W01-T', '水印开关显式开启（watermark=true）', 2, '3.36', [text()], watermark=True),
    task('B01-F', 'Flash 模型文生', 2, '2.20', [text()], flash=True),
    task('B03-2', '首尾帧过渡', 2, '3.36', [text(), media_item('image_url', 'first_frame', 'first_image'), media_item('image_url', 'last_frame', 'last_image')], ratio='adaptive'),
    task('B03-L', '独立尾帧图生（仅传 last_frame）', 2, '3.36', [text('固定机位，镜头缓慢拉远，最终定格在桌面静物构图。'), media_item('image_url', 'last_frame', 'last_image')], ratio='adaptive'),
    task('B04', '无文字 WebP 首帧', 2, '3.36', [media_item('image_url', 'first_frame', 'webp')], ratio='adaptive'),
    task('B05-720', '720p 图音视频三模态联合参考', 2, '18', [text('参考图片主体、参考视频的镜头节奏和参考音频的声效生成自然过渡画面。'), media_item('image_url', 'reference_image', 'first_image'), media_item('video_url', 'reference_video', 'mp4'), media_item('audio_url', 'reference_audio', 'mp3')], resolution='720p', generate_audio=True, omni_reference_task_type='reference'),
    task('B06', 'MP4 与 MOV 多视频参考', 2, '24', [text('参考第一段的运镜和第二段的主体运动。'), media_item('video_url', 'reference_video', 'mp4'), media_item('video_url', 'reference_video', 'mov')], omni_reference_task_type='reference'),
    task('B07', 'MP3 与 WAV 纯音频参考', 2, '3.36', [text('参考两段音频节奏生成视频。'), media_item('audio_url', 'reference_audio', 'mp3'), media_item('audio_url', 'reference_audio', 'wav')], omni_reference_task_type='reference'),
    task('B09-A', '视频向前延长', 2, '20', [text('在参考视频开头之前增加镜头。'), media_item('video_url', 'reference_video', 'mp4')], ratio='adaptive', omni_reference_task_type='extend'),
    task('B09-B', '视频向后延长', 2, '20', [text('在参考视频结束后继续拍摄。'), media_item('video_url', 'reference_video', 'mp4')], ratio='adaptive', omni_reference_task_type='extend'),
    task('D04-D', '创建标准版样片（draft）', 2, '1.68', [text()], draft=True, generate_audio=False),
    task('D04-F', '样片转 1080p 正式片', 2, '18.71', [{'type': 'draft_task', 'draft_task': {'id': {'dependency': 'D04-D'}}}], resolution='1080p'),
    task('F01', '写实人物纯文生（有声）', 2, '3.36', [text('固定中景镜头，自然窗光下，一位年轻女性在明亮咖啡馆桌前微笑抬头看向镜头，轻轻点头并用温和的中文说：“你好，今天天气真不错。”画面写实自然。')], group='真人支持', generate_audio=True),
    task('F02', '真人照片直传首帧图生', 2, '3.36', [text('固定机位，画面中人物自然微笑并轻微转头，光线柔和自然。'), media_item('image_url', 'first_frame', 'portrait_image')], group='真人支持', ratio='adaptive'),
    task('F03', '真人照片直传主体参考', 2, '3.36', [text('参考图中人物形象，在阳光明媚的公园林荫道上漫步并微笑挥手，中景平稳跟拍。'), media_item('image_url', 'reference_image', 'portrait_image')], group='真人支持', omni_reference_task_type='reference'),
    task('R03-U', '图视频混合参考：公网 URL', 2, '36', [text(), media_item('image_url', 'reference_image', 'first_image'), media_item('video_url', 'reference_video', 'mp4')], duration=15, ratio='21:9', omni_reference_task_type='reference'),
    task('R03-S-PROBE', '素材 ID 引用路由探测（asset:// 占位）', 2, '0', [text('测试素材 ID 引用路由探测。'), {'type': 'image_url', 'image_url': {'url': 'asset://asset-probe-nonexistent-001'}, 'role': 'reference_image'}], group='素材边界', omni_reference_task_type='reference', asset_probe=True),
    task('R03-S', '图视频混合参考：授权资产 ID', 2, '36', [text(), media_item('image_url', 'reference_image', 'image_asset'), media_item('video_url', 'reference_video', 'video_asset')], duration=15, ratio='21:9', omni_reference_task_type='reference'),
]

MANUAL = [
    ('A05', '回调、重试及重复消息', '接口一致性'),
    ('A06', '任务和产物链接有效期', '接口一致性'),
    ('B05', '多图与三模态混合参考审查', '生成能力'),
    ('C01-C05', '素材引用、格式、数量、大小、时长与比例全边界', '素材边界'),
    ('E01-E04', '人工审片、试听、参考绑定与重复性', '画面与音频'),
    ('F01-F04', '写实人物、直传限制、真人授权、素材引用', '真人支持'),
    ('G03', '上游模型来源与官方双边同素材对照', '模型来源'),
    ('R01', '自动参数和固定参数的账单实际对账', '计费回归'),
]


def substitutions(item, cfg: dict, ids: dict):
    if isinstance(item, dict):
        if set(item) == {'fixture'}:
            name = item['fixture']
            value = cfg.get('fixtures', {}).get(name)
            if not isinstance(value, str) or not value.startswith(('https://', 'asset://')):
                raise Problem(f'缺少已授权 HTTPS 素材或 asset ID：{name}')
            return value
        if set(item) == {'dependency'}:
            if item['dependency'] not in ids:
                raise Problem('前置样片尚未成功，因此不创建正式任务')
            return ids[item['dependency']]
        return {k: substitutions(v, cfg, ids) for k, v in item.items()}
    if isinstance(item, list):
        return [substitutions(v, cfg, ids) for v in item]
    return item


def cost(case: dict, cfg: dict) -> D:
    rates = cfg.get('estimated_cost_by_case', {})
    if case['id'] in rates:
        return decimal(rates[case['id']], case['id'] + ' 费用')
    if D(case['cost']) == 0:
        return D(0)
    return (D(case['cost']) * decimal(cfg['units_per_cny'], '每元积分倍率', positive=True)
            * decimal(cfg.get('price_ratio', 1), '刊例倍率', positive=True))


def build_plan(cfg: dict, tier: str, case_ids: list[str] | None = None) -> dict:
    reserve = decimal(cfg.get('reserve_ratio', .3), '预留比例')
    level = LEVELS.index(tier) if tier in LEVELS else 0
    wanted = [c.strip() for c in case_ids if c.strip()] if case_ids else None
    if wanted is not None:
        known = {t['id'] for t in TASKS}
        unknown = [c for c in wanted if c not in known]
        if unknown:
            raise Problem(f'未知用例 ID：{", ".join(unknown)}')
    selected, missing = [], []
    for case in TASKS:
        if wanted is not None:
            if case['id'] not in wanted:
                continue
        elif case['level'] > level:
            continue
        if case['params'].get('flash') and not cfg.get('flash_model'):
            missing.append((case, 'Flash 模型 ID 未配置'))
            continue
        try:
            substitutions(case['contents'], cfg, {'D04-D': 'planned'})
        except Problem as err:
            missing.append((case, str(err)))
            continue
        selected.append(case)
    total = sum((cost(c, cfg) for c in selected), D(0)) * (1 + reserve)
    return dict(
        name='自定义用例' if wanted is not None else tier,
        selected=selected,
        missing=missing,
        amount=total.quantize(D('.01'), rounding=dec.ROUND_UP),
    )


def plans(cfg: dict) -> list[dict]:
    return [build_plan(cfg, name) for name in LEVELS]


def show_plan(cfg: dict, balance, message: str, offer: list[dict], target_tier: str = '冒烟'):
    unit = cfg['unit']
    mode_label = '官方直连（Volcengine Ark）' if cfg.get('mode') == 'official' else '第三方接口'
    print(f'验证模式：{mode_label} | 协议风格：{cfg.get("api_style")} | 目标模型：{cfg.get("model", MODEL)}', flush=True)
    print(f'余额信息：{message}。当前余额：{balance if balance is not None else "未知"} {unit}（仅参考提醒，不阻断执行）', flush=True)
    for p in offer:
        advisory = ''
        if balance is not None and p['amount'] > balance:
            advisory = ' [提醒：余额低于参考估算]'
        print(f'  - {p["name"]}：{len(p["selected"])} 条用例，参考估算 {p["amount"]} {unit}；缺前置素材 {len(p["missing"])} 条{advisory}', flush=True)
    return next((p for p in offer if p['name'] == target_tier), offer[0])


def default_result(group: str, id_: str, name: str, status: str, detail: str, **kwargs) -> dict:
    return dict(id=id_, name=name, group=group, status=status, detail=detail, **kwargs)


def event(out: Path, entry: dict):
    line = {'time': timestamp(), **entry}
    with _IO_LOCK:
        with (out / 'events.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(line, ensure_ascii=False) + '\n')
        seq = f'[{line["index"]}/{line["total"]}] ' if 'index' in line else ''
        print(f'{seq}{line.get("id", "")} {line.get("phase", "")}: {line.get("detail", "")}', flush=True)


def save_summary(out: Path, state: dict):
    with _IO_LOCK:
        pending = out / '.run.json.tmp'
        pending.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
        pending.replace(out / 'run.json')


def numeric_fields(obj, fields: dict) -> dict:
    facts = {}
    for name, path in fields.items():
        value = optional(obj, path)
        if isinstance(value, (bool, int, float)) and (not isinstance(value, float) or math.isfinite(value)):
            facts[name] = value
    return facts


def normalize_status(raw_state, strict: bool) -> tuple[str | None, str | None]:
    """Return (canonical_state, deviation_note)."""
    if not isinstance(raw_state, str) or not raw_state.strip():
        return None, None
    if raw_state in OFFICIAL_STATES:
        return raw_state, None
    if strict:
        return None, f'官方接口返回非标准状态枚举：{raw_state}'
    mapped = STATUS_ALIASES.get(raw_state.strip().lower())
    if mapped:
        return mapped, f'第三方状态枚举偏离官方：返回 "{raw_state}"（已映射为 "{mapped}"）'
    return None, f'未识别的任务状态枚举：{raw_state}'


def build_payload(cfg: dict, case: dict, contents: list, params: dict) -> dict:
    flash = params.pop('flash', False)
    model = cfg.get('flash_model') if flash else cfg.get('model', MODEL)
    defaults = {} if case['id'] == 'D04-F' else {
        'resolution': '480p', 'duration': 4, 'ratio': '16:9', 'generate_audio': False,
    }
    task_type_key = cfg.get('task_type_field', 'omni_reference_task_type')
    if 'omni_reference_task_type' in params and task_type_key != 'omni_reference_task_type':
        params[task_type_key] = params.pop('omni_reference_task_type')
    payload = {'model': model, 'content': contents, **defaults, **params}
    if cfg.get('provider'):
        payload.setdefault('provider', cfg['provider'])
    for k, v in (cfg.get('extra_payload') or {}).items():
        payload.setdefault(k, v)
    return payload


def probe_connection(client: Client, cfg: dict, auto_style: bool = False) -> tuple[dict, list[str]]:
    """Read-only probe tailored to official vs third-party mode. Returns (check_result, discovered_models)."""
    mode = cfg['mode']
    discovered_models: list[str] = []
    notes: list[str] = []
    deviations: list[str] = []

    # 1. For third-party or v1_openai, try /models if configured or auto-detecting
    if mode == 'third-party' and (cfg.get('models_path') or auto_style):
        m_path = cfg.get('models_path') or '/models'
        try:
            m_code, m_obj = client.request('GET', m_path, timeout=12)
            if 200 <= m_code < 300 and isinstance(m_obj, dict) and isinstance(m_obj.get('data'), list):
                all_ids = [str(item.get('id')) for item in m_obj['data'] if isinstance(item, dict) and item.get('id')]
                seedance_ids = [m for m in all_ids if 'seedance' in m.lower()]
                discovered_models = seedance_ids or all_ids[:10]
                notes.append(f'GET {m_path} 返回 {len(all_ids)} 个模型（含 {len(seedance_ids)} 个 Seedance 模型）')
                if auto_style and cfg['api_style'] != 'v1_openai' and '/v1' in urllib.parse.urlsplit(cfg['base_url']).path.lower():
                    apply_style_paths(cfg, 'v1_openai', force=True)
            elif m_code in (401, 403):
                raise Problem(f'只读探活 GET {m_path} 返回 HTTP {m_code}：API Key 无效或无权限')
            else:
                notes.append(f'GET {m_path} 返回 HTTP {m_code}（忽略，继续探测生成路由）')
        except Problem as err:
            if 'HTTP 401' in str(err) or 'HTTP 403' in str(err):
                raise
            notes.append(f'GET {m_path} 探测异常：{err}')

    # 2. Probe task list route
    list_route = cfg.get('list_path') or cfg.get('create_path', '/contents/generations/tasks')
    code, obj = client.request('GET', list_route, query={'page_size': 1}, timeout=12)

    # Auto fallback from v3_ark to v1_openai on 404 for third-party when api_style=auto
    if mode == 'third-party' and auto_style and code == 404 and cfg['api_style'] == 'v3_ark':
        alt_code, alt_obj = client.request('GET', '/videos/generations', query={'page_size': 1}, timeout=12)
        if alt_code != 404:
            apply_style_paths(cfg, 'v1_openai', force=True)
            list_route, code, obj = '/videos/generations', alt_code, alt_obj
            notes.append('自动切换为 OpenAI 兼容路径（/videos/generations）')

    if code in (401, 403):
        brief = format_error_brief(extract_error_summary(obj, client.key))
        raise Problem(f'只读探活 HTTP {code}：请检查 API Key 或权限' + (f'（{brief}）' if brief else ''))

    evidence = {
        'mode': mode,
        'api_style': cfg['api_style'],
        'probe_route': list_route,
        'discovered_models_count': len(discovered_models),
        'discovered_seedance_models': discovered_models[:10],
    }

    if 200 <= code < 300 and isinstance(obj, dict) and isinstance(obj.get('items'), list):
        notes.append(f'GET {list_route} 返回标准 items 列表结构')
        evidence['verified'] = True
        evidence['list_supported'] = True
        return default_result('接口一致性', 'A00-PROBE', '只读探活与协议识别', 'pass', '；'.join(notes), http_status=code, evidence=evidence), discovered_models

    if mode == 'official':
        if code >= 500 or 300 <= code < 400 or code == 429:
            raise Problem(f'官方接口只读探活 HTTP {code}：服务异常或限流')
        deviations.append(f'官方列表探活 GET {list_route} 返回 HTTP {code}，非预期 items 结构')
        evidence['protocol_deviations'] = deviations
        evidence['list_supported'] = False
        return default_result('接口一致性', 'A00-PROBE', '只读探活与协议识别', 'inconclusive', '；'.join(notes + deviations), http_status=code, evidence=evidence), discovered_models

    # Third-party: 404/405/501 on list endpoint is common and must NOT block generation tests
    evidence['list_supported'] = False
    if code in (404, 405, 501):
        deviations.append(f'第三方未开放列表查询 GET {list_route}（HTTP {code}），不阻断生成验证')
    else:
        brief = format_error_brief(extract_error_summary(obj, client.key))
        deviations.append(f'GET {list_route} 返回 HTTP {code}' + (f'（{brief}）' if brief else '') + '，继续执行生成验证')
    evidence['protocol_deviations'] = deviations
    evidence['verified'] = True
    return default_result('接口一致性', 'A00-PROBE', '只读探活与协议识别', 'inconclusive', '；'.join(notes + deviations), http_status=code, evidence=evidence), discovered_models


def check_list_consistency(client: Client, cfg: dict, created_task_id: str, out: Path) -> dict:
    """Official vs third-party task list consistency check (zero cost)."""
    start = time.monotonic()
    mode = cfg['mode']
    list_route = cfg.get('list_path') or cfg.get('create_path', '/contents/generations/tasks')
    try:
        code, obj = client.request('GET', list_route, query={'page_size': 10}, timeout=12)
    except Problem as err:
        return default_result('接口一致性', 'A01-LIST', '任务列表与详情一致性', 'inconclusive', str(err), elapsed_seconds=round(time.monotonic() - start, 2))
    elapsed = round(time.monotonic() - start, 2)
    if code in (404, 405, 501) and mode == 'third-party':
        return default_result(
            '接口一致性', 'A01-LIST', '任务列表与详情一致性', 'blocked',
            f'第三方未开放列表查询接口（HTTP {code}）',
            http_status=code, elapsed_seconds=elapsed,
            evidence={'list_supported': False, 'protocol_deviations': [f'未实现列表查询接口（HTTP {code}）']},
        )
    if not (200 <= code < 300) or not isinstance(obj, dict):
        brief = format_error_brief(extract_error_summary(obj, client.key))
        status = 'fail' if mode == 'official' else 'inconclusive'
        return default_result(
            '接口一致性', 'A01-LIST', '任务列表与详情一致性', status,
            f'列表查询 HTTP {code}' + (f'（{brief}）' if brief else ''),
            http_status=code, elapsed_seconds=elapsed,
        )
    items = obj.get('items') if isinstance(obj.get('items'), list) else obj.get('data') if isinstance(obj.get('data'), list) else None
    if items is None:
        status = 'fail' if mode == 'official' else 'inconclusive'
        return default_result(
            '接口一致性', 'A01-LIST', '任务列表与详情一致性', status,
            '列表接口返回 200，但缺少标准 items 数组',
            http_status=code, elapsed_seconds=elapsed,
            evidence={'protocol_deviations': ['列表响应结构非官方 items 格式']},
        )
    found = any(isinstance(it, dict) and str(it.get('id', '')) == created_task_id for it in items)
    ev = {'list_count': len(items), 'created_task_visible': found, 'verified': found}
    if found:
        return default_result('接口一致性', 'A01-LIST', '任务列表与详情一致性', 'pass', f'列表返回 {len(items)} 条记录，已检索到刚创建的任务', http_status=code, elapsed_seconds=elapsed, evidence=ev)
    return default_result('接口一致性', 'A01-LIST', '任务列表与详情一致性', 'inconclusive', f'列表返回 {len(items)} 条记录，但未命中刚创建的任务（可能存在延迟或分页排序差异）', http_status=code, elapsed_seconds=elapsed, evidence=ev)


def try_cancel_task(client: Client, cfg: dict, task_id: str) -> str:
    del_tmpl = cfg.get('delete_path') or cfg.get('query_path')
    if not del_tmpl or '{id}' not in del_tmpl:
        return '未配置取消路径'
    route = del_tmpl.replace('{id}', urllib.parse.quote(task_id, safe=''))
    try:
        code, _ = client.request('DELETE', route, timeout=10)
        return f'已尝试取消（DELETE HTTP {code}）'
    except Problem:
        return '尝试取消请求失败'


def execute(client: Client, cfg: dict, case: dict, ids: dict, out: Path, index: int, total: int,
            download_media: bool = True, keep_media: bool = False) -> dict:
    start = time.monotonic()
    id_, name = case['id'], case['name']
    mode = cfg['mode']
    strict = (mode == 'official')

    def log(phase: str, detail: str):
        event(out, dict(id=id_, index=index, total=total, phase=phase, detail=detail))

    def finish(status: str, detail: str, **kwargs) -> dict:
        r = default_result(
            case['group'], id_, name, status, detail,
            elapsed_seconds=round(time.monotonic() - start, 2), **kwargs,
        )
        log(status, detail)
        return r

    params = dict(case['params'])
    negative_expect_reject = bool(params.pop('negative_expect_reject', False))
    asset_probe = bool(params.pop('asset_probe', False))
    try:
        contents = substitutions(case['contents'], cfg, ids)
    except Problem as err:
        return finish('blocked', str(err))

    payload = build_payload(cfg, case, contents, params)
    req_model = payload['model']
    create_path = cfg.get('create_path', '/contents/generations/tasks')
    log('创建任务', f'{name}（{create_path}）')

    try:
        status, obj = client.request('POST', create_path, payload, timeout=25)
    except Problem as err:
        return finish('inconclusive', f'{err}；请求结果未知', stop_run=False)

    # Special handling for zero-cost asset:// reference routing probe
    if asset_probe:
        err_info = extract_error_summary(obj, client.key)
        brief = format_error_brief(err_info)
        msg_l = (err_info.get('error_message') or '').lower()
        if status in (401, 403):
            return finish('fail', f'鉴权失败 HTTP {status}（{brief}）', http_status=status, evidence=err_info, stop_run=True)
        if 400 <= status < 500:
            if 'unavailable' in msg_l or 'not supported' in msg_l or 'unsupported' in msg_l:
                ev = {
                    'verified': False, 'asset_reference_supported': False, **err_info,
                    'protocol_deviations': [f'该模型不支持 asset:// 素材 ID 引用（{brief}）'],
                }
                return finish('fail', f'模型不支持素材 ID 引用 HTTP {status}（{brief}）', http_status=status, evidence=ev)
            if 'not found' in msg_l or 'does not exist' in msg_l or 'invalid asset' in msg_l:
                ev = {'verified': True, 'asset_reference_supported': True, **err_info}
                return finish('pass', f'asset:// 资产查询链路已打通（占位 ID 返回不存在 HTTP {status}：{brief}）', http_status=status, evidence=ev)
            return finish('inconclusive', f'素材 ID 探测返回 HTTP {status}（{brief}），需结合真实资产 ID 复核', http_status=status, evidence=err_info or None)
        if 200 <= status < 300:
            raw_tid, _, _ = first_pointer(obj, cfg.get('id_pointer', '/id'), FALLBACK_POINTERS['id'], strict=False)
            cancel_note = try_cancel_task(client, cfg, str(raw_tid)) if raw_tid is not None else ''
            ev = {'verified': False, 'protocol_deviations': ['占位 asset:// ID 未被校验直接创建了任务']}
            return finish('fail', f'异常：无效占位 asset:// 未被拒收（HTTP {status}）；{cancel_note}', http_status=status, evidence=ev)
        return finish('inconclusive', f'素材 ID 探测返回非预期 HTTP {status}', http_status=status, evidence=err_info or None)

    # Special handling for negative parameter boundary check (e.g. N01 duration=999)
    if negative_expect_reject:
        if 400 <= status < 500 and status not in (401, 403):
            err_info = extract_error_summary(obj, client.key)
            brief = format_error_brief(err_info)
            ev = {'verified': True, 'rejected_as_expected': True, **err_info}
            if status == 402:
                ev['protocol_deviations'] = ['越界参数（duration=999）先触发网关预扣费不足 HTTP 402，而非参数范围校验 HTTP 400']
            return finish('pass', f'非法参数被同步拒收 HTTP {status}' + (f'（{brief}）' if brief else ''), http_status=status, evidence=ev)
        if status in (401, 403):
            err_info = extract_error_summary(obj, client.key)
            return finish('fail', f'鉴权失败 HTTP {status}（{format_error_brief(err_info)}）', http_status=status, evidence=err_info, stop_run=True)
        if 200 <= status < 300:
            raw_tid, _, _ = first_pointer(obj, cfg.get('id_pointer', '/id'), FALLBACK_POINTERS['id'], strict=False)
            cancel_note = try_cancel_task(client, cfg, str(raw_tid)) if raw_tid is not None else ''
            ev = {
                'verified': False, 'rejected_as_expected': False,
                'protocol_deviations': ['接口静默忽略非法越界参数（duration=999）并创建了任务'],
            }
            return finish('fail', f'异常：非法参数未被拒收（HTTP {status}）；{cancel_note}', http_status=status, evidence=ev)
        return finish('inconclusive', f'负向校验返回非预期 HTTP {status}', http_status=status)

    # Normal positive cases: handle non-2xx create responses
    if not (200 <= status < 300):
        err_info = extract_error_summary(obj, client.key)
        brief = format_error_brief(err_info)
        # Only stop the whole run on clear auth/account hard blocks (401/403/402)
        fatal = status in (401, 402, 403)
        reason = f'创建失败 HTTP {status}' + (f'（{brief}）' if brief else '')
        if fatal:
            reason += '；鉴权或账户硬限制，停止后续任务'
        res_status = 'inconclusive' if status >= 500 or status == 429 else 'fail'
        return finish(res_status, reason, http_status=status, evidence=err_info or None, stop_run=fatal)

    deviations: list[str] = []
    raw_tid, tid_ptr, tid_fb = first_pointer(obj, cfg.get('id_pointer', '/id'), FALLBACK_POINTERS['id'], strict=strict)
    if tid_fb and tid_ptr:
        deviations.append(f'任务 ID 路径偏离官方：使用 {tid_ptr} 而非 {cfg.get("id_pointer", "/id")}')
    task_id = str(raw_tid) if isinstance(raw_tid, (str, int)) and not isinstance(raw_tid, bool) else None
    if not task_id or not re.fullmatch(r'[A-Za-z0-9._~:/-]{1,256}', task_id):
        return finish('fail' if strict else 'inconclusive', '创建返回 2xx 但缺少可查询的任务 ID', http_status=status, evidence={'protocol_deviations': deviations} if deviations else None)

    query_tmpl = cfg.get('query_path', '/contents/generations/tasks/{id}')
    route = query_tmpl.replace('{id}', urllib.parse.quote(task_id, safe=''))
    poll_timeout = cfg.get('poll_timeout_seconds', 300)
    interval = cfg.get('poll_interval_seconds', 5)
    deadline = time.monotonic() + poll_timeout
    last_state = None
    first_running_at = None
    consecutive_errors = 0

    while time.monotonic() < deadline:
        try:
            q_status, q_obj = client.request('GET', route, timeout=max(0.2, min(20, deadline - time.monotonic())))
            consecutive_errors = 0
        except Problem as err:
            consecutive_errors += 1
            if consecutive_errors >= 3:
                return finish('inconclusive', f'连续轮询异常（{err}）；任务可能仍在服务端执行')
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
            continue

        if not (200 <= q_status < 300):
            err_info = extract_error_summary(q_obj, client.key)
            brief = format_error_brief(err_info)
            if q_status in (401, 403):
                return finish('fail', f'查询鉴权失败 HTTP {q_status}（{brief}）', http_status=q_status, evidence=err_info, stop_run=True)
            consecutive_errors += 1
            if consecutive_errors >= 3 or q_status == 404:
                return finish('fail' if q_status == 404 else 'inconclusive', f'查询失败 HTTP {q_status}' + (f'（{brief}）' if brief else ''), http_status=q_status, evidence=err_info or None)
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
            continue

        raw_state, st_ptr, st_fb = first_pointer(q_obj, cfg.get('status_pointer', '/status'), FALLBACK_POINTERS['status'], strict=strict)
        if st_fb and st_ptr:
            note = f'状态字段路径偏离官方：使用 {st_ptr} 而非 {cfg.get("status_pointer", "/status")}'
            if note not in deviations:
                deviations.append(note)
        state, st_dev = normalize_status(raw_state, strict=strict)
        if st_dev and st_dev not in deviations:
            deviations.append(st_dev)
        if state is None:
            return finish(
                'fail' if strict else 'inconclusive',
                st_dev or '查询响应未包含有效状态字段',
                http_status=q_status,
                evidence={'protocol_deviations': deviations} if deviations else None,
            )

        if state != last_state:
            log('轮询状态', f'{state}' + (f'（原始：{raw_state}）' if raw_state != state else ''))
            if state == 'running' and first_running_at is None:
                first_running_at = time.monotonic()
            last_state = state

        if state in OFFICIAL_TERMINAL:
            facts = numeric_fields(q_obj, {
                'duration_echo': '/duration',
                'generate_audio_echo': '/generate_audio',
                'watermark_echo': '/watermark',
                'seed': '/seed',
            })
            if 'watermark' in payload and 'watermark_echo' not in facts:
                deviations.append(f'请求显式传入 watermark={payload["watermark"]}，但响应未回显 watermark 字段（需抽帧/人工核验成片水印是否生效）')
            usage_val, usage_ptr, _ = first_pointer(q_obj, '/usage/completion_tokens', FALLBACK_POINTERS['usage_tokens'], strict=strict)
            if isinstance(usage_val, (int, float)) and not isinstance(usage_val, bool) and math.isfinite(usage_val):
                facts['usage_tokens'] = usage_val
                if usage_ptr and usage_ptr != '/usage/completion_tokens':
                    deviations.append(f'用量字段路径偏离官方：使用 {usage_ptr}')
            elif strict and state == 'succeeded':
                deviations.append('官方成功终态缺少 /usage/completion_tokens')

            model_echo, _, _ = first_pointer(q_obj, '/model', FALLBACK_POINTERS['model_echo'], strict=False)
            if isinstance(model_echo, str) and model_echo.strip():
                facts['model_echo'] = model_echo
                if model_echo != req_model:
                    deviations.append(f'响应 model 回显不一致：请求 "{req_model}"，回显 "{model_echo}"')

            facts['task_status'] = state
            if raw_state != state:
                facts['raw_task_status'] = raw_state
            if first_running_at is not None:
                facts['queue_seconds'] = round(first_running_at - start, 2)
                facts['run_seconds'] = round(time.monotonic() - first_running_at, 2)

            if state != 'succeeded':
                err_info = extract_error_summary(q_obj, client.key)
                facts.update(err_info)
                if deviations:
                    facts['protocol_deviations'] = deviations
                brief = format_error_brief(err_info)
                return finish('fail', f'任务终态 {state}' + (f'（{brief}）' if brief else ''), http_status=q_status, evidence=facts)

            url_val, url_ptr, url_fb = first_pointer(q_obj, cfg.get('video_url_pointer', '/content/video_url'), FALLBACK_POINTERS['video_url'], strict=strict)
            if url_fb and url_ptr:
                deviations.append(f'视频链接路径偏离官方：使用 {url_ptr} 而非 {cfg.get("video_url_pointer", "/content/video_url")}')
            has_url = isinstance(url_val, str) and bool(url_val.strip())
            facts['result_url_present'] = has_url
            if not has_url:
                if deviations:
                    facts['protocol_deviations'] = deviations
                return finish('fail', '任务成功终态但缺少产物链接字段', http_status=q_status, evidence=facts)

            media_host = urllib.parse.urlsplit(url_val.strip()).hostname or ''
            if media_host:
                facts['video_url_host'] = media_host
                is_official_media_host = bool(OFFICIAL_MEDIA_HOST_RE.search(media_host))
                facts['video_url_is_official_domain'] = is_official_media_host
                if not is_official_media_host and media_host not in ('localhost', '127.0.0.1', '::1'):
                    deviations.append(f'产物视频资源域名非官方域名（实测：{media_host}），疑似第三方转存、代理或非官方上游')

            if payload.get('return_last_frame') is True:
                lf_val, _, _ = first_pointer(q_obj, '/content/last_frame_url', FALLBACK_POINTERS['last_frame_url'], strict=strict)
                facts['last_frame_url_present'] = isinstance(lf_val, str) and bool(lf_val.strip())
                if not facts['last_frame_url_present']:
                    deviations.append('请求 return_last_frame=true，但响应未返回 last_frame_url')

            with _IO_LOCK:
                ids[id_] = task_id

            # Optional real media download + ffprobe spec check
            spec_failures: list[str] = []
            spec_warnings: list[str] = []
            if download_media:
                log('核验成片', '下载成片并用 ffprobe 校验规格')
                media_dir = out / 'media'
                tmp_path = None
                try:
                    if keep_media:
                        media_dir.mkdir(parents=True, exist_ok=True)
                        ext = 'mov' if payload.get('output_format') == 'mov' else 'mp4'
                        dest = media_dir / f'{id_}.{ext}'
                    else:
                        fd, tmp_name = tempfile.mkstemp(prefix=f'seedance-{id_}-', suffix='.mp4')
                        os.close(fd)
                        tmp_path = Path(tmp_name)
                        dest = tmp_path
                    size_bytes = client.download_media(url_val.strip(), dest)
                    facts['downloaded_bytes'] = size_bytes
                    media_info = probe_media_ffprobe(dest)
                    if media_info is not None:
                        facts['media'] = media_info
                        spec_failures, spec_warnings = verify_media_specs(media_info, payload)
                        if media_info.get('decode_ok'):
                            facts['output_verified'] = True
                            facts['output_count'] = 1
                            facts['elapsed_scope'] = 'end_to_end'
                            # Approximate official token formula check for pure T2V
                            w, h, fps, dur = (
                                media_info.get('width'), media_info.get('height'),
                                media_info.get('fps'), media_info.get('actual_duration'),
                            )
                            if (isinstance(w, int) and isinstance(h, int)
                                    and isinstance(fps, (int, float)) and isinstance(dur, (int, float))
                                    and 'usage_tokens' in facts and not any(c.get('type') == 'video_url' for c in contents)):
                                expected_tok = max(1, round(w * h * fps * dur / 1024))
                                facts['expected_tokens_approx'] = expected_tok
                                facts['token_ratio'] = round(facts['usage_tokens'] / expected_tok, 2)
                    else:
                        facts['output_verified'] = True
                        facts['output_count'] = 1
                        facts['elapsed_scope'] = 'end_to_end'
                        spec_warnings.append('本机未安装 ffprobe，仅核验成片可下载非空')
                except Problem as err:
                    spec_failures.append(str(err))
                finally:
                    if tmp_path is not None and tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass

            if spec_warnings:
                facts['spec_warnings'] = spec_warnings
            if deviations:
                facts['protocol_deviations'] = deviations
            if payload.get('return_last_frame') is True and not facts.get('last_frame_url_present'):
                spec_failures.append('未返回尾帧链接 last_frame_url')

            if spec_failures:
                facts['verified'] = False
                facts['spec_failures'] = spec_failures
                return finish('fail', '接口返回成功但成片核验未通过：' + '；'.join(spec_failures), http_status=q_status, evidence=facts)

            facts['verified'] = True
            media_brief = ''
            m = facts.get('media')
            if isinstance(m, dict) and m.get('decode_ok'):
                media_brief = f'；实测 {m.get("width")}x{m.get("height")} {m.get("actual_duration")}s {m.get("fps")}fps ' + (
                    f'有声({m.get("audio_codec")})' if m.get('has_audio') else '无音轨'
                )
            dev_brief = f'；协议差异 {len(deviations)} 项' if deviations else ''
            warn_brief = f'；提示：{"；".join(spec_warnings)}' if spec_warnings else ''
            detail = (
                f'成功终态且成片已核验{media_brief}{dev_brief}{warn_brief}'
                if facts.get('output_verified')
                else f'成功终态且包含产物链接（未下载解码）{dev_brief}'
            )
            return finish('pass', detail, http_status=q_status, evidence=facts)

        time.sleep(min(interval, max(0, deadline - time.monotonic())))

    return finish('inconclusive', f'超过轮询上限（{poll_timeout}s），任务可能仍在服务端执行')


def run_stress(client: Client, cfg: dict, count: int, out: Path, download_media: bool = False) -> dict:
    """Run N concurrent lightweight smoke tasks to evaluate concurrency & rate limits."""
    start = time.monotonic()
    smoke_case = next(c for c in TASKS if c['id'] == 'B02-F')
    event(out, dict(phase='并发压测', detail=f'启动 {count} 路并发压测（480p 4s 无声）'))

    def worker(i: int):
        c = dict(smoke_case, id=f'S{i:02d}', name=f'并发压测 #{i}', group='速度与稳定性')
        return execute(client, cfg, c, {}, out, i, count, download_media=download_media, keep_media=False)

    sub_results = []
    with ThreadPoolExecutor(max_workers=min(count, 16)) as pool:
        futures = [pool.submit(worker, i) for i in range(1, count + 1)]
        for fut in as_completed(futures):
            sub_results.append(fut.result())

    succeeded = [r for r in sub_results if r['status'] == 'pass']
    rate_limited = sum(1 for r in sub_results if r.get('http_status') == 429)
    latencies = sorted(r['elapsed_seconds'] for r in succeeded if isinstance(r.get('elapsed_seconds'), (int, float)))
    p50 = round(statistics.median(latencies), 2) if latencies else None
    p90 = round(latencies[min(len(latencies) - 1, int(math.ceil(len(latencies) * 0.9)) - 1)], 2) if latencies else None
    ev = {
        'concurrency': count,
        'succeeded': len(succeeded),
        'failed_or_other': count - len(succeeded),
        'rate_limited_429': rate_limited,
        'p50_seconds': p50,
        'p90_seconds': p90,
        'verified': len(succeeded) == count,
    }
    status = 'pass' if len(succeeded) == count else ('inconclusive' if succeeded else 'fail')
    detail = f'{count} 路并发：成功 {len(succeeded)}/{count}，429 限流 {rate_limited} 次' + (
        f'，P50={p50}s，P90={p90}s' if p50 is not None else ''
    )
    return default_result(
        '速度与稳定性', 'G01-STRESS', f'{count} 路并发压测', status, detail,
        elapsed_seconds=round(time.monotonic() - start, 2), evidence=ev,
    )


def load_config(path: str) -> dict:
    try:
        cfg = json.loads(Path(path).read_text(encoding='utf-8'))
        assert isinstance(cfg, dict) and isinstance(cfg['base_url'], str) and isinstance(cfg.get('unit', 'CNY'), str)
        assert 'api_key' not in cfg and 'token' not in cfg, '不要将 Key 或 token 保存到配置文件'
        assert isinstance(cfg.get('fixtures', {}), dict)
        assert cfg.get('task_type_field', 'omni_reference_task_type') in {'omni_reference_task_type', 'reference_task_type'}
        if 'query_path' in cfg:
            assert isinstance(cfg['query_path'], str) and cfg['query_path'].count('{id}') == 1
        for field, default, low, high in [('poll_timeout_seconds', 300, 1, 1800), ('poll_interval_seconds', 5, .05, 60)]:
            assert type(cfg.get(field, default)) in (int, float) and low <= cfg.get(field, default) <= high
        cfg.setdefault('unit', 'CNY')
        cfg.setdefault('units_per_cny', 1)
        return cfg
    except (OSError, ValueError, TypeError, KeyError, AssertionError) as err:
        raise Problem('配置文件无效；请检查示例、字段类型与凭证存放方式') from err


def parse_headers(items: list[str] | None) -> dict:
    headers = {}
    for raw in items or []:
        if ':' not in raw:
            raise Problem(f'自定义请求头格式无效（应为 Key: Value）：{raw}')
        k, v = raw.split(':', 1)
        k, v = k.strip(), v.strip()
        if not k or k.lower() == 'authorization':
            raise Problem('请通过 SEEDANCE_API_KEY 或终端输入传递鉴权 Key，不要放到 --header')
        headers[k] = v
    return headers


def build_runtime_config(args) -> tuple[dict, bool]:
    """Build merged runtime config and return (cfg, is_auto_api_style)."""
    cfg: dict = {'unit': 'CNY', 'units_per_cny': 1}
    if getattr(args, 'config', None):
        existing = load_config(args.config)
        cfg.update(existing)
    if getattr(args, 'base_url', None):
        base = normalized_base(args.base_url)
        if getattr(args, 'config', None) and normalized_base(cfg['base_url']) != base:
            raise Problem('配置的 Base URL 与本次地址不同；未发送 Key')
        cfg['base_url'] = base
    elif 'base_url' in cfg:
        cfg['base_url'] = normalized_base(cfg['base_url'])
    else:
        raise Problem('请提供 --base-url 或包含 base_url 的 --config')

    if getattr(args, 'model', None) is not None:
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}', args.model):
            raise Problem('Model ID 格式无效；未发送请求')
        cfg['model'] = args.model
    if getattr(args, 'provider', None):
        cfg['provider'] = args.provider.strip()
    extra_headers = parse_headers(getattr(args, 'header', None))
    if extra_headers:
        cfg['extra_headers'] = {**(cfg.get('extra_headers') or {}), **extra_headers}

    req_mode = getattr(args, 'mode', None) or cfg.get('mode', 'auto')
    cfg['mode'] = detect_mode(cfg['base_url'], req_mode)

    req_style = getattr(args, 'api_style', None) or cfg.get('api_style', 'auto')
    has_explicit_paths = bool(getattr(args, 'config', None) and 'create_path' in load_config(args.config))
    is_auto_style = (req_style == 'auto' and not has_explicit_paths)
    style = detect_api_style(cfg['base_url'], cfg['mode'], req_style, cfg)
    apply_style_paths(cfg, style, force=not has_explicit_paths)
    return cfg, is_auto_style


def run_suite(args, cfg: dict, client: Client, plan: dict, balance, balance_msg: str,
              probe_result: dict | None = None, discovered_models: list[str] | None = None) -> int:
    if not plan['selected'] and not getattr(args, 'stress', 0):
        raise Problem('没有可执行的测试用例；请检查 --tier / --cases 或素材配置')

    # Advisory balance / budget warning (NEVER blocks execution)
    notes = [
        f'验证模式：{"官方直连（Volcengine Ark）" if cfg["mode"] == "official" else "第三方接口"}（协议风格：{cfg["api_style"]}）',
        balance_msg,
        '费用估算仅供前期参考，不阻断执行；实际扣费以供应商账单为准。',
    ]
    if balance is not None and balance < plan['amount']:
        warn = f'提醒：当前余额 {balance} {cfg["unit"]} 低于本次参考估算 {plan["amount"]} {cfg["unit"]}，已按要求继续执行。'
        print(f'⚠️  {warn}', flush=True)
        notes.append(warn)
    elif balance is None:
        notes.append('余额未知，已按要求直接继续执行验证。')

    out_str = getattr(args, 'out', None) or str(Path('runs') / f'{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}')
    out = Path(out_str)
    try:
        out.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise Problem('输出目录已存在，请使用新目录以避免覆盖证据') from None
    print(f'报告与实时日志目录：{out}', flush=True)

    # Auto-select discovered Seedance model if user omitted --model in third-party mode
    if not cfg.get('model') and discovered_models:
        seedance_hit = next((m for m in discovered_models if 'seedance' in m.lower()), None)
        if seedance_hit:
            cfg['model'] = seedance_hit
            notes.append(f'未显式指定 Model ID，已从 /models 自动选用：{seedance_hit}')
            print(f'ℹ️  未指定 --model，自动选用探活发现的模型：{seedance_hit}', flush=True)

    state = dict(
        title=f'Seedance 接口验收报告（{"官方直连" if cfg["mode"] == "official" else "第三方接入"}）',
        started_at=timestamp(),
        base_host=client.host,
        mode=cfg['mode'],
        api_style=cfg['api_style'],
        provider=cfg.get('provider'),
        model=cfg.get('model', MODEL),
        baseline_model=MODEL,
        stage='执行中',
        notes=notes,
        plan=dict(
            name=plan['name'],
            total=str(plan['amount']),
            unit=cfg['unit'],
            balance=None if balance is None else str(balance),
            selected_count=len(plan['selected']),
        ),
        results=[],
    )
    if probe_result is not None:
        state['results'].append(probe_result)
    state['results'].append(default_result(
        '接口一致性', 'A00-BAL', '余额提醒检查',
        'pass' if balance is not None else 'inconclusive',
        balance_msg + (f'（当前余额 {balance} {cfg["unit"]}）' if balance is not None else ''),
        evidence={'verified': balance is not None, 'balance': None if balance is None else str(balance), 'estimated': str(plan['amount'])},
    ))
    save_summary(out, state)
    event(out, dict(phase='开始', detail=f'模式={cfg["mode"]} 风格={cfg["api_style"]} 用例数={len(plan["selected"])} 参考估算={plan["amount"]} {cfg["unit"]}'))

    download_media = not getattr(args, 'no_download', False)
    keep_media = bool(getattr(args, 'keep_media', False))
    concurrency = max(1, int(getattr(args, 'concurrency', 1) or 1))
    stop = False
    ids: dict[str, str] = {}

    # Split dependent cases (D04-F depends on D04-D) from independent ones
    selected = list(plan['selected'])
    total = len(selected)
    try:
        if concurrency == 1:
            for i, case in enumerate(selected, 1):
                if stop:
                    r = default_result(case['group'], case['id'], case['name'], 'skipped', '前序出现鉴权/账户硬限制，停止继续执行')
                    event(out, dict(id=case['id'], index=i, total=total, phase='skipped', detail=r['detail']))
                else:
                    r = execute(client, cfg, case, ids, out, i, total, download_media=download_media, keep_media=keep_media)
                    stop = r.pop('stop_run', False)
                state['results'].append(r)
                save_summary(out, state)
        else:
            # Run negative check first if present, then independent cases concurrently, then dependent cases
            first_wave = [c for c in selected if c['id'] == 'N01']
            dep_wave = [c for c in selected if c['id'] == 'D04-F']
            main_wave = [c for c in selected if c['id'] not in ('N01', 'D04-F')]
            idx = 0
            for case in first_wave:
                idx += 1
                r = execute(client, cfg, case, ids, out, idx, total, download_media=download_media, keep_media=keep_media)
                stop = r.pop('stop_run', False)
                state['results'].append(r)
                save_summary(out, state)
            if not stop and main_wave:
                with ThreadPoolExecutor(max_workers=min(concurrency, len(main_wave))) as pool:
                    fut_map = {}
                    for case in main_wave:
                        idx += 1
                        fut_map[pool.submit(execute, client, cfg, case, ids, out, idx, total, download_media, keep_media)] = case
                    for fut in as_completed(fut_map):
                        r = fut.result()
                        if r.pop('stop_run', False):
                            stop = True
                        state['results'].append(r)
                        save_summary(out, state)
            for case in dep_wave:
                idx += 1
                if stop:
                    r = default_result(case['group'], case['id'], case['name'], 'skipped', '前序出现鉴权/账户硬限制，跳过依赖用例')
                else:
                    r = execute(client, cfg, case, ids, out, idx, total, download_media=download_media, keep_media=keep_media)
                    r.pop('stop_run', False)
                state['results'].append(r)
                save_summary(out, state)

        # Post-run zero-cost task list consistency check using first created task ID
        if not stop and ids:
            first_tid = next(iter(ids.values()))
            list_res = check_list_consistency(client, cfg, first_tid, out)
            state['results'].append(list_res)
            event(out, dict(id=list_res['id'], phase=list_res['status'], detail=list_res['detail']))
            save_summary(out, state)

        # Optional stress concurrency test
        stress_n = int(getattr(args, 'stress', 0) or 0)
        if not stop and stress_n > 0:
            stress_res = run_stress(client, cfg, stress_n, out, download_media=False)
            state['results'].append(stress_res)
            event(out, dict(id=stress_res['id'], phase=stress_res['status'], detail=stress_res['detail']))
            save_summary(out, state)

    except KeyboardInterrupt:
        state['notes'].append('用户中断本地执行；服务端已提交任务可能继续运行。')
        stop = True
    finally:
        recorded = {r['id'] for r in state['results']}
        missing = {c['id']: why for c, why in plan['missing']}
        for case in TASKS:
            cid = case['id']
            if cid not in recorded:
                state['results'].append(default_result(
                    case['group'], cid, case['name'],
                    'blocked' if cid in missing else 'skipped',
                    missing.get(cid, '未纳入本次所选档位'),
                ))
        for cid, cname, cgroup in MANUAL:
            state['results'].append(default_result(cgroup, cid, cname, 'manual', '需另行人工审片、官方同素材对照或账单复核'))
        state['stage'] = '因鉴权/账户硬限制中止' if stop else '自动验证已完成'
        state['finished_at'] = timestamp()
        save_summary(out, state)
        result = render_report(state, out, html_only=getattr(args, 'html_only', False))
        event(out, dict(phase='生成报告', detail=json.dumps(result, ensure_ascii=False)))

    return int(stop or any(r['status'] == 'fail' for r in state['results']))


def cmd_verify(args) -> int:
    cfg, is_auto_style = build_runtime_config(args)
    client = Client(cfg, secret())
    print(f'连接目标：{client.host}（模式：{cfg["mode"]}，协议：{cfg["api_style"]}）', flush=True)
    probe_res, discovered = probe_connection(client, cfg, auto_style=is_auto_style)
    print(f'探活结果：{probe_res["detail"]}', flush=True)
    balance, bal_msg = read_balance(client, cfg)
    offer = plans(cfg)
    case_ids = args.cases.split(',') if getattr(args, 'cases', None) else None
    tier = getattr(args, 'tier', None) or '冒烟'
    if getattr(args, 'stress_only', False):
        if not int(getattr(args, 'stress', 0) or 0):
            raise Problem('使用 --stress-only 时必须同时指定 --stress <并发数>')
        plan = dict(name='仅并发压测', selected=[], missing=[], amount=D('0.00'))
    else:
        plan = build_plan(cfg, tier, case_ids=case_ids)
    show_plan(cfg, balance, bal_msg, offer, target_tier=tier)
    if getattr(args, 'preflight_only', False) or getattr(args, 'dry_run', False):
        print('只读检查完成，未创建生成任务。', flush=True)
        return 0
    return run_suite(args, cfg, client, plan, balance, bal_msg, probe_result=probe_res, discovered_models=discovered)


def add_common_verify_args(cmd: argparse.ArgumentParser, require_base: bool = False):
    cmd.add_argument('--base-url', required=require_base, help='API Base URL（如 https://ark.cn-beijing.volces.com/api/v3 或 https://provider.example/v1）')
    cmd.add_argument('--model', help='Model ID（官方默认 doubao-seedance-2-5-260628；第三方可不填以尝试从 /models 探测）')
    cmd.add_argument('--provider', help='可选：多上游第三方网关通道名（如 mijing、chinamobile、MegaVolcengine）')
    cmd.add_argument('--mode', choices=MODES, default='auto', help='验证模式：auto（自动识别官方/第三方）、official、third-party')
    cmd.add_argument('--api-style', choices=API_STYLES, default='auto', help='协议风格：auto、v3_ark、v1_openai')
    cmd.add_argument('--tier', choices=LEVELS, default='冒烟', help='验证档位：冒烟（默认）、核心、扩展')
    cmd.add_argument('--cases', help='可选：逗号分隔的指定用例 ID（如 N01,B02-F,B02-AUD,B02-720）')
    cmd.add_argument('--concurrency', type=int, default=1, help='用例并发数（默认 1）')
    cmd.add_argument('--stress', type=int, default=0, help='可选：附加 N 路并发压测（如 --stress 4）')
    cmd.add_argument('--stress-only', action='store_true', help='仅运行 --stress 并发压测，跳过常规用例')
    cmd.add_argument('--header', action='append', help='可选：附加请求头，格式 "Key: Value"，可重复指定')
    cmd.add_argument('--config', help='可选：高级 JSON 配置文件（余额映射、素材 fixtures 等）')
    cmd.add_argument('--preflight-only', '--dry-run', dest='preflight_only', action='store_true', help='仅做只读探活与计划检查，不创建任务')
    cmd.add_argument('--no-download', action='store_true', help='不下载成片，仅验接口终态与链接字段')
    cmd.add_argument('--keep-media', action='store_true', help='保留下载的成片到 <out>/media/ 目录')
    cmd.add_argument('--out', help='可选：自定义输出目录（默认 runs/<timestamp>-<id>）')
    cmd.add_argument('--html-only', action='store_true', help='仅输出 HTML，不调用 Chrome 打印 PDF')
    cmd.add_argument('--yes', '--confirm', dest='yes', action='store_true', help='兼容参数；默认直接执行，无需二次确认')


def main() -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)

    v = sub.add_parser('verify', help='直接传入 Base URL（与 SEEDANCE_API_KEY）验证官方或第三方 Seedance 接口')
    add_common_verify_args(v, require_base=False)

    c = sub.add_parser('connect', help='verify 的兼容别名')
    add_common_verify_args(c, require_base=True)

    pf = sub.add_parser('preflight', help='只读探活与计划检查（兼容旧命令）')
    add_common_verify_args(pf, require_base=False)

    rn = sub.add_parser('run', help='执行验证套件（兼容旧命令）')
    add_common_verify_args(rn, require_base=False)
    rn.add_argument('--max-spend', help='已改为仅参考字段，不再阻断执行')
    rn.add_argument('--allow-unknown-balance', action='store_true', help='兼容参数（默认允许未知余额直接执行）')

    rep = sub.add_parser('report', help='从已有脱敏 run.json 离线重建报告')
    rep.add_argument('--run-json', required=True)
    rep.add_argument('--out', required=True)
    rep.add_argument('--html-only', action='store_true')

    args = parser.parse_args()
    try:
        if args.action == 'report':
            out = Path(args.out)
            out.mkdir(parents=True, exist_ok=False)
            run_data = json.loads(Path(args.run_json).read_text(encoding='utf-8'))
            result = render_report(run_data, out, html_only=args.html_only)
            print(json.dumps(result, ensure_ascii=False))
            return int('error' in result)
        if args.action == 'preflight':
            args.preflight_only = True
        return cmd_verify(args)
    except KeyRequired as err:
        print(f'停止：{err}', file=sys.stderr)
        return 3
    except Problem as err:
        print(f'停止：{err}', file=sys.stderr)
        return 2
    except (KeyError, TypeError, ValueError, OSError, dec.InvalidOperation):
        print('停止：配置、报告输入或文件操作无效；未输出敏感字段。', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
