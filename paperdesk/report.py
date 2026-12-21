"""Freeze short, reviewed excerpts. Vault edits and arbitrary HTML never enter an issue."""
import html
import hashlib
import json
import re
from pathlib import Path

from kernel import papers, paper_reading, paper_summary_skill
from . import figures


SECTIONS = ('速读', '方法', '实验', '边界')
DEFAULT_CONFIG = {
    'title': '论文日报',
    'subtitle': '研究速读',
    'intro': '',
    'outro': '',
    'show_links': True,
    'show_figures': True,
    'sections': list(SECTIONS),
    'sort': 'input',
    'max_articles': 0,
    'default_instructions': '',
}


def normalize_config(value=None):
    """Return a safe, backwards-compatible report configuration."""
    result = dict(DEFAULT_CONFIG)
    if isinstance(value, dict):
        for key in ('title', 'subtitle', 'intro', 'outro', 'default_instructions'):
            if isinstance(value.get(key), str):
                result[key] = value[key].strip()
        for key in ('show_links', 'show_figures'):
            if isinstance(value.get(key), bool):
                result[key] = value[key]
        if value.get('sort') in ('input', 'title'):
            result['sort'] = value['sort']
        if type(value.get('max_articles')) is int and 0 <= value['max_articles'] <= 20:
            result['max_articles'] = value['max_articles']
        sections = value.get('sections')
        if isinstance(sections, (list, tuple)):
            result['sections'] = [x for x in SECTIONS if x in sections]
    result['title'] = result['title'][:40] or DEFAULT_CONFIG['title']
    result['subtitle'] = result['subtitle'][:40] or DEFAULT_CONFIG['subtitle']
    result['intro'] = result['intro'][:800]
    result['outro'] = result['outro'][:800]
    result['default_instructions'] = result['default_instructions'][:3000]
    if not result['sections']:
        result['sections'] = list(SECTIONS)
    return result


def validate_config(data):
    """Validate a UI payload and return the normalized persisted value."""
    if not isinstance(data, dict):
        raise ValueError('报告要求格式无效')
    for key, cap in (('title', 40), ('subtitle', 40), ('intro', 800), ('outro', 800),
                     ('default_instructions', 3000)):
        value = data.get(key, '')
        if not isinstance(value, str) or '\x00' in value or len(value.strip()) > cap:
            raise ValueError(f'{key} 内容过长或格式无效')
    sections = data.get('sections', list(SECTIONS))
    if not isinstance(sections, list) or not sections or any(x not in SECTIONS for x in sections):
        raise ValueError('至少选择一个报告板块')
    if any(key in data and type(data[key]) is not bool for key in ('show_links', 'show_figures')):
        raise ValueError('报告开关格式无效')
    if data.get('sort', 'input') not in ('input', 'title'):
        raise ValueError('论文排序方式无效')
    if type(data.get('max_articles', 0)) is not int or not 0 <= data.get('max_articles', 0) <= 20:
        raise ValueError('单日报告篇数应为 0 至 20，0 表示自动')
    return normalize_config(data)


def fingerprint(config):
    raw = json.dumps(normalize_config(config), ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def public_config(config):
    return normalize_config(config)


def daily_prompt(day, cards, config=None):
    """Return the canonical multi-paper synthesis instructions.

    The current journal is rendered from reviewed evidence deterministically;
    this prompt is also exposed to model-backed extensions so they use the
    same problem-to-evidence chain instead of producing title-only summaries.
    """
    config = normalize_config(config)
    titles = [str(card.get('title', '')) for card in select_cards(cards, config)]
    return paper_summary_skill.daily_report_prompt(day, titles, config['default_instructions'])


def select_cards(cards, config=None):
    config = normalize_config(config)
    result = list(cards)
    if config['sort'] == 'title':
        result.sort(key=lambda card: plain(str(card.get('title', ''))).casefold())
    if config['max_articles']:
        result = result[:config['max_articles']]
    return result


def plain(text):
    text = re.sub(r'(?m)^> *\[![A-Za-z]+\][^\n]*\n|^> ?', '', text)
    text = re.sub(r'!\[.*?\]\(.*?\)', '', text)
    text = re.sub(r'\[([^]]+)]\([^)]+\)', r'\1', text)
    text = re.sub(r'https?://\S+|www\.\S+', '', text)
    return ' '.join(text.replace('**', '').replace('`', '').strip(' -*•').split())


# Strip editorial boilerplate only; AI as a research subject belongs in the article.
NOTICE = re.compile(
    r'^(?:[（(【\[]\s*)?(?:(?:声明|说明|免责声明|提示)[:：]\s*)?'
    r'(?:(?:本|此|以下|上述|这些|该)(?:文(?:章)?|内容|简报|日报|笔记|总结|摘要|报告|段落|篇|稿件|文案|回答|解读|材料|份|的|\s){1,8})?'
    r'(?:均|系|是|为|由|借助|使用|通过|基于|\s)*(?:AI|人工智能|大语言模型|大模型|ChatGPT)'
    r'(?:\s|自动|辅助|协助|参与|工具|所|的)*(?:生成|整理|撰写|编写|制作|总结|写作|审查)'
    r'(?=的?\s*(?:内容\s*)?(?:[。！？；，,、.）)】\]]|并经|$))'
    r'|^(?:this (?:article|brief|summary|report|content) (?:was |is )?)?(?:ai[- ]generated(?: content)?|generated by (?:ai|chatgpt))(?=[.,;:!]|$)', re.I)


def clean(text):
    result = []
    for line in text.splitlines():
        for sentence in re.split(r'(?<=[。！？])|(?<=\.) (?=[A-Z])', plain(line)):
            if not NOTICE.match(sentence.strip()):
                result.append(sentence.strip())
    return ' '.join(result).strip()


def excerpts(text):
    """Extract a beginner-friendly, evidence-first digest from a reviewed note.

    Existing reports use four labels for compatibility.  The extractor now
    deliberately combines the problem/motivation/prior-work chain, rather than
    selecting a single arbitrary paragraph from each note.  It remains fully
    deterministic: no claim or number is invented during daily-report
    generation.
    """
    text = re.sub(r'(?ms)^```.*?^```[^\n]*|^\$\$.*?^\$\$[^\n]*', '', text)
    parts = re.split(r'(?m)^(#{1,6})[ \t]+(.+)$', text)
    sections, parents = [], []
    for marks, title, body in zip(parts[1::3], parts[2::3], parts[3::3]):
        depth = len(marks)
        parents = [(n, h) for n, h in parents if n < depth]
        parents.append((depth, title.strip()))
        heading = ' / '.join(h for n, h in parents if n > 1) or title.strip()
        sections.append((heading, title.strip(), body))

    def blocks_for(body):
        values = []
        for block in re.split(r'\n\s*\n|\n(?= *[-*] )', body):
            if re.search(r'(?m)^\s*(?:[|!]|\$\$|```|---)', block):
                continue
            value = clean(block)
            if 8 <= len(value) <= 760 and not value.endswith((':', '：')):
                values.append(value)
        return values

    rows = []
    for order, (heading, title, body) in enumerate(sections):
        values = blocks_for(body)
        for value in values:
            rows.append((order, heading, title, value))

    def choose(patterns, *, exclude=(), max_items=1, preferred=()):
        found = []
        for order, heading, title, value in rows:
            joined = f'{heading} / {title}'
            if not any(re.search(pattern, joined, re.I) for pattern in patterns):
                continue
            if any(re.search(pattern, joined, re.I) for pattern in exclude):
                continue
            score = 0
            if any(re.search(pattern, joined, re.I) for pattern in preferred):
                score += 10
            if re.search('实验|结果|提升|下降|高于|优于', value) and patterns == ('实验',):
                score += 2
            found.append((-score, order, value))
        found.sort()
        result = []
        for _, _, value in found:
            if value not in result:
                result.append(value)
            if len(result) >= max_items:
                break
        return result

    # Keep the explanation chain semantically separated. In particular,
    # "研究问题" must not be mislabeled as prior work, and "现有方法不足"
    # must not leak into the limitations section.
    summary = choose((r'一句话理解', r'一句话先懂', r'概览', r'核心观点'), max_items=1,
                     preferred=(r'一句话',))
    problem = choose((r'研究问题', r'问题背景', r'问题定义', r'任务定义', r'要解决'), max_items=1,
                     preferred=(r'研究问题', r'问题定义'))
    motivation = choose((r'为什么值得解决', r'研究动机', r'动机', r'重要性', r'研究意义'), max_items=1,
                        preferred=(r'为什么值得解决', r'动机'))
    prior = choose((r'现有方法与不足', r'现有方法', r'相关工作', r'已有方法', r'共同瓶颈', r'瓶颈', r'挑战'),
                   exclude=(r'方法与关键公式', r'方法详解', r'核心方法'), max_items=1,
                   preferred=(r'现有方法与不足', r'相关工作'))

    found = []
    chain = []
    if summary:
        chain.append(('一句话先懂', summary[0]))
    if problem:
        chain.append(('研究问题', problem[0]))
    if motivation:
        chain.append(('为什么重要', motivation[0]))
    if prior:
        chain.append(('现有方法与不足', prior[0]))
    if chain:
        found.append(('速读', ' '.join(f'{label}：{value}' for label, value in chain)))
    else:
        # Legacy notes may only have a heading such as “速读/摘要”.
        legacy = choose((r'速读', r'摘要', r'简述'), max_items=1)
        if legacy:
            found.append(('速读', legacy[0]))

    method = choose((r'论文的核心思路', r'核心思路', r'方法与关键公式', r'方法详解',
                     r'关键方法', r'方法', r'原理', r'机制', r'框架'),
                    exclude=(r'现有方法', r'相关工作', r'已有方法', r'方法与不足'),
                    max_items=2, preferred=(r'论文的核心思路', r'核心思路', r'方法与关键公式', r'方法详解'))
    if method:
        found.append(('方法', '方法思路：' + ' 方法细节：'.join(method) if len(method) > 1 else method[0]))

    experiment = choose((r'实验设置', r'主要结果', r'实验结果', r'消融', r'评估', r'实验'),
                        exclude=(r'局限', r'边界', r'限制', r'贡献'), max_items=2,
                        preferred=(r'主要结果', r'实验结果', r'消融'))
    if experiment:
        found.append(('实验', '；'.join(experiment)))

    boundary = choose((r'贡献与局限', r'局限与适用边界', r'适用边界', r'局限', r'限制', r'研究启发'),
                      max_items=2, preferred=(r'局限', r'适用边界'))
    if boundary:
        found.append(('边界', '；'.join(boundary)))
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
    text = (root / 'note.md').read_text(encoding='utf-8')
    figure = figures.select(home, a, root, text)
    lines = excerpts(text)
    if not lines or not figure:
        limit = 1 if lines else 3
        evidence = []
        for row in papers.read_json(root / 'evidence.json'):
            claim = clean(str(row['claim']))
            if claim and len(claim) <= 420:
                evidence.append(('原文证据', f"{claim}（第 {row['page']} 页）"))
            if len(evidence) == limit:
                break
        lines.extend(evidence)
    if not lines:
        raise ValueError('当前笔记没有合适的完整段落可供摘录')
    links = paper_reading.links(p)
    ref = ''
    if p.get('arxiv'):
        ref = 'arXiv: ' + p['arxiv'] + p.get('version', '')
    elif p.get('source_arxiv'):
        ref = 'arXiv: ' + p['source_arxiv']
    elif p.get('doi'):
        ref = 'DOI: ' + p['doi']
    return {'slug': p['slug'], 'title': plain(p['title'])[:220] or '论文精读', 'ref': ref[:130],
            'links': links, 'lines': lines, 'figure': figure}


def _compact(value, limit=220):
    value = clean(str(value or ''))
    if len(value) <= limit:
        return value
    # Keep a complete prefix where possible so the map never invents a new claim.
    cut = value[:limit - 1]
    for mark in ('。', '；', '，', '：', ' ') :
        pos = cut.rfind(mark)
        if pos >= limit // 2:
            cut = cut[:pos + (mark != ' ')]
            break
    return cut.rstrip('，；： ') + '…'


def research_map(cards):
    """Build a compact, evidence-preserving map for multi-paper reports.

    This is intentionally deterministic.  It does not infer a shared topic or
    compare numbers across papers; it only reuses the already reviewed four
    excerpts so a reader can orient themselves before opening each paper.
    """
    rows = []
    for card in cards:
        lines = dict(card.get('lines') or ())
        rows.append({
            'title': plain(str(card.get('title', '论文精读')))[:220] or '论文精读',
            'problem': _compact(lines.get('速读', '研究问题尚未摘录'), 220),
            'method': _compact(lines.get('方法', '方法尚未摘录'), 220),
            'evidence': _compact(lines.get('实验', '实验结果尚未摘录'), 180),
            'boundary': _compact(lines.get('边界', '适用边界尚未摘录'), 160),
        })
    return rows


def research_map_intro(count):
    if count <= 1:
        return '先看问题和旧方法的瓶颈，再看本文机制，最后用实验和适用边界判断结论。'
    return ('下面不把不同数据集、指标或任务强行排成排行榜，而是逐篇对照“研究问题 → 旧方法瓶颈 → 核心机制 → 实验证据 → 适用边界”。')


def illustration(fig):
    caption = f'原文图 {fig["number"]}　·　第 {fig["page"]} 页'
    if fig['caption']:
        caption += '　' + fig['caption']
    text = html.escape(caption)
    return (f'<section style="margin:20px 0 18px">'
            f'<img src="paperdesk:{fig["key"]}" alt="{text}" style="display:block;width:100%;height:auto;margin:0 auto">'
            f'<p style="margin:9px 0 0;font-size:13px;line-height:1.65;text-align:center;color:#526a68">{text}</p></section>')


def issue(day, cards, config=None):
    esc = html.escape
    config = normalize_config(config)
    cards = select_cards(cards, config)
    title = f"{config['title']} · {day}｜{len(cards)} 篇{config['subtitle']}"
    chunks = ['<section style="color:#203936;line-height:1.85;font-size:16px;word-break:break-word">',
              '<section style="background-color:#123e39;padding:20px 18px;border-top:4px solid #dda766">',
              f'<p style="margin:0;color:#a8dcd1;font-size:13px;letter-spacing:1px">PaperDesk　/　{day}</p>',
              f'<p style="margin:6px 0 0;color:#ffffff;font-size:21px"><strong>{esc(config["subtitle"])}</strong>　·　{len(cards)} 篇</p></section>']
    if config['intro']:
        chunks.append(f'<p style="margin:20px 0 8px;color:#405c58">{esc(config["intro"]).replace(chr(10), "<br>")}</p>')
    chunks.append(f'<p style="margin:16px 0 4px;color:#526a68;font-size:14px;line-height:1.75">{esc(research_map_intro(len(cards)))}</p>')
    if len(cards) > 1:
        chunks.append('<section style="margin:22px 0 8px;padding:15px 16px;background:#f3f8f5;border:1px solid #c7ded8;border-radius:10px">')
        chunks.append('<p style="margin:0 0 8px;color:#087562;font-size:15px"><strong>今日研究地图</strong>　先建立每篇论文的问题—方案—证据轮廓，再进入下方精读。</p>')
        for i, row in enumerate(research_map(cards), 1):
            chunks.append(
                f'<p style="margin:10px 0 0;color:#203936;font-size:14px;line-height:1.75">'
                f'<strong>{i:02}　{esc(row["title"])}</strong><br>'
                f'<span>问题：{esc(row["problem"])}</span><br>'
                f'<span>方案：{esc(row["method"])}</span><br>'
                f'<span>证据：{esc(row["evidence"])}</span></p>'
            )
        chunks.append('</section>')
    for i, card in enumerate(cards, 1):
        chunks.append('<section style="margin:28px 0 0;border-top:1px solid #c7ded8;padding:15px 0 0">')
        chunks.append(f'<h2 style="margin:0;font-size:19px;line-height:1.55;color:#0a5d50;font-weight:700">{i:02}　{esc(card["title"])}</h2>')
        if card.get('ref'):
            chunks.append(f'<p style="margin:6px 0 16px;color:#617472;font-size:13px">{esc(card["ref"])}</p>')
        if config['show_links']:
            links = []
            for label, url in (card.get('links') or {}).items():
                safe = paper_reading.public_url(url)
                if safe:
                    links.append(f'<a href="{esc(safe, quote=True)}" target="_blank" rel="noopener noreferrer" style="color:#087562">{esc(label)}</a>')
            if links:
                chunks.append('<p style="margin:4px 0 14px;font-size:13px">原文：' + '　·　'.join(links) + '</p>')
        fig = card.get('figure') if config['show_figures'] else None
        for label, val in card['lines']:
            if label not in config['sections']:
                continue
            if fig and label not in ('速读', '方法'):
                chunks.append(illustration(fig))
                fig = None
            val = clean(val)
            if not val:
                continue
            color, bg = ('#935122', '#fcf3e8') if label == '边界' else ('#087562', '#edf6f2')
            box = f'border-left:3px solid {color};background-color:{bg};padding:12px 14px;' if label in ('速读','边界') else ''
            display_label = paper_summary_skill.DAILY_SECTION_LABELS.get(label, label)
            chunks.append(f'<p style="{box}margin:15px 0;font-size:16px;color:#203936"><strong style="color:{color}">{esc(display_label)}｜</strong>{esc(val)}</p>')
        if fig:
            chunks.append(illustration(fig))
        chunks.append('</section>')
    if config['outro']:
        chunks.append(f'<p style="margin:22px 0 8px;color:#405c58">{esc(config["outro"]).replace(chr(10), "<br>")}</p>')
    chunks.append('</section>')
    return {'title': title, 'html': ''.join(chunks),
            'slugs': [c['slug'] for c in cards]}


def fit_issue(day, cards, config=None):
    # Reserve space for each remote URL before freezing the selection.
    config = normalize_config(config)
    cards = select_cards(cards, config)
    result = None
    for i in range(1, len(cards)+1):
        candidate = issue(day, cards[:i], config)
        body = figures.SLOT.sub('x' * 320, candidate['html'])
        if len(body) > 18500 or len(body.encode()) > 950000:
            break
        result = candidate
    if not result:
        raise ValueError('单篇摘录过长，无法生成日报')
    return result


def archive(row, base):
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>' + html.escape(row['title']) + '</title>'
            '<body style="max-width:680px;margin:24px auto;padding:0 18px;font-family:sans-serif">'
            + figures.render(row, base) + '</body></html>').encode()
