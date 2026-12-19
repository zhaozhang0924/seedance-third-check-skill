#!/usr/bin/env python3
"""Run budget-gated, user-authorized Seedance API acceptance checks."""
import argparse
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
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import warnings

from report import render_report

D = dec.Decimal
LEVELS = ('冒烟', '核心', '扩展')
TERMINAL = {'succeeded', 'failed', 'expired', 'cancelled'}
STATES = TERMINAL | {'queued', 'running'}
MODEL = 'doubao-seedance-2-5-260628'
FLASH = 'doubao-seedance-2-5-flash-261115'
CORE_TEXT = '固定机位。白色桌上的木质积木轻微转动，背景简洁，无对白。'


class Problem(Exception):
    pass


class KeyRequired(Problem):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def timestamp():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def decimal(value, label, positive=False):
    try:
        v = D(str(value))
    except (dec.InvalidOperation, ValueError):
        raise Problem(f'{label}不是有效数字') from None
    if not v.is_finite() or v < 0 or (positive and not v):
        raise Problem(f'{label}超出有效范围')
    return v


def pointer(obj, path):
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


def optional(obj, path):
    try:
        return pointer(obj, path)
    except Problem:
        return None


class Client:
    def __init__(self, config, key):
        base = config['base_url'].rstrip('/')
        uri = urllib.parse.urlsplit(base)
        local = uri.hostname in ('localhost', '127.0.0.1', '::1')
        if (not uri.hostname or uri.username or uri.password or uri.query or uri.fragment
                or uri.scheme != 'https' and not (uri.scheme == 'http' and local and config.get('allow_local_http') is True)):
            raise Problem('Base URL 必须使用 HTTPS，且不能包含账号、查询串或片段')
        self.base, self.host, self.key = base, uri.hostname, key
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, method, route, payload=None, timeout=12, query=None):
        if not re.fullmatch(r'/[A-Za-z0-9._~/%-]*', route) or route.startswith('//') or any(
                segment in ('.', '..') for segment in urllib.parse.unquote(route).split('/')):
            raise Problem('接口路径无效；必须为当前 Base URL 下的相对路径')
        headers = {'Authorization': 'Bearer '+self.key, 'Accept': 'application/json'}
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        if body is not None:
            headers['Content-Type'] = 'application/json'
        suffix = '?' + urllib.parse.urlencode(query) if query else ''
        req = urllib.request.Request(self.base+route+suffix, data=body, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as response:
                status, raw = response.status, response.read(1_048_577)
        except urllib.error.HTTPError as exc:
            # Provider error bodies may reflect secrets, prompts and signed URLs.
            code = exc.code
            exc.close()
            return code, None
        except (OSError, ValueError, http.client.HTTPException):
            raise Problem('请求超时或连接失败；未自动重试') from None
        if len(raw) > 1_048_576:
            raise Problem('响应超过本工具读取上限')
        try:
            return status, json.loads(raw)
        except (ValueError, UnicodeError):
            return status, None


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


def secret():
    with terminal_input() as terminal:
        if terminal is None:
            raise KeyRequired('当前没有交互终端；请在自己的终端运行同一条命令并按提示输入 API Key。不用设置环境变量，也不要把 Key 发到聊天。')
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error', getpass.GetPassWarning)
                key = getpass.getpass('本次测试的 API Key（不回显、不保存）: ')
        except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
            raise KeyRequired('未能安全读取 API Key；未发送请求。请在自己的交互终端重试。') from None
    if not key or not re.fullmatch(r'[!-~]+', key):
        raise KeyRequired('没有收到有效的 API Key；未发送请求。')
    return key


def confirm_payment():
    with terminal_input() as terminal:
        if terminal is None:
            return False
        try:
            prompt = '确认按以上预算执行？输入“确认”继续，其他输入退出：'
            if terminal is sys.stdin:
                return input(prompt).strip() == '确认'
            print(prompt, end='', file=sys.stderr, flush=True)
            return terminal.readline().strip() == '确认'
        except (EOFError, KeyboardInterrupt):
            return False


def read_balance(client, cfg):
    options = cfg.get('balance')
    if not options:
        return None, '未配置供应商余额 API；没有通用的 Seedance 查询积分接口'
    try:
        status, obj = client.request('GET', options['path'])
        if not 200 <= status < 300:
            return None, f'余额查询 HTTP {status}'
        amount = decimal(pointer(obj, options['value_pointer']), '余额')
        if options.get('unit_pointer') and pointer(obj, options['unit_pointer']) != cfg['unit']:
            return None, '余额返回单位与预算单位不一致'
        return amount * decimal(options.get('multiplier', 1), '余额倍率', positive=True), '余额读取成功'
    except (Problem, KeyError, TypeError):
        return None, '余额请求失败或余额映射不匹配'


def text(value=CORE_TEXT):
    return {'type':'text','text':value}


def media(kind, role, fixture):
    return {'type':kind,kind:{'url': {'fixture':fixture}},'role':role}


def task(id_, name, level, cost, contents, **params):
    return {'id':id_,'name':name,'level':level,'cost':cost,'contents':contents,'params':params,'group':'生成能力'}


TASKS = [
    task('B02-F','固定 4 秒文生',0,'3.36',[text()]),
    task('B02-A','智能时长文生',1,'21',[text()],duration=-1),
    task('B03-I','首帧图生',1,'3.36',[text(),media('image_url','first_frame','first_image')],ratio='adaptive'),
    task('B08','视频编辑',1,'36',[text('将桌面背景换为淡蓝色，保留主体与原有动作。'),media('video_url','reference_video','mp4')],duration=-1,ratio='adaptive',omni_reference_task_type='edit'),
    task('B01-F','Flash 文生',2,'2.20',[text()],flash=True),
    task('B03-2','首尾帧',2,'3.36',[text(),media('image_url','first_frame','first_image'),media('image_url','last_frame','last_image')],ratio='adaptive'),
    task('B04','无文字 WebP 首帧',2,'3.36',[media('image_url','first_frame','webp')],ratio='adaptive',exploratory=True),
    task('B06','MP4 与 MOV 多视频参考',2,'24',[text('参考第一段的运镜和第二段的主体运动。'),media('video_url','reference_video','mp4'),media('video_url','reference_video','mov')],omni_reference_task_type='reference'),
    task('B07','MP3 与 WAV 纯音频参考',2,'3.36',[text('参考两段音频节奏生成视频。'),media('audio_url','reference_audio','mp3'),media('audio_url','reference_audio','wav')],omni_reference_task_type='reference'),
    task('B09-A','视频向前延长',2,'20',[text('在参考视频开头之前增加镜头。'),media('video_url','reference_video','mp4')],ratio='adaptive',omni_reference_task_type='extend'),
    task('B09-B','视频向后延长',2,'20',[text('在参考视频结束后继续拍摄。'),media('video_url','reference_video','mp4')],ratio='adaptive',omni_reference_task_type='extend'),
    task('D04-D','创建标准版样片',2,'3.36',[text()],draft=True,generate_audio=False),
    task('D04-F','样片转 1080p 正式片',2,'18.71',[{'type':'draft_task','draft_task':{'id': {'dependency':'D04-D'}}}],resolution='1080p'),
    task('R03-U','图视频混合参考：公网 URL',2,'36',[text(),media('image_url','reference_image','first_image'),media('video_url','reference_video','mp4')],duration=15,ratio='21:9',omni_reference_task_type='reference'),
    task('R03-S','图视频混合参考：授权资产 ID',2,'36',[text(),media('image_url','reference_image','image_asset'),media('video_url','reference_video','video_asset')],duration=15,ratio='21:9',omni_reference_task_type='reference'),
]
MANUAL = [
    ('A03','列表分页、过滤及详情一致性','接口一致性'), ('A04','专用测试任务取消与删除','接口一致性'),
    ('A05','回调、重试及重复消息','接口一致性'), ('A06','任务和产物链接有效期','接口一致性'),
    ('A07','控制字段、错误语义和默认值','接口一致性'), ('B05','多图与三模态混合参考审查','生成能力'),
    ('B09-C','单次双向延长及返回完整原片','生成能力'), ('B10','互斥组合及越界负例','生成能力'),
    ('C01-C05','素材引用、格式、数量、大小、时长与比例全边界','素材边界'),
    ('D01-D03','解码核对分辨率、容器、编码、音轨、水印与尾帧','成片规格'),
    ('E01-E04','人工审片、试听、参考绑定、重复性','画面与音频'),
    ('F01-F04','写实人物、直传限制、真人授权、素材引用','真人支持'),
    ('G01-G02','受控重复试验及耗时/稳定性分析','速度与稳定性'), ('G03','上游模型来源和路由证明','模型来源'),
    ('R01','自动参数和固定参数的用量及对账','计费回归'), ('R02','样片转正回显、结算与普通生成对照','计费回归'),
    ('R03','混合参考的仅图/仅视频与官方同素材复验','历史回归'),
]


def substitutions(item, cfg, ids):
    if isinstance(item, dict):
        if set(item) == {'fixture'}:
            name = item['fixture']
            value = cfg.get('fixtures', {}).get(name)
            if not isinstance(value, str) or not value.startswith(('https://','asset://')):
                raise Problem(f'缺少已授权 HTTPS 素材或 asset ID：{name}')
            return value
        if set(item) == {'dependency'}:
            if item['dependency'] not in ids:
                raise Problem('前置样片尚未成功，因此不创建正式任务')
            return ids[item['dependency']]
        return {k:substitutions(v,cfg,ids) for k,v in item.items()}
    if isinstance(item, list):
        return [substitutions(v,cfg,ids) for v in item]
    return item


def cost(case, cfg):
    rates = cfg.get('estimated_cost_by_case', {})
    if case['id'] in rates:
        return decimal(rates[case['id']], case['id']+' 费用', positive=True)
    return (D(case['cost'])*decimal(cfg['units_per_cny'], '每元积分倍率', positive=True)
            *decimal(cfg.get('price_ratio',1),'刊例倍率',positive=True))


def plans(cfg):
    reserve = decimal(cfg.get('reserve_ratio',.3),'预留比例')
    output = []
    for level,name in enumerate(LEVELS):
        selected, missing = [], []
        for case in TASKS:
            if case['level']>level:
                continue
            if case['params'].get('flash') and not cfg.get('flash_model'):
                missing.append((case,'Flash 模型 ID 未配置'))
                continue
            try:
                substitutions(case['contents'],cfg,{'D04-D':'planned'})
            except Problem as e:
                missing.append((case,str(e)))
                continue
            selected.append(case)
        total = sum((cost(c,cfg) for c in selected), D(0)) * (1+reserve)
        output.append(dict(name=name, selected=selected, missing=missing, amount=total.quantize(D('.01'),rounding=dec.ROUND_UP)))
    return output


def show_plan(cfg, balance, message, offer):
    unit = cfg['unit']
    print(f'{message}。余额：{balance if balance is not None else "未知"} {unit}',flush=True)
    for p in offer:
        print(f'{p["name"]}：{len(p["selected"])} 条自动付费用例，预算 {p["amount"]} {unit}；缺少前置条件 {len(p["missing"])} 条',flush=True)
    feasible = [p for p in offer if p['selected'] and balance is not None and p['amount'] <= balance]
    selected = max(feasible,key=lambda p:len(p['selected']),default=None)
    print(f'推荐：{selected["name"]}（当前可负担且覆盖最多的预设）' if selected else '没有可自动确认的方案；请补齐余额信息或充值。',flush=True)
    return selected


def default_result(group,id_,name,status,detail,**kwargs):
    return dict(id=id_,name=name,group=group,status=status,detail=detail,**kwargs)


def event(out, entry):
    line = {'time':timestamp(), **entry}
    with (out/'events.jsonl').open('a',encoding='utf-8') as stream:
        stream.write(json.dumps(line,ensure_ascii=False)+'\n')
    seq = f'[{line["index"]}/{line["total"]}] ' if 'index' in line else ''
    print(f'{seq}{line.get("id", "")} {line.get("phase", "")}: {line.get("detail", "")}',flush=True)


def numeric_fields(obj, fields):
    facts = {}
    for name,path in fields.items():
        value=optional(obj,path)
        if isinstance(value,(bool,int,float)) and (not isinstance(value,float) or math.isfinite(value)):
            facts[name] = value
    return facts


def execute(client,cfg,case,ids,out,index,total):
    start = time.monotonic(); id_,name=case['id'],case['name']
    def log(phase,detail): event(out,dict(id=id_,index=index,total=total,phase=phase,detail=detail))
    def result(status,detail,**kwargs):
        r=default_result(case['group'],id_,name,status,detail,elapsed_seconds=round(time.monotonic()-start,2),**kwargs)
        log(status,detail); return r
    params=dict(case['params']); flash=params.pop('flash',False); exploratory=params.pop('exploratory',False)
    try:
        contents=substitutions(case['contents'],cfg,ids)
    except Problem as err:
        return result('blocked',str(err))
    task_type_key=cfg.get('task_type_field','omni_reference_task_type')
    if 'omni_reference_task_type' in params and task_type_key!='omni_reference_task_type':
        params[task_type_key]=params.pop('omni_reference_task_type')
    model=cfg.get('flash_model') if flash else cfg.get('model',MODEL)
    defaults={} if id_=='D04-F' else {'resolution':'480p','duration':4,'ratio':'16:9','generate_audio':False}
    payload={'model':model,'content':contents,**defaults,**params}
    log('创建任务',name)
    try:
        status, obj=client.request('POST',cfg.get('create_path','/contents/generations/tasks'),payload)
    except Problem as err:
        return result('inconclusive',f'{err}；创建结果未知，停止后续付费任务避免重复扣费',stop_run=True)
    if not 200<=status<300:
        unclear = status >= 500 or 300 <= status < 400 or status in {401,403,429}
        reason=f'创建 HTTP {status}，未自动重试' + ('；停止后续付费任务' if unclear else '')
        return result('inconclusive' if unclear or exploratory else 'fail', reason,http_status=status,stop_run=unclear)
    task_id=optional(obj,cfg.get('id_pointer','/id'))
    if not isinstance(task_id,str) or not re.fullmatch(r'[A-Za-z0-9._~-]{1,256}',task_id):
        return result('inconclusive','创建已受理但缺少可查询的任务 ID，停止后续付费任务',stop_run=True,http_status=status)
    route=cfg.get('query_path','/contents/generations/tasks/{id}').replace('{id}',urllib.parse.quote(task_id,safe=''))
    deadline=time.monotonic()+cfg.get('poll_timeout_seconds',240); interval=cfg.get('poll_interval_seconds',5); last=None
    while time.monotonic()<deadline:
        try:
            status,obj=client.request('GET',route,timeout=max(.1,min(12,deadline-time.monotonic())))
        except Problem as err:
            return result('inconclusive',f'{err}；任务可能仍在执行，停止后续付费任务',stop_run=True)
        if not 200<=status<300:
            return result('inconclusive',f'查询 HTTP {status}；任务状态未知，停止后续付费任务',http_status=status,stop_run=True)
        state=optional(obj,cfg.get('status_pointer','/status'))
        if not isinstance(state,str) or state not in STATES:
            return result('inconclusive','查询未返回官方状态枚举；停止后续付费任务',http_status=status,stop_run=True)
        if state!=last:
            log('轮询状态',state); last=state
        if state in TERMINAL:
            facts=numeric_fields(obj,{'usage_tokens':'/usage/completion_tokens','duration_echo':'/duration','generate_audio_echo':'/generate_audio','seed':'/seed'})
            facts['task_status']=state
            if state!='succeeded':
                return result('inconclusive' if exploratory else 'fail',f'任务终态 {state}；不能作为出片通过',http_status=status,evidence=facts)
            url=optional(obj,cfg.get('video_url_pointer','/content/video_url'))
            has_url=isinstance(url,str) and bool(url.strip())
            facts['result_url_present']=has_url
            facts['verified']=has_url and not exploratory
            if not has_url:
                return result('fail','任务成功但缺少产物链接字段',http_status=status,evidence=facts)
            ids[id_]=task_id
            return result('inconclusive' if exploratory else 'pass','成功终态且包含产物链接；仅通过这一接口检查，文件未下载，成片质量未判定',http_status=status,evidence=facts)
        time.sleep(min(interval,max(0,deadline-time.monotonic())))
    return result('inconclusive','超过本地轮询上限，任务可能仍在执行；停止后续付费任务',stop_run=True)


def config(path):
    try:
        cfg=json.loads(Path(path).read_text(encoding='utf-8'))
        assert isinstance(cfg,dict) and isinstance(cfg['base_url'],str) and isinstance(cfg['unit'],str) and cfg['unit']
        assert 'api_key' not in cfg and 'token' not in cfg, '不要将 Key 或 token 保存到配置文件'
        assert isinstance(cfg.get('fixtures',{}),dict)
        assert isinstance(cfg.get('create_path','/contents/generations/tasks'),str)
        assert cfg.get('task_type_field','omni_reference_task_type') in {'omni_reference_task_type','reference_task_type'}
        q=cfg.get('query_path','/contents/generations/tasks/{id}'); assert isinstance(q,str) and q.count('{id}')==1
        for field,default,low,high in [('poll_timeout_seconds',240,1,1800),('poll_interval_seconds',5,.05,60)]:
            assert type(cfg.get(field,default)) in (int,float) and low<=cfg.get(field,default)<=high
        return cfg
    except (OSError, ValueError, TypeError, KeyError, AssertionError) as err:
        raise Problem('配置文件无效；请检查示例、字段类型与凭证存放方式') from err


def normalized_base(base):
    base = base.rstrip('/')
    if base == 'https://ark.cn-beijing.volces.com':
        return base + '/api/v3'
    return base


def guided_config(args):
    base = normalized_base(args.base_url)
    cfg = {'base_url':base,'unit':'CNY','units_per_cny':1}
    if args.config:
        existing = config(args.config)
        if normalized_base(existing['base_url']) != base:
            raise Problem('配置的 Base URL 与本次地址不同；未发送 Key')
        cfg.update({**existing,'base_url':base})
    if args.model is not None:
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}',args.model):
            raise Problem('Model ID 格式无效；未发送请求')
        cfg['model'] = args.model
    return cfg


def probe_connection(client, cfg):
    route = cfg.get('create_path','/contents/generations/tasks')
    code, obj = client.request('GET',route,query={'page_size':1})
    if code in (401,403):
        raise Problem(f'只读请求 HTTP {code}：检查 Key 或接口权限；未创建任务')
    if 300 <= code < 400 or code >= 500 or code == 429:
        raise Problem(f'只读请求 HTTP {code}：接口暂不可确认；未创建任务')
    if isinstance(obj, dict) and isinstance(obj.get('items'), list):
        return code,'带 Key 的只读请求返回了预期列表结构；这不证明 Key 有生成权限，未创建任务'
    return code,f'只读请求 HTTP {code}，未确认标准列表行为；不据此判断生成接口可用性'


def connect(args):
    cfg = guided_config(args)
    client = Client(cfg,secret())
    print(f'连接目标：{client.host}。先做只读检查，不创建任务。',flush=True)
    code, probe = probe_connection(client,cfg)
    print(probe,flush=True)
    balance,msg = read_balance(client,cfg)
    offer = plans(cfg)
    if balance is None:
        plan = offer[0]
        print(f'{msg}。余额未知，只建议 {len(plan["selected"])} 条冒烟验证。',flush=True)
    else:
        feasible = [p for p in offer if p['selected'] and p['amount'] <= balance]
        plan = max(feasible,key=lambda p:len(p['selected']),default=None)
        print(f'当前余额：{balance} {cfg["unit"]}。',flush=True)
        if plan is None:
            print(f'余额不足：最低档估算 {offer[0]["amount"]} {cfg["unit"]}。未创建任务。',flush=True)
            return 2
    print(f'建议：{plan["name"]}（{len(plan["selected"])} 条），估算 {plan["amount"]} {cfg["unit"]}，含预留，实际扣费由供应商决定。',flush=True)
    if args.preflight_only:
        print('只读检查已结束，未创建任务。',flush=True)
        return 0
    if not confirm_payment():
        print('未确认付费，未创建任务。',flush=True)
        return 0
    if balance is not None:
        balance,msg=read_balance(client,cfg)
        if balance is None:
            raise Problem('付费前未能复核已知余额，本次未创建任务')
    out = args.out or str(Path('runs') / f'{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}')
    print(f'报告与实时日志目录：{out}',flush=True)
    options = argparse.Namespace(tier=plan['name'], max_spend=str(plan['amount']), allow_unknown_balance=balance is None,
                                 confirm=True, out=out, html_only=args.html_only, connection_check=(code,probe))
    return run(options,cfg,client,offer,balance,msg,plan)


def save_summary(out,state):
    pending=out/'.run.json.tmp'; pending.write_text(json.dumps(state,ensure_ascii=False,indent=2),encoding='utf-8'); pending.replace(out/'run.json')


def run(args,cfg,client,offer,balance,message,recommended):
    candidates={p['name']:p for p in offer}; plan=candidates[args.tier] if args.tier else recommended
    if plan is None or not plan['selected']:
        raise Problem('没有可执行用例；请补齐积分信息，或选择明确的档位和自担额度')
    cap=decimal(args.max_spend,'用户明确同意的预算上限',positive=True)
    if plan['amount']>cap:
        raise Problem('所选档超出明确同意的预算上限；未创建任务')
    if balance is None and not args.allow_unknown_balance:
        raise Problem('未取得可用余额；未创建任务。请配置余额 API 或明确同意未知余额模式')
    if balance is not None and balance<plan['amount']:
        raise Problem('余额不足以覆盖所选档预算；未创建任务')
    if not args.confirm:
        raise Problem('缺少本次付费确认 --confirm；未创建任务')
    out=Path(args.out)
    try: out.mkdir(parents=True,exist_ok=False)
    except FileExistsError: raise Problem('输出目录已存在，请使用新目录以避免覆盖证据') from None
    state=dict(title='Seedance 2.5 验收报告',started_at=timestamp(),base_host=client.host,model=cfg.get('model',MODEL),baseline_model=MODEL,stage='执行中',notes=[message,'预算为估算，不是供应商硬限额；实际扣费待对账。','未运行官方双边对照，接口兼容及底层来源不能据此确认。'],plan=dict(name=plan['name'],total=str(plan['amount']),unit=cfg['unit'],balance=None if balance is None else str(balance),selected_count=len(plan['selected'])),results=[])
    check = getattr(args,'connection_check',None)
    if check is not None:
        code, description = check
        state['results'].append(default_result('接口一致性','A00-GET','只读连接检查','inconclusive',description,http_status=code))
    state['results'].append(default_result('接口一致性','A00','查询余额','pass' if balance is not None else 'blocked',message))
    save_summary(out,state)
    event(out,dict(phase='开始',detail=f'{len(plan["selected"])} 项付费用例；预算 {plan["amount"]} {cfg["unit"]}'))
    stop=False; ids={}
    try:
        for i,case in enumerate(plan['selected'],1):
            if stop:
                r=default_result(case['group'],case['id'],case['name'],'skipped','前序任务状态不明确，停止继续付费')
                event(out,dict(id=case['id'],index=i,total=len(plan['selected']),phase='skipped',detail=r['detail']))
            else:
                r=execute(client,cfg,case,ids,out,i,len(plan['selected']))
                stop=r.pop('stop_run',False)
            state['results'].append(r); save_summary(out,state)
    except KeyboardInterrupt:
        state['notes'].append('用户停止本地执行；服务端已提交任务可能继续计费。'); stop=True
    finally:
        recorded={r['id'] for r in state['results']}; missing={c['id']:why for c,why in plan['missing']}
        for case in TASKS:
            id_=case['id']
            if id_ not in recorded:
                state['results'].append(default_result(case['group'],id_,case['name'],'blocked' if id_ in missing else 'skipped',missing.get(id_,'未选择该用例或执行已中断')))
        for id_,name,group in MANUAL:
            state['results'].append(default_result(group,id_,name,'manual','需另行人工、官方对照或账单证据，不自动判为通过'))
        state['stage']='已中止其余付费任务' if stop else '自动用例执行完毕，人工项待补'
        state['finished_at']=timestamp(); save_summary(out,state)
        result=render_report(state,out,html_only=args.html_only)
        event(out,dict(phase='生成报告',detail=json.dumps(result,ensure_ascii=False)))
    return int(stop or 'error' in result or any(r['status']=='fail' for r in state['results']))


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__); sub=parser.add_subparsers(dest='action',required=True)
    guide=sub.add_parser('connect',help='用 Base URL 直接预查，交互确认后验证')
    guide.add_argument('--base-url',required=True)
    guide.add_argument('--model',help='可选：此供应商的 Model ID；缺省使用 Seedance 2.5 标准版')
    guide.add_argument('--config',help='高级用法：为当前地址显式指定接口和余额配置')
    guide.add_argument('--preflight-only',action='store_true',help='只做只读检查')
    guide.add_argument('--out',help='可选：自定义报告目录')
    guide.add_argument('--html-only',action='store_true')
    for action in ('preflight','run'):
        cmd=sub.add_parser(action); cmd.add_argument('--config',required=True)
    cmd=sub.choices['run']; cmd.add_argument('--tier',choices=LEVELS); cmd.add_argument('--max-spend',required=True); cmd.add_argument('--confirm',action='store_true'); cmd.add_argument('--allow-unknown-balance',action='store_true'); cmd.add_argument('--out',required=True);cmd.add_argument('--html-only',action='store_true')
    report=sub.add_parser('report'); report.add_argument('--run-json',required=True); report.add_argument('--out',required=True); report.add_argument('--html-only',action='store_true')
    args=parser.parse_args()
    try:
        if args.action=='connect':
            return connect(args)
        if args.action=='report':
            out=Path(args.out); out.mkdir(parents=True,exist_ok=False)
            result=render_report(json.loads(Path(args.run_json).read_text()),out,html_only=args.html_only)
            print(json.dumps(result,ensure_ascii=False)); return int('error' in result)
        cfg=config(args.config); offer=plans(cfg); client=Client(cfg,secret())
        balance,msg=read_balance(client,cfg); recommended=show_plan(cfg,balance,msg,offer)
        if args.action=='preflight': return 0 if recommended is not None else 2
        return run(args,cfg,client,offer,balance,msg,recommended)
    except KeyRequired as err:
        print(f'停止：{err}',file=sys.stderr); return 3
    except Problem as err:
        print(f'停止：{err}',file=sys.stderr); return 2
    except (KeyError,TypeError,ValueError,OSError,dec.InvalidOperation):
        print('停止：配置、报告输入或文件操作无效；未输出秘密字段。',file=sys.stderr); return 2


if __name__=='__main__':
    raise SystemExit(main())
