"""One Linux user, one SIA home, one persistent queue, one WeChat account."""
import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from kernel import papers, paper_sources, limits
from . import outbox, report, wechat

ROOT = Path(__file__).resolve().parents[1]
CST = timezone(timedelta(hours=8))
DEFAULTS = {'cut': '20:00', 'start': '08:00', 'topic': '', 'count': 3, 'daily': False,
            'mode': 'local', 'appid': '', 'media': '', 'secret': '', 'cover': ''}


def uid():
    return secrets.token_hex(12)


def store(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + '.' + uid() + '.tmp')
    with tmp.open('xb') as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write(path, data):
    store(path, json.dumps(data, ensure_ascii=False).encode())


def check(ok, message):
    if not ok:
        raise ValueError(message)


def decode(data, cap):
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, TypeError):
        raise ValueError('上传内容编码无效') from None
    check(0 < len(raw) <= cap, '文件为空或过大')
    return raw


def parse_input(text):
    result = []
    for line in text.splitlines():
        v = line.strip()
        if not v:
            continue
        check(len(v) <= 1500 and not re.search(r'[\s\\\x00-\x1f]', v), '每行请填写一个完整的论文链接或标识')
        if paper_sources.arxiv_id(v):
            v = 'https://arxiv.org/abs/' + ''.join(paper_sources.arxiv_id(v))
        elif re.fullmatch(r'10\.\d{4,9}/\S+', paper_sources.doi_id(v)):
            v = 'https://doi.org/' + paper_sources.doi_id(v)
        else:
            u = urlsplit(v)
            check(v.startswith('https://') and u.hostname and not u.username and not u.password and u.port in (443, None),
                  '请输入 arXiv 编号、DOI 或公开 HTTPS 链接。本地论文请用上传按钮。')
        if v not in result:
            result.append(v)
    return result


def count_of(x):
    check(type(x) is int and 1 <= x <= 10, '每次检索 1 至 10 篇')
    return x


def valid_time(v):
    check(re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', v), '时间应为 HH:MM')
    return v


class Desk:
    def __init__(self, home):
        self.home = home.resolve()
        self.base = self.home / 'kernel/paperdesk'
        self.base.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.base / 'state.json'
        self.config = self.home / 'kernel/config.json'
        self.lock = threading.RLock()
        self.stopping = False
        self.state = papers.read_json(self.path, {'settings': DEFAULTS.copy(), 'jobs': [], 'cards': {},
                                                'issues': {}, 'scheduled': ''})
        self.settings = self.state['settings']
        self.client = None
        self.health = self.diagnose()
        self.fault = ''
        for j in self.state['jobs']:
            if j['state'] == 'reading':
                j.update(state='queued', message='服务重启，准备从批次记录恢复。')
        for r in self.state['issues'].values():
            if r['state'] == 'writing':
                r.update(state='uncertain', error='写入期间服务中断，请核对微信后台，未自动重发。')
        self.save()

    def save(self):
        write(self.path, self.state)

    def diagnose(self):
        if not self.config.exists():
            return '首次运行，请在「模型与 API」里连接模型。'
        try:
            from kernel.supervisor import Kernel
            settings = papers.config(self.home)
            check(shutil.which(settings.get('pdftotext') or 'pdftotext'), '请安装 poppler-utils')
            Kernel(self.home)._config()
        except (limits.ConfigError, ValueError, OSError) as e:
            return str(e)[:600]
        return ''

    def setup(self, data):
        from . import model_config
        check(not self.config.exists(), '已有 SIA 配置，请从模型与 API 页面修改。')
        return model_config.save(self, data)

    def configure(self, data):
        old = self.settings
        s = dict(old, start=valid_time(data['start']), cut=valid_time(data['cut']), topic=data['topic'].strip(),
                 count=count_of(data['count']), daily=data['daily'] is True, mode=data['mode'])
        check(len(s['topic']) <= 300 and (not s['daily'] or s['topic']), '请填写每日检索主题（最多 300 字）')
        check(s['mode'] in ('local', 'draft', 'publish'), '未知投递模式')
        if s['mode'] != 'local':
            check(not self.health, '请先完成 SIA 运行环境设置')
            check(not str(papers.read_json(self.config)['agent'].get('adapter')).startswith('fake'), '测试模型不能连接公众号')
            check(data.get('agree') is True, '请确认公众号授权及内容使用范围')
            appid = data['appid'].strip()
            check(re.fullmatch('wx[a-zA-Z0-9]{16}', appid), '请核对公众号 AppID')
            check(not old['appid'] or old['appid'] == appid, '一个工作台仅绑定一个公众号，切换账号请使用独立 SIA_HOME。')
            s['appid'] = appid
            if data.get('secret'):
                check(re.fullmatch(r'[a-zA-Z0-9_-]{12,128}', data['secret']), '请核对 AppSecret 格式')
                s['secret'] = 'wechat-' + uid()
                store(self.base / s['secret'], data['secret'].encode())
            check(s['secret'], '首次连接需要 AppSecret')
            if data.get('cover'):
                raw = decode(data['cover'], 2 * 1024 * 1024)
                check(raw.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff')), '请上传 PNG / JPEG 封面')
                s.update(cover='cover-' + uid(), media='')
                store(self.base / s['cover'], raw)
            check(s['cover'], '请上传一张有权使用的封面（不超过 2 MiB）')
        self.settings = self.state['settings'] = s
        self.client = None
        self.save()

    def enqueue(self, data, now, scheduled=False):
        check(not self.health, '请先检查设置中的运行环境')
        kind, text = data['kind'], data['text'].strip()
        check(kind in ('topic', 'links', 'pdf'), '未知输入类型')
        job_id = uid()
        folder = self.base / job_id
        data_in = {'kind': kind, 'text': text, 'inputs': []}
        if kind == 'topic':
            check(0 < len(text) <= 300, '请填写检索主题，最多 300 字')
            data_in['count'] = count_of(data['count'])
            label = text
        elif kind == 'links':
            inputs = parse_input(text)
            check(1 <= len(inputs) <= 20, '每次请输入 1 至 20 篇论文')
            data_in['inputs'] = inputs
            label = (inputs[0].split('?')[0][:100] if len(inputs) == 1 else f'{len(inputs)} 篇指定论文')
        else:
            files = data['files']
            check(1 <= len(files) <= 10, '请上传 1 至 10 篇 PDF')
            for i, f in enumerate(files):
                raw = decode(f['data'], 30 * 1024 * 1024)
                check(raw.lstrip().startswith(b'%PDF-'), '仅接受 PDF 文件')
                path = folder / f'upload-{i+1}.pdf'
                store(path, raw)
                data_in['inputs'].append(str(path))
            label = str(files[0]['name'])[:100] if len(files) == 1 else f'{len(files)} 篇 PDF'
        data_in['label'] = label
        write(folder / 'input.json', data_in)
        mode = self.settings['mode'] if data.get('share') is True else 'local'
        check(mode == 'local' or data.get('mode') == mode, '投递设置已变更，请刷新后重新提交。')
        self.state['jobs'].append({'id': job_id, 'label': label, 'kind': kind, 'mode': mode, 'state': 'queued',
                                   'created': now.strftime('%Y-%m-%d %H:%M'), 'scheduled': scheduled, 'message': ''})
        if scheduled:
            self.state['scheduled'] = now.date().isoformat()
        self.save()
        return job_id

    def batch(self, j):
        pointer = papers.read_json(self.base / j['id'] / 'batch.json')
        if not pointer:
            return {}
        return papers.read_json(papers.batch_file(self.home, pointer['id']), {})

    def run_one(self):
        with self.lock:
            job = next((j for j in self.state['jobs'] if j['state'] == 'queued' and j.get('next', 0) <= time.time()), None)
            if self.stopping or not job or self.health:
                return
            job.update(state='reading', message='')
            self.save()
        folder = self.base / job['id']
        try:
            with (folder / 'worker.log').open('ab') as log:
                proc = subprocess.run([sys.executable, '-m', 'paperdesk.worker', str(self.home), str(folder)],
                                      cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            result = papers.read_json(folder / 'result.json', {})
            batch = self.batch(job)
            code = proc.returncode
            message = result.get('message', '') if result.get('code') == code else '任务中断，请检查运行环境后续做。'
            cards, issues = [], []
            for item in batch.get('items', []):
                if item['status'] == 'published':
                    try:
                        cards.append(report.reviewed_card(self.home, item))
                    except (ValueError, KeyError, OSError, TypeError) as e:
                        issues.append(f'日报未收录：{e}')
            with self.lock:
                for card in cards:
                    self.state['cards'].setdefault(card['slug'], {**card, 'mode': job['mode'], 'job': job['id']})
                job.update(state={0: 'done', 3: 'paused'}.get(code, 'failed'), message=('\n'.join(issues) or (message if code else ''))[:1000])
                if issues and not code:
                    job['state'] = 'failed'
                # Only retry pre-reading transport failures. Never override a quota, stop or review refusal.
                items = batch.get('items', [])
                failed = [i for i in items if i.get('status') not in ('published', 'duplicate')]
                retryable = not items or (failed and all(i.get('status') == 'failed' and not i.get('attempt') for i in failed))
                if code == 1 and retryable and job.get('tries', 0) < 2:
                    job.update(state='queued', tries=job.get('tries', 0) + 1, next=time.time() + 180 * (job.get('tries', 0) + 1))
                self.save()
        except Exception:
            with self.lock:
                job.update(state='failed', message='精读进程异常，请检查工作目录日志，再点续做。')
                self.save()

    def retry(self, key):
        for j in self.state['jobs']:
            if j['id'] == key:
                check(j['state'] in ('paused', 'failed'), '该任务不需要续做')
                j.update(state='queued', message='', next=0, tries=0)
                self.save()
                return
        r = self.state['issues'].get(key)
        check(r and r['state'] == 'blocked', '仅微信明确拒绝的请求允许重试。')
        r.update(state='checking' if r.get('publish_id') else 'ready', error='', next=0, token_retry=False)
        self.save()

    def pending(self, mode):
        used = {slug for r in self.state['issues'].values() for slug in r['slugs']}
        return [c for k, c in self.state['cards'].items() if k not in used and c['mode'] == mode]

    def tick(self, now):
        with self.lock:
            if self.stopping:
                return
            s = self.settings
            day, clock = now.date().isoformat(), now.strftime('%H:%M')
            if not self.health and s['daily'] and clock >= s['start'] and self.state['scheduled'] < day:
                self.enqueue({'kind': 'topic', 'text': s['topic'], 'count': s['count'], 'share': True, 'mode': s['mode']}, now, True)
            if clock >= s['cut']:
                for mode in dict.fromkeys(('local', s['mode'])):
                    key = day + ('-local' if mode == 'local' else '-wechat')
                    cards = self.pending(mode)
                    if key not in self.state['issues'] and cards:
                        r = report.fit_issue(day, cards)
                        r.update(id=key, owner=s['appid'] if mode != 'local' else '', mode=mode,
                                 state='local' if mode == 'local' else 'ready', error='')
                        self.state['issues'][key] = r
                        self.save()
            for r in self.state['issues'].values():
                archive = self.base / 'reports' / (r['id'] + '.html')
                if not archive.exists():
                    store(archive, ('<!doctype html><meta charset=utf-8><title>' + r['title'] + '</title>' + r['html']).encode())
            if s['mode'] == 'local':
                return
            for r in self.state['issues'].values():
                if r['state'] in outbox.TERMINAL or r.get('next', 0) > time.time():
                    continue
                if r['mode'] != s['mode'] and not r.get('publish_id'):
                    continue
                if not self.client:
                    self.client = wechat.WeChat(s['appid'], (self.base / s['secret']).read_text().strip())
                outbox.advance(r, s, self.client, self.save, lambda: (self.base / s['cover']).read_bytes())
                break

    def loop(self, reading=False):
        while True:
            try:
                if reading:
                    self.run_one()
                else:
                    self.tick(datetime.now(CST))
                    self.fault = ''
            except Exception as exc:
                self.fault = f'后台任务异常：{type(exc).__name__}，请检查权限与磁盘空间。'
            time.sleep(2 if reading else 5)
