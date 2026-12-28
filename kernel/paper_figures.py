"""Crop only the graphic above a matching caption. Run via the paper sandbox, not the HTTP server."""
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET


def poppler(tool, args):
    return subprocess.check_output([tool, *args], timeout=15, stderr=subprocess.DEVNULL)


def rect(node):
    return tuple(float(node.get(k)) for k in ('xMin', 'yMin', 'xMax', 'yMax'))


def locate(page, number):
    w, h = (int(float(page.get(k))) for k in ('width', 'height'))
    if not 80 <= w <= 1800 or not 100 <= h <= 2400:
        raise ValueError('页面尺寸异常')
    blocks = [(rect(b), ' '.join(t.text or '' for t in b.findall('.//{*}word')))
              for b in page.findall('.//{*}block')]
    captions = [box for box, text in blocks if re.match(r'^(?:fig(?:ure)?\.?|图)\s*'+re.escape(number)+r'(?:[.:：\s]|$)',text,re.I)]
    if len(captions) != 1:
        raise ValueError('未找到唯一的图题')
    x, y, right, _ = captions[0]
    # Respect single-column captions in a two-column layout; never grab the adjacent column.
    # A short caption alone does not imply a column break. Require evidence of
    # a separate right column before clipping either side of a centered figure.
    two_columns = any(.49*w <= box[0] <= .62*w and box[2] > .77*w and
                      (len(text) > 80 or abs(box[1]-y)<15) and box != captions[0]
                      for box,text in blocks)
    left = int(w * .5) if x >= .49*w else 0
    end = int(w * .5) if two_columns and right <= .51*w and x < .24*w else w
    top, bottom = int(h * .035), int(y) - 1
    for (x0, y0, x1, y1), text in blocks:
        # Margin stamps run vertically across a figure and its caption.
        if x1 < .105*w and y1-y0 > 3*(x1-x0) and re.search(r'arxiv|\d{4}\.\d{4}',text,re.I):
            left = max(left, math.ceil(x1)+2)
        if x1 <= left or x0 >= end or y1 > y:
            continue
        # Page numbers, running heads and project links are not part of the graphic.
        if ((y1 < .105*h and y1-y0 < 19 and (text.strip().isdigit() or len(text)>18))
                or re.match(r'^(?:project|code|https?://|github\.com)\b', text.strip(), re.I)):
            top = max(top, math.ceil(y1)+2)
        if (len(text) > 65 and x1-x0 > (end-left)*.46 or
                re.match(r'^(?:table|fig(?:ure)?\.?|图|表)\s*\d', text, re.I)):
            top = max(top, math.ceil(y1)+1)
    if not (0 <= left < end <= w and 0 <= top < bottom <= h):
        raise ValueError('无法分离图片和正文')
    return w,h,left,top,end,bottom


def crop(pdf, page, number):
    single = ['-f', str(page), '-l', str(page)]
    xml = poppler('pdftotext', [*single, '-bbox-layout', pdf, '-'])
    doc = ET.fromstring(xml).find('.//{*}page')
    if doc is None:
        raise ValueError('页码无效')
    w,h,x,y,r,b = locate(doc, number)
    def render(scale, mode):
        return poppler('pdftoppm', [*single, '-singlefile', '-r', str(72*scale), mode,
                       '-x', str(x*scale), '-y', str(y*scale), '-W', str((r-x)*scale), '-H', str((b-y)*scale), pdf])
    # Scan a small grayscale clip for ink. High-resolution output is rendered directly from the PDF.
    pgm = render(1, '-gray')
    header = re.match(rb'P5\s+(\d+)\s+(\d+)\s+255\s', pgm)
    if not header or (int(header[1]),int(header[2])) != (r-x,b-y):
        raise ValueError('无法核对图像坐标')
    data = pgm[header.end():]
    # A row projection bounds memory even for dense photos. Separate preceding
    # headings and body fragments across large blank gutters.
    if len(data) != (r-x)*(b-y):
        raise ValueError('图像尺寸不符')
    rows = []
    white = bytes(range(235,256))
    for i in range(b-y):
        raw = data[i*(r-x):(i+1)*(r-x)]
        line = raw.strip(white)
        if line:
            start = len(raw) - len(raw.lstrip(white))
            rows.append((i,start,start+len(line)))
    if len(rows)<12 or b-y-rows[-1][0]>44:
        raise ValueError('图像为空或距图题过远')
    # Remove isolated header/rule strips, but never split two substantial panels
    # across a gutter and silently keep only a legend.
    for i in range(len(rows)-1,0,-1):
        gap = rows[i][0] - rows[i-1][0]
        above = rows[i-1][0] - rows[0][0]
        below = rows[-1][0] - rows[i][0]
        if gap > 28 and below > 24:
            if above > 23:
                raise ValueError('多面板边界不确定')
            rows = rows[i:]
            break
    # The gutter above may have removed a running head but left its thin rule.
    # Check actual ink density so two small labels are not mistaken for a line.
    for i in range(1, min(4, len(rows))):
        if rows[i-1][0] - rows[0][0] > 2:
            break
        if rows[i][0] - rows[i-1][0] > 9 and rows[-1][0] - rows[i][0] >= 38:
            start = rows[0][0] * (r-x)
            if len(data[start:start+r-x].translate(None, white)) > (r-x)*.55:
                rows = rows[i:]
            break
    if len(rows) < 12 or rows[0][0] == 0 or any(start == 0 or end == r-x for _,start,end in rows):
        raise ValueError('图形可能被截断')
    # Do not expand below the caption boundary. Reject page-size, tiny and ambiguous regions.
    r,b = min(r,x+max(row[2] for row in rows)+4),min(b,y+rows[-1][0]+5)
    x,y = max(x,x+min(row[1] for row in rows)-4),max(y,y+rows[0][0]-4)
    if (b-y < 60 and (r-x) > 3.6*(b-y)):
        raise ValueError('疑似只裁到图例')
    if r-x<45 or b-y<22 or b-y>h*.64 or (r-x)*(b-y)>w*h*.48 or (r-x)*(b-y)>1500000:
        raise ValueError('裁图范围异常，拒绝整页截图')
    png = render(3, '-png')
    if not png.startswith(b'\x89PNG\r\n\x1a\n') or len(png)>16000000:
        raise ValueError('图像不可用')
    return png


def save(folder, page, number, png):
    digest = hashlib.sha256(png).hexdigest()
    name = f'fig{number}-p{page}-{digest[:12]}.png'
    folder.mkdir(exist_ok=True)
    path = folder / name
    if not path.exists():
        with path.open('xb') as f:
            f.write(png)
    if path.read_bytes() != png:
        raise ValueError('图片文件冲突')
    return name, digest


if __name__ == '__main__':
    results = {}
    for key in json.loads(sys.argv[1]):
        page, number = key.split(':')
        try:
            png = crop('../source/paper.pdf', int(page), number)
            results[key] = save(Path('assets'),page,number,png)
        except (ValueError, OSError, ET.ParseError, subprocess.SubprocessError):
            results[key] = None
    print(json.dumps(results))
