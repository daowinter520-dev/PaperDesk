"""Loopback-only UI. A per-installation launch key never travels in a request URL."""
import argparse
import base64
import hmac
import json
import os
import re
import secrets
import signal
import threading
from datetime import datetime
from pathlib import Path
from http.server import BaseHTTPRequestHandler

from kernel import papers, paper_reading
from . import brief, service, task_chat, cover, model_config, wechat, wechat_center, morning
from .desk import Desk, CST, check, store, report

STATIC = Path(__file__).with_name('static')


def library(d):
    if not d.config.exists():
        return []
    return [{'slug': p['slug'], 'title': p['title'], 'year': p.get('year'), 'ref': p.get('arxiv') or p.get('doi', '')}
            for p in reversed(list(papers.catalog(d.home).values()))]


def cover_warning(d):
    if any('cover_retry' in r for table in ('cards', 'issues') for r in d.state[table].values()):
        return cover.ERROR + ' 已保留正文，系统将自动重试。'
    return ''


def view(d):
    s = d.settings
    jobs = []
    for j in reversed(d.state['jobs']):
        b = d.batch(j)
        items = [{'title': x.get('paper', {}).get('title', '') or '等待获取论文', 'state': x['status'],
                  'review': x.get('review'), 'note': Path(x.get('note', '')).stem,
                  'error': str(x.get('error', ''))[:350]} for x in b.get('items', [])]
        thread = d.state.get('threads', {}).get(j['id'], {})
        jobs.append({**j, 'items': items, 'counts': task_chat.counts(b), 'batch': b.get('id'),
                     'ask': bool(thread.get('ask')), 'chatVersion': thread.get('version', 0)})
    reports = [{k: v for k, v in row.items() if k not in ('owner', 'html', 'media', 'cover_retry', 'draft_cover', 'digest', 'image_urls', '_archive_id')} for row in reversed(list(d.state['issues'].values()))]
    workspace = d.workspace()
    return {'settings': {k: s[k] for k in ('daily', 'topic', 'count', 'start', 'cut', 'mode', 'appid')},
            'reportConfig': d.report_config(),
            'wechat': wechat_center.public(d), 'modelConfig': model_config.public(d), 'connected': bool(s['secret']), 'health': d.health, 'new': not d.config.exists(), 'fault': d.fault or cover_warning(d),
            'now': datetime.now(CST).strftime('%Y-%m-%d %H:%M'), 'jobs': jobs, 'library': library(d), 'reports': reports,
            'projects': workspace['projects'], 'deletedTasks': workspace['deletedTasks'],
            'editions': d.editions.public(), 'editionWarning': d.editions.warning,
            'waiting': brief.waiting(d, datetime.now(CST).date().isoformat()),
            'morning': morning.public(d),
            'pending': {mode: len(d.pending(mode)) for mode in ('local', 'draft', 'publish')}}


def note(d, slug):
    check(re.fullmatch('[0-9a-f]{16}', slug) and slug in papers.catalog(d.home), '未找到该论文')
    root = Path(papers.config(d.home)['vault']).expanduser().resolve()
    path = (root / 'papers' / (slug + '.md')).resolve()
    check(root in path.parents and path.is_file(), '笔记文件不在知识库中')
    text = path.read_text(encoding='utf-8')
    entry = papers.catalog(d.home)[slug]
    refs = paper_reading.links(entry)
    return {'text': text, 'slug': slug, 'links': refs, 'title': entry['title'], 'year': entry.get('year','')}


def issue_view(d, data, day):
    mode, slug = data.get('preview'), data.get('sample')
    rebuild = data.get('rebuild')
    check(sum(bool(data.get(k)) for k in ('testDraft', 'preview', 'sample', 'id', 'rebuild')) == 1, '请选择一篇简报')
    if data.get('testDraft'):
        r = wechat_center.SAMPLE
        fixed = bool(d.settings['cover'])
    elif rebuild:
        day = rebuild['day']
        r, _, info = brief.prepare(d, day, rebuild['mode'])
        fixed = rebuild['mode'] == 'draft' and d.settings['cover_mode'] == 'fixed'
    elif mode:
        day, r = brief.preview(d, mode, day)
        fixed = mode != 'local' and d.settings['cover_mode'] == 'fixed'
    elif slug:
        p = note(d, slug)
        entry = papers.catalog(d.home)[slug]
        card = d.state['cards'].get(slug)
        lines = report.excerpts(p['text']) or (card and card['lines'])
        check(lines, '这篇笔记暂时没有可摘录的段落')
        r = report.issue(day, [{'slug': slug, 'title': entry['title'], 'lines': lines,
                                'figure': (card or {}).get('figure'), 'ref': entry.get('arxiv') or entry.get('doi') or '',
                                'links': paper_reading.links(entry)}], d.report_config())
        fixed = False
    else:
        r = d.state['issues'][data['id']]
        day = r['id'][:10]
        fixed = r['mode'] != 'local' and not r.get('auto_cover')

    fields = wechat.article_fields(r, local=d.base)
    answer = {'title': fields['title'], 'html': fields['content'], 'digest': fields['digest'],
              'fixed': fixed, 'day': day, 'state': r.get('state', ''), 'account': d.settings['account_name'] or 'PaperDesk'}
    if rebuild:
        answer['rebuild'] = info
    try:
        if data.get('testDraft'):
            raw = wechat_center.sample_cover(d)
        elif data.get('wechat') and fixed:
            # A legacy draft without a snapshot must never borrow a newer account image.
            uncertain = r.get('operation') == 'draft' and r.get('state') in ('writing', 'uncertain')
            sent = r.get('draft_id') or r.get('publish_id') or uncertain
            name = r.get('draft_cover') if sent else d.settings['cover']
            if not name:
                return dict(answer, coverError='未记录当时的固定封面' if sent else '未设置固定封面')
            raw = wechat_center.fixed_cover(d, name)
        elif mode or rebuild:
            raw = cover.render([d.state['cards'][k] for k in r['slugs']], day)
        elif slug:
            path = d.card_path(slug)
            raw = path.read_bytes() if path.is_file() else cover.render([card or entry])
        elif 'auto_cover' in r:
            raw = d.issue_path(r).read_bytes()
        else:
            return dict(answer, coverError='旧版归档未保存当期配图')
        answer.update(cover=base64.b64encode(raw).decode(), coverType='jpeg' if raw.startswith(b'\xff\xd8\xff') else 'png')
    except (OSError, ValueError):
        answer['coverError'] = '固定封面不可用' if fixed and data.get('wechat') else cover.ERROR
    return answer


def action(d, path, data):
    now = datetime.now(CST)
    if path == '/api/state':
        return view(d)
    if path == '/api/issue/rebuild':
        return brief.regenerate(d, data)
    if path == '/api/report/draft':
        return d.push_report_draft(data.get('id'))
    if path == '/api/task/refill':
        return task_chat.refill(d, data)
    if path in ('/api/task', '/api/task/send'):
        return task_chat.action(d, data, submit=path.endswith('/send'))
    if path == '/api/submit':
        return {'id': d.enqueue(data, now)}
    if path == '/api/project/create':
        return {'project': d.create_project(data)}
    if path == '/api/project/rename':
        return {'project': d.rename_project(data)}
    if path in ('/api/task/archive', '/api/task/restore', '/api/task/delete', '/api/task/restore-deleted'):
        operation = path.rsplit('/', 1)[-1]
        return {'task': d.task_action(data, operation)}
    if path == '/api/morning/config':
        return {'morning': morning.configure(d, data)}
    if path == '/api/morning/run':
        return morning.start_run(d, manual=True)
    if path == '/api/morning/preview':
        return morning.preview(d, data)
    if path == '/api/morning/push':
        return morning.push(d, data)
    if path == '/api/morning/retry':
        return morning.retry(d, data)
    if path == '/api/morning/resubmit':
        return morning.resubmit(d, data)
    if path == '/api/config':
        d.configure(data)
    elif path == '/api/report-config':
        return {'reportConfig': d.configure_report(data)}
    elif path == '/api/setup':
        return d.setup(data)
    elif path == '/api/model':
        return model_config.save(d, data)
    elif path == '/api/model-test':
        return model_config.probe(d, data)
    elif path == '/api/wechat/config':
        wechat_center.configure(d, data)
    elif path in ('/api/wechat/probe', '/api/wechat/draft', '/api/test'):
        if path == '/api/test':
            result = wechat_center.run(d, {'revision': d.settings['wx_revision']})
            check(result['ok'], result['message'])
        else:
            return wechat_center.run(d, data, draft=path.endswith('/draft'))
    elif path == '/api/diagnose':
        d.health = d.diagnose()
    elif path == '/api/retry':
        d.retry(data['id'])
    elif path == '/api/note':
        return note(d, data['slug'])
    elif path == '/api/original':
        slug = data['slug']
        text = note(d, slug)['text']
        rel = paper_reading.original({'slug':slug})
        root = Path(papers.config(d.home)['vault']).expanduser().resolve()
        pdf = (root / rel).resolve()
        check(f'](../{rel})' in text and pdf == root / rel and pdf.is_file()
              and pdf.stat().st_size <= 40*1024*1024, '本地原文不可用')
        raw = pdf.read_bytes()
        check(raw.lstrip().startswith(b'%PDF-'), '无效的 PDF')
        return {'data': base64.b64encode(raw).decode()}
    elif path == '/api/asset':
        slug, name = data['slug'], data['name']
        text = note(d, slug)['text']
        check(re.fullmatch(r'[\w.-]+\.(?:png|jpe?g|webp)', name, re.I) and f'../assets/{slug}/{name}' in text, '无法查看此图片')
        root = Path(papers.config(d.home)['vault']).expanduser().resolve()
        target = (root / 'assets' / slug / name).resolve()
        check(root in target.parents and target.is_file() and target.stat().st_size <= 16000000, '图片不可用')
        return {'data': base64.b64encode(target.read_bytes()).decode()}
    elif path == '/api/issue':
        return issue_view(d, data, now.date().isoformat())
    else:
        raise ValueError('未知操作')
    return {'ok': True}


LimaServer = service.DeskServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, obj, kind='application/json'):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', kind + '; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        if self.path == '/' and isinstance(self.server, LimaServer):
            self.send_header('X-PaperDesk-Instance', self.server.instance_id)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src data:; font-src 'self' data:; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        host = self.headers.get('Host')
        return (host in (f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}')
                and self.headers.get('Origin', 'http://' + host) == 'http://' + host)

    def do_GET(self):
        files = {'/wechat.js': ('wechat.js', 'text/javascript'), '/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'), '/style.css': ('style.css', 'text/css')}
        for name in ('edition.js', 'thread.js', 'thread.css', 'service.js', 'service.css', 'reader.css', 'reader.js', 'preview.js', 'preview.css', 'katex.min.css', 'katex.min.js', 'markdown-it.umd.min.js', 'highlight.min.js'):
            files['/' + name] = (name if name.startswith(('edition.', 'reader.', 'preview.', 'service.', 'thread.')) else 'vendor/' + name,
                                  'text/css' if name.endswith('.css') else 'text/javascript')
        if not self.local() or self.path not in files:
            return self.send(404, {})
        filename, kind = files[self.path]
        self.send(200, (STATIC / filename).read_bytes(), kind)

    def lifecycle(self, data, authorized):
        server = self.server
        op = data.get('op')
        check(op in ('stop', 'restart') and data.get('confirm') is True, '请确认关闭或重启服务。')
        if not authorized and not hmac.compare_digest(
                service.proof(server.key, server.instance_id, op).encode(), self.headers.get('X-Desk-Control', '').encode()):
            return self.send(403, {'error': '请重新打开工作台。'})
        check(data.get('instance') == server.instance_id, '服务已切换，请刷新页面后重新确认。')
        if not server.reserve_idle():
            return self.send(409, {'error': service.BUSY})
        try:
            self.send(200, {'accepted': op})
        finally:
            server.transition = op

    def do_POST(self):
        authorized = hmac.compare_digest(self.server.key.encode(), self.headers.get('X-Desk-Key', '').encode())
        control = self.path == '/api/service' and isinstance(self.server, service.DeskServer)
        if (not self.local() or self.headers.get_content_type() != 'application/json' or
                not (authorized or (control and self.headers.get('X-Desk-Control')))):
            return self.send(403, {'error': '请双击启动脚本重新打开工作台。'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if control:
                check(length <= 512, '无效请求')
            check(1 <= length <= 44 * 1024 * 1024, '本次上传上限为 30 MiB')
            self.connection.settimeout(45)
            data = json.loads(self.rfile.read(length))
            check(isinstance(data, dict), '无效请求')
            if control:
                return self.lifecycle(data, authorized)
            if self.path == '/api/edition':
                editions = self.server.desk.editions
                day = data['day']
                check(isinstance(day, str), '请选择精读日期')
                if data.get('rebuild') is True:
                    editions.sync(force=day)
                    return self.send(200, {'ok': True})
                return self.send(200, editions.fetch(day, data.get('preview') is True), 'application/octet-stream')
            if self.path in ('/api/model-test', '/api/wechat/probe', '/api/wechat/draft', '/api/report/draft',
                             '/api/morning/push', '/api/morning/retry', '/api/morning/resubmit', '/api/test'):
                # A slow network request must not stall the scheduler or the UI.
                with self.server.desk.lock:
                    check(not self.server.desk.stopping, '工作台正在关闭')
                    self.server.network_tasks = getattr(self.server, 'network_tasks', 0) + 1
                try:
                    answer = action(self.server.desk, self.path, data)
                finally:
                    with self.server.desk.lock:
                        self.server.network_tasks -= 1
            else:
                with self.server.desk.lock:
                    check(not self.server.desk.stopping, '工作台正在关闭')
                    answer = action(self.server.desk, self.path, data)
                    if self.path == '/api/state' and isinstance(self.server, service.DeskServer):
                        answer['service'] = {'instance': self.server.instance_id, 'lima': self.server.lima}
            self.send(200, answer)
        except ValueError as exc:
            self.send(400, {'error': str(exc)[:500]})
        except (KeyError, TypeError, AttributeError):
            self.send(400, {'error': '请检查输入内容和设置'})
        except Exception:
            self.send(500, {'error': '本地处理异常，请核对运行环境、文件权限及磁盘空间。'})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--home', type=Path, default=Path.home() / '.sia-paper')
    parser.add_argument('--port', type=int, default=8768)
    commands = parser.add_mutually_exclusive_group()
    for op in ('link', 'stop', 'restart'):
        commands.add_argument('--' + op, action='store_const', const=op, dest='command')
    parser.add_argument('--lima', action='store_true', help='Enable guest-only idle stop signal')
    args = parser.parse_args()
    os.umask(0o077)
    base = args.home.expanduser().resolve() / 'kernel/paperdesk'
    if args.command:
        return service.control(base, args.port, args.command)
    base.mkdir(parents=True, exist_ok=True)
    secret = base / 'access'
    lock = service.acquire(base / 'server.lock')
    server = service.DeskServer(('127.0.0.1', args.port), Handler)
    server.lima = args.lima
    if args.lima:
        signal.signal(signal.SIGUSR1, server.request_stop)
    if not secret.exists():
        store(secret, secrets.token_hex(32).encode())
    server.key = secret.read_text()
    check(re.fullmatch('[0-9a-f]{64}', server.key), '工作台访问凭据格式异常')
    server.desk = Desk(args.home.expanduser())
    service.identify(lock, server)
    threading.Thread(target=server.desk.editions.loop, daemon=True).start()
    for reading in (True, False):
        threading.Thread(target=server.desk.loop, args=(reading,), daemon=True).start()
    print(f'论文工作台已就绪（127.0.0.1:{server.server_port}）。用 python3 -m paperdesk --link 查看私有入口。', flush=True)
    try:
        with server:
            server.serve_forever(poll_interval=0.1)
    except SystemExit:
        if server.transition != 'restart':
            raise
        service.restart(lock)


if __name__ == '__main__':
    main()
