"""Loopback-only UI. A per-installation launch key never travels in a request URL."""
import argparse
import fcntl
import hmac
import json
import os
import re
import secrets
import signal
import threading
from datetime import datetime
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from kernel import papers, paper_reading
from . import model_config
from .desk import Desk, CST, check, store, report, wechat

STATIC = Path(__file__).with_name('static')


def library(d):
    if not d.config.exists():
        return []
    return [{'slug': p['slug'], 'title': p['title'], 'year': p.get('year'), 'ref': p.get('arxiv') or p.get('doi', '')}
            for p in reversed(list(papers.catalog(d.home).values()))]


def view(d):
    s = d.settings
    jobs = []
    for j in reversed(d.state['jobs']):
        b = d.batch(j)
        items = [{'title': x.get('paper', {}).get('title', '') or '等待获取论文', 'state': x['status'],
                  'note': Path(x.get('note', '')).stem, 'error': str(x.get('error', ''))[:350]} for x in b.get('items', [])]
        jobs.append({**j, 'items': items})
    reports = [{k: v for k, v in row.items() if k not in ('owner', 'html')} for row in reversed(list(d.state['issues'].values()))]
    return {'settings': {k: s[k] for k in ('daily', 'topic', 'count', 'start', 'cut', 'mode', 'appid')},
            'modelConfig': model_config.public(d), 'connected': bool(s['secret']), 'health': d.health, 'new': not d.config.exists(), 'fault': d.fault,
            'now': datetime.now(CST).strftime('%Y-%m-%d %H:%M'), 'jobs': jobs, 'library': library(d), 'reports': reports,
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


def action(d, path, data):
    now = datetime.now(CST)
    if path == '/api/state':
        return view(d)
    if path == '/api/submit':
        return {'id': d.enqueue(data, now)}
    if path == '/api/config':
        d.configure(data)
    elif path == '/api/setup':
        return d.setup(data)
    elif path == '/api/model':
        return model_config.save(d, data)
    elif path == '/api/model-test':
        return model_config.probe(d, data)
    elif path == '/api/test':
        s = d.settings
        check(s['mode'] != 'local', '请先保存公众号设置')
        try:
            client = wechat.WeChat(s['appid'], (d.base / s['secret']).read_text().strip())
            client.auth()
            d.client = client
        except (wechat.Refused, wechat.Unknown) as exc:
            raise ValueError(str(exc)) from None
    elif path == '/api/diagnose':
        d.health = d.diagnose()
    elif path == '/api/retry':
        d.retry(data['id'])
    elif path == '/api/note':
        return note(d, data['slug'])
    elif path == '/api/original':
        import base64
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
        import base64
        slug, name = data['slug'], data['name']
        text = note(d, slug)['text']
        check(re.fullmatch(r'[\w.-]+\.(?:png|jpe?g|webp)', name, re.I) and f'../assets/{slug}/{name}' in text, '无法查看此图片')
        root = Path(papers.config(d.home)['vault']).expanduser().resolve()
        target = (root / 'assets' / slug / name).resolve()
        check(root in target.parents and target.is_file() and target.stat().st_size <= 16000000, '图片不可用')
        return {'data': base64.b64encode(target.read_bytes()).decode()}
    elif path == '/api/issue':
        if data.get('preview'):
            cards = d.pending(data['preview'])
            check(cards, '目前没有待编入日报的笔记')
            r = report.fit_issue(now.date().isoformat(), cards)
        elif data.get('sample'):
            p = note(d, data['sample'])
            entry = papers.catalog(d.home)[p['slug']]
            lines = report.excerpts(p['text'])
            check(lines, '这篇笔记暂时没有可摘录的段落')
            return report.issue(now.date().isoformat(), [{'slug': p['slug'], 'title': entry['title'], 'lines': lines,
                                                          'ref': entry.get('arxiv') or entry.get('doi') or ''}])
        else:
            r = d.state['issues'][data['id']]
        return {'html': r['html'], 'title': r['title']}
    else:
        raise ValueError('未知操作')
    return {'ok': True}


class LimaServer(ThreadingHTTPServer):
    """A guest-local signal, not a network endpoint, requests a clean idle stop."""
    stop_requested = False

    def request_stop(self, *_):
        self.stop_requested = True

    def service_actions(self):
        if not self.stop_requested:
            return
        self.stop_requested = False
        # Delivery holds the lock throughout a write. Do not defer a refused
        # stop: the operator should never get a surprise shutdown later.
        d = self.desk
        if not d.lock.acquire(blocking=False):
            return
        try:
            if (any(j['state'] == 'reading' for j in d.state['jobs']) or
                    any(r['state'] == 'writing' for r in d.state['issues'].values())):
                return
            d.stopping = True
            raise SystemExit(0)
        finally:
            d.lock.release()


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
        files = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'), '/style.css': ('style.css', 'text/css')}
        for name in ('reader.css', 'reader.js', 'katex.min.css', 'katex.min.js', 'markdown-it.umd.min.js', 'highlight.min.js'):
            files['/' + name] = (name if name.startswith('reader.') else 'vendor/' + name,
                                  'text/css' if name.endswith('.css') else 'text/javascript')
        if not self.local() or self.path not in files:
            return self.send(404, {})
        filename, kind = files[self.path]
        self.send(200, (STATIC / filename).read_bytes(), kind)

    def do_POST(self):
        if (not self.local() or self.headers.get_content_type() != 'application/json' or
                not hmac.compare_digest(self.server.key.encode(), self.headers.get('X-Desk-Key', '').encode())):
            return self.send(403, {'error': '请双击启动脚本重新打开工作台。'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            check(1 <= length <= 44 * 1024 * 1024, '本次上传上限为 30 MiB')
            self.connection.settimeout(45)
            data = json.loads(self.rfile.read(length))
            check(isinstance(data, dict), '无效请求')
            if self.path == '/api/model-test':
                # A slow model endpoint must not stall the scheduler or the UI.
                answer = action(self.server.desk, self.path, data)
            else:
                with self.server.desk.lock:
                    check(not self.server.desk.stopping, '工作台正在关闭')
                    answer = action(self.server.desk, self.path, data)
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
    parser.add_argument('--link', action='store_true', help='Print private launch URL for this user')
    parser.add_argument('--lima', action='store_true', help='Enable guest-only idle stop and port identification')
    args = parser.parse_args()
    os.umask(0o077)
    base = args.home.expanduser().resolve() / 'kernel/paperdesk'
    base.mkdir(parents=True, exist_ok=True)
    secret = base / 'access'
    if args.link:
        if not secret.is_file():
            raise SystemExit(1)
        from urllib.request import Request, build_opener, ProxyHandler
        from .wechat import NoRedirect
        url = f'http://127.0.0.1:{args.port}/'
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(url, timeout=2) as res:
                check(b'paperdesk' in res.read(), '端口已被其他程序占用。')
            with (base / 'server.lock').open('a') as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise SystemExit(1)
        except (OSError, ValueError):
            raise SystemExit(1)
        print(url + '#' + secret.read_text())
        return
    lock = (base / 'server.lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit('该工作台已经启动。')
    server_type = LimaServer if args.lima else ThreadingHTTPServer
    server = server_type(('127.0.0.1', args.port), Handler)
    if args.lima:
        server.instance_id = secrets.token_hex(16)  # Public nonce, unrelated to the access key.
        signal.signal(signal.SIGUSR1, server.request_stop)
    if not secret.exists():
        store(secret, secrets.token_hex(32).encode())
    server.key = secret.read_text()
    check(re.fullmatch('[0-9a-f]{64}', server.key), '工作台访问凭据格式异常')
    server.desk = Desk(args.home.expanduser())
    for reading in (True, False):
        threading.Thread(target=server.desk.loop, args=(reading,), daemon=True).start()
    print(f'论文工作台已就绪（127.0.0.1:{server.server_port}）。用 python3 -m paperdesk --link 查看私有入口。', flush=True)
    with server:
        server.serve_forever()


if __name__ == '__main__':
    main()
