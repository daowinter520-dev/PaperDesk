"""WeChat official-account transport. No credentials in URLs exposed to the UI or logs."""
import json
import time
import uuid
from urllib.parse import urlencode
from urllib.request import Request, HTTPRedirectHandler, build_opener
from urllib.error import HTTPError


class Refused(Exception):
    """Remote endpoint explicitly rejected the request."""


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


def post(endpoint, data, token='', cover=None):
    url = 'https://api.weixin.qq.com/cgi-bin/' + endpoint
    if token:
        url += '?' + urlencode({'access_token': token, **({'type': 'image'} if cover else {})})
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
        with build_opener(NoRedirect()).open(req, timeout=25) as response:
            result = json.loads(response.read(1024 * 1024))
    except (HTTPError, OSError, ValueError, EOFError) as exc:
        raise Unknown('微信网络或响应异常') from None
    if not isinstance(result, dict):
        raise Unknown('微信响应格式异常')
    code = result.get('errcode', 0)
    if code:
        if not isinstance(code, int):
            raise Unknown('微信响应异常')
        error = Expired if code in (40014, 42001) else Refused
        raise error(f'微信 {code}：' + ERRORS.get(code, '请核对公众号接口权限、额度与参数'))
    return result


class WeChat:
    def __init__(self, appid, secret):
        self.appid, self.secret = appid, secret
        self.expiry = 0

    def auth(self):
        if time.time() >= self.expiry:
            r = post('stable_token', {'grant_type': 'client_credential', 'appid': self.appid,
                                      'secret': self.secret, 'force_refresh': False})
            if not r.get('access_token'):
                raise Unknown('未取得公众号令牌')
            self.token = r['access_token']
            self.expiry = time.time() + int(r.get('expires_in', 7200)) - 300
        return self.token

    def call(self, path, data, key, cover=None):
        try:
            result = post(path, data, self.auth(), cover)
        except Refused:
            self.expiry = 0
            raise
        if key not in result or result[key] in ('', None):
            raise Unknown('微信未返回预期回执')
        return result

    def cover(self, data):
        return self.call('material/add_material', {}, 'media_id', data)['media_id']

    def draft(self, report, media):
        article = {'title': report['title'], 'content': report['html'], 'thumb_media_id': media,
                   'digest': 'AI 辅助生成的研究速读，含论文方法与实验摘录。', 'need_open_comment': 0}
        return self.call('draft/add', {'articles': [article]}, 'media_id')['media_id']

    def submit(self, media):
        return self.call('freepublish/submit', {'media_id': media}, 'publish_id')['publish_id']

    def status(self, publish_id):
        return self.call('freepublish/get', {'publish_id': publish_id}, 'publish_status')
