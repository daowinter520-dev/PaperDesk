"""Local reading editions. Never use the WeChat selection, account or delivery queue."""
import base64
from datetime import date, datetime
from functools import lru_cache
import hashlib
from html import escape
import json
from pathlib import Path
import re
import threading
import time

from kernel import papers, paper_reading
from .desk import CST, check, store, write
from . import report
from kernel import paper_summary_skill

STATIC = Path(__file__).with_name('static')
SCRIPTS = ('vendor/markdown-it.umd.min.js', 'vendor/katex.min.js', 'reader.js', 'edition.js')
VERSION = 1
MARKER = '<!-- PaperDesk offline runtime -->'


def valid_day(value):
    return isinstance(value, str) and re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}', value)


def local_file(path, limit):
    if path.resolve() != path or not path.is_file() or path.stat().st_size > limit:
        raise ValueError('笔记或插图不可用')
    return path


def focus(text):
    # Use a complete sentence from the problem section, without guessing a shared topic.
    sections = re.split(r'(?m)^#{2,6} +(.+)$', text)
    for heading, body in zip(sections[1::2], sections[2::2]):
        if not re.search('动机|研究问题|问题背景|要解决|背景与|问题定义', heading):
            continue
        for block in body.strip().split('\n\n'):
            if block.startswith(('|', '!', '```', '$$')):
                continue
            sentence = re.split(r'(?<=[。！？])', report.plain(block), maxsplit=1)[0]
            if 12 <= len(sentence) <= 145 and '$' not in sentence:
                return sentence
    return ''


def read_note(root, entry, budget, config=None):
    config = report.normalize_config(config)
    slug = entry['slug']
    path = local_file(root / 'papers' / (slug + '.md'), 2_000_000)
    text = path.read_text(encoding='utf-8-sig')
    text = re.sub(r'\A---\n.*?\n---\n', '', text, count=1, flags=re.S).strip()
    # Local PDF paths and the private YAML header do not belong in portable copies.
    text = re.sub(r'(?m)^\*\*原文入口\*\*[^\n]*\n?', '', text)
    text = text.replace(f'[本地 PDF](../originals/{slug}.pdf)', '本地 PDF（仅在论文库可用）')
    check(text, '笔记为空')
    assets = {}
    omitted = 0
    if not config['show_figures']:
        text = re.sub(r'(?m)^!\[[^\n]*\]\(\.\./assets/' + re.escape(slug) +
                      r'/fig\d+-p\d+-[0-9a-f]{12}\.png\)\n?', '', text)
    refs = re.findall(r'!\[[^\]\n]*\]\(\.\./assets/' + slug + r'/([^)/\n]+)\)', text) if config['show_figures'] else []
    for name in dict.fromkeys(refs):
        # Only include the cropped PNGs produced by the paper reader, never a PDF page.
        try:
            check(re.fullmatch(r'fig\d+-p\d+-[0-9a-f]{12}\.png', name), '非系统裁图')
            raw = local_file(root / 'assets' / slug / name, min(16_000_000, budget)).read_bytes()
            check(raw.startswith(b'\x89PNG\r\n\x1a\n'), '图片不可用')
            check(name.endswith('-' + hashlib.sha256(raw).hexdigest()[:12] + '.png'), '图片已更改')
            budget -= len(raw)
            assets[name] = 'data:image/png;base64,' + base64.b64encode(raw).decode()
        except (OSError, ValueError, RuntimeError):
            omitted += 1
    lines = dict(report.excerpts(text))
    heading = re.search(r'(?m)^# +(.+)$', text)
    title = report.plain(heading[1]) if heading else ''
    original = entry['title']
    if len(title) < 4 or title in ('论文精读', '精读笔记'):
        title = original
    authors = entry.get('authors') or ''
    if isinstance(authors, list):
        authors = '、'.join(str(a) for a in authors)
    return dict(slug=slug, title=title, original=original, authors=authors, text=text, lines=lines,
                links=paper_reading.links(entry), assets=assets, omitted=omitted, focus=focus(text)), budget


def paragraph(row, key):
    return escape(row['lines'].get(key, '详见精读正文'))


def card(row, num, config=None):
    config = report.normalize_config(config)
    links = ''.join(f'<a href="{escape(safe, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(k)} ↗</a>'
                    for k, u in row['links'].items() if (safe := paper_reading.public_url(u))) if config['show_links'] else ''
    title = escape(row['title'])
    alt = escape(row['original']) if row['original'] != row['title'] else ''
    meta = ' · '.join(filter(None, (alt, escape(str(row['authors'])))))
    labels = {'速读': paper_summary_skill.DAILY_SECTION_LABELS['速读'],
              '方法': paper_summary_skill.DAILY_SECTION_LABELS['方法'],
              '实验': paper_summary_skill.DAILY_SECTION_LABELS['实验'],
              '边界': paper_summary_skill.DAILY_SECTION_LABELS['边界']}
    highlights = ''.join(f'<div class="line l{i}"><b>{label}</b><span class="math">{paragraph(row, key)}</span></div>'
                         for i, (key, label) in enumerate(labels.items())
                         if key in config['sections'] and key in row['lines'])
    hint = f' · {len(row["assets"])} 张原图' if row['assets'] else ''
    return f'''<article id="p{num}"><div class="index">PAPER　{num}</div><h2>{title}</h2>
    <div class="byline">{meta}</div>{highlights}<div class="sources">{links}</div>
    <details><summary>精读全文 · 方法与公式{hint}</summary><div class="note"></div>
    <a href="#p{num}">返回本篇 ↑</a>　<a href="#top">返回目录 ↑</a></details></article>'''


@lru_cache(maxsize=1)
def runtime():
    scripts = []
    for script in SCRIPTS:
        code = (STATIC / script).read_text(encoding='utf-8').replace('</script', r'<\/script')
        scripts.append(f'<script>{code}</script>')
    notices = '\n'.join((STATIC / 'vendor' / license).read_text(encoding='utf-8') for license in
                        ('markdown-it-15.1.0.LICENSE', 'katex-0.19.1.LICENSE'))
    return '<pre hidden>' + escape(notices) + '</pre>' + ''.join(scripts)


def document(day, rows, config=None):
    config = report.normalize_config(config)
    rows = report.select_cards(rows, config)
    labels = {'速读': '研究要点', '方法': '方法', '实验': '实验证据', '边界': '适用边界'}
    css = '\n'.join((STATIC / name).read_text(encoding='utf-8') for name in ('vendor/katex.min.css', 'edition.css'))
    nav, cards, compare, notes = [], [], [], []
    for i, row in enumerate(rows, 1):
        num = f'{i:02}'
        title = escape(row['title'])
        lead = escape(row['focus'])
        nav.append(f'<a href="#p{num}"><b>{num}</b><span>{title}<small>{lead}</small></span></a>')
        cards.append(card(row, num, config))
        cells = ''.join(f'<td class="math">{paragraph(row, k)}</td>' for k in config['sections'])
        compare.append(f'<tr><th><a href="#p{num}">{num}　{title}</a></th>{cells}</tr>')
        notes.append({k: row[k] for k in ('text', 'slug', 'assets', 'links')})
    total = len(rows)
    count = sum(len(r['assets']) for r in rows)
    missed = sum(r['omitted'] for r in rows)
    research_rows = report.research_map(rows)
    warning = f' · {missed} 张图未嵌入' if missed else ''
    weekday = '一二三四五六日'[date.fromisoformat(day).weekday()]
    data = json.dumps(notes, ensure_ascii=False, separators=(',', ':')).replace('<', r'\u003c')
    research_markup = ''
    if total > 1:
        research_markup = ('<section class="research-map"><div class="index">RESEARCH MAP</div>'
                           '<h2>今日研究地图</h2>'
                           '<p>不把不同数据集、指标或任务强行排成排行榜，先逐篇看清问题、方案和证据。</p>'
                           '<div class="research-map-grid">' + ''.join(
            f'<article><h3><a href="#p{i:02}">{i:02}　{escape(row["title"])}</a></h3>'
            f'<p><b>问题</b>{escape(row["problem"])}</p>'
            f'<p><b>方案</b>{escape(row["method"])}</p>'
            f'<p><b>证据</b>{escape(row["evidence"])}</p></article>'
            for i, row in enumerate(research_rows, 1)) + '</div></section>')
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>{day} · 每日精读 | PaperDesk</title><style>{css}</style></head>
<body><main id="top"><header><div class="mast"><b>PaperDesk</b> / READING JOURNAL <time>{day}　星期{weekday}</time></div>
 <h1>{escape(config['title'])}<span>。</span></h1><p class="stats">{total} 篇论文　/　{count} 张原图　/　离线阅读{warning}</p>
 {('<p class="report-intro">' + escape(config['intro']).replace(chr(10), '<br>') + '</p>') if config['intro'] else ''}
  <p class="reading-order">{escape(report.research_map_intro(total))}</p>
  {research_markup}
<nav>{''.join(nav)}</nav><a class="jump" href="#compare">{'跨论文对照' if total > 1 else '要点速查'} ↓</a></header>
<div class="tools"><input type="search" id="filter" aria-label="搜索标题、作者或正文" placeholder="搜索标题、作者或正文"><span id="matches" aria-live="polite"></span><button id="all">展开全部</button></div>
<p id="empty" hidden>没有找到匹配的论文，请换个关键词。</p>{''.join(cards)}
<section id="compare"><div class="index">READING MATRIX</div><h2>{'跨论文对照' if total > 1 else '要点速查'}</h2>
<p>按研究问题、旧方法瓶颈、核心机制、实验支持和适用边界对照阅读。不同数据集与评价标准下的数字不宜直接排名。</p>
<div class="scroll"><table><thead><tr><th>论文</th>{''.join(f'<th>{escape(labels[k])}</th>' for k in config['sections'])}</tr></thead><tbody>{''.join(compare)}</tbody></table></div><a href="#top">返回目录 ↑</a></section>
 <footer>{(escape(config['outro']).replace(chr(10), '<br>') + '<br>') if config['outro'] else ''}基于本地精读笔记整理，未独立复现实验。文内原图与公式支持离线阅读，外部来源需联网。<br>本文件包含精读全文，分享前请核对内容和授权范围。</footer></main>
<dialog id="zoom"><button>关闭 ×</button><img alt=""></dialog><script type="application/json" id="notes">{data}</script>
{MARKER}{runtime()}</body></html>'''.encode()


class Archive:
    """Serialize rebuilds separately from the queue; archive only successful editions."""
    def __init__(self, desk):
        self.desk = desk
        self.root = desk.base / 'daily'
        self.index = self.root / 'index.json'
        self.lock = threading.Lock()
        self.stamp = None
        try:
            index = papers.read_json(self.index, {})
            self.entries = {day: row for day, row in index.items()
                            if valid_day(day) and isinstance(row, dict) and isinstance(row.get('slugs'), list)
                            and all(isinstance(s, str) for s in row['slugs'])
                            and all(isinstance(row.get(k), int) for k in ('images', 'omitted'))}
        except (OSError, ValueError, AttributeError):
            # A damaged optional index must not prevent the queue from starting.
            self.entries = {}
        self.warning = ''

    def public(self):
        return [{'day': day, 'count': len(row.get('report_slugs', row['slugs'])), 'images': row['images'], 'omitted': row['omitted']}
                for day, row in sorted(self.entries.items(), reverse=True)]

    def sync(self, force=None):
        with self.lock:
            home = self.desk.home
            catalog = papers.store(home) / 'catalog.json'
            if force is not None:
                check(valid_day(force) and force in self.entries, '未找到这一天的精读总结')
            check(not self.desk.stopping, '工作台正在关闭')
            if not catalog.is_file():
                check(force is None, '论文目录不可用')
                return
            config = self.desk.report_config()
            revision = self.desk.settings.get('report_revision') or report.fingerprint(config)
            stamp = (catalog.stat().st_mtime_ns, revision)
            if not force and stamp == self.stamp:
                return
            vault = Path(papers.config(home)['vault']).expanduser().resolve()
            groups = {}
            known = {s: day for day, record in self.entries.items() for s in record['slugs']}
            failed = False
            for slug, item in papers.catalog(home).items():
                if (not isinstance(item, dict) or not re.fullmatch('[a-f0-9]{16}', slug)
                        or item.get('note') != f'papers/{slug}.md'):
                    continue
                try:
                    day = known.get(slug)
                    if not day:
                        published = item.get('published_at') or local_file(vault / item['note'], 2_000_000).stat().st_mtime
                        day = datetime.fromtimestamp(published, CST).date().isoformat()
                    groups.setdefault(day, {})[slug] = item
                except (ValueError, TypeError, OSError, OverflowError, RuntimeError):
                    failed = True
            if force:
                check(force in groups, '无法读取这一天的笔记，请检查知识库')
            for day, group in sorted(groups.items(), reverse=True):
                if force and day != force:
                    continue
                target = self.root / (day + '.html')
                old = self.entries.get(day, {})
                if (not force and old.get('version') == VERSION and old.get('report_revision') == revision
                        and old.get('slugs') == list(group) and target.is_file()):
                    continue
                try:
                    check(set(old.get('slugs', ())) <= group.keys(), '原有笔记不完整，已保留上次的总结')
                    rows, budget = [], 64_000_000
                    for slug, item in group.items():
                        row, budget = read_note(vault, dict(item, slug=slug), budget, config)
                        rows.append(row)
                    rows = report.select_cards(rows, config)
                    record = dict(slugs=list(group), report_slugs=[r['slug'] for r in rows], version=VERSION,
                                  report_revision=revision,
                                  images=sum(len(r['assets']) for r in rows),
                                  omitted=sum(r['omitted'] for r in rows))
                    store(target, document(day, rows, config))
                    updated = {**self.entries, day: record}
                    write(self.index, updated)
                    self.entries = updated
                except (ValueError, OSError, KeyError, RuntimeError, TypeError, AttributeError):
                    if force:
                        raise ValueError('重新生成失败，请检查笔记和磁盘空间。') from None
                    failed = True
            if not force:
                self.warning = '部分精读总结未更新，请检查知识库路径、笔记与磁盘空间。' if failed else ''
                self.stamp = None if failed else stamp

    def loop(self):
        while not self.desk.stopping:
            try:
                self.sync()
            except Exception:
                self.warning = '精读总结更新失败，请检查知识库与磁盘空间。'
            time.sleep(60 if self.warning else 5)

    def fetch(self, day, preview=False):
        check(valid_day(day) and day in self.entries, '未找到这一天的精读总结')
        path = self.root / (day + '.html')
        check(not path.is_symlink() and path.is_file(), '文件不可用，请重新生成')
        raw = path.read_bytes()
        if not preview:
            return raw
        # The sandboxed preview uses only same-origin static scripts, no inline script permission.
        body, marker, _ = raw.partition(MARKER.encode())
        check(marker, '请重新生成总结')
        scripts = ''.join(f'<script src="/{Path(name).name}"></script>' for name in SCRIPTS)
        return body + (scripts + '</body></html>').encode()
