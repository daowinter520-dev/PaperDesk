"""Single-account setup, read-only connectivity check and isolated draft test."""
import re
from datetime import datetime

from kernel import papers
from . import cover, wechat
from .desk import CST, check, decode, store, uid

SAMPLE = {'title': 'PaperDesk 连接测试｜论文日报', 'digest': '这是一篇用于验证草稿箱连接的测试文章。',
          'html': '<h2>论文日报 · 连接测试</h2><p>如果你在草稿箱中看到本文，说明测试草稿已送达。</p>'
                  '<p>这是固定示例，不含论文、模型输出或账号凭据。无需发表。</p>'}
UNCERTAIN = '写入结果未知，未自动重试。请先在公众号后台核对永久素材和草稿箱。'


def stamp():
    return datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')


def available(d):
    check(not d.stopping, '工作台正在关闭')
    check(not d.wx_busy, '微信操作正在进行，请稍后再试')


def current(d, data):
    available(d)
    check(data.get('revision') == d.settings['wx_revision'], '公众号设置已变化，请重新载入')


def prepare(d, s, data):
    available(d)
    mode = data['mode']
    check(mode in ('local', 'draft', 'publish'), '未知投递模式')
    if mode != 'local':
        check(not d.health, '请先完成 SIA 运行环境设置')
        check(not str(papers.read_json(d.config)['agent'].get('adapter')).startswith('fake'), '测试模型不能开启自动投递')
        check(data.get('agree') is True, '请确认公众号授权及内容使用范围')
        if mode == 'publish':
            check(data.get('publishConfirm') is True, '请明确授权自动公开发表')
    name = data.get('account_name', s['account_name']).strip()
    check(len(name) <= 48, '账号备注最多 48 字')
    network = data.get('network', s['network'])
    check(network in ('direct', 'system'), '未知微信联网方式')
    appid = data['appid'].strip()
    check(re.fullmatch('wx[a-zA-Z0-9]{16}', appid), '请核对公众号 AppID')
    changed = appid != s['appid']
    # A typo may be corrected only before first successful authentication or use.
    check(not changed or not s['appid'] or s.get('provisional'), '工作台已绑定公众号，切换账号请使用独立 SIA_HOME。')
    secret = data.get('secret', '').strip()
    if secret:
        check(re.fullmatch(r'[a-zA-Z0-9_-]{12,128}', secret), '请核对 AppSecret 格式')
    check(secret or (not changed and s['secret'] and (d.base / s['secret']).is_file()), '首次连接或修正 AppID 需要填写 AppSecret')
    raw = decode(data['cover'], 2 * 1024 * 1024) if data.get('cover') else None
    if raw:
        check(raw.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff')), '请上传 PNG / JPEG 封面')
    choice = data.get('cover_mode', s['cover_mode'])
    check(choice in ('auto', 'fixed'), '请选择日报封面方式')
    check(choice == 'auto' or raw or (s['cover'] and (d.base / s['cover']).is_file()), '固定模式请先选择封面（不超过 2 MiB）')
    s['cover_mode'] = choice
    if secret:
        check(secret not in name and secret not in appid, '请勿将密钥填入公开字段')
        s['secret'] = 'wechat-' + uid()
        store(d.base / s['secret'], secret.encode())
    if raw:
        s.update(cover='cover-' + uid(), media='')
        store(d.base / s['cover'], raw)
    s.update(mode=mode, appid=appid, network=network, account_name=name, wx_revision=uid(),
             provisional=mode == 'local' and (changed or s.get('provisional', False)))
    return s


def commit(d, s):
    available(d)
    old = d.settings
    d.state['settings'] = s
    try:
        d.save()
    except Exception:
        d.state['settings'] = old
        raise
    d.settings = s
    if any(old[k] != s[k] for k in ('network', 'appid', 'secret')):
        d.wx_probe = None
        d.client = None
    if old['wx_revision'] != s['wx_revision']:
        d.wx_ticket = uid()


def configure(d, data):
    with d.lock:
        current(d, data)
        commit(d, prepare(d, d.settings.copy(), data))


def public(d):
    s = d.settings
    issues = d.state['issues'].values()
    return {'revision': s['wx_revision'], 'ticket': d.wx_ticket, 'busy': d.wx_busy,
            'account_name': s['account_name'], 'network': s['network'],
            'bound': bool(s['appid'] and not s.get('provisional')),
            'hasSecret': bool(s['secret'] and (d.base / s['secret']).is_file()),
            'hasCover': bool(s['cover'] and (d.base / s['cover']).is_file()),
            'cover_mode': s['cover_mode'],
            'media': bool(s['media'] or s.get('sample_media')) or any(r.get('media') for r in issues),
            'probe': d.wx_probe, 'test': d.state.get('wx_test'),
            'drafted': any(r.get('draft_id') for r in issues) or bool(d.state.get('wx_drafted')),
            'published': any(r['state'] == 'published' for r in issues)}


def probe(client):
    try:
        client.auth()
        return dict(ok=True, time=stamp(), message='已获取令牌。下方写入权限按实际回执显示。')
    except wechat.Refused as exc:
        return dict(ok=False, time=stamp(), message=str(exc), code=exc.code, ip=exc.ip)
    except Exception:
        return dict(ok=False, time=stamp(), message='未取得有效响应，请检查微信联网方式、网络和代理。')


def fixed_cover(d, name):
    check(re.fullmatch(r'cover-[0-9a-f]{24}', name or ''), '无固定封面记录')
    path = d.base / name
    check(not path.is_symlink() and path.is_file() and path.stat().st_size <= 2 * 1024 * 1024, '固定封面不可用')
    image = path.read_bytes()
    check(image.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff')), '固定封面不可用')
    return image


def sample_cover(d):
    name = d.settings['cover']
    return fixed_cover(d, name) if name else cover.render([{'title': 'PaperDesk 连接测试'}])


def test_draft(d, client):
    s = d.settings
    key = 'media' if s['cover'] else 'sample_media'
    op = 'cover' if not s.get(key) else 'draft'
    try:
        if op == 'cover':
            try:
                image = sample_cover(d)
            except (OSError, ValueError):
                raise wechat.Refused(cover.ERROR) from None
        with d.lock:
            d.state['wx_test'] = dict(state='writing', operation=op, time=stamp(), message='正在发送测试草稿…')
            d.save()  # Persist intent before either remote write.
        if op == 'cover':
            media = client.cover(image)
            with d.lock:
                s[key] = media
                op = 'draft'
                d.state['wx_test']['operation'] = op
                d.save()
        client.draft(SAMPLE, s[key])
        result = dict(state='drafted', message='测试草稿已创建，请到公众号草稿箱查看「' + SAMPLE['title'] + '」。')
    except wechat.Refused as exc:
        result = dict(state='blocked', message=str(exc), code=exc.code)
        if exc.code == 40164:
            with d.lock:
                d.wx_probe = dict(ok=False, time=stamp(), message=str(exc), code=exc.code, ip=exc.ip)
    except Exception:
        result = dict(state='uncertain', message=UNCERTAIN)
    with d.lock:
        if result['state'] == 'drafted':
            d.state['wx_drafted'] = True
        d.state['wx_test'] = dict(result, operation=op, time=stamp())
        d.save()
        return d.state['wx_test']


def run(d, data, *, draft=False):
    with d.lock:
        current(d, data)
        s = d.settings
        check(s['secret'] and (d.base / s['secret']).is_file(), '请先保存 AppID 和 AppSecret')
        if draft:
            check(data.get('confirm') is True, '请确认创建真实测试草稿')
            check(data.get('ticket') == d.wx_ticket, '本次确认已失效，请刷新并核对草稿箱')
            check(d.wx_probe and d.wx_probe['ok'], '请先检查连接')
            check(not s['cover'] or (d.base / s['cover']).is_file(), '保存的固定封面不可用，请重新选择')
            if d.state.get('wx_test', {}).get('state') in ('writing', 'uncertain'):
                check(data.get('reconciled') is True, '请先在公众号后台核对上次写入结果')
            d.wx_ticket = uid()
        client = d.wechat_client()
        d.wx_busy = True
    try:
        result = probe(client)
        with d.lock:
            d.wx_probe = result
            if result['ok'] and s.get('provisional'):
                s['provisional'] = False
                d.save()
        if draft and result['ok']:
            return test_draft(d, client)
        return result
    finally:
        with d.lock:
            d.wx_busy = False
