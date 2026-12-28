"""PaperDesk's editable subset of SIA configuration. Credentials never enter a view."""
import fcntl
import hashlib
import http.client
import json
import math
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from kernel import agents, limits
from kernel.supervisor import Kernel
from .desk import check, store, uid, write


DEFAULTS = dict(gateway='', model='', api='chat', minutes=None, callMinutes=limits.DEFAULT_CALL_TIMEOUT_SECONDS / 60, usd=None, call=None,
                run=2000000, day=5000000, hasKey=False, editable=True, revision='new')


def gateway(value):
    value = value.strip().rstrip('/')
    try:
        u = urlsplit(value)
        valid = (u.scheme == 'https' and u.hostname and u.username is None and u.port != 0 and
                 len(value) <= 1024 and re.fullmatch(r'[!-~]+', value) and
                 not any(c in value for c in '? #\\@') and not re.search(r'/\.{1,2}(/|$)', u.path))
    except ValueError:
        valid = False
    check(valid, '请填写 HTTPS Base URL，不要包含账号、密钥、查询参数或片段。')
    check(not u.path.lower().endswith(agents.PATHS), '请填写基础地址，不要附加 /chat/completions 或 /responses。')
    return value


def load(d):
    check(not d.config.is_symlink(), '不支持在网页修改链接到其他位置的配置。')
    if not d.config.exists():
        return b'', {}, DEFAULTS.copy()
    raw = d.config.read_bytes()
    cfg = json.loads(raw)
    check(cfg.get('agent', {}).get('adapter') == 'opencode' and 'slots' not in cfg['agent']
          and isinstance(cfg.get('opencode'), dict),
          '此实例不是单一 OpenCode 配置，工作台不会覆盖已有智能体设置。')
    m, budget = cfg['opencode'], cfg['limits']
    caps = m.get('limits', {})
    try:
        address = gateway(m.get('base_url') or '')
    except ValueError:
        address = ''  # Never echo credentials in malformed legacy URLs.
    timeout = limits.call_timeout(cfg, True)
    info = dict(callMinutes=timeout / 60 if math.isfinite(timeout) else None, editable=True, revision=hashlib.sha256(raw).hexdigest(), gateway=address,
                model=m.get('model',''), api=m.get('api','responses'), hasKey=bool(m.get('key_file') and address),
                minutes=budget.get('per_attempt_minutes'), usd=budget.get('per_attempt_usd'),
                call=caps.get('per_call'), run=caps.get('per_run'), day=caps.get('per_day'))
    return raw, cfg, info


def public(d):
    try:
        return load(d)[2]
    except (KeyError, AttributeError, TypeError, OSError, ValueError):
        return {'editable': False}


def prepare(d, data):
    raw, cfg, old = load(d)
    check(data.get('revision', 'new') == old['revision'], '配置已被其他窗口修改，请重新载入模型设置。')
    address = gateway(data['gateway'])
    key = data.get('key', '').strip()
    if key:
        check(re.fullmatch(r'[!-~]{8,4096}', key), 'API Key 须为 8–4096 个可见英文字符，不含空格。')
        check(key not in address and key not in data['model'], '不要将 API Key 填入公开字段。')
    else:
        check(old['hasKey'] and old['gateway'] == address, '首次配置或更换网关地址时，请重新填写 API Key。')
    check(data['api'] in ('chat', 'responses'), '请选择支持的协议。')
    check(all(k in data for k in ('minutes', 'usd', 'call', 'run', 'day')), '请确认高级设置后再保存。')
    for name in ('minutes', 'usd'):
        n = data[name]
        if n is not None:
            check(type(n) in (int, float) and 0 < n <= 1e9 and math.isfinite(n), '时限和预算需填写正数或留空。')
    if not raw:
        cfg = {'paper': {'vault': str(d.home / 'vault')}, 'agent': {'adapter': 'opencode'},
               'limits': {}, 'opencode': {'provider': 'paperdesk', 'binary': '/usr/local/bin/opencode'}}
    if 'callMinutes' in data:  # Older clients must not reset the operator's timeout.
        minutes = data['callMinutes']
        check(minutes is None or (type(minutes) in (int, float) and 0 < minutes <= 1e9 and math.isfinite(minutes)),
              '单次调用超时需填写正数或留空。')
        cfg['call_timeout_seconds'] = None if minutes is None else minutes * 60
    model = cfg['opencode']
    if key:
        model['key_file'] = str(d.base / ('model-' + uid()))
    model.update(model=data['model'].strip(), base_url=address, api=data['api'])
    model.setdefault('limits', {}).update(per_call=data['call'], per_run=data['run'], per_day=data['day'])
    cfg['limits'].update(per_attempt_usd=data['usd'], per_attempt_minutes=data['minutes'])
    try:
        settings = agents.opencode_settings(model)
    except limits.ConfigError as e:
        raise ValueError(str(e)) from None
    return raw, cfg, settings, key


def save(d, data):
    with d.lock, (d.config.parent / 'supervisor.lock').open('a') as lock:
        check(not any(j['state'] == 'reading' for j in d.state['jobs']), '精读正在运行，请在本批次结束后保存。')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('SIA 正在运行，请稍后保存模型设置。') from None
        raw, cfg, settings, key = prepare(d, data)
        if not raw:
            from .check import check as check_install
            binary = check_install()
            cfg['opencode']['binary'] = binary
            real = Path(binary).resolve()
            if not str(real).startswith('/usr/'):
                cfg['sandbox_read'] = [str(real)]
        if key:
            store(settings.key_file, key.encode())
        candidate = d.base / ('config-' + uid() + '.json')
        write(candidate, cfg)
        # Run the same checks as a paper worker before activating a new configuration.
        kernel = Kernel(d.home)
        kernel.real_config = candidate
        try:
            kernel._config()
        except limits.ConfigError as exc:
            raise ValueError('未切换模型。请检查密钥和运行环境。' if '密钥' in str(exc) else str(exc)) from None
        if raw:
            check(d.config.read_bytes() == raw, '配置已更新，请重新载入。')
            store(d.base / ('before-model-' + uid() + '.json'), raw)
            store(d.config, candidate.read_bytes())
        else:
            os.link(candidate, d.config)
        d.health = d.diagnose()
        return public(d)


def probe(d, data):
    """Only on explicit request. No papers, provider messages or redirects are forwarded."""
    check(data.get('confirm') is True, '测试会向模型发送一次简短请求，可能产生费用，请先确认。')
    _, _, s, key = prepare(d, data)
    if not key:
        try:
            key = agents.read_key(s.key_file)
        except limits.ConfigError:
            raise ValueError('已保存的密钥不可用，请重新填写 API Key。') from None
    url = urlsplit(s.base_url)
    text = 'Reply only OK.'
    if s.api == 'chat':
        endpoint = '/chat/completions'
        body = dict(model=s.model, messages=[dict(role='user', content=text)], max_tokens=16)
    else:
        endpoint = '/responses'
        body = dict(model=s.model, input=text, max_output_tokens=16)
    conn = http.client.HTTPSConnection(url.hostname, url.port or 443, timeout=15)
    try:
        conn.request('POST', url.path.rstrip('/') + endpoint, json.dumps(body).encode(),
                     {'Authorization':'Bearer ' + key, 'Content-Type':'application/json', 'User-Agent':'sia'})
        response = conn.getresponse()
        code = response.status
        if code != 200:
            reason = {401:'请检查 API Key', 403:'请检查模型权限', 404:'请检查基础地址、协议和模型 ID',
                      429:'请检查余额、配额或调用频率', 400:'请检查协议、模型 ID 和短请求参数兼容性'}.get(code, '请检查网关和协议')
            raise ValueError(f'测试未通过（HTTP {code}），{reason}。')
        try:
            result = json.loads(response.read(256 * 1024))
            output = result.get('choices' if s.api == 'chat' else 'output')
            check(not result.get('error') and isinstance(output, list) and output and isinstance(output[0], dict)
                  and ('message' in output[0] if s.api == 'chat' else result.get('object') == 'response'), '')
        except (ValueError, AttributeError, RecursionError):
            raise ValueError('返回格式不匹配，请核对所选协议和网关。') from None
    except (OSError, http.client.HTTPException):
        raise ValueError('无法连接模型网关，请检查地址、网络和 HTTPS 证书。') from None
    finally:
        conn.close()
    return {'ok': True}
