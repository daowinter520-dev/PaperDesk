"""One Linux user, one SIA home, one persistent queue, one WeChat account."""
import base64
import copy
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

from kernel import papers, paper_sources, limits, paper_recovery
from . import brief, cover, figures, outbox, report, wechat

ROOT = Path(__file__).resolve().parents[1]
CST = timezone(timedelta(hours=8))
DEFAULTS = {'cut': '20:00', 'start': '08:00', 'topic': '', 'count': 3, 'daily': False,
            'mode': 'local', 'appid': '', 'media': '', 'secret': '', 'cover': ''}
DEFAULT_PROJECT_ID = 'default'
DEFAULT_PROJECT_NAME = '默认项目'
AUTO_RECOVERY_LIMIT = 3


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
        from .edition import Archive
        self.editions = Archive(self)
        self.stopping = False
        self.state = papers.read_json(self.path, {'settings': DEFAULTS.copy(), 'jobs': [], 'cards': {},
                                                'issues': {}, 'scheduled': ''})
        self.state.setdefault('brief_wait', {})
        self._ensure_workspace()
        self.settings = self.state['settings']
        self.settings.setdefault('report', {})
        if not isinstance(self.settings['report'], dict):
            self.settings['report'] = {}
        self.settings['report'] = report.normalize_config(self.settings['report'])
        self.settings.setdefault('report_revision', report.fingerprint(self.settings['report']))
        # Existing installations previously inherited the system proxy.
        self.settings.setdefault('network', 'system' if self.settings['appid'] else 'direct')
        self.settings.setdefault('account_name', '')
        # Preserve an active account's pre-existing choice of a fixed image.
        self.settings.setdefault('cover_mode', 'fixed' if self.settings['cover'] and self.settings['mode'] != 'local' else 'auto')
        self.settings.setdefault('wx_revision', uid())
        self.wx_busy = False
        self.wx_probe = None
        if self.state.get('wx_test', {}).get('state') == 'writing':
            from .wechat_center import UNCERTAIN
            self.state['wx_test'].update(state='uncertain', message=UNCERTAIN)
        self.wx_ticket = uid()
        self.client = None
        self.health = self.diagnose()
        self.fault = ''
        brief.upgrade_pending(self)
        from . import task_chat
        for j in self.state['jobs']:
            if j['state'] == 'reading':
                j.update(state='queued', message='服务重启，准备从批次记录恢复。')
            elif j['state'] == 'failed' and not self.state.get('threads', {}).get(j['id'], {}).get('ask'):
                task_chat.mark_partial(j, self.batch(j))
            brief.recover_partial(self, j)
        for r in self.state['issues'].values():
            if r['state'] == 'writing':
                outbox.interrupted(r)
        self.save()

    @staticmethod
    def _workspace_text(value, fallback, limit, label):
        if value is None:
            value = ''
        check(isinstance(value, str), f'{label}格式无效')
        value = ' '.join(value.replace('\x00', ' ').split())
        check(len(value) <= limit, f'{label}不能超过 {limit} 个字符')
        return value or fallback

    def _ensure_workspace(self):
        """Backfill project/task metadata without moving or deleting any task data."""
        projects = self.state.get('projects')
        if isinstance(projects, list):
            projects = {p.get('id'): p for p in projects if isinstance(p, dict) and p.get('id')}
        elif not isinstance(projects, dict):
            projects = {}
        now = datetime.now(CST).strftime('%Y-%m-%d %H:%M')
        default = projects.get(DEFAULT_PROJECT_ID)
        if not isinstance(default, dict):
            projects[DEFAULT_PROJECT_ID] = {'id': DEFAULT_PROJECT_ID, 'name': DEFAULT_PROJECT_NAME,
                                            'created': now, 'archived': False, 'deleted': False}
        else:
            default.setdefault('id', DEFAULT_PROJECT_ID)
            default.setdefault('name', DEFAULT_PROJECT_NAME)
            default.setdefault('created', now)
            default.setdefault('archived', False)
            default.setdefault('deleted', False)
        for project_id, project in list(projects.items()):
            if not isinstance(project, dict):
                projects[project_id] = {'id': project_id, 'name': str(project_id), 'created': now,
                                        'archived': False, 'deleted': False}
                continue
            project.setdefault('id', project_id)
            project.setdefault('name', project_id)
            project.setdefault('created', now)
            project.setdefault('archived', False)
            project.setdefault('deleted', False)
        for job in self.state.get('jobs', []):
            if not isinstance(job, dict):
                continue
            project_id = job.get('project_id')
            if project_id not in projects or projects[project_id].get('deleted'):
                job['project_id'] = DEFAULT_PROJECT_ID
            job.setdefault('title', job.get('label', '未命名任务'))
            job.setdefault('archived', False)
            job.setdefault('deleted', False)
        self.state['projects'] = projects

    def workspace(self):
        projects = []
        jobs = self.state.get('jobs', [])
        for project in self.state.get('projects', {}).values():
            if project.get('deleted'):
                continue
            tasks = [dict(j) for j in jobs if j.get('project_id') == project['id'] and not j.get('deleted')]
            tasks.sort(key=lambda j: j.get('created', ''), reverse=True)
            projects.append({**project, 'taskCount': len(tasks), 'tasks': tasks})
        projects.sort(key=lambda p: (p.get('id') != DEFAULT_PROJECT_ID, p.get('name', '')))
        deleted = [dict(j) for j in jobs if j.get('deleted')]
        deleted.sort(key=lambda j: j.get('deleted_at', j.get('created', '')), reverse=True)
        return {'projects': projects, 'deletedTasks': deleted}

    def _project(self, project_id):
        project_id = project_id or DEFAULT_PROJECT_ID
        check(isinstance(project_id, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', project_id), '项目标识无效')
        project = self.state['projects'].get(project_id)
        check(project and not project.get('deleted'), '项目不存在或已删除')
        return project

    def create_project(self, data):
        name = self._workspace_text(data.get('name'), '', 80, '项目名称')
        check(name, '请填写项目名称')
        check(not any(p.get('name') == name and not p.get('deleted') for p in self.state['projects'].values()),
              '已经存在同名项目')
        project_id = 'p-' + uid()[:16]
        self.state['projects'][project_id] = {'id': project_id, 'name': name,
                                              'created': datetime.now(CST).strftime('%Y-%m-%d %H:%M'),
                                              'archived': False, 'deleted': False}
        self.save()
        return self.state['projects'][project_id]

    def rename_project(self, data):
        project = self._project(data.get('id'))
        name = self._workspace_text(data.get('name'), '', 80, '项目名称')
        check(name, '请填写项目名称')
        check(not any(p['id'] != project['id'] and p.get('name') == name and not p.get('deleted')
                      for p in self.state['projects'].values()), '已经存在同名项目')
        project['name'] = name
        self.save()
        return project

    def task_action(self, data, operation):
        key = data.get('id')
        check(isinstance(key, str) and re.fullmatch(r'[0-9a-f]{24}', key), '任务标识无效')
        job = next((j for j in self.state['jobs'] if j.get('id') == key), None)
        check(job is not None, '任务不存在')
        if operation in ('archive', 'delete'):
            check(job.get('state') not in ('queued', 'reading'), '任务正在执行，完成后才能归档或删除')
            check(not any(key in group.get('jobs', []) for group in self.state.get('brief_wait', {}).values()),
                  '任务正在参与日报编排，请先完成或处理日报')
        if operation == 'archive':
            check(not job.get('deleted'), '已删除任务不能归档')
            job['archived'] = True
        elif operation == 'restore':
            check(not job.get('deleted'), '已删除任务不能恢复归档状态')
            job['archived'] = False
        elif operation == 'delete':
            job['deleted'] = True
            job['archived'] = True
            job['deleted_at'] = datetime.now(CST).strftime('%Y-%m-%d %H:%M')
        elif operation == 'restore-deleted':
            check(job.get('deleted'), '该任务没有被删除')
            job['deleted'] = False
            job['archived'] = False
            job.pop('deleted_at', None)
        else:
            raise ValueError('未知任务操作')
        self.save()
        return dict(job)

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
        from . import wechat_center
        s = dict(self.settings, start=valid_time(data['start']), cut=valid_time(data['cut']),
                 topic=data['topic'].strip(), count=count_of(data['count']), daily=data['daily'] is True)
        check(len(s['topic']) <= 300 and (not s['daily'] or s['topic']), '请填写每日检索主题（最多 300 字）')
        if data.get('scheduleOnly') is True:
            check(data.get('revision') == s['wx_revision'], '公众号投递方式已变化，请刷新后重试')
            if s['daily'] and s['mode'] != 'local':
                check(data.get('agree') is True, '请确认自动检索结果的投递范围')
        elif data['mode'] != 'local':
            # Support the original combined settings form.
            s = wechat_center.prepare(self, s, data)
        else:
            s.update(mode='local', wx_revision=uid())
        wechat_center.commit(self, s)

    def report_config(self):
        return report.public_config(self.settings.get('report'))

    def configure_report(self, data):
        current = self.report_config()
        payload = dict(current)
        for key in ('title', 'subtitle', 'intro', 'outro', 'default_instructions', 'sections',
                    'show_links', 'show_figures', 'sort', 'max_articles'):
            if key in data:
                payload[key] = data[key]
        updated = report.validate_config(payload)
        self.settings['report'] = updated
        self.settings['report_revision'] = report.fingerprint(updated)
        self.save()
        return updated

    def wechat_client(self):
        s = self.settings
        return wechat.WeChat(s['appid'], (self.base / s['secret']).read_text().strip(), s['network'])

    def enqueue(self, data, now, scheduled=False):
        check(not self.health, '请先检查设置中的运行环境')
        kind, text = data['kind'], data['text'].strip()
        check(kind in ('topic', 'links', 'pdf'), '未知输入类型')
        project = self._project(data.get('project_id') or DEFAULT_PROJECT_ID)
        check(not project.get('archived'), '该项目已归档，请选择其他项目')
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
        title = self._workspace_text(data.get('title'), label, 120, '任务名称')
        self.state['jobs'].append({'id': job_id, 'label': label, 'title': title, 'project_id': project['id'],
                                   'kind': kind, 'mode': mode, 'state': 'queued',
                                   'created': now.strftime('%Y-%m-%d %H:%M'), 'scheduled': scheduled, 'brief_open': True,
                                   'report_instructions': self.report_config()['default_instructions'], 'message': '',
                                   'archived': False, 'deleted': False})
        if scheduled:
            self.state['scheduled'] = now.date().isoformat()
        self.save()
        return job_id

    def batch(self, j, *, active=False):
        from . import task_chat
        pointer = papers.read_json(task_chat.folder(self, j, active=active) / 'batch.json')
        if not pointer:
            return {}
        return papers.read_json(papers.batch_file(self.home, pointer['id']), {})

    def card_path(self, slug):
        check(re.fullmatch('[0-9a-f]{16}', slug), '论文标识无效')
        return self.base / 'covers' / (slug + '.png')

    def issue_path(self, row):
        return self.base / 'reports' / (row['id'] + '.png')

    def report_path(self, row):
        # HTML 日报按自然日归档，避免把渠道后缀暴露在文件名中。
        return self.base / 'reports' / (row['id'][:10] + '.html')

    def _attempt_checkpoint(self, item):
        attempt = item.get('attempt')
        if not isinstance(attempt, str) or not re.fullmatch(r'a-\d{4,}', attempt):
            return {}
        path = self.home / 'kernel' / 'state' / 'attempts' / (attempt + '.json')
        return papers.read_json(path, {}) if path.is_file() else {}

    @staticmethod
    def _checkpoint_model_reason(attempt):
        if not isinstance(attempt, dict):
            return ''
        calls = attempt.get('calls') or []
        history = attempt.get('history') or []
        for call, entry in zip(reversed(calls), reversed(history)):
            output = entry.get('result', '') if isinstance(entry, dict) else ''
            if isinstance(output, dict):
                output = json.dumps(output, ensure_ascii=False)
            reason = paper_recovery.model_reason(output, call.get('http_status'), call.get('upstream_error'))
            if reason:
                return reason
        return paper_recovery.model_reason(attempt.get('reason', ''))

    def _recovery_candidate(self, item):
        """Return a safe replay plan only for transient paper failures."""
        if item.get('status') != 'failed':
            return None
        attempt = self._attempt_checkpoint(item)
        if item.get('network_error'):
            return 'network', item.get('error') or '论文原文网络请求失败', '重试原文下载'
        reason = self._checkpoint_model_reason(attempt) or paper_recovery.model_reason(item.get('error', ''))
        if reason:
            action = '从精读检查点恢复' if attempt else '重新执行该论文的精读'
            return 'model', reason, action
        return None

    def _schedule_recovery(self, job, batch, selection, thread):
        """Schedule bounded retries for only transient, failed papers."""
        from . import task_chat
        if not batch.get('items'):
            return False
        indices = selection if selection is not None else range(len(batch['items']))
        candidates, blocked, details = [], [], []
        max_delay = 0
        for index in indices:
            if not isinstance(index, int) or not 0 <= index < len(batch['items']):
                continue
            item = batch['items'][index]
            diagnosis = self._recovery_candidate(item)
            if not diagnosis:
                if item.get('status') == 'failed':
                    blocked.append(index)
                    details.append(f'第 {index + 1} 篇：{item.get("error") or "原因无法安全判断"}，需要人工处理')
                continue
            kind, reason, action = diagnosis
            record = item.setdefault('auto_recovery', {'attempts': 0, 'history': []})
            attempts = int(record.get('attempts', 0))
            if attempts >= AUTO_RECOVERY_LIMIT:
                blocked.append(index)
                details.append(f'第 {index + 1} 篇：已达到自动恢复上限，需要人工处理')
                continue
            attempts += 1
            delays = paper_recovery.NETWORK_DELAYS if kind == 'network' else paper_recovery.MODEL_DELAYS
            delay = delays[min(attempts - 1, len(delays) - 1)]
            max_delay = max(max_delay, delay)
            record['attempts'] = attempts
            record.setdefault('history', []).append({
                'at': datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S'),
                'reason': reason, 'action': action, 'attempt': attempts,
            })
            candidates.append(index)
            details.append(f'第 {index + 1} 篇：{reason}，{action}（第 {attempts}/{AUTO_RECOVERY_LIMIT} 次）')
        if not candidates:
            if blocked:
                recovery = job.setdefault('recovery', {'attempts': 0, 'history': []})
                recovery.update(phase='manual', indices=[], blocked=blocked, next=0,
                                message='已达到自动恢复边界或无法判断安全恢复动作，请人工处理。')
                recovery.setdefault('history', []).append({
                    'at': datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S'),
                    'indices': [], 'blocked': blocked, 'delay': 0, 'details': details,
                })
                job.pop('retry_indices', None)
                job.update(state='failed', message='SIA 已分析失败原因：' + '；'.join(details))
                task_chat.add(thread, 'system', job['message'])
            return False
        recovery = job.setdefault('recovery', {'attempts': 0, 'history': []})
        recovery.update(phase='scheduled', indices=candidates, blocked=blocked,
                        next=time.time() + max_delay)
        recovery['attempts'] = max(recovery.get('attempts', 0), max(
            item.get('auto_recovery', {}).get('attempts', 0) for item in batch['items']))
        recovery.setdefault('history', []).append({
            'at': datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S'),
            'indices': candidates, 'blocked': blocked, 'delay': max_delay,
            'details': details,
        })
        job['retry_indices'] = candidates
        job.update(state='queued', next=time.time() + max_delay,
                   message='SIA 已分析失败原因，将自动恢复：' + '；'.join(details))
        task_chat.add(thread, 'system', job['message'])
        return True

    def push_report_draft(self, key):
        """Create one WeChat draft from an archived report without publishing it."""
        check(isinstance(key, str), '日报标识无效')
        source = self.state['issues'].get(key)
        check(source, '日报不存在或已被移除')
        s = self.settings
        check(s.get('appid') and s.get('secret'), '请先保存微信公众号 AppID 和 AppSecret')
        if source.get('draft_id'):
            return {'id': source['id'], 'state': source['state'], 'draft_id': source['draft_id'],
                    'title': source.get('title', '')}
        check(source.get('state') != 'uncertain', '上次写入结果未知，请先在微信后台核对，不能自动重发')

        row = None
        if source.get('mode') == 'draft' and source.get('owner') == s['appid'] and s.get('mode') != 'local':
            row = source
            row.update(state='ready', error='', next=0)
            row.pop('operation', None)
        else:
            existing = next((r for r in self.state['issues'].values()
                             if r.get('manual_push') and r.get('original') == source['id']
                             and r.get('owner') == s['appid']), None)
            if existing:
                if existing.get('draft_id'):
                    return {'id': existing['id'], 'state': existing['state'], 'draft_id': existing['draft_id'],
                            'title': existing.get('title', '')}
                check(existing.get('state') != 'uncertain', '该日报的微信写入结果未知，请先核对后台')
                row = existing
                row.update(state='ready', error='', next=0)
            else:
                row = copy.deepcopy(source)
                row.update(id=f"{source['id'][:10]}-wechat-manual-{uid()[:8]}",
                           original=source['id'], mode='draft', owner=s['appid'],
                           state='ready', error='', next=0, manual_push=True,
                           auto_cover=True, image_urls={})
                for field in ('draft_id', 'publish_id', 'media', 'draft_cover', 'url', 'operation'):
                    row.pop(field, None)
                self.state['issues'][row['id']] = row
                self.make_cover(row, daily=True)
        self.save()
        check(self.issue_path(row).is_file(), '日报封面尚未生成，请稍后重试')
        if not self.client:
            self.client = self.wechat_client()
        # Manual delivery always targets the draft API, even when scheduled
        # delivery is currently disabled in the local settings.
        account = dict(s, mode='draft')
        for _ in range(80):
            if row.get('state') in outbox.TERMINAL:
                break
            outbox.advance(row, account, self.client, self.save, self.issue_path(row).read_bytes,
                           now=time.time(), image_bytes=lambda digest: figures.read(self.base, digest))
            if row.get('next', 0) > time.time() and not row.get('draft_id'):
                break
        self.save()
        return {'id': row['id'], 'original': source['id'], 'state': row.get('state', ''),
                'draft_id': row.get('draft_id', ''), 'title': row.get('title', ''),
                'error': row.get('error', '')}

    def make_cover(self, row, *, daily=False):
        try:
            path = self.issue_path(row) if daily else self.card_path(row['slug'])
            if not path.is_file():
                cards = [self.state['cards'][k] for k in row['slugs']] if daily else [row]
                store(path, cover.render(cards, row['id'][:10] if daily else ''))
            row.pop('cover_retry', None)
        except (ValueError, OSError):
            # A missing renderer must not invalidate an approved reading or send a stale image.
            row['cover_retry'] = time.time() + 300

    def run_one(self):
        from . import task_chat
        with self.lock:
            ready = [j for j in self.state['jobs'] if j['state'] == 'queued' and j.get('next', 0) <= time.time()]
            job = next((j for j in ready if j.get('resuming')), ready[0] if ready else None)
            if self.stopping or not job or self.health:
                return
            # A waiting attempt owns the single kernel slot. Do not fail the rest of the queue.
            if (not job.get('resuming') and any(j['state'] == 'paused' and not j.get('archived') and not j.get('deleted')
                                                for j in self.state['jobs'])
                    and limits.load(self.config).parallel_attempts == 1):
                return
            t = task_chat.remember(self, job)
            folder = task_chat.folder(self, job)
            run_id = uid()
            defaults = job.get('report_instructions', '').strip()
            specific = t.get('instructions', '').strip()
            if defaults and specific:
                instructions = ('全局报告默认要求（本任务可补充或覆盖具体偏好）：\n' + defaults
                                + '\n\n本任务补充要求（优先）：\n' + specific)
            else:
                instructions = specific or defaults
            request = {'run': run_id, 'instructions': instructions, 'network_only': bool(job.get('tries'))}
            if job.get('refill'):
                request['refill'] = job['refill']
            if job.get('retry_indices'):
                request['retry_indices'] = job['retry_indices']
            job.update(state='reading', message='')
            task_chat.add(t, 'progress', '任务已启动，正在准备论文原文和精读流程。')
            self.save()
        try:
            write(folder / 'request.json', request)
            progress_file = folder / 'progress.ndjson'
            progress_offset = progress_file.stat().st_size if progress_file.is_file() else 0
            progress_buffer = ''
            progress_seen = set()
            worker = {}

            def run_worker():
                try:
                    with (folder / 'worker.log').open('ab') as log:
                        worker['result'] = subprocess.run(
                            [sys.executable, '-m', 'paperdesk.worker', str(self.home), str(folder)],
                            cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
                except BaseException as exc:
                    worker['error'] = exc

            thread = threading.Thread(target=run_worker, name='paperdesk-worker', daemon=True)
            thread.start()

            def consume_progress():
                nonlocal progress_offset, progress_buffer
                if not progress_file.is_file():
                    return
                with progress_file.open('rb') as stream:
                    stream.seek(progress_offset)
                    chunk = stream.read()
                if not chunk:
                    return
                progress_offset += len(chunk)
                progress_buffer += chunk.decode('utf-8', errors='replace')
                lines = progress_buffer.split('\n')
                progress_buffer = lines.pop()
                for line in lines:
                    try:
                        event = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if event.get('run') != run_id or not event.get('message'):
                        continue
                    key = (event.get('stage'), event.get('index'), event['message'])
                    if key in progress_seen:
                        continue
                    progress_seen.add(key)
                    with self.lock:
                        task_chat.add(t, 'progress', event['message'])
                        self.save()

            while thread.is_alive():
                thread.join(0.25)
                consume_progress()
            thread.join()
            consume_progress()
            if worker.get('error'):
                raise worker['error']
            proc = worker['result']
            result = papers.read_json(folder / 'result.json', {})
            batch = self.batch(job, active=True)
            code = proc.returncode
            current = result.get('run') == run_id and result.get('code') == code
            message = result.get('message', '') if current else '任务中断，请检查运行环境后续做。'
            cards, issues = [], []
            selection = (request.get('refill', {}).get('indices') or
                         request.get('retry_indices'))
            expected_batch = (request.get('refill') or {}).get('batch')
            if selection is not None and expected_batch and batch.get('id') != expected_batch:
                batch = {}  # Do not issue cards or schedule retries for a different batch.
            for index, item in enumerate(batch.get('items', [])):
                if selection is not None and index not in selection:
                    # An earlier card snapshot may have failed even though the note passed.
                    if item['status'] != 'published' or Path(item['note']).stem in self.state['cards']:
                        continue
                if not t.get('ask') and item['status'] == 'published':
                    try:
                        card = report.reviewed_card(self.home, item)
                        self.make_cover(card)
                        cards.append(card)
                    except (ValueError, KeyError, OSError, TypeError) as e:
                        issues.append(f'日报未收录：{e}')
            with self.lock:
                for card in cards:
                    self.state['cards'].setdefault(card['slug'], {**card, 'mode': job['mode'], 'job': job['id']})
                job.update(state={0: 'done', 3: 'paused'}.get(code, 'failed'), message=('\n'.join(issues) or (message if code else ''))[:1000])
                if not code and (issues or not current):
                    job['state'] = 'failed'
                    job['message'] = job['message'] or message
                from kernel.paper_recovery import NETWORK_DELAYS
                items = batch.get('items', [])
                network = [i for index, i in enumerate(items) if (selection is None or index in selection)
                           and i.get('network_error') and i.get('status') == 'failed']
                if code == 1 and current and (network or result.get('network_error')):
                    tries = job.get('tries', 0)
                    reason = network[0]['error'] if network else message
                    if tries < len(NETWORK_DELAYS):
                        delay = NETWORK_DELAYS[tries]
                        job.update(state='queued', tries=tries + 1, next=time.time() + delay,
                                   message=f'{reason} {delay} 秒后自动补试网络请求（{tries+1}/{len(NETWORK_DELAYS)}）。')
                    else:
                        job['message'] = f'{reason} 网络重试已结束，恢复连接后可续做。\n' + job['message'][:750]
                if (code == 1 and current and not t.get('ask') and not network
                        and not result.get('network_error')):
                    self._schedule_recovery(job, batch, selection, t)
                job.pop('resuming', None)
                if not t.get('ask'):
                    if selection and not code and any(i['status'] not in ('published', 'duplicate') for i in items):
                        job.update(state='failed', message='选中论文已处理，仍有未完成论文，请在任务对话中续做。')
                    task_chat.mark_partial(job, batch)
                    if job['state'] == 'partial' and current and code == 1 and not issues and not network:
                        # The worker's CLI summary contains paths; the UI already has per-paper errors.
                        if message.startswith('批次 ' + batch['id'] + '：'):
                            job['message'] = '已保留成功笔记，可只补读失败的论文。'
                if not t.get('ask'):
                    brief.recover_partial(self, job)
                task_chat.finish(self, job, batch)
                if job['state'] not in ('paused', 'queued'):
                    job.pop('refill', None)
                    job.pop('retry_indices', None)
                self.save()
        except Exception:
            with self.lock:
                job.update(state='failed', message='精读进程异常，请检查工作目录日志，再点续做。')
                job.pop('resuming', None)
                job.pop('refill', None)
                task_chat.add(t, 'system', job['message'])
                self.save()

    def retry(self, key):
        for j in self.state['jobs']:
            if j['id'] == key:
                check(j['state'] in ('paused', 'failed', 'partial'), '该任务不需要续做')
                from . import task_chat
                check(not task_chat.questions(self, j, self.batch(j, active=True)), '请先在任务对话中回答问题。')
                task_chat.add(task_chat.remember(self, j), 'user', '按原要求续做')
                task_chat.queue(j)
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
            brief.tick(self, day, clock)
            current = time.time()
            for rows, daily in ((self.state['cards'], False), (self.state['issues'], True)):
                due = next((row for row in rows.values() if 'cover_retry' in row and row['cover_retry'] <= current), None)
                if due:
                    self.make_cover(due, daily=daily)
                    self.save()
            archive_changed = False
            for r in self.state['issues'].values():
                archive = self.report_path(r)
                if not archive.exists() or r.get('_archive_id') != r['id']:
                    store(archive, report.archive(r, self.base))
                    r['_archive_id'] = r['id']
                    archive_changed = True
            if archive_changed:
                self.save()
            if s['mode'] == 'local' or self.wx_busy:
                return
            for r in self.state['issues'].values():
                if r['state'] in outbox.TERMINAL or r.get('next', 0) > time.time():
                    continue
                if r['mode'] != s['mode'] and not r.get('publish_id'):
                    continue
                if r.get('auto_cover') and not r.get('media') and not r.get('draft_id'):
                    if 'cover_retry' in r:
                        continue
                    if not self.issue_path(r).is_file():
                        self.make_cover(r, daily=True)
                        self.save()
                        if r.get('cover_retry'):
                            continue
                if not self.client:
                    self.client = self.wechat_client()
                image = self.issue_path(r) if r.get('auto_cover') else self.base / s['cover']
                outbox.advance(r, s, self.client, self.save, image.read_bytes,
                               image_bytes=lambda key: figures.read(self.base, key))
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

