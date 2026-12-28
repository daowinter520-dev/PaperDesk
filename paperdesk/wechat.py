"""WeChat official-account transport. No credentials in URLs exposed to the UI or logs."""
import html
import ipaddress
import json
import re
import time
import uuid
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, HTTPRedirectHandler, ProxyHandler, build_opener
from urllib.error import HTTPError

from . import figures, morning_sources


class Refused(Exception):
    """Only sanitized fields may cross the transport boundary."""
    def __init__(self, message, code=None, ip=''):
        super().__init__(message)
        self.code, self.ip = code, ip


def whitelist_ip(message):
    if not isinstance(message, str):
        return ''
    match = re.search(r'\binvalid\s+ip(?:\s*:\s+|\s+)(\[?[0-9a-f:.]+\]?)(?=[,;\s]|$)', message[:512], re.I)
    if not match:
        return ''
    try:
        addr = ipaddress.ip_address(match[1].strip('[]'))
        addr = getattr(addr, 'ipv4_mapped', None) or addr
        return str(addr) if addr.is_global and not addr.is_multicast else ''
    except ValueError:
        return ''


class Expired(Refused):
    """The platform explicitly rejected an invalid or expired access token."""


class Unknown(Exception):
    """Delivery outcome is unknown; never blindly replay a write."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


ERRORS = {40001: '凭据或令牌无效', 40013: 'AppID 不正确', 40125: 'AppSecret 不正确',
          40164: '请在公众号后台配置出口 IP 白名单', 48001: '公众号没有该接口权限',
          40007: '封面素材 ID 无效', 45009: '接口调用次数已达上限', 42001: '令牌过期',
          40014: '令牌无效', 45005: '正文过长', 45003: '标题过长'}


def post(endpoint, data, token='', cover=None, *, network='system'):
    url = 'https://api.weixin.qq.com/cgi-bin/' + endpoint
    if token:
        url += '?' + urlencode({'access_token': token, **({'type': 'image'} if cover and endpoint == 'material/add_material' else {})})
    mime = 'application/json; charset=utf-8'
    payload = json.dumps(data, ensure_ascii=False).encode()
    if cover:
        bound = uuid.uuid4().hex
        mime = 'multipart/form-data; boundary=' + bound
        ext = 'png' if cover.startswith(b'\x89PNG') else 'jpeg'
        payload = (f'--{bound}\r\nContent-Disposition: form-data; name="media"; filename="cover.{ext}"\r\n'
                   f'Content-Type: image/{ext}\r\n\r\n').encode() + cover + f'\r\n--{bound}--\r\n'.encode()
    try:
        req = Request(url, data=payload, headers={'Content-Type': mime})
        proxy = ProxyHandler({}) if network == 'direct' else ProxyHandler()
        with build_opener(proxy, NoRedirect()).open(req, timeout=25) as response:
            result = json.loads(response.read(1024 * 1024))
    except (HTTPError, HTTPException, OSError, ValueError, EOFError):
        raise Unknown('微信网络或响应异常') from None
    if not isinstance(result, dict):
        raise Unknown('微信响应格式异常')
    code = result.get('errcode', 0)
    if type(code) is not int:
        raise Unknown('微信响应异常')
    if code:
        error = Expired if code in (40014, 42001) else Refused
        ip = whitelist_ip(result.get('errmsg')) if code == 40164 else ''
        hint = f'（微信识别到 {ip}）' if ip else ''
        raise error(f'微信 {code}：' + ERRORS.get(code, '请核对公众号接口权限、额度与参数') + hint, code, ip)
    return result


DEFAULT_DIGEST = '今日论文速读｜研究方法、关键结果与适用边界。'
SOURCE_URL_LIMIT = 1024


def _sensitive_query(name):
    """Reject query parameters that commonly carry credentials or signatures."""
    text = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', str(name or '')).lower()
    parts = {part for part in re.sub(r'[^a-z0-9]+', '_', text).strip('_').split('_') if part}
    return (bool(parts & {'token', 'sig', 'signature', 'credential', 'auth', 'authorization',
                          'key', 'secret', 'password', 'passwd', 'pwd'})
            or 'apikey' in ''.join(parts))


def public_source_url(value):
    """Return a bounded, public http(s) URL suitable for WeChat's content_source_url."""
    if not isinstance(value, str):
        return ''
    raw = html.unescape(value).strip()
    try:
        if not raw or len(raw.encode('utf-8')) > SOURCE_URL_LIMIT:
            return ''
    except UnicodeEncodeError:
        return ''
    if re.search(r'[\x00-\x1f\x7f\s<>"\'\\]', raw):
        return ''
    link = morning_sources.safe_link(raw)
    if not link:
        return ''
    try:
        parsed = urlsplit(link)
        _ = parsed.port
        host = parsed.hostname
        params = parse_qsl(parsed.query, keep_blank_values=True)
    except ValueError:
        return ''
    if (parsed.scheme.lower() not in ('http', 'https') or not host or
            parsed.username is not None or parsed.password is not None):
        return ''
    if any(_sensitive_query(name) for name, _ in params):
        return ''
    result = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ''))
    try:
        if not result or len(result.encode('utf-8')) > SOURCE_URL_LIMIT:
            return ''
    except UnicodeEncodeError:
        return ''
    return result


class _AnchorHrefs(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.url = ''

    def handle_starttag(self, tag, attrs):
        if self.url or tag.lower() != 'a':
            return
        for name, value in attrs:
            if name.lower() != 'href':
                continue
            safe = public_source_url(value)
            if safe:
                self.url = safe
                return


def first_source_url(content):
    if not isinstance(content, str) or not content:
        return ''
    parser = _AnchorHrefs()
    try:
        parser.feed(content[:500000])
        parser.close()
    except Exception:
        pass
    return parser.url


def source_url(report, content=None):
    """Choose the article-level '阅读原文' target from a report snapshot."""
    if not isinstance(report, dict):
        return ''
    direct = public_source_url(report.get('source_url', ''))
    if direct:
        return direct
    items = report.get('items')
    if isinstance(items, (list, tuple)):
        for item in items:
            if not isinstance(item, dict):
                continue
            link = public_source_url(item.get('url', '') or item.get('source_url', ''))
            if link:
                return link
    body = content if isinstance(content, str) else report.get('html', '')
    return first_source_url(body)


def article_fields(report, *, local=None):
    """One source for the visible fields of both the local preview and draft/add."""
    return {'title': report['title'], 'content': figures.render(report, local), 'digest': report.get('digest', DEFAULT_DIGEST)}


class WeChat:
    def __init__(self, appid, secret, network='system'):
        self.network = network
        self.appid, self.secret = appid, secret
        self.expiry = 0

    def auth(self):
        if time.time() >= self.expiry:
            r = post('stable_token', {'grant_type': 'client_credential', 'appid': self.appid,
                                      'secret': self.secret, 'force_refresh': False}, network=self.network)
            ttl = r.get('expires_in', 7200)
            if not isinstance(r.get('access_token'), str) or not r['access_token'] or type(ttl) is not int or ttl < 1:
                raise Unknown('未取得公众号令牌')
            self.token = r['access_token']
            self.expiry = time.time() + max(1, ttl - 300)
        return self.token

    def call(self, path, data, key, cover=None):
        try:
            result = post(path, data, self.auth(), cover, network=self.network)
        except Refused:
            self.expiry = 0
            raise
        if key not in result or result[key] in ('', None) or (key == 'media_id' and not isinstance(result[key], str)):
            raise Unknown('微信未返回预期回执')
        return result

    def cover(self, data):
        return self.call('material/add_material', {}, 'media_id', data)['media_id']

    def upload_image(self, data):
        return self.call('media/uploadimg', {}, 'url', data)['url']

    def draft(self, report, media):
        fields = article_fields(report)
        article = {**fields, 'thumb_media_id': media, 'need_open_comment': 0}
        link = source_url(report, fields['content'])
        if link:
            article['content_source_url'] = link
        return self.call('draft/add', {'articles': [article]}, 'media_id')['media_id']

    def submit(self, media):
        return self.call('freepublish/submit', {'media_id': media}, 'publish_id')['publish_id']

    def status(self, publish_id):
        return self.call('freepublish/get', {'publish_id': publish_id}, 'publish_status')
