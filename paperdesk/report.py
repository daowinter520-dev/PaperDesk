"""Freeze short, reviewed excerpts. Vault edits and arbitrary HTML never enter an issue."""
import html
import re
from pathlib import Path

from kernel import papers


def plain(text):
    text = re.sub(r'(?m)^> *\[![A-Za-z]+\][^\n]*\n|^> ?', '', text)
    text = re.sub(r'!\[.*?\]\(.*?\)', '', text)
    text = re.sub(r'\[([^]]+)]\([^)]+\)', r'\1', text)
    text = re.sub(r'https?://\S+|www\.\S+', '', text)
    return ' '.join(text.replace('**', '').replace('`', '').strip(' -*•').split())


def excerpts(text):
    groups = [('速读', '一句话|概览|摘要|核心观点|简述'), ('方法', '方法|原理|机制|框架'),
              ('实验', '实验|主要结果|评估'), ('边界', '局限|不足|限制|限定')]
    text = re.sub(r'(?ms)^```.*?^```[^\n]*|^\$\$.*?^\$\$[^\n]*', '', text)
    parts = re.split(r'(?m)^(#{1,6})[ \t]+(.+)$', text)
    sections, parents = [], []
    for marks, title, body in zip(parts[1::3], parts[2::3], parts[3::3]):
        depth = len(marks)
        parents = [(n, h) for n, h in parents if n < depth]
        parents.append((depth, title))
        # A subsection such as “开放域问答” belongs to the experiment above it.
        heading = ' / '.join(h for n, h in parents if n > 1) or title
        sections.append((heading, title, body))
    found = []
    for label, pattern in groups:
        choices = []
        for heading, title, body in sections:
            if not re.search(pattern, heading):
                continue
            if label == '实验' and re.search('局限|限定|贡献', heading):
                continue
            for p in re.split(r'\n\s*\n|\n(?= *[-*] )', body):
                if re.search(r'(?m)^\s*(?:[|!]|\$\$|```|---)', p):
                    continue
                value = plain(p)
                if not 14 <= len(value) <= 460 or value.endswith((':', '：')) or value in dict(found).values():
                    continue
                if label == '边界' and not re.search(pattern + '|未验证|尚未|不能|不代表|仅限|低于', title + value):
                    continue
                score = 0
                if label == '实验':
                    score = 2 * bool(re.search('高于|低于|达到|提升|下降|优于|超过|提高|降低', value)) + bool(re.search(r'\d', value))
                if label == '方法' and ('$' in value or '\\(' in value or '\\[' in value):
                    score -= 1
                choices.append((score, value))
        if choices:
            found.append((label, max(choices, key=lambda pair: pair[0])[1]))
    return found


def reviewed_card(home, item):
    a = papers.read_json(home / 'kernel/state/attempts' / (item['attempt'] + '.json'))
    if not a or a.get('status') != 'succeeded' or not a.get('paper_verified') or a.get('paper_published') != item['note']:
        raise ValueError('缺少成功的精读审查记录')
    error = papers.done_gate(None, a)
    if error:
        raise ValueError(error)
    root = Path(a['workspace']) / 'impl'
    p = a['paper']
    lines = excerpts((root / 'note.md').read_text(encoding='utf-8'))
    if not lines:
        for row in papers.read_json(root / 'evidence.json'):
            claim = plain(str(row['claim']))
            if claim and len(claim) <= 420:
                lines.append(('原文证据', f"{claim}（第 {row['page']} 页）"))
            if len(lines) == 3:
                break
    if not lines:
        raise ValueError('当前笔记没有合适的完整段落可供摘录')
    ref = ''
    if p.get('arxiv'):
        ref = 'arXiv: ' + p['arxiv'] + p.get('version', '')
    elif p.get('source_arxiv'):
        ref = 'arXiv: ' + p['source_arxiv']
    elif p.get('doi'):
        ref = 'DOI: ' + p['doi']
    return {'slug': p['slug'], 'title': plain(p['title'])[:220] or '论文精读', 'ref': ref[:130], 'lines': lines}


def issue(day, cards):
    esc = html.escape
    title = f"论文日报 · {day}｜{len(cards)} 篇研究速读"
    chunks = ['<section style="color:#203936;line-height:1.85;font-size:16px">',
              f'<p style="color:#087562;font-size:14px">SIA 研究札记　/　{day}</p>',
              '<p>以下内容由 AI 辅助生成并经独立 AI 审查，摘自论文精读笔记。研究结论及适用条件请以原文为准。</p>']
    for i, card in enumerate(cards, 1):
        chunks.append(f'<h2 style="font-size:19px;color:#006655;margin-top:32px;border-top:1px solid #d3e5de;padding-top:16px;line-height:1.55">{i:02}　{esc(card["title"])}</h2>')
        if card['ref']:
            chunks.append(f'<p style="color:#637572;font-size:13px">{esc(card["ref"])}</p>')
        for label, val in card['lines']:
            color, bg = ('#985023', '#fcf3ea') if label == '边界' else ('#087562', '#edf6f2')
            box = f'border-left:3px solid {color};background:{bg};padding:12px 14px;' if label in ('速读','边界') else ''
            chunks.append(f'<p style="{box}margin:14px 0"><strong style="color:{color}">{esc(label)}｜</strong>{esc(val)}</p>')
    chunks.append('</section>')
    return {'title': title, 'html': ''.join(chunks), 'slugs': [c['slug'] for c in cards]}


def fit_issue(day, cards):
    # Leave room for platform limits; unselected cards remain in the inbox for the next day.
    picked = []
    for card in cards:
        result = issue(day, picked + [card])
        if len(result['html']) > 18500 or len(result['html'].encode()) > 950000:
            break
        picked.append(card)
    if not picked:
        raise ValueError('单篇摘录过长，无法生成日报')
    return issue(day, picked)
