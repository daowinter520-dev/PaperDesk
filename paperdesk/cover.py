"""Offline artwork for reviewed cards and fitted daily editions."""
import hashlib
import html
import math
import os
import re
import subprocess
import tempfile
from pathlib import Path

WIDTH, HEIGHT = 1410, 600
ERROR = '封面生成失败，请检查磁盘空间和图形依赖（见指南第 04 节）。'


def _weight(c):
    if ord(c) > 127 or c in 'WMmw@%#&':
        return 1.02
    if c in 'iIljtf .,:;!|':
        return .44
    return .84 if c.isupper() else .71


def _wrap(title, capacity):
    rows, line, width = [], '', 0
    for token in re.findall(r'[A-Za-z0-9]+|.', title):
        if width + sum(map(_weight, token)) > capacity and line:
            rows.append(line.rstrip())
            line, width = '', 0
        for c in token:
            if width + _weight(c) > capacity:
                rows.append(line.rstrip())
                line, width = '', 0
            if line or c != ' ':
                line += c
                width += _weight(c)
    if line:
        rows.append(line.rstrip())
    return rows


def _layout(title, daily):
    limit = 2 if daily else 3
    for size in ((40, 36, 33, 30) if daily else (74, 66, 58, 50, 44)):
        width = 660 / size
        rows = _wrap(title, width)
        if len(rows) <= limit and (len(rows) <= 1 or sum(map(_weight, rows[-1])) >= width * .3):
            return size, rows
    if len(rows) > limit:
        rows = rows[:limit]
        while rows[-1] and sum(map(_weight, rows[-1])) + 1.1 > width:
            rows[-1] = re.sub(r' *[A-Za-z0-9]+$|.$', '', rows[-1]) if ' ' in rows[-1] else rows[-1][:-1]
        rows[-1] = rows[-1].rstrip(' ,:;，。；：-') + '…'
    return size, rows


def _art(cards, day, zh):
    seed = hashlib.sha256((day + '\n' + '\n'.join(c['title'] for c in cards)).encode()).digest()
    sky, light, ink = [('#073C38', '#58E9B2', '#03967C'), ('#0A3046', '#60EBDD', '#118AAA'),
                       ('#1C3153', '#91D4FF', '#497DDA')][seed[0] % 3]
    gold, white = '#FFCA49', '#FFFDF0'
    svg = [f'''<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" font-family="DejaVu Sans,Microsoft YaHei,Noto Sans CJK SC,sans-serif" font-weight="bold">
    <defs><linearGradient id="sun" x2="0" y2="1"><stop stop-color="#FFE78A"/><stop offset="1" stop-color="#FFAA24"/></linearGradient>
    <linearGradient id="fold" x2="0.8" y2="1"><stop stop-color="{white}"/><stop offset="1" stop-color="{light}"/></linearGradient></defs>
    <rect width="{WIDTH}" height="{HEIGHT}" fill="{sky}"/>
    <g transform="translate(70 52) scale(.14)"><circle fill="{gold}" cx="182" cy="150" r="55"/>
    <path fill="{white}" d="M78 205C149 210 205 235 247 282V404C198 362 145 339 78 334Z"/>
    <path fill="#58E9B2" d="M265 394V272C265 205 317 143 376 117V247Q300 292 265 394Z"/>
    <path fill="#1ABE98" d="M434 205Q414 206 394 211V258Q319 305 291 384Q353 340 434 334Z"/></g>
    <text x="144" y="103" font-size="36" fill="{white}">PaperDesk</text>''']
    add = svg.append
    # A rising sun, a folded page taking flight, and a family of wavefronts.
    x, y = 1025 + seed[1] % 90, 235 + seed[2] % 38
    add(f'<circle cx="{x}" cy="{y}" r="145" fill="url(#sun)"/>')
    for r in (165, 216):
        add(f'<circle cx="{x}" cy="{y}" r="{r}" stroke="{light}" stroke-opacity=".34" stroke-width="1.5" fill="none"/>')
    for i in range(16):
        a = i * math.pi / 8
        r = 4 if i % 4 == 0 else 2
        add(f'<circle cx="{x+216*math.cos(a):.1f}" cy="{y+216*math.sin(a):.1f}" r="{r}" fill="{light}"/>')
    for i in range(47):
        t = i/46
        a = 472 + 300*t
        b = 308 + seed[3]%86 + 350*t
        c = 145 + seed[4]%124 + 235*t
        add(f'<path d="M565 {a+165} C830 {a+40} 805 {b-135*t} 1050 {b} S1270 {c-40} 1440 {c} V820H565Z" fill="{sky}" stroke="{light}" stroke-width="2" stroke-opacity="{.36+.62*t:.2f}"/>')
    add(f'''<path d="M770 475 Q897 498 1025 310" stroke-width="3" stroke="{white}" stroke-dasharray="7 9" fill="none"/>
    <g transform="rotate({seed[5]%13-6} 1080 240)">
      <path fill="{ink}" d="M995 273L1020 359L1299 99Z"/>
      <path fill="{light}" d="M1020 359L1042 302L1299 99Z"/>
      <path fill="{white}" d="M852 222L1299 99L995 273Z"/>
      <path fill="url(#fold)" d="M1042 302L1299 99L1174 387Z"/>
    </g>''')
    for i, (sx, sy, r) in enumerate(((836,128,14),(1288,316,10),(773,361,7),(1193,65,6))):
        add(f'<path fill="{gold if i%2==0 else white}" transform="translate({sx} {sy}) scale({r/10})" d="M0 -14Q1 -1 12 0Q1 1 0 14Q-1 1 -12 0Q-1 -1 0 -14Z"/>')
    def text(value, baseline, size, color):
        add(f'<text x="80" y="{baseline}" fill="{color}" font-size="{size}">{html.escape(value)}</text>')
    title = ' '.join(cards[0]['title'][:220].split())
    title = re.sub(r'[^ -~\u3000-\u303f\u4e00-\u9fff\uff01-\uff5eα-ωΑ-Ω–—·“”‘’…]' if zh else r'[^ -~]', '', title).strip()
    size, lines = _layout(title if any(c.isalnum() for c in title) else 'Research Notes', bool(day))
    if day:
        text('论文日报' if zh else 'Research Daily', 275, 112 if zh else 74, white)
        for i, line in enumerate(lines):
            text(line, 352+i*51, size, light)
        footer = day.replace('-', ' / ') + (f'     ·     {len(cards):02} 篇精选' if zh else f'     /     {len(cards):02} READS')
    else:
        for i, line in enumerate(lines):
            text(line, 310+(i-(len(lines)-1)/2)*size*1.25+size*.28, size, white)
        footer = '论文精读     /     RESEARCH NOTES' if zh else 'RESEARCH NOTES'
    add(f'<rect x="81" y="470" width="58" height="5" rx="2" fill="{gold}"/>')
    text(footer, 535, 29, white)
    return ''.join(svg) + '</svg>'


def _render_art(builder):
    """Run an SVG builder through the local renderer in a private scratch directory."""
    try:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            env = os.environ.copy()
            zh = Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc').is_file()
            if not zh and Path('/mnt/c/Windows/Fonts/msyhbd.ttc').is_file():
                conf = path / 'fonts.conf'
                conf.write_text('<fontconfig><include>/etc/fonts/fonts.conf</include><dir>/mnt/c/Windows/Fonts</dir></fontconfig>')
                env['FONTCONFIG_FILE'] = str(conf)
                zh = True
            src, dst = path / 'page.svg', path / 'page.png'
            src.write_text(builder(zh), encoding='utf-8')
            subprocess.run(['gdk-pixbuf-thumbnailer', '-s', str(WIDTH), str(src), str(dst)],
                           env=env, capture_output=True, check=True, timeout=20)
            raw = dst.read_bytes()
            if (raw[:8] == b'\x89PNG\r\n\x1a\n' and len(raw) <= 2*1024*1024 and
                    raw[16:24] == WIDTH.to_bytes(4, 'big') + HEIGHT.to_bytes(4, 'big')):
                return raw
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(ERROR) from exc
    raise ValueError(ERROR)


def render(cards, day=''):
    """Convert trusted drawing commands and escaped title text in a private scratch directory."""
    return _render_art(lambda zh: _art(cards, day, zh))


def _art_morning(day, titles, zh):
    titles = [str(x).strip() for x in titles if str(x).strip()]
    seed = hashlib.sha256((day + '\n' + '\n'.join(titles)).encode()).digest()
    sky, light, ink = [('#102C55', '#62D9FF', '#1F5EFF'), ('#123A55', '#60EBDD', '#12B8A6'),
                       ('#17325F', '#9AC8FF', '#497DDA')][seed[0] % 3]
    gold, white = '#FFB35C', '#FFFDF0'
    svg = [f'''<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" font-family="DejaVu Sans,Microsoft YaHei,Noto Sans CJK SC,sans-serif" font-weight="bold">
    <defs><linearGradient id="sun" x2="0" y2="1"><stop stop-color="#FFE3A3"/><stop offset="1" stop-color="#FF8A3D"/></linearGradient>
    <linearGradient id="fold" x2="0.8" y2="1"><stop stop-color="{white}"/><stop offset="1" stop-color="{light}"/></linearGradient></defs>
    <rect width="{WIDTH}" height="{HEIGHT}" fill="{sky}"/>
    <g transform="translate(70 52) scale(.14)"><circle fill="{gold}" cx="182" cy="150" r="55"/>
    <path fill="{white}" d="M78 205C149 210 205 235 247 282V404C198 362 145 339 78 334Z"/>
    <path fill="#58E9B2" d="M265 394V272C265 205 317 143 376 117V247Q300 292 265 394Z"/>
    <path fill="#1ABE98" d="M434 205Q414 206 394 211V258Q319 305 291 384Q353 340 434 334Z"/></g>
    <text x="144" y="103" font-size="36" fill="{white}">PaperDesk</text>''']
    add = svg.append
    x, y = 1020 + seed[1] % 95, 235 + seed[2] % 42
    add(f'<circle cx="{x}" cy="{y}" r="145" fill="url(#sun)"/>')
    for r in (165, 216):
        add(f'<circle cx="{x}" cy="{y}" r="{r}" stroke="{light}" stroke-opacity=".34" stroke-width="1.5" fill="none"/>')
    for i in range(16):
        a = i * math.pi / 8
        r = 4 if i % 4 == 0 else 2
        add(f'<circle cx="{x+216*math.cos(a):.1f}" cy="{y+216*math.sin(a):.1f}" r="{r}" fill="{light}"/>')
    for i in range(47):
        t = i/46
        a = 472 + 300*t
        b = 308 + seed[3]%86 + 350*t
        c = 145 + seed[4]%124 + 235*t
        add(f'<path d="M565 {a+165} C830 {a+40} 805 {b-135*t} 1050 {b} S1270 {c-40} 1440 {c} V820H565Z" fill="{sky}" stroke="{light}" stroke-width="2" stroke-opacity="{.36+.62*t:.2f}"/>')
    add(f'''<path d="M770 475 Q897 498 1025 310" stroke-width="3" stroke="{white}" stroke-dasharray="7 9" fill="none"/>
    <g transform="rotate({seed[5]%13-6} 1080 240)">
      <path fill="{ink}" d="M995 273L1020 359L1299 99Z"/>
      <path fill="{light}" d="M1020 359L1042 302L1299 99Z"/>
      <path fill="{white}" d="M852 222L1299 99L995 273Z"/>
      <path fill="url(#fold)" d="M1042 302L1299 99L1174 387Z"/>
    </g>''')
    for i, (sx, sy, r) in enumerate(((836,128,14),(1288,316,10),(773,361,7),(1193,65,6))):
        add(f'<path fill="{gold if i%2==0 else white}" transform="translate({sx} {sy}) scale({r/10})" d="M0 -14Q1 -1 12 0Q1 1 0 14Q-1 1 -12 0Q-1 -1 0 -14Z"/>')
    def text(value, baseline, size, color):
        add(f'<text x="80" y="{baseline}" fill="{color}" font-size="{size}">{html.escape(value)}</text>')
    title = ' '.join((titles[0] if titles else 'AI Morning Brief')[:220].split())
    title = re.sub(r'[^ -~\u3000-\u303f\u4e00-\u9fff\uff01-\uff5eα-ωΑ-Ω–—·“”‘’…]' if zh else r'[^ -~]', '', title).strip()
    size, lines = _layout(title if any(c.isalnum() for c in title) else ('AI 综合早报' if zh else 'AI Morning Brief'), True)
    text('AI 综合早报' if zh else 'AI MORNING BRIEF', 252, 102 if zh else 62, white)
    for i, line in enumerate(lines):
        text(line, 352+i*51, size, light)
    footer = day.replace('-', ' / ') + (f'     ·     {len(titles):02} 条精选' if zh else f'     /     {len(titles):02} HIGHLIGHTS')
    add(f'<rect x="81" y="470" width="58" height="5" rx="2" fill="{gold}"/>')
    text(footer, 535, 29, white)
    return ''.join(svg) + '</svg>'


def render_morning(day, titles):
    """Render a 1410x600 cover for the AI morning brief."""
    if isinstance(titles, str):
        titles = [titles]
    if not isinstance(titles, (list, tuple)):
        titles = []
    return _render_art(lambda zh: _art_morning(day, list(titles), zh))
