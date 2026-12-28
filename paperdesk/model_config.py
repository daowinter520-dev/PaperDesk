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


def _response_details(api, result):
    """Extract assistant text and finish metadata from a chat/responses payload."""
    if not isinstance(result, dict) or result.get('error'):
        raise ValueError('模型返回了错误响应。')
    if api == 'chat':
        choices = result.get('choices')
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError('模型返回格式不匹配。')
        choice = choices[0]
        message = choice.get('message')
        if not isinstance(message, dict):
            raise ValueError('模型返回格式不匹配。')
        content = message.get('content')
        text = ''
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts = [part.get('text', '') for part in content
                     if isinstance(part, dict) and isinstance(part.get('text'), str)]
            if parts:
                text = ''.join(parts)
        reasoning = message.get('reasoning_content')
        if not isinstance(reasoning, str):
            reasoning = message.get('reasoning') if isinstance(message.get('reasoning'), str) else ''
        finish = str(choice.get('finish_reason') or '')
        usage = result.get('usage') if isinstance(result.get('usage'), dict) else {}
        details = usage.get('completion_tokens_details')
        reasoning_tokens = 0
        if isinstance(details, dict) and isinstance(details.get('reasoning_tokens'), int):
            reasoning_tokens = details['reasoning_tokens']
        text = text.strip() if isinstance(text, str) else ''
        reasoning_only = not text and (bool(reasoning.strip()) or reasoning_tokens > 0)
        truncated = finish == 'length'
        return {'text': text, 'finish_reason': finish, 'reasoning_tokens': reasoning_tokens,
                'reasoning_only': reasoning_only, 'truncated': truncated}
    direct = result.get('output_text')
    if isinstance(direct, str) and direct.strip():
        return {'text': direct.strip(), 'finish_reason': str(result.get('status') or ''),
                'reasoning_tokens': 0, 'reasoning_only': False, 'truncated': False}
    output = result.get('output')
    if not isinstance(output, list):
        raise ValueError('模型返回格式不匹配。')
    parts, saw_reasoning = [], False
    for item in output:
        if not isinstance(item, dict):
            continue
        if str(item.get('type') or '').lower() == 'reasoning':
            saw_reasoning = True
        content = item.get('content')
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and isinstance(part.get('text'), str):
                parts.append(part['text'])
    text = ''.join(parts).strip()
    status = str(result.get('status') or '')
    truncated = status == 'incomplete'
    return {'text': text, 'finish_reason': status, 'reasoning_tokens': 0,
            'reasoning_only': not text and saw_reasoning, 'truncated': truncated}


def _empty_text_error(details):
    if details.get('reasoning_only') and details.get('truncated'):
        return '模型思考过程耗尽输出预算，正文为空。请提高单次调用词元上限后重试。'
    if details.get('reasoning_only'):
        return '模型只返回了思考内容，正文为空。请更换支持最终文本输出的模型或提高输出预算。'
    if details.get('truncated'):
        return '模型输出被截断，正文为空。请提高单次调用词元上限后重试。'
    return '模型没有返回可用文本。'


def _response_text(api, result):
    """Extract only assistant text from a chat/responses payload."""
    details = _response_details(api, result)
    if details['text']:
        return details['text']
    raise ValueError(_empty_text_error(details))


def complete(d, messages, max_tokens=None, timeout=None, with_details=False):
    """Call the saved model once.

    By default return plain assistant text.  With ``with_details=True`` return
    a dict containing text, finish reason and reasoning-only diagnostics so the
    morning brief can retry with a larger output budget instead of silently
    degrading to rule-based summaries.
    """
    if not isinstance(messages, list) or not messages:
        raise ValueError('模型请求内容为空。')
    safe_messages = []
    for item in messages:
        if not isinstance(item, dict) or item.get('role') not in ('system', 'user', 'assistant'):
            raise ValueError('模型请求格式无效。')
        content = item.get('content')
        if not isinstance(content, str) or not content.strip():
            raise ValueError('模型请求内容为空。')
        safe_messages.append({'role': item['role'], 'content': content[:120000]})
    _, cfg, _ = load(d)
    try:
        settings = agents.opencode_settings(cfg['opencode'])
        key = agents.read_key(settings.key_file)
    except (KeyError, TypeError, ValueError, OSError):
        raise ValueError('已保存的模型配置或密钥不可用，请在“模型与 API”中重新保存。') from None
    address = urlsplit(settings.base_url)
    limit = 60 if timeout is None else max(1, min(float(timeout), 300))
    if settings.api == 'chat':
        endpoint = '/chat/completions'
        body = {'model': settings.model, 'messages': safe_messages}
        if max_tokens is not None:
            body['max_tokens'] = int(max_tokens)
    else:
        endpoint = '/responses'
        body = {'model': settings.model, 'input': safe_messages}
        if max_tokens is not None:
            body['max_output_tokens'] = int(max_tokens)
    conn = http.client.HTTPSConnection(address.hostname, address.port or 443, timeout=limit)
    try:
        conn.request('POST', address.path.rstrip('/') + endpoint, json.dumps(body, ensure_ascii=False).encode('utf-8'),
                     {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json', 'User-Agent': 'sia'})
        response = conn.getresponse()
        raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError('模型返回内容过长。')
        if response.status != 200:
            reason = {401: '请检查 API Key', 403: '请检查模型权限', 404: '请检查基础地址、协议和模型 ID',
                      429: '请检查余额、配额或调用频率'}.get(response.status, '请检查网关和协议')
            raise ValueError(f'模型调用失败（HTTP {response.status}），{reason}。')
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise ValueError('模型返回格式不匹配。') from None
        got = _response_details(settings.api, result)
        if with_details:
            return got
        if got['text']:
            return got['text']
        raise ValueError(_empty_text_error(got))
    except ValueError:
        raise
    except (OSError, http.client.HTTPException, OverflowError):
        raise ValueError('无法连接模型网关，请检查网络和 HTTPS 证书。') from None
    finally:
        conn.close()
