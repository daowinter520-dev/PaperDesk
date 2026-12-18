"""One SIA invocation per subprocess: signals and kernel locks stay on the main thread."""
import fcntl
import ipaddress
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlencode
from urllib.request import build_opener, Request, ProxyHandler

from kernel import papers, paper_sources as sources


def validate_url(url):
    u = urlsplit(url)
    if u.scheme != 'https' or u.username is not None or not u.hostname or u.port not in (None, 443):
        raise ValueError('只接收公开 HTTPS 论文地址')
    if any(not ipaddress.ip_address(info[4][0]).is_global for info in socket.getaddrinfo(u.hostname, 443)):
        raise ValueError('不能访问内网地址')


class Redirect(sources.PublicFileRedirect):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def bounded_fetch(url, data=None, headers=None, method=None):
    validate_url(url)
    req = Request(url, data=data, headers={'User-Agent': 'SIA-paper/1.0', **(headers or {})}, method=method)
    with build_opener(ProxyHandler({}), Redirect()).open(req, timeout=45) as response:
        data = response.read(40 * 1024 * 1024 + 1)
        if len(data) > 40 * 1024 * 1024:
            raise ValueError('论文下载超过 40 MiB')
        return data, response.headers.get('Content-Type', ''), response.url


def run(home, folder):
    job = papers.read_json(folder / 'input.json')
    # Only this isolated worker handles web inputs. No path or file: links from the text field.
    sources.fetch = bounded_fetch
    pointer = folder / 'batch.json'
    if pointer.exists():
        batch = papers.read_json(papers.batch_file(home, papers.read_json(pointer)['id']))
        resume = any(i.get('attempt') for i in batch['items'])
    else:
        if job['kind'] == 'topic':
            query = job['text']
            params = urlencode({'search_query': query if ':' in query else 'all:' + query,
                                'start': 0, 'max_results': job['count'], 'sortBy': 'submittedDate',
                                'sortOrder': 'descending'})
            found = sources.arxiv_query(params)
            if not found:
                raise ValueError('arXiv 未返回论文，请尝试英文主题或调整检索式。')
            items = [{'input': p['url'], 'paper': p, 'status': 'pending'} for p in found]
        else:
            items = [{'input': v, 'status': 'pending'} for v in job['inputs']]
        batch = papers.new_batch(home, 'collect' if job['kind'] == 'topic' else 'read', job['label'], items)
        papers.write_json(pointer, {'id': batch['id']})
        resume = False
    code, message = papers.run_batch(home, batch, resume=resume)
    papers.write_json(folder / 'result.json', {'code': code, 'message': message[:1800]})
    return code


if __name__ == '__main__':
    home, folder = map(Path, sys.argv[1:])
    with (folder / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            status = run(home, folder)
        except (ValueError, OSError) as exc:
            papers.write_json(folder / 'result.json', {'code': 1, 'message': str(exc)[:600]})
            status = 1
        sys.exit(status)
