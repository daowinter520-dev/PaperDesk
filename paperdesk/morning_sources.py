"""Safe, read-only source collection for the AI morning brief."""
from __future__ import annotations

import gzip
import io
import zlib
import hashlib
import html
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree as ET

from .report import clean

MAX_URL = 2048
MAX_RESPONSE = 2_000_000
MAX_FEED_RESPONSE = 3_000_000
MAX_ARTICLE_RESPONSE = 1_500_000
MAX_ARTICLE_CONTENT = 12_000
UA = 'PaperDesk/1.0 (+https://github.com/daowinter520-dev)'
AI_TERMS = re.compile(
    r'\b(?:ai|a\.i\.|agi|llm|llms|gpt|chatgpt|openai|anthropic|claude|gemini|deepseek|qwen|llama|mistral|agent|agents|agentic|'
    r'machine learning|deep learning|neural|transformer|diffusion|multimodal|vision language|vlm|rag|retrieval augmented|'
    r'embedding|embeddings|reinforcement learning|rlhf|fine[- ]?tuning|inference|model|models|foundation model|generative)\b',
    re.I,
)
OFFICIAL_FEEDS = (
    ('Hugging Face Blog', 'https://huggingface.co/blog/feed.xml'),
    ('OpenAI News', 'https://openai.com/news/rss.xml'),
    ('Google AI Blog', 'https://blog.google/technology/ai/rss/'),
    ('Google DeepMind', 'https://deepmind.google/blog/rss.xml'),
)


class FetchError(ValueError):
    """A source or URL could not be read safely."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ('script', 'style', 'noscript', 'svg'):
            self.skip += 1

    def handle_endtag(self, tag):
        if tag.lower() in ('script', 'style', 'noscript', 'svg') and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


_ARTICLE_SKIP_TAGS = frozenset((
    'script', 'style', 'noscript', 'svg', 'canvas', 'template', 'iframe',
    'form', 'button', 'select', 'textarea',
))
_ARTICLE_BOILER_TAGS = frozenset(('nav', 'footer', 'header', 'aside'))
_ARTICLE_BLOCK_TAGS = frozenset((
    'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'blockquote', 'pre',
))
_ARTICLE_MARKER = re.compile(
    r'(?:^|[\s_-])(?:article|post|entry|story|news)[\s_-]*(?:body|content|text|main)|'
    r'articlebody|rich_media_content|js_content|markdown-body|content-body|body-content',
    re.I,
)
_ARTICLE_NOISE = re.compile(
    r'(?i)^(?:advertisement|sponsored|subscribe|sign up|log in|share this|copy link|'
    r'cookie|accept all|privacy policy|terms of use|all rights reserved|'
    r'版权所有|免责声明|扫码关注|关注我们|相关阅读|推荐阅读|上一篇|下一篇|阅读原文|查看原文)',
)


def _clean_paragraph(value):
    return html.unescape(' '.join(str(value or '').replace('\xa0', ' ').split()))


class _ArticleExtractor(HTMLParser):
    """Collect article-like blocks while discarding navigation and scripts."""

    _VOID_TAGS = frozenset((
        'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link',
        'meta', 'param', 'source', 'track', 'wbr',
    ))

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.boilerplate = 0
        self.in_title = False
        self.ld_depth = 0
        self.ld_parts = []
        self.ld_docs = []
        self.title_parts = []
        self.meta_description = ''
        self.og_description = ''
        self.meta_title = ''
        self.block_tag = ''
        self.block_parts = []
        self.open_tags = []
        self.article_depth = 0
        self.main_depth = 0
        self.article_parts = []
        self.main_parts = []
        self.body_parts = []
        self.all_blocks = []
        self.article_blocks = []
        self.main_blocks = []

    @staticmethod
    def _attrs(attrs):
        return {str(key).lower(): str(value or '').strip() for key, value in attrs}

    def _remember_meta(self, attrs):
        values = self._attrs(attrs)
        key = (values.get('property') or values.get('name') or values.get('itemprop') or '').lower()
        content = values.get('content') or ''
        if not content:
            return
        if key in ('og:title', 'twitter:title'):
            self.meta_title = self.meta_title or content
        elif key == 'og:description':
            self.og_description = self.og_description or content
        elif key in ('description', 'twitter:description'):
            self.meta_description = self.meta_description or content

    @staticmethod
    def _is_article(tag, attrs):
        if tag == 'article':
            return True
        values = _ArticleExtractor._attrs(attrs)
        marker = ' '.join((values.get('id', ''), values.get('class', ''),
                           values.get('itemprop', ''), values.get('property', ''),
                           values.get('role', '')))
        return bool(_ARTICLE_MARKER.search(marker))

    def _push_tag(self, tag, attrs):
        if tag in self._VOID_TAGS:
            return
        values = self._attrs(attrs)
        is_article = self._is_article(tag, attrs)
        is_main = tag == 'main' or values.get('role', '').lower() == 'main'
        self.open_tags.append((tag, is_article, is_main))
        if is_article:
            self.article_depth += 1
        if is_main:
            self.main_depth += 1

    def _pop_tag(self, tag):
        index = -1
        for position in range(len(self.open_tags) - 1, -1, -1):
            if self.open_tags[position][0] == tag:
                index = position
                break
        if index < 0:
            return
        while len(self.open_tags) > index:
            _, is_article, is_main = self.open_tags.pop()
            if is_article and self.article_depth:
                self.article_depth -= 1
            if is_main and self.main_depth:
                self.main_depth -= 1

    def handle_starttag(self, tag, attrs):
        tag = (tag or '').lower()
        if tag == 'meta':
            if not self.skip and not self.boilerplate:
                self._remember_meta(attrs)
            return
        if tag == 'script':
            values = self._attrs(attrs)
            if (not self.skip and not self.boilerplate and
                    'ld+json' in values.get('type', '').lower()):
                self.ld_depth = 1
                self.ld_parts = []
            self.skip += 1
            return
        if tag in _ARTICLE_SKIP_TAGS:
            self.skip += 1
            return
        if tag in _ARTICLE_BOILER_TAGS:
            self.boilerplate += 1
            return
        if self.skip or self.boilerplate:
            return
        if tag in ('br', 'hr'):
            if self.block_tag:
                self.block_parts.append(' ')
            if self.article_depth:
                self.article_parts.append(' ')
            if self.main_depth:
                self.main_parts.append(' ')
            self.body_parts.append(' ')
            return
        if tag in ('div', 'section', 'article', 'main', 'p', 'h1', 'h2', 'h3',
                   'h4', 'h5', 'h6', 'li', 'blockquote', 'pre', 'tr'):
            self.body_parts.append(' ')
        if tag == 'title':
            self.in_title = True
            return
        if tag in _ARTICLE_BLOCK_TAGS:
            if self.block_parts:
                self._flush_block()
            self.block_tag = tag
            self.block_parts = []
        self._push_tag(tag, attrs)

    def handle_endtag(self, tag):
        tag = (tag or '').lower()
        if tag == 'script':
            if self.ld_depth:
                self.ld_docs.append(''.join(self.ld_parts))
                self.ld_parts = []
                self.ld_depth = 0
            if self.skip:
                self.skip -= 1
            return
        if tag in _ARTICLE_SKIP_TAGS:
            if self.skip:
                self.skip -= 1
            return
        if tag in _ARTICLE_BOILER_TAGS:
            if self.boilerplate:
                self.boilerplate -= 1
            return
        if self.skip or self.boilerplate:
            return
        if tag == 'title':
            self.in_title = False
            return
        if tag in _ARTICLE_BLOCK_TAGS and self.block_tag:
            self._flush_block()
            self.block_tag = ''
            self.block_parts = []
            if self.article_depth:
                self.article_parts.append(' ')
            if self.main_depth:
                self.main_parts.append(' ')
            self.body_parts.append(' ')
        self._pop_tag(tag)

    def handle_data(self, data):
        if self.ld_depth:
            self.ld_parts.append(data)
            return
        if self.in_title and not self.skip and not self.boilerplate:
            self.title_parts.append(data)
            return
        if self.skip or self.boilerplate:
            return
        if self.block_tag:
            self.block_parts.append(data)
        if self.article_depth:
            self.article_parts.append(data)
        if self.main_depth:
            self.main_parts.append(data)
        self.body_parts.append(data)

    def _flush_block(self):
        if not self.block_tag:
            return
        text = _clean_paragraph(''.join(self.block_parts))
        self.block_parts = []
        if not text:
            return
        if (len(text) < 12 and not (self.article_depth or self.main_depth)
                and self.block_tag not in ('h1', 'h2', 'h3', 'h4')):
            return
        if len(text) <= 90 and _ARTICLE_NOISE.search(text):
            return
        if text not in self.all_blocks:
            self.all_blocks.append(text)
        if self.article_depth and text not in self.article_blocks:
            self.article_blocks.append(text)
        if self.main_depth and text not in self.main_blocks:
            self.main_blocks.append(text)

    @staticmethod
    def _ld_values(docs):
        bodies, descriptions, titles = [], [], []

        def add_unique(target, value):
            if isinstance(value, str):
                text = _clean_paragraph(value)
                if text and text not in target:
                    target.append(text)

        def visit(value):
            if isinstance(value, list):
                for row in value:
                    visit(row)
                return
            if not isinstance(value, dict):
                return
            types = value.get('@type')
            if isinstance(types, list):
                types = ' '.join(str(row) for row in types)
            kind = str(types or '').lower()
            if any(word in kind for word in ('article', 'blogposting', 'newsarticle')) or 'articleBody' in value:
                add_unique(bodies, value.get('articleBody'))
                add_unique(descriptions, value.get('description'))
                add_unique(titles, value.get('headline'))
            for nested in value.values():
                if isinstance(nested, (dict, list)):
                    visit(nested)

        for raw in docs:
            try:
                visit(json.loads(raw))
            except (TypeError, ValueError):
                continue
        return bodies, descriptions, titles

    def result(self):
        if self.block_tag:
            self._flush_block()
            self.block_tag = ''
        bodies, descriptions, titles = self._ld_values(self.ld_docs)
        title = _clean_paragraph(self.meta_title or ''.join(self.title_parts) or (titles[0] if titles else ''))
        description = _clean_paragraph(self.og_description or self.meta_description or (descriptions[0] if descriptions else ''))

        def joined(parts):
            rows = [_clean_paragraph(part) for part in parts]
            return '\n'.join(row for row in rows if row)

        json_body = max((body for body in bodies if len(body) >= 120), key=len, default='')
        dom_article = joined(self.article_blocks)
        dom_main = joined(self.main_blocks)
        dom_all = joined(self.all_blocks)
        content = max((row for row in (dom_article, json_body) if row), key=len, default='')
        if len(content) < 200:
            content = max((row for row in (dom_article, dom_main, dom_all, json_body) if row),
                          key=len, default='')
        if not content:
            content = max((row for row in (
                _clean_paragraph(''.join(self.article_parts)),
                _clean_paragraph(''.join(self.main_parts)),
                _clean_paragraph(''.join(self.body_parts)),
                description,
            ) if row), key=len, default='')
        return {
            'title': title[:300],
            'description': description[:1000],
            'content': content[:MAX_ARTICLE_CONTENT],
        }

def _decode_html(raw):
    if not isinstance(raw, (bytes, bytearray)):
        return str(raw or '')
    data = bytes(raw)
    if data.startswith(b'%PDF-') or b'\x00' in data[:2048]:
        return ''
    sample = data[:8192].decode('ascii', errors='ignore')
    match = re.search(r'charset\s*=\s*["\']?\s*([a-zA-Z0-9._-]+)', sample, re.I)
    encodings = []
    if match:
        encodings.append(match.group(1).lower())
    encodings.extend(('utf-8-sig', 'gb18030', 'cp1252'))
    seen = set()
    for encoding in encodings:
        if encoding in seen:
            continue
        seen.add(encoding)
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode('utf-8', errors='replace')


def extract_article(raw):
    """Extract readable article content from an HTML response."""
    text = _decode_html(raw)
    if not text.strip():
        return {'title': '', 'description': '', 'content': ''}
    parser = _ArticleExtractor()
    try:
        parser.feed(text[:MAX_ARTICLE_RESPONSE])
        parser.close()
        result = parser.result()
    except Exception:
        fallback = clean(strip_html(text[:500000], MAX_ARTICLE_CONTENT))
        result = {'title': '', 'description': '', 'content': fallback}
    if not result.get('content') and result.get('description'):
        result['content'] = result['description'][:MAX_ARTICLE_CONTENT]
    return result


def _local(tag):
    return tag.rsplit('}', 1)[-1].lower() if isinstance(tag, str) else ''


def _public_ip(value):
    try:
        addr = ipaddress.ip_address(str(value).split('%', 1)[0])
    except ValueError:
        return False
    mapped = getattr(addr, 'ipv4_mapped', None)
    if mapped is not None:
        addr = mapped
    return bool(addr.is_global and not addr.is_multicast)


def _valid_hostname(host):
    """Return the ASCII hostname when it is a plausible public DNS name."""
    low = str(host or '').rstrip('.').lower()
    if (not low or len(low) > 253 or low in ('localhost', 'localhost.localdomain') or
            low.endswith(('.local', '.internal', '.localhost'))):
        return ''
    if re.fullmatch(r'[0-9.]+', low) or re.fullmatch(r'0[xX][0-9a-fA-F]+', low):
        return ''
    try:
        ascii_host = low.encode('idna').decode('ascii')
    except UnicodeError:
        return ''
    if (not re.fullmatch(r'[a-z0-9.-]{1,253}', ascii_host) or '..' in ascii_host or
            ascii_host.startswith('.') or ascii_host.endswith('.') or '.' not in ascii_host):
        return ''
    return ascii_host


def validate_url(url):
    """Validate an HTTPS URL that may be fetched server-side."""
    if not isinstance(url, str):
        raise FetchError('链接格式无效')
    value = url.strip()
    if not value or len(value) > MAX_URL or re.search(r'[\x00-\x1f\x7f\s]', value):
        raise FetchError('链接格式无效')
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ''
        port = parsed.port
    except ValueError:
        raise FetchError('链接格式无效') from None
    if (parsed.scheme.lower() != 'https' or not host or parsed.username is not None or
            parsed.password is not None or port not in (None, 443)):
        raise FetchError('仅支持公开的 HTTPS 链接')
    low = host.rstrip('.').lower()
    try:
        address = ipaddress.ip_address(low.strip('[]').split('%', 1)[0])
    except ValueError:
        netloc = _valid_hostname(low)
        if not netloc:
            raise FetchError('域名格式无效')
    else:
        if not _public_ip(address):
            raise FetchError('不接受本地或内网地址')
        netloc = '[' + str(address) + ']' if address.version == 6 else str(address)
    return urlunsplit(('https', netloc, parsed.path or '/', parsed.query, ''))


def resolve_public(host):
    if not host:
        raise FetchError('域名格式无效')
    low = host.rstrip('.').lower().strip('[]')
    if _public_ip(low):
        return
    try:
        infos = socket.getaddrinfo(low, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise FetchError('域名解析失败') from None
    addresses = []
    for info in infos:
        try:
            addr = info[4][0]
        except (IndexError, TypeError):
            continue
        addresses.append(addr)
        if not _public_ip(addr):
            raise FetchError('目标地址解析到本地或内网范围')
    if not addresses:
        raise FetchError('域名没有可用地址')


def _proxy_handler(network='system', proxy_url=''):
    """Build a proxy handler without exposing proxy credentials in errors."""
    text = proxy_url.strip() if isinstance(proxy_url, str) else ''
    if text:
        if len(text) > 512 or re.search(r'[\x00-\x20\x7f]', text):
            raise FetchError('来源代理地址格式无效')
        try:
            parsed = urlsplit(text)
            _ = parsed.port
        except ValueError:
            raise FetchError('来源代理地址格式无效') from None
        if (parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or
                parsed.username is not None or parsed.password is not None or parsed.fragment):
            raise FetchError('来源代理地址格式无效')
        return urllib.request.ProxyHandler({'http': text, 'https': text})
    if network == 'direct':
        return urllib.request.ProxyHandler({})
    return urllib.request.ProxyHandler()


def _retryable_network_error(exc):
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, (http.client.IncompleteRead, http.client.RemoteDisconnected)):
        return True
    if isinstance(reason, (TimeoutError, socket.timeout, ConnectionResetError, ConnectionAbortedError,
                          ConnectionRefusedError, socket.gaierror)):
        return True
    text = str(reason or exc).lower()
    if isinstance(reason, ssl.SSLError):
        if isinstance(reason, ssl.SSLCertVerificationError) or any(token in text for token in (
            'certificate verify failed', 'certificate required', 'unknown ca',
            'hostname mismatch', 'certificate has expired', 'self signed certificate',
        )):
            return False
        if isinstance(reason, (ssl.SSLEOFError, ssl.SSLZeroReturnError,
                              ssl.SSLWantReadError, ssl.SSLWantWriteError)):
            return True
        return any(token in text for token in (
            'timed out', 'timeout', 'unexpected eof', 'eof occurred',
            'connection reset', 'connection aborted', 'connection closed',
            'handshake timeout',
        ))
    return any(token in text for token in (
        'timed out', 'timeout', 'temporary failure in name resolution',
        'name or service not known', 'connection reset', 'connection aborted',
        'try again',
    ))


def _read_bounded(response, initial, limit):
    """Read at most limit + 1 bytes from a response without unbounded buffering."""
    if limit < 0:
        raise FetchError('来源响应超过大小限制')
    data = bytearray(initial)
    target = limit + 1
    while len(data) < target:
        chunk = response.read(min(65536, target - len(data)))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def _read_response(response, limit):
    headers = getattr(response, 'headers', None)
    try:
        encoding = str(headers.get('Content-Encoding', '') or '') if headers is not None else ''
    except Exception:
        encoding = ''

    # Read only a tiny prefix first so compressed and uncompressed responses
    # have separate bounded-size paths.
    prefix = response.read(min(2, max(0, limit + 1)))
    is_gzip = 'gzip' in encoding.lower() or prefix[:2] == b'\x1f\x8b'
    if not is_gzip:
        raw = _read_bounded(response, prefix, limit)
        if len(raw) > limit:
            raise FetchError('来源响应超过大小限制')
        return raw

    compressed_limit = max(limit * 2, limit + 65536)
    compressed = _read_bounded(response, prefix, compressed_limit)
    if len(compressed) > compressed_limit:
        raise FetchError('来源响应超过大小限制')
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(compressed), mode='rb') as stream:
            decoded = stream.read(limit + 1)
    except (OSError, EOFError, ValueError, zlib.error):
        raise FetchError('来源 gzip 响应无效') from None
    if len(decoded) > limit:
        raise FetchError('来源响应超过大小限制')
    return decoded

def safe_fetch(url, *, limit=MAX_RESPONSE, timeout=15, redirects=3,
               network='system', proxy_url='', retry_delay=0.2):
    """Fetch a bounded HTTPS response after validating every redirect target."""
    current = validate_url(url)
    proxy = _proxy_handler(network, proxy_url)
    for hop in range(redirects + 1):
        parsed = urlsplit(current)
        resolve_public(parsed.hostname or '')
        request = urllib.request.Request(current, headers={
            'User-Agent': UA,
            'Accept': 'application/atom+xml, application/rss+xml, application/json, text/xml, application/xml, text/html;q=0.9, */*;q=0.5',
            'Accept-Encoding': 'identity',
        })
        for attempt in range(2):
            opener = urllib.request.build_opener(proxy, _NoRedirect())
            try:
                with opener.open(request, timeout=timeout) as response:
                    code = getattr(response, 'status', 200)
                    if code != 200:
                        if code in (429, 500, 502, 503, 504) and attempt == 0:
                            time.sleep(retry_delay)
                            continue
                        raise FetchError(f'来源返回 HTTP {code}')
                    return _read_response(response, limit)
            except urllib.error.HTTPError as exc:
                if exc.code in (301, 302, 303, 307, 308) and hop < redirects:
                    location = exc.headers.get('Location') if exc.headers else ''
                    if not location:
                        raise FetchError('来源返回了无效跳转') from None
                    current = validate_url(urljoin(current, location))
                    break
                if exc.code in (429, 500, 502, 503, 504) and attempt == 0:
                    time.sleep(retry_delay)
                    continue
                raise FetchError(f'来源返回 HTTP {exc.code}') from None
            except FetchError:
                raise
            except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
                if attempt == 0 and _retryable_network_error(exc):
                    time.sleep(retry_delay)
                    continue
                raise FetchError('来源连接失败或超时') from None
        else:
            continue
        # A valid redirect starts the next hop with a freshly parsed and checked URL.
        if current != request.full_url:
            continue
    raise FetchError('来源跳转次数过多')


def strip_html(value, limit=800):
    if not isinstance(value, str):
        return ''
    text = value[:50000]
    parser = _TextExtractor()
    try:
        parser.feed(text)
        parser.close()
        result = html.unescape(' '.join(parser.parts))
    except Exception:
        result = re.sub(r'<[^>]+>', ' ', text)
    result = ' '.join(result.replace('\xa0', ' ').split())
    if len(result) > limit:
        result = result[:limit - 1].rstrip() + '…'
    return result


def fetch_article(url, *, timeout=12, network='system', proxy_url=''):
    """Fetch and extract the readable body of a public news/article page."""
    link = safe_link(url)
    if not link:
        raise FetchError('原文链接无效')
    parsed = urlsplit(link)
    if parsed.scheme.lower() == 'http':
        link = urlunsplit(('https', parsed.netloc, parsed.path, parsed.query, ''))
    safe_url = validate_url(link)
    raw = safe_fetch(safe_url, limit=MAX_ARTICLE_RESPONSE, timeout=timeout,
                     network=network, proxy_url=proxy_url)
    return extract_article(raw)


def first_image(value, base=''):
    if not isinstance(value, str):
        return ''
    match = re.search(r'<img\b[^>]*?\bsrc\s*=\s*["\']([^"\']+)["\']', value[:200000], re.I)
    if not match:
        return ''
    raw = urljoin(base, match.group(1)) if base else match.group(1)
    return safe_link(raw)


def safe_link(value):
    if not isinstance(value, str):
        return ''
    raw = value.strip()
    if raw.startswith('//'):
        raw = 'https:' + raw
    if not raw or len(raw) > MAX_URL or re.search(r'[\x00-\x1f\x7f\s]', raw):
        return ''
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname or ''
        _ = parsed.port
    except ValueError:
        return ''
    if (parsed.scheme.lower() not in ('http', 'https') or not host or
            parsed.username is not None or parsed.password is not None):
        return ''
    low = host.rstrip('.').lower()
    try:
        address = ipaddress.ip_address(low.strip('[]').split('%', 1)[0])
    except ValueError:
        if not _valid_hostname(low):
            return ''
    else:
        if not _public_ip(address):
            return ''
    return raw


def canonical_url(value):
    link = safe_link(value)
    if not link:
        return ''
    parsed = urlsplit(link)
    host = (parsed.hostname or '').lower().rstrip('.')
    if parsed.port and parsed.port not in (80, 443):
        host += ':' + str(parsed.port)
    path = re.sub(r'/+', '/', parsed.path or '/')
    if path != '/':
        path = path.rstrip('/')
    pairs = []
    for key, val in parse_qsl(parsed.query, keep_blank_values=False):
        low = key.lower()
        if low.startswith('utm_') or low in ('fbclid', 'gclid', 'yclid', 'mc_cid', 'mc_eid', 'ref', 'source'):
            continue
        pairs.append((key, val))
    query = urlencode(sorted(pairs), doseq=True)
    return urlunsplit(('https' if parsed.scheme.lower() == 'https' else 'http', host, path, query, ''))


def url_key(value):
    link = canonical_url(value)
    if not link:
        return ''
    parsed = urlsplit(link)
    return parsed.netloc + parsed.path + ('?' + parsed.query if parsed.query else '')


def title_key(value):
    text = clean(strip_html(value, 500)).casefold()
    return re.sub(r'[^\w\u3400-\u9fff]+', '', text)


def parse_time(value):
    if value is None or value == '':
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r'\d{9,13}(?:\.\d+)?', text):
        try:
            stamp = float(text)
            if stamp > 10_000_000_000:
                stamp /= 1000
            return datetime.fromtimestamp(stamp, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    candidate = text.replace('Z', '+00:00').replace('z', '+00:00')
    try:
        parsed = datetime.fromisoformat(candidate)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%Y/%m/%d'):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def iso_time(value):
    parsed = parse_time(value)
    return parsed.isoformat(timespec='seconds') if parsed else ''


def within_window(item, start, end):
    stamp = parse_time(item.get('published_at'))
    return bool(stamp and start.astimezone(timezone.utc) <= stamp <= end.astimezone(timezone.utc))


def _tags(value):
    if isinstance(value, str):
        value = re.split(r'[,;|]+', value)
    if not isinstance(value, (list, tuple)):
        return []
    result = []
    for item in value:
        text = clean(strip_html(str(item), 80)) if item is not None else ''
        if text and text not in result:
            result.append(text[:80])
        if len(result) >= 8:
            break
    return result


def candidate(*, title, url, source, source_type='news', published_at='', summary='', content='',
              author='', tags=None, image='', metrics=None):
    link = safe_link(url)
    heading = clean(strip_html(title, 240))
    if not heading or not link:
        return None
    source_name = clean(strip_html(source, 80)) or (urlsplit(link).hostname or '来源')
    kind = source_type if source_type in ('paper', 'repo', 'news', 'official', 'article', 'wechat') else 'news'
    stamp = iso_time(published_at)
    if not stamp:
        return None
    desc = clean(strip_html(summary or content, 1000))
    body = clean(strip_html(content, MAX_ARTICLE_CONTENT)) if content else ''
    safe_metrics = {}
    if isinstance(metrics, dict):
        for key, value in list(metrics.items())[:6]:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                safe_metrics[str(key)[:40]] = value
            elif isinstance(value, str):
                safe_metrics[str(key)[:40]] = clean(strip_html(value, 80))
    result = {
        'title': heading[:240],
        'url': link,
        'source': source_name[:80],
        'source_type': kind,
        'published_at': stamp,
        'summary': desc,
        'content': body,
        'author': clean(strip_html(author, 160)),
        'tags': _tags(tags),
        'image': safe_link(image),
        'metrics': safe_metrics,
    }
    result['fingerprint'] = fingerprint(result)
    return result


def fingerprint(item):
    url = url_key(item.get('url', ''))
    title = title_key(item.get('title', ''))
    raw = (url + '|' + title).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def dedupe(items):
    result = []
    urls, titles, fingerprints = set(), set(), set()
    for item in items:
        if not isinstance(item, dict):
            continue
        key = url_key(item.get('url', ''))
        tkey = title_key(item.get('title', ''))
        item = dict(item)
        item['fingerprint'] = fingerprint(item)
        fp = item['fingerprint']
        if ((key and key in urls) or (len(tkey) >= 8 and tkey in titles) or
                (fp and fp in fingerprints)):
            continue
        if key:
            urls.add(key)
        if len(tkey) >= 8:
            titles.add(tkey)
        if fp:
            fingerprints.add(fp)
        result.append(item)
    return result


def _child(node, names):
    for child in list(node):
        if _local(child.tag) in names:
            return child
    return None


def _raw_text(node, names, limit=50000):
    child = _child(node, names)
    if child is None:
        return ''
    value = ''.join(child.itertext()) if list(child) else (child.text or '')
    return value[:limit]


def _text(node, names, limit=4000):
    return strip_html(_raw_text(node, names, max(limit * 10, 4000)), limit)


def _atom_link(node):
    fallback = ''
    for child in list(node):
        if _local(child.tag) != 'link':
            continue
        href = (child.attrib.get('href') or '').strip()
        rel = (child.attrib.get('rel') or 'alternate').lower()
        if href and rel == 'alternate':
            return href
        if href and not fallback:
            fallback = href
        if child.text and child.text.strip() and not fallback:
            fallback = child.text.strip()
    return fallback


def _rss_link(node):
    child = _child(node, ('link',))
    if child is None:
        return ''
    if child.attrib.get('href'):
        return child.attrib.get('href', '')
    return (child.text or '').strip()


def parse_feed(raw, feed_url, source_type='article', source_name=''):
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, ValueError):
        raise FetchError('RSS/Atom 解析失败') from None
    feed_title = ''
    for child in list(root):
        if _local(child.tag) == 'title':
            feed_title = strip_html(''.join(child.itertext()), 100)
            break
    label = clean(source_name or feed_title or (urlsplit(feed_url).hostname or 'RSS'))
    nodes = [node for node in root.iter() if _local(node.tag) in ('item', 'entry')]
    results = []
    for node in nodes[:80]:
        if _local(node.tag) == 'entry':
            link = _atom_link(node)
        else:
            link = _rss_link(node)
        link = urljoin(feed_url, link) if link else ''
        if link:
            link = safe_link(link) or ''
        if not link:
            ident = _raw_text(node, ('guid', 'id'), 2048).strip()
            ident_url = urlsplit(ident)
            if ident_url.scheme.lower() in ('http', 'https'):
                link = safe_link(urljoin(feed_url, ident)) or ''
        title = _text(node, ('title',), 300)
        raw_summary = _raw_text(node, ('description', 'summary'), 50000)
        raw_content = _raw_text(node, ('encoded', 'content'), 80000)
        summary = strip_html(raw_summary, 1200)
        content = strip_html(raw_content, 1800)
        date = _text(node, ('pubdate', 'published', 'updated', 'date', 'created'), 80)
        author = _text(node, ('author', 'creator'), 160)
        image = ''
        for child in list(node):
            raw_image = ''
            if _local(child.tag) in ('thumbnail', 'image') and child.attrib.get('url'):
                raw_image = child.attrib.get('url', '')
            elif _local(child.tag) == 'enclosure' and str(child.attrib.get('type', '')).lower().startswith('image/'):
                raw_image = child.attrib.get('url', '')
            elif _local(child.tag) in ('content', 'thumbnail') and child.attrib.get('url'):
                raw_image = child.attrib.get('url', '')
            if raw_image:
                image = safe_link(urljoin(feed_url, raw_image))
                if image:
                    break
        if not image:
            image = first_image(raw_summary, feed_url) or first_image(raw_content, feed_url)
        tags = []
        for child in list(node):
            if _local(child.tag) in ('category', 'subject'):
                value = (child.attrib.get('term') or child.text or '').strip()
                if value:
                    tags.append(value)
        item = candidate(title=title, url=link, source=label, source_type=source_type,
                         published_at=date, summary=summary, content=content, author=author,
                         tags=tags, image=image)
        if item:
            results.append(item)
    return results


def fetch_feed(url, source_type='article', source_name='', *, timeout=15, network='system', proxy_url=''):
    raw = safe_fetch(url, limit=MAX_FEED_RESPONSE, timeout=timeout, network=network, proxy_url=proxy_url)
    return parse_feed(raw, url, source_type=source_type, source_name=source_name)


def fetch_arxiv(config, now, start, *, network='system', proxy_url=''):
    query = ' OR '.join('cat:' + c for c in ('cs.AI', 'cs.LG', 'cs.CL', 'cs.CV', 'cs.IR', 'cs.RO', 'cs.MA'))
    url = 'https://export.arxiv.org/api/query?' + urlencode({
        'search_query': query, 'start': 0, 'max_results': 50,
        'sortBy': 'submittedDate', 'sortOrder': 'descending',
    })
    raw = safe_fetch(url, timeout=20, network=network, proxy_url=proxy_url)
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, ValueError):
        raise FetchError('arXiv 返回格式异常') from None
    results = []
    for node in root.iter():
        if _local(node.tag) != 'entry':
            continue
        link = ''
        for child in list(node):
            if _local(child.tag) == 'link':
                rel = (child.attrib.get('rel') or 'alternate').lower()
                if rel == 'alternate' and child.attrib.get('href'):
                    link = child.attrib['href']
                    break
                if not link and child.attrib.get('href'):
                    link = child.attrib['href']
        if not link:
            link = _text(node, ('id',), 2048)
        title = _text(node, ('title',), 400)
        summary = _text(node, ('summary',), 1800)
        published = _text(node, ('published', 'updated'), 80)
        authors = [_text(child, ('name',), 120) for child in list(node) if _local(child.tag) == 'author']
        tags = [child.attrib.get('term', '') for child in list(node) if _local(child.tag) == 'category']
        item = candidate(title=title, url=link, source='arXiv', source_type='paper',
                         published_at=published, summary=summary, author=', '.join(x for x in authors if x),
                         tags=tags)
        if item:
            results.append(item)
    return results


def fetch_hf(config, now, start, *, network='system', proxy_url=''):
    raw = safe_fetch('https://huggingface.co/api/daily_papers?limit=60', timeout=20, network=network, proxy_url=proxy_url)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise FetchError('Hugging Face 返回格式异常') from None
    if isinstance(data, dict):
        data = data.get('papers') or data.get('items') or []
    if not isinstance(data, list):
        raise FetchError('Hugging Face 返回格式异常')
    results = []
    for row in data[:80]:
        if not isinstance(row, dict):
            continue
        paper = row.get('paper') if isinstance(row.get('paper'), dict) else row
        ident = str(paper.get('id') or paper.get('paperId') or '').strip()
        title = paper.get('title') or row.get('title') or ''
        summary = paper.get('summary') or paper.get('abstract') or row.get('summary') or ''
        link = row.get('url') or paper.get('url') or (f'https://huggingface.co/papers/{ident}' if ident else '')
        published = paper.get('publishedAt') or paper.get('published_at') or row.get('publishedAt') or row.get('date')
        authors = paper.get('authors') or row.get('authors') or []
        if isinstance(authors, list):
            authors = ', '.join(a.get('name', '') if isinstance(a, dict) else str(a) for a in authors[:6])
        upvotes = paper.get('upvotes') if isinstance(paper.get('upvotes'), (int, float)) else row.get('upvotes')
        image = paper.get('thumbnail') or row.get('thumbnail') or row.get('image') or ''
        item = candidate(title=title, url=link, source='Hugging Face Daily Papers', source_type='paper',
                         published_at=published, summary=summary, author=authors, image=image,
                         metrics={'upvotes': upvotes} if isinstance(upvotes, (int, float)) else None)
        if item:
            results.append(item)
    return results


def fetch_github(config, now, start, *, network='system', proxy_url=''):
    since = start.astimezone(timezone.utc).strftime('%Y-%m-%d')
    query = f'(topic:llm OR topic:artificial-intelligence OR topic:machine-learning OR topic:agents) created:>={since}'
    url = 'https://api.github.com/search/repositories?' + urlencode({
        'q': query, 'sort': 'stars', 'order': 'desc', 'per_page': 40,
    })
    raw = safe_fetch(url, timeout=20, network=network, proxy_url=proxy_url)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise FetchError('GitHub 返回格式异常') from None
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        raise FetchError('GitHub 返回格式异常')
    results = []
    for row in data['items'][:60]:
        if not isinstance(row, dict) or row.get('fork') or row.get('archived'):
            continue
        desc = row.get('description') or ''
        metrics = {}
        for key in ('stargazers_count', 'forks_count', 'open_issues_count'):
            if isinstance(row.get(key), int):
                metrics[key] = row[key]
        item = candidate(title=row.get('full_name') or row.get('name') or '', url=row.get('html_url') or '',
                         source='GitHub', source_type='repo', published_at=row.get('created_at') or row.get('pushed_at'),
                         summary=desc, author=(row.get('owner') or {}).get('login', '') if isinstance(row.get('owner'), dict) else '',
                         tags=row.get('topics') if isinstance(row.get('topics'), list) else [],
                         metrics=metrics)
        if item:
            results.append(item)
    return results


def _hn_query(query, start, timeout=9, *, network='system', proxy_url=''):
    url = 'https://hn.algolia.com/api/v1/search_by_date?' + urlencode({
        'query': query, 'tags': 'story', 'hitsPerPage': 80,
        'numericFilters': f'created_at_i>{int(start.timestamp())}',
    })
    raw = safe_fetch(url, timeout=timeout, network=network, proxy_url=proxy_url)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise FetchError('Hacker News 返回格式异常') from None
    if not isinstance(data, dict) or not isinstance(data.get('hits'), list):
        raise FetchError('Hacker News 返回格式异常')
    return data['hits']


def fetch_hn(config, now, start, *, network='system', proxy_url=''):
    hits, last_error = [], None
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_hn_query, query, start, network=network, proxy_url=proxy_url)
                   for query in ('AI', 'LLM', 'OpenAI', 'Anthropic')]
        for future in as_completed(futures):
            try:
                hits.extend(future.result())
            except FetchError as exc:
                last_error = exc
    if not hits and last_error:
        raise last_error
    results, seen = [], set()
    for row in hits:
        if not isinstance(row, dict):
            continue
        ident = str(row.get('objectID') or row.get('story_id') or '')
        if ident in seen:
            continue
        seen.add(ident)
        title = row.get('title') or ''
        link = row.get('url') or (f'https://news.ycombinator.com/item?id={ident}' if ident else '')
        text = row.get('story_text') or row.get('comment_text') or ''
        if not AI_TERMS.search(title + ' ' + text):
            continue
        points = row.get('points')
        if isinstance(points, int) and points < 5:
            continue
        item = candidate(title=title, url=link, source='Hacker News', source_type='news',
                         published_at=row.get('created_at_i') or row.get('created_at'), summary=text,
                         author=row.get('author') or '',
                         metrics={'points': points, 'comments': row.get('num_comments')}
                         if isinstance(points, int) or isinstance(row.get('num_comments'), int) else None)
        if item:
            results.append(item)
    return results


SOURCE_FETCHERS = {
    'arxiv': fetch_arxiv,
    'hf': fetch_hf,
    'github': fetch_github,
    'hn': fetch_hn,
}


def _safe_label(url, fallback='RSS'):
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or '').lower()
        path = (parsed.path or '').rstrip('/')
        if len(path) > 32:
            path = path[:32] + '…'
        return (host + path) if host else fallback
    except ValueError:
        return fallback


def collect(config, now, *, progress=None, fetchers=None, network='system', proxy_url=''):
    """Collect configured sources. One failed source never blocks the others."""
    fetchers = dict(SOURCE_FETCHERS if fetchers is None else fetchers)
    builtins = SOURCE_FETCHERS
    start = now - timedelta(hours=int(config.get('window_hours', 24)))
    sources = config.get('sources') if isinstance(config.get('sources'), dict) else {}
    items, errors, stats = [], [], {}
    def emit(stage, message):
        if progress:
            progress(stage, message)
    def add_source(name, callback, label=None):
        emit('collect', f'正在读取 {label or name}')
        try:
            if callback is builtins.get(name):
                rows = callback(config, now, start, network=network, proxy_url=proxy_url) or []
            else:
                rows = callback(config, now, start) or []
            rows = [row for row in rows if isinstance(row, dict)]
            stats[label or name] = len(rows)
            items.extend(rows)
            emit('collect', f'{label or name}：{len(rows)} 条候选')
        except Exception as exc:
            errors.append({'source': label or name, 'error': str(exc)[:180] or '来源读取失败'})
            emit('collect', f'{label or name}：读取失败，已跳过')
    for name in ('arxiv', 'hf', 'github', 'hn'):
        if sources.get(name, name in ('arxiv', 'hf', 'github', 'hn')) and name in fetchers:
            add_source(name, fetchers[name], {'arxiv': 'arXiv', 'hf': 'Hugging Face Daily Papers',
                                              'github': 'GitHub', 'hn': 'Hacker News'}[name])
    feed_groups = []
    if sources.get('official', True):
        for label, url in OFFICIAL_FEEDS:
            feed_groups.append(('official', label, url, 'official'))
    if sources.get('custom', False):
        for url in config.get('custom_rss') or []:
            feed_groups.append(('custom', _safe_label(url, '自定义 RSS'), url, 'article'))
    if sources.get('wechat', False):
        for url in config.get('wechat_rss') or []:
            feed_groups.append(('wechat', _safe_label(url, '微信公众号 RSS'), url, 'wechat'))
    feed_fetcher = fetchers.get('feed', fetch_feed)
    for group, label, url, kind in feed_groups:
        emit('collect', f'正在读取 {label}')
        try:
            if feed_fetcher is fetch_feed:
                rows = feed_fetcher(url, kind, label, network=network, proxy_url=proxy_url) or []
            else:
                rows = feed_fetcher(url, kind, label) or []
            stats[label] = len(rows)
            items.extend(row for row in rows if isinstance(row, dict))
            emit('collect', f'{label}：{len(rows)} 条候选')
        except Exception as exc:
            errors.append({'source': label, 'error': str(exc)[:180] or '来源读取失败'})
            emit('collect', f'{label}：读取失败，已跳过')
    return items, errors, stats


def in_window_and_dedupe(items, start, end):
    filtered = []
    for item in items:
        if isinstance(item, dict) and within_window(item, start, end):
            filtered.append(item)
    return dedupe(filtered)
