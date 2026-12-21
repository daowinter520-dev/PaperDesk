"""Task-scoped conversation. API calls and queue transitions hold Desk.lock."""
from datetime import datetime
from pathlib import Path
import re

from kernel import decision, limits, papers
from .desk import CST, check, count_of, parse_input, uid, write


def thread(d, job):
    return d.state.setdefault('threads', {}).setdefault(job['id'], {'version': 0, 'messages': []})


def folder(d, job, *, active=True):
    t = d.state.get('threads', {}).get(job['id'], {})
    return d.base / job['id'] / ((active and t.get('ask')) or t.get('source', ''))


def add(t, role, text):
    t['messages'].append({'role': role, 'text': text, 'at': datetime.now(CST).strftime('%m-%d %H:%M')})
    t['version'] += 1


def describe(src):
    if src['kind'] == 'topic':
        return f"检索 {src['count']} 篇 · {src['text']}"
    return src['text'] if src['kind'] == 'links' else src['label']


def remember(d, job):
    # Import the last error of an older installation before its first retry.
    t = thread(d, job)
    if not t['messages'] and job['message']:
        add(t, 'system', job['message'])
    return t


def questions(d, job, batch):
    if job['state'] != 'paused':
        return []
    waiting = {i['attempt'] for i in batch.get('items', []) if i.get('attempt') and i['status'] == 'waiting'}
    if not waiting:
        return []
    dm = decision.CommandLineDecisionMaker(d.home / 'kernel')
    return [{'number': q['number'], 'text': q['question']} for q in dm.open_items()
            if q['kind'] == 'question' and q.get('attempt') in waiting]


def counts(batch):
    items = batch.get('items', [])
    return {'total': len(items), **{s: sum(item.get('status') == s for item in items)
                                    for s in ('published', 'duplicate', 'failed')}}


def mark_partial(job, batch):
    stats = counts(batch)
    if (job['state'] == 'failed' and batch.get('mode') != 'ask' and stats['failed']
            and (stats['published'] or stats['duplicate'])):
        job['state'] = 'partial'


def refill(d, data):
    # Validate against the current, locked task rather than trusting a stale list of titles.
    job = next((j for j in d.state['jobs'] if j['id'] == data.get('id')), None)
    check(job and job['state'] in ('partial', 'failed') and job['state'] == data.get('state'),
          '任务状态已变化，请刷新后重试。')
    t = thread(d, job)
    check(not t.get('ask') and type(data.get('version')) is int and t['version'] == data['version'],
          '任务已更新，不能按旧列表补读。')
    batch = d.batch(job)
    check(batch.get('id') and batch['id'] == data.get('batch') and batch.get('mode') in ('read', 'collect'),
          '批次不匹配，已停止补读。')
    indices, items = data.get('indices'), batch['items']
    check(isinstance(indices, list) and 0 < len(indices) <= len(items) and
          all(type(i) is int and 0 <= i < len(items) and items[i]['status'] == 'failed' for i in indices)
          and len(set(indices)) == len(indices), '只能选择本批次尚未完成的失败论文。')
    check(not any(i['status'] == 'waiting' for i in items), '请先在任务对话中回答问题。')
    indices = sorted(indices)
    add(remember(d, job), 'user', '只补读第 ' + '、'.join(str(i + 1) for i in indices) + ' 篇，沿用原要求。')
    job['refill'] = {'batch': batch['id'], 'indices': indices}
    queue(job)
    d.save()
    return {'queued': len(indices)}


def details(d, job):
    t = thread(d, job)
    original = papers.read_json(d.base / job['id'] / 'input.json')
    src = papers.read_json(folder(d, job, active=False) / 'input.json')
    batch = d.batch(job, active=True)
    items = batch.get('items', [])
    editable = (not t.get('ask') and not job.get('refill') and src['kind'] in ('topic', 'links') and job['state'] in ('queued', 'failed')
                and all(i['status'] == 'failed' and not i.get('attempt') for i in items))
    messages = [{'role': 'user', 'text': describe(original), 'at': job['created']}, *t['messages']]
    if not t['messages'] and job['message']:
        messages.append({'role': 'system', 'text': job['message'], 'at': ''})
    return {'id': job['id'], 'label': job['label'], 'state': job['state'], 'mode': job['mode'],
            'version': t['version'], 'messages': messages, 'ask': bool(t.get('ask')),
            'refill': bool(job.get('refill')), 'instructions': t.get('instructions', ''), 'questions': questions(d, job, batch),
            'source': {k: src[k] for k in ('kind', 'count', 'text') if k in src} if editable else None,
            'errors': [str(i['error'])[:500] for i in items if i.get('error')],
            'health': d.health}


def clean(v, cap):
    check(isinstance(v, str) and len(v) <= cap and '\x00' not in v, f'请输入不超过 {cap} 字的有效文字')
    return v.strip()


def revise(old, data):
    check(old and data.get('kind') == old['kind'], '当前任务已锁定论文来源')
    if old['kind'] == 'topic':
        text = clean(data['text'], 300)
        check(text, '请填写检索主题')
        return dict(kind='topic', text=text, label=text, inputs=[], count=count_of(data['count']))
    text = clean(data['text'], 32000)
    inputs = parse_input(text)
    check(1 <= len(inputs) <= 20, '每次请输入 1 至 20 篇论文')
    label = inputs[0].split('?')[0][:100] if len(inputs) == 1 else f'{len(inputs)} 篇指定论文'
    return dict(kind='links', text=text, label=label, inputs=inputs)


def ask(d, job, t, text):
    check(text, '请写下想追问的问题')
    catalog = papers.catalog(d.home)
    slugs = list(dict.fromkeys(Path(i['note']).stem for i in d.batch(job).get('items', [])
                               if i['status'] in ('published', 'duplicate') and i.get('note')))
    check(slugs and all(s in catalog for s in slugs), '没有可用于追问的已入库论文')
    name = 'qa-' + uid()
    history = [m['text'][:800] for m in t['messages'] if m['role'] in ('question', 'response')][-4:]
    write(d.base / job['id'] / name / 'input.json', dict(kind='ask', text=text, slugs=slugs, history=history))
    t.update(ask=name, instructions='')
    add(t, 'question', text)


def queue(job):
    # A paused batch owns the single kernel slot even when older jobs become ready.
    if job['state'] == 'paused':
        job['resuming'] = True
    # Answering a question in a network catch-up run must not restart other failed papers.
    tries = job.get('tries', 0) if job['state'] == 'paused' else 0
    job.update(state='queued', message='', next=0, tries=tries)


def send(d, job, data):
    info = details(d, job)
    check(data.get('version') == info['version'] and data.get('state') == job['state'],
          '任务已更新，请重新打开任务对话后再提交。')
    check(job['state'] in ('queued', 'paused', 'failed', 'partial', 'done'), '正在执行，请等待本轮结束。')
    text = clean(data.get('instructions', info['instructions']), 3000)
    source = revise(info['source'], data['source']) if 'source' in data else None
    q = next(iter(info['questions']), None)
    number = data.get('number')
    check((type(number) is int and number == q['number']) if q else number is None,
          '待回答的问题已变化，请重新打开对话。')
    answer = clean(data.get('answer', ''), 3000)
    check(bool(answer) == bool(q), '请针对当前问题填写答复')
    t = thread(d, job)
    if job['state'] == 'done':
        ask(d, job, t, text)
    else:
        changes = []
        if source and any(source[k] != v for k, v in info['source'].items()):
            # A new source gets its own batch pointer; retain the former input, logs and batch.
            name = 'rev-' + uid()
            write(d.base / job['id'] / name / 'input.json', source)
            t['source'] = name
            job['label'] = source['label']
            changes.append('修改来源：' + describe(source))
        if q:
            # Inbox numbers are unique and reply() checks kind + open state under its file lock.
            try:
                decision.CommandLineDecisionMaker(d.home / 'kernel').reply(q['number'], 'answer', answer)
            except limits.ConfigError as e:
                raise ValueError(str(e)) from None
            remember(d, job)
            add(t, 'model', q['text'])
            changes.append('答复：' + answer)
        if text != info['instructions']:
            changes.append('精读要求：' + text if text else '清空补充要求')
        check(changes or job['state'] != 'queued' or job.get('next'), '请先修改来源或补充要求')
        remember(d, job)
        add(t, 'user', '\n'.join(changes) or '按原要求续做')
        t['instructions'] = text
    queue(job)
    d.save()
    return details(d, job)


def action(d, data, *, submit):
    job = next((j for j in d.state['jobs'] if j['id'] == data.get('id')), None)
    check(job, '任务不存在')
    return send(d, job, data) if submit else details(d, job)


def finish(d, job, batch):
    t = thread(d, job)
    if job['state'] == 'done' and t.get('ask'):
        note = batch['items'][0]['note']
        check(re.fullmatch(r'topics/[a-f0-9]{16}\.md', note), '追问结果路径无效')
        vault = Path(papers.config(d.home)['vault']).expanduser().resolve()
        path = vault / note
        check(path.resolve() == path, '追问结果不在知识库中')
        text = path.read_text(encoding='utf-8').split('\n---\n', 1)[-1].strip()
        add(t, 'response', text[:16000] + (f'\n完整回答见 {note}' if len(text) > 16000 else ''))
        t.pop('ask')
        t['instructions'] = ''
    else:
        msg = job['message'] or ('精读完成，可继续追问。' if job['state'] == 'done' else '本轮未完成。')
        if not t.get('ask') and batch.get('items'):
            stats = counts(batch)
            msg = (f"本批共 {stats['total']} 篇，精读通过 {stats['published']} 篇，"
                   f"已读跳过 {stats['duplicate']} 篇，失败 {stats['failed']} 篇。\n" + msg)
        for n, item in enumerate(batch.get('items', []), 1):
            if job.get('refill') and n - 1 not in job['refill']['indices']:
                continue
            review = item.get('review', {})
            if review.get('grade') in ('minor', 'blocker'):
                label = '非阻断建议' if review['grade'] == 'minor' else '审查阻断'
                msg += f"\n第 {n} 篇 · {label}：{review['detail']}"
            if item.get('recovery'):
                msg += f"\n第 {n} 篇：{item['recovery']}。"
        if job['state'] == 'paused' and any(i['status'] == 'waiting' for i in batch.get('items', [])):
            msg = '精读助手需要你确认一个问题，答复后将继续。'
        if job['state'] == 'queued':
            msg += '\n已安排自动重试，也可立即修改。'
        add(t, 'system', msg)
