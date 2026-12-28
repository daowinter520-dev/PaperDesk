"""Presentation rules for reviewed notes. Never use model-generated URLs for the source bar."""
import hashlib
import json
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit, quote

from kernel import paper_sources, paper_figures

REQUEST = re.compile(r'(?m)^!\[([^\]\n]+)\]\(figure:([1-9]\d{0,4}):([1-9]\d{0,3})\)[ \t]*$')
GUIDE = ('插图仅用单独一行 ![图 1：中文图意](figure:2:1)，两个整数依次为 PDF 实际页码和图号。'
         '系统按原图题自动裁图；原文有可核实的架构图或关键结果图时，至少引用一幅并说明图意；没有则注明证据页码，不得虚构图号。不要自行生成图片、整页截图或嵌入 HTML。'
         '多论文问答只引用来源与页码，不嵌图。')


def public_url(value):
    value = (value or '').strip()
    try:
        u = urlsplit(value)
        if (u.scheme not in ('http','https') or not u.hostname or u.username is not None or
                re.search(r'[\s<>"\\\x00-\x1f]',value) or
                re.search(r'(?i)(?:^|&)(?:.*token|.*signature|.*credential|auth|key|api_key|sig|password)=',u.query)):
            return ''
        return u._replace(fragment='').geturl().replace('(', '%28').replace(')', '%29')
    except ValueError:
        return ''


def identify_stamp(paper, page):
    # A versioned arXiv margin stamp is stronger evidence than a citation in the body.
    if not paper.get('arxiv') and not paper.get('url'):
        ids = set(re.findall(r'(?im)^\s*arxiv:\s*(\d{4}\.\d{4,5}v\d+)\s+\[[^\]\n]+\]\s+\d{1,2}\s+[A-Za-z]{3}\s+\d{4}\b', page))
        if len(ids) == 1:
            paper['source_arxiv'] = ids.pop()


def links(paper):
    result = {}
    arxiv = paper_sources.arxiv_id(paper.get('arxiv') or paper.get('source_arxiv') or paper.get('url') or '')
    if arxiv:
        version = paper.get('version') or arxiv[1]
        ref = arxiv[0] + (version if re.fullmatch('v[0-9]+',version) else '')
        result.update({'论文原文':'https://arxiv.org/abs/'+ref,'PDF 全文':'https://arxiv.org/pdf/'+ref})
    else:
        url, pdf = (public_url(paper.get(key)) for key in ('url','pdf_url'))
        if url and url != pdf and not urlsplit(url).path.lower().endswith('.pdf'):
            result['论文原文'] = url
        if pdf or (url and not result):
            result['PDF 全文'] = pdf or url
    doi = paper_sources.doi_id(paper.get('doi') or '')
    if re.fullmatch(r'10\.\d{4,9}/[^\s]+', doi):
        doi_url = 'https://doi.org/'+quote(doi,safe='/._-;:')
        if doi_url not in result.values():
            result['DOI'] = doi_url
    return result


def original(paper):
    return 'originals/'+paper['slug']+'.pdf'


def source_bar(text, refs):
    if not refs or '**原文入口**' in text:
        return text
    line = '**原文入口**　' + '　·　'.join(f'[{name}]({url})' for name,url in refs.items())
    heading = re.search(r'(?m)^# [^\n]+',text)
    pos = heading.end() if heading else 0
    return text[:pos] + ('\n\n' if pos else '') + line+'\n\n'+text[pos:].lstrip('\n')


def decorate(text, paper, source):
    if paper['mode'] == 'ask':
        return text
    refs = links(paper)
    if 'PDF 全文' not in refs and source.is_file():
        dest = Path(paper['vault']) / original(paper)
        dest.parent.mkdir(exist_ok=True,parents=True)
        if not dest.exists():
            with dest.open('xb') as f, source.open('rb') as src:
                shutil.copyfileobj(src,f)
        if dest.is_symlink() or hashlib.sha256(dest.read_bytes()).digest()!=hashlib.sha256(source.read_bytes()).digest():
            raise ValueError('本地原文文件冲突，已保留原件')
        refs['本地 PDF'] = '../'+original(paper)
    text = source_bar(text, refs)
    # Retain the headings so the table of contents and digest extraction stay stable.
    def highlight(m):
        kind = 'abstract' if '一句话' in m[1] else 'tip'
        return m[1]+'\n\n> [!'+kind+'] '+('核心观点' if kind=='abstract' else '阅读者分析')+'\n> '+m[2]
    return re.sub(r'(?m)^(## (?:一句话理解|研究启发)[^\n]*)\n\n([^\n>#|!*`$\-\d][^\n]+)$(?=\n\n|\Z)',highlight,text)


CROP = re.compile(r'assets/fig([1-9]\d{0,3})-p([1-9]\d{0,4})-[0-9a-f]{12}\.png')
EMBED = re.compile(r'!\[([^\]\n]*)\]\((' + CROP.pattern + r')\)')


def _reference(a, desc, page, number):
    key = page + ':' + number
    a.setdefault('figure_fallbacks', {})[key] = True
    pdf = links(a['paper']).get('PDF 全文')
    label = f'{desc}（原文第 {page} 页） · 图 {number}'
    if not pdf and re.fullmatch('[0-9a-f]{16}', a['paper'].get('slug', '')):
        # Keep the figure reference visible even when an offline export removes local links.
        return f"{label} · [本地 PDF](../{original(a['paper'])}#page={page})"
    return f'[{label}]({pdf}#page={page})' if pdf else label


def _archive_unused(k, a, root, text):
    # Only move our own hash-verified artifacts, never user files or arbitrary paths.
    import tempfile
    for name, digest in a.get('figure_hashes', {}).items():
        if not CROP.fullmatch(name) or name in text:
            continue
        src = root/name
        if (not src.is_file() or src.is_symlink() or src.stat().st_size > 16000000 or
                hashlib.sha256(src.read_bytes()).hexdigest() != digest):
            continue
        folder = k.kernel_dir/'papers'/'retired-figures'/a['id']
        folder.mkdir(parents=True, exist_ok=True)
        src.rename(Path(tempfile.mkdtemp(dir=folder))/src.name)


def materialize(k, a, root, time_left):
    """Crop verified local assets or replace uncertain ones with a PDF page link."""
    from kernel import launcher, papers
    path = root/'note.md'
    if (a['paper']['mode']=='ask' or a['paper'].get('figure_policy') != 'crop' or not path.is_file()
            or root.is_symlink() or any(p.is_symlink() for p in root.rglob('*'))):
        return
    text = path.read_text(encoding='utf-8')
    rejected = a.get('figure_fallbacks', {})
    keys = [key for key in dict.fromkeys(f'{m[2]}:{m[3]}' for m in REQUEST.finditer(text)) if key not in rejected][:8]
    results = {}
    if keys:
        inst = k._new_instance(a, launcher.ROLES[0])
        code = Path(paper_figures.__file__).read_text(encoding='utf-8')
        kind, output, status = k._run_process(a,inst,['python3','-I','-B','-c',code,json.dumps(keys)],
                                             None,90,time_left,label='paper-figures')
        if kind in ('stopped', 'time_limit'):
            return
        if kind == 'finished' and not status:
            try:
                parsed = json.loads(output)
                if isinstance(parsed, dict):
                    results = parsed
            except (ValueError, RecursionError):
                pass

    def existing(m):
        desc, name, n, page = m.groups()
        if page+':'+n not in rejected or name not in a.get('figure_hashes', {}):
            return m[0]
        return _reference(a, desc.removesuffix(f'（原文第 {page} 页）'), page, n)

    def render(m):
        desc,page,n = m.groups()
        item = results.get(page+':'+n)
        if not item:
            return _reference(a, desc, page, n)
        name,digest = item
        if not re.fullmatch(fr'fig{n}-p{page}-[0-9a-f]{{12}}\.png',name):
            raise ValueError('裁图名称无效')
        a.setdefault('figure_hashes',{})['assets/'+name]=digest
        return f'![{desc}（原文第 {page} 页）](assets/{name})'

    updated = REQUEST.sub(render, EMBED.sub(existing, text))
    if updated != text:
        # Save provenance first: a crash between writes must not orphan a valid crop.
        k._save(a)
        papers.write_text(path,updated)
    _archive_unused(k, a, root, updated)


def review_grade(result):
    """One fail-closed interpretation for dispatch, publication, reports and the desk."""
    if not isinstance(result, dict):
        return {'grade': 'blocker', 'detail': '审查结果格式无效，需重新核验。'}
    severity = result.get('severity', 'clear')
    blocks = result.get('blocking_issues', [])
    advice = result.get('suggestions', [])
    figures = result.get('bad_figures', [])
    report = result.get('report')
    valid = all(isinstance(items, list) and all(isinstance(s, str) and s.strip() for s in items)
                for items in (blocks, advice, figures))
    # Legacy reviewers only emitted verdict + report. Never upgrade an explicit fail,
    # even if the reviewer mislabels it as cosmetic or includes no blocking details.
    if (not valid or result.get('verdict') != 'pass' or severity not in ('clear', 'minor')
            or blocks or figures or result.get('figures_only', False) is not False):
        reason = '；'.join(blocks) if valid and blocks else report
        if not isinstance(reason, str) or not reason.strip():
            reason = '插图需重新核验。' if figures else '未取得有效的独立审查通过结论。'
        return {'grade': 'blocker', 'detail': reason.strip()[:400]}
    if severity == 'minor' or advice:
        note = '；'.join(advice) or (report if isinstance(report, str) else '')
        return {'grade': 'minor', 'detail': note.strip()[:400]}
    return {'grade': 'clear', 'detail': ''}


def flagged(a, result):
    """Trust neither reviewer paths nor coordinates. Only previously generated IDs."""
    issues = result.get('bad_figures')
    if not isinstance(issues, list):
        return set()
    known = {m[2]+':'+m[1] for name in a.get('figure_hashes', {}) if (m := CROP.fullmatch(name))}
    return {x for x in issues if isinstance(x,str) and x in known}


def check_images(a,root,text):
    if re.search(r'(?i)<\s*img\b|!\[\[|!\[[^\]\n]*\](?!\(assets/)', text):
        return '图片只允许通过系统裁图。'+GUIDE
    for name in re.findall(r'!\[[^\]\n]*\]\(([^)]+)\)',text):
        if not re.fullmatch(r'assets/fig\d+-p\d+-[0-9a-f]{12}\.png',name):
            return '图片不能是整页截图或外部附件。'+GUIDE
        path=root/name
        if not path.is_file() or path.stat().st_size>16000000 or hashlib.sha256(path.read_bytes()).hexdigest()!=a.get('figure_hashes',{}).get(name):
            return '图片未通过原图校验。'+GUIDE
    return ''
