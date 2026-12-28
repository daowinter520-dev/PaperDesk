"""Freeze the scope at cutoff, not a partial article. All calls hold Desk.lock."""
from datetime import date
import hashlib
from pathlib import Path

from . import figures, report, wechat


def upgrade_pending(d):
    """Backfill pre-upgrade cards only from their own still-verifiable review copy."""
    jobs = {j['id']: j for j in d.state['jobs']}
    for mode in ('local', 'draft', 'publish'):
        for card in d.pending(mode):
            if 'figure' in card or card.get('job') not in jobs:
                continue
            try:
                batch = d.batch(jobs[card['job']])
                for item in batch.get('items', []):
                    if item['status'] == 'published' and item.get('note') == f"papers/{card['slug']}.md":
                        reviewed = report.reviewed_card(d.home, item)
                        if reviewed['slug'] == card['slug']:
                            card['figure'] = reviewed['figure']
                            if not card['figure'] and not any(label == '原文证据' for label, _ in card['lines']):
                                card['lines'].extend(line for line in reviewed['lines'] if line[0] == '原文证据')
                        break
            except (OSError, ValueError, KeyError, TypeError):
                # A missing legacy workspace is not a reason to trust a mutable vault copy.
                continue


def scope(d, mode, day):
    held = d.state['brief_wait'].values()
    jobs = {jid for h in held for jid in h['jobs']}
    deleted = {j['id'] for j in d.state['jobs'] if j.get('deleted')}
    reserved = {slug for h in held for slug in h['slugs']}
    cards = [c for c in d.pending(mode) if c.get('job') not in jobs and c.get('job') not in deleted
             and c['slug'] not in reserved]
    sources = {c.get('job') for c in cards}
    # Pre-upgrade failures with neither a pending card nor a current task are unrelated.
    members = [j['id'] for j in d.state['jobs'] if j['mode'] == mode and j['id'] not in jobs and
               not j.get('deleted') and
               (j['id'] in sources or j.get('brief_open', j.get('created', '')[:10] == day))]
    return dict(mode=mode, jobs=members, slugs=[c['slug'] for c in cards],
                owner=d.settings['appid'] if mode != 'local' else '')


def inspect(d, group):
    members = set(group['jobs'])
    cards = [c for c in d.pending(group['mode']) if c['slug'] in group['slugs'] or c.get('job') in members]
    blocked = []
    for j in d.state['jobs']:
        jid = j['id']
        if jid not in members:
            continue
        # Questions run against a different batch and cannot revoke a finished reading.
        asking = d.state.get('threads', {}).get(jid, {}).get('ask')
        items = d.batch(j).get('items', [])
        if ((not asking and j['state'] != 'done') or
                any(i['status'] not in ('published', 'duplicate') or
                    (i['status'] == 'published' and Path(i.get('note', '')).stem not in d.state['cards'])
                    for i in items)):
            blocked.append(jid)
    return cards, blocked


def preview(d, mode, day):
    group = scope(d, mode, day)
    for key, waiting in d.state['brief_wait'].items():
        if waiting['mode'] == mode:
            group, day = waiting, key[:10]
            break
    cards, blocked = inspect(d, group)
    if blocked:
        raise ValueError('本期仍有精读未完成，待补读通过后再生成简报。')
    if group.get('repair'):
        return day, prepare(d, day, mode)[0]
    if not cards:
        raise ValueError('目前没有待编入日报的笔记')
    return day, report.fit_issue(day, cards, d.report_config())


def waiting(d, day):
    rows = []
    for key, group in d.state['brief_wait'].items():
        rows.append(dict(day=key[:10], mode=group['mode'], jobs=inspect(d, group)[1], error=group.get('error', '')))
    for mode in ('local', 'draft', 'publish'):
        _, blocked = inspect(d, scope(d, mode, day))
        if blocked:
            rows.append(dict(day='', mode=mode, jobs=blocked))
    return rows


def close(d, key, group):
    mode = group['mode']
    s = d.settings
    if mode != 'local' and (mode != s['mode'] or group['owner'] != s['appid']):
        return
    cards, blocked = inspect(d, group)
    holds = d.state['brief_wait']
    if blocked:
        if key not in holds:
            holds[key] = group
            d.save()
        return
    if not cards and not group['jobs'] and key not in holds:
        return
    if group.get('repair'):
        try:
            row, cohort, _ = prepare(d, key[:10], mode)
        except ValueError as exc:
            if group.get('error') != str(exc):
                group['error'] = str(exc)
                d.save()
            return
        commit(d, key, cohort, row)
        return
    row = None
    if cards:
        row = report.fit_issue(key[:10], cards, d.report_config())
        # Fail before committing an edition if its original images are unavailable.
        try:
            for digest in set(figures.SLOT.findall(row['html'])):
                figures.read(d.base, digest)
        except (OSError, ValueError):
            if not group.get('error'):
                group['error'] = '原图缺失或校验失败，本期未出刊。请恢复原图缓存，系统将自动复查。'
                holds[key] = group
                d.save()
            return
    commit(d, key, group, row)


def commit(d, key, group, row):
    mode = group['mode']
    if row:
        row.update(digest=wechat.DEFAULT_DIGEST, owner=group['owner'], mode=mode,
                   state='local' if mode == 'local' else 'ready', error='', cover_retry=0,
                   auto_cover=mode == 'local' or d.settings['cover_mode'] == 'auto')
        row.setdefault('id', key)
        if row['id'] in d.state['issues']:
            raise ValueError('已有新版，请重新预览。')
        d.state['issues'][row['id']] = row
    d.state['brief_wait'].pop(key, None)
    for j in d.state['jobs']:
        if j['id'] in group['jobs']:
            j['brief_open'] = False
    d.save()
    if row:
        d.make_cover(row, daily=True)
        d.save()


def issue_key(day, mode):
    if not isinstance(day, str) or len(day) != 10 or date.fromisoformat(day).isoformat() != day:
        raise ValueError('请选择有效的日报日期。')
    if mode not in ('local', 'draft'):
        raise ValueError('重新生成只支持本地归档或微信草稿，不会公开发表。')
    return day + ('-local' if mode == 'local' else '-wechat')


def prepare(d, day, mode):
    """Reconstruct the whole edition from reviewed cards, never from client-supplied slugs."""
    key = issue_key(day, mode)
    settings = d.settings
    owner = settings['appid'] if mode == 'draft' else ''
    if mode == 'draft' and (settings['mode'] != 'draft' or not owner or not settings['secret']):
        raise ValueError('请先连接公众号，并将日报投递方式设为微信草稿。')
    issues, holds = d.state['issues'], d.state['brief_wait']
    versions = [r for r in issues.values() if r['id'] == key or r.get('original') == key]
    held = holds.get(key)
    for old in versions + ([held] if held else []):
        if old['mode'] != mode or old.get('owner', '') != owner:
            raise ValueError('原期的投递渠道或公众号与当前设置不一致。')
        if old is not held and old['state'] not in ('local', 'drafted'):
            raise ValueError('原稿尚未完成投递或回执待核对。请先在简报归档查看状态或重试。')
    previous = versions[-1]['slugs'] if versions else []
    known = d.state['cards']
    slugs = list(previous)
    if held:
        slugs.extend(held['slugs'])
    members = {known[k].get('job') for k in slugs if k in known} - {None}
    if held:
        members.update(held['jobs'])
    else:
        members.update(j['id'] for j in d.state['jobs'] if j['mode'] == mode and j.get('created', '')[:10] == day)
    jobs = [j for j in d.state['jobs'] if j['id'] in members and j['mode'] == mode]
    if len(jobs) != len(members):
        raise ValueError('原期任务记录不完整，请核对任务历史。')
    group = dict(jobs=sorted(members), slugs=slugs, owner=owner, mode=mode)
    if inspect(d, group)[1]:
        raise ValueError('本期仍有精读未完成，请先在任务对话中补读。')
    items = {}
    for j in jobs:
        batch = d.batch(j)
        if not batch.get('items'):
            raise ValueError('缺少原始精读批次，未生成不完整的日报。')
        for item in batch['items']:
            if item['status'] == 'published':
                slug = Path(item['note']).stem
                items[slug] = item
    slugs = list(dict.fromkeys([*items, *slugs]))
    if not slugs:
        raise ValueError('所选日期和渠道没有可编入的论文。')
    for other, h in holds.items():
        if other != key and (members.intersection(h['jobs']) or set(slugs).intersection(h['slugs'])):
            raise ValueError('论文已锁定在另一期待刊日报中，请先处理该期。')
    cards = []
    for slug in slugs:
        card = known.get(slug)
        if not card or card['mode'] != mode or (card.get('job') and card['job'] not in members):
            raise ValueError('缺少同渠道的已审核论文，未生成不完整的日报。')
        # Old issued cards were excluded by the pending-card migration. Restore
        # their reviewed excerpts and crops without altering the old snapshot.
        item = items.get(slug, {})
        if 'figure' not in card and item.get('attempt'):
            try:
                fresh = report.reviewed_card(d.home, item)
                if fresh['slug'] == slug:
                    card = fresh
            except (OSError, ValueError, KeyError, TypeError):
                pass  # Keep only the previously frozen, approved excerpts.
        cards.append(card)
    config = d.report_config()
    row = report.fit_issue(day, cards, config)
    if len(row['slugs']) != len(cards) and not config['max_articles']:
        raise ValueError('整期篇幅超过单篇图文容量，未截断或投递。')
    try:
        for digest in set(figures.SLOT.findall(row['html'])):
            figures.read(d.base, digest)
    except OSError as exc:
        raise ValueError('原图读取失败，请检查原图缓存。') from exc
    version = len(versions) + 1
    row.update(id=key if not versions else f'{key}-v{version}', version=version)
    if versions:
        row['original'] = key
    revision = settings['wx_revision'] if owner else ''
    token = hashlib.sha256(repr((revision, owner, row, group)).encode()).hexdigest()
    return row, group, dict(token=token, before=len(previous), count=len(row['slugs']),
                            figures=len(figures.SLOT.findall(row['html'])), version=version)


def regenerate(d, data):
    day, mode = data['day'], data['mode']
    row, group, info = prepare(d, day, mode)
    if data.get('confirm') is not True or data.get('token') != info['token']:
        raise ValueError('内容、投递设置或版本已变化，请重新预览并确认。')
    commit(d, issue_key(day, mode), group, row)
    return dict(id=row['id'], state=row['state'], count=info['count'])


def recover_partial(d, job):
    """Reserve a legacy partial batch as soon as a refill finishes, before the next cutoff."""
    mode = job['mode']
    if mode not in ('draft', 'local') or job['state'] != 'done' or 'brief_open' in job:
        return
    day = job.get('created', '')[:10]
    if not day:
        return
    key = day + ('-local' if mode == 'local' else '-wechat')
    old = d.state['issues'].get(key)
    if not old or old['mode'] != mode or old['state'] not in ('drafted', 'local') or key in d.state['brief_wait']:
        return
    if any(r.get('original') == key for r in d.state['issues'].values()):
        return
    sources = {d.state['cards'].get(k, {}).get('job') for k in old['slugs']}
    if job['id'] not in sources or not any(c.get('job') == job['id'] for c in d.pending(mode)):
        return
    jobs = [j['id'] for j in d.state['jobs'] if j['mode'] == mode and j.get('created', '')[:10] == day]
    if set(jobs) != sources or any(sources.intersection(h['jobs']) for h in d.state['brief_wait'].values()):
        return  # Do not silently combine unrelated later submissions.
    d.state['brief_wait'][key] = dict(jobs=jobs, slugs=old['slugs'][:], mode=mode,
                                      owner=old['owner'], repair=True)


def tick(d, day, clock):
    # A delayed edition keeps its original date across restarts and midnight.
    for key, group in list(d.state['brief_wait'].items()):
        close(d, key, group)
    if clock >= d.settings['cut']:
        for mode in dict.fromkeys(('local', d.settings['mode'])):
            key = day + ('-local' if mode == 'local' else '-wechat')
            if key not in d.state['issues'] and key not in d.state['brief_wait']:
                close(d, key, scope(d, mode, day))
