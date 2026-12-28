"""Bounded paper-only recovery. Never promote a failed model result to a verdict."""
from http.client import IncompleteRead
from pathlib import Path
import re
import socket
import ssl
import time
from urllib.error import HTTPError, URLError

MODEL_DELAYS = (5, 15, 45)
NETWORK_DELAYS = (60, 180, 600)
TRANSIENT_HTTP = (408, 429, 500, 502, 503, 504, 529)
DNS = 'DNS 解析失败，请检查 WSL / Lima 内的网络、DNS 和 VPN。'
TLS = 'SSL 证书校验失败，请检查系统时间、可信 CA 和代理证书链；未关闭证书校验。'
STAGES = {'paper-read': '精读', 'paper-review': '独立审查', 'paper-fix': '修改笔记',
          'paper-evidence-fix': '证据修正', 'paper-result-fix': '交审修正'}


class ReadFailure(OSError):
    """Only raised for read-only requests; writes are never replayed."""


def network_reason(exc):
    if isinstance(exc, HTTPError):
        return f'论文服务暂不可用（HTTP {exc.code}）。' if exc.code in TRANSIENT_HTTP else ''
    cause = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(cause, socket.gaierror):
        return DNS
    if isinstance(cause, ssl.SSLCertVerificationError):
        return TLS
    if isinstance(cause, (TimeoutError, ConnectionError, ssl.SSLError, IncompleteRead)):
        return '论文服务连接中断或超时，请检查网络。'
    if isinstance(exc, URLError) and isinstance(cause, OSError):
        return '论文服务连接失败，请检查 WSL / Lima 网络。'
    return ''


def model_reason(message, status=None, upstream=False):
    # A known gateway wraps transient upstream failures in a 400. Plain 400s,
    # context errors, credentials, hard quotas and refusals must stay terminal.
    text = str(message).lower()
    if re.search(r'quota|billing|insufficient|credit|余额|欠费|限额|unauthorized|forbidden|invalid.api.key|'
                 r'context.length|too many tokens|maximum context|invalid.request|content.policy|\b(?:401|403)\b|答复 sia 不转', text):
        return ''
    if status == 400:
        return '模型上游异常' if upstream else ''
    if status and status not in TRANSIENT_HTTP:
        return ''
    if re.search(r'gaierror|name resolution|enotfound|eai_again', text):
        return DNS
    if re.search(r'certificate.verify.failed|sslcertverificationerror|certificate verify failed', text):
        return TLS
    if status in TRANSIENT_HTTP or re.search(
            r'当前请求暂时无法处理|服务暂时不可用|连不上模型网关|temporarily unavailable|overloaded|'
            r'connection (?:reset|aborted|refused)|econnreset|timed? out|gateway timeout|rate.limit|'
            r'\bhttp(?:/\d(?:\.\d)?)?\s*(?:408|429|500|502|503|504|529)\b', text):
        return '模型服务暂时不可用'
    return ''


def record_call(a, entry, ending, result):
    """Record the interruption alongside accounting, before the atomic attempt save."""
    if ending == 'ok':
        a.pop('paper_retry', None)
        return
    if ending not in ('error', 'timeout') or entry['step'] not in STAGES:
        return
    previous = a.pop('paper_retry', {})
    reason = model_reason(result.output, result.http_status, result.upstream_error) if ending == 'error' else ''
    count = previous.get('count', 0) if previous.get('step') == entry['step'] else 0
    entry['interruption'] = True
    auto = bool(reason and count < len(MODEL_DELAYS))
    delay = MODEL_DELAYS[count] if auto else 0
    a['paper_retry'] = dict(step=entry['step'], count=count + int(auto), auto=auto,
                            reason=reason, due=time.time() + delay, delay=delay)


def wait_for_retry(k, a, time_left):
    pending = a.get('paper_retry', {})
    if not pending.get('auto'):
        return
    end = time.monotonic() + max(0, min(pending['delay'], pending['due'] - time.time()))
    while (remaining := min(end - time.monotonic(), time_left())) > 0 and not k._stop_requested():
        time.sleep(min(.5, remaining))


def can_resume(a, paper):
    """Resume a matching failed step, including pre-upgrade failures, not arbitrary failed Runs."""
    if (a.get('status') != 'failed' or a.get('kind') != 'paper' or a.get('survivors_left')
            or not a.get('calls') or not a.get('history') or a.get('paper', {}).get('slug') != paper.get('slug')):
        return False
    from kernel.paper_reading import review_grade
    call, entry = a['calls'][-1], a['history'][-1]
    if (entry.get('ok') and entry.get('step') == 'paper-review' and
            not entry.get('interruption') and review_grade(entry.get('result'))['grade'] == 'blocker' and
            a.get('reason') == '笔记审查仍未通过，已到修改次数上限。'):
        # One explicit user continuation authorizes one more repair, not a new full read.
        from kernel import workflow_host
        seen = next((h['data'] for h in reversed(a['history']) if h.get('kernel') == 'review_copy' and h.get('ok')), {})
        if seen.get('digest') != workflow_host.impl_digest(a, Path(a['workspace']) / 'impl'):
            raise ValueError('审查检查点不一致，已保留原笔记。')
        a['manual_review_rounds'] = a.get('manual_review_rounds', 0) + 1
        return True
    if (entry.get('ok') or call.get('outcome') not in ('error', 'timeout')
            or call.get('step') not in STAGES or call['step'] != entry.get('step')
            or call.get('role') != entry.get('role')):
        return False
    root = Path(a['workspace'])
    if not all((root / name).is_dir() for name in ('source', 'impl', 'review')):
        return False
    entry['interruption'] = True
    a.pop('paper_retry', None)
    return True


def summary(a):
    events = [h for h in a.get('history', []) if h.get('interruption')]
    parts = []
    if events:
        parts.append(f'模型中断 {len(events)} 次，保留阶段：{STAGES.get(events[-1]["step"], "精读")}')
    if a.get('figure_fallbacks'):
        parts.append(f'插图转页码 {len(a["figure_fallbacks"])} 张')
    return '；'.join(parts)
