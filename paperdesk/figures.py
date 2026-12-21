"""Cropped, reviewed figures. Neither mutable vault files nor remote URLs are inputs."""
import base64
import hashlib
import html
from pathlib import Path
import re
import subprocess
import tempfile

from kernel.paper_reading import EMBED

PNG = b'\x89PNG\r\n\x1a\n'
LIMIT = 950_000
SLOT = re.compile(r'src="paperdesk:([a-f0-9]{64})"')


def compact(raw):
    if not raw.startswith(PNG) or len(raw) > 16_000_000:
        raise ValueError('原图格式或大小异常')
    if len(raw) <= LIMIT:
        return raw
    # Large crops only: resize the entire image, without changing its aspect ratio.
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / 'crop.png'
        source.write_bytes(raw)
        for edge in (1440, 1080, 800, 600, 448):
            target = Path(tmp) / f'{edge}.png'
            try:
                subprocess.run(['gdk-pixbuf-thumbnailer', '-s', str(edge), str(source), str(target)],
                               capture_output=True, timeout=20, check=True)
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError('缩放原图失败，请检查封面渲染工具后续做') from exc
            image = target.read_bytes()
            if image.startswith(PNG) and len(image) <= LIMIT:
                # Exclude thumbnail metadata such as the path to the local source file.
                data = bytearray(PNG)
                i = len(PNG)
                while i < len(image):
                    end = i + 12 + int.from_bytes(image[i:i+4], 'big')
                    if image[i+4:i+8] not in (b'tEXt', b'iTXt', b'zTXt', b'eXIf'):
                        data.extend(image[i:end])
                    i = end
                return bytes(data)
    raise ValueError('原图超出简报图片限制')


def select(home, attempt, root, text):
    from .desk import store
    from .report import clean
    candidates = list(EMBED.finditer(text))
    if not candidates:
        return None
    def rank(match):
        return bool(re.search('框架|架构|概览|流程|对比|结果|消融|性能|实验|overview|architecture', match[1], re.I))
    desc, name, number, page = max(candidates, key=rank).groups()
    path = root / name
    if path.resolve() != path or not path.is_file() or path.stat().st_size > 16_000_000:
        raise ValueError('原图路径或大小异常')
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != attempt.get('figure_hashes', {}).get(name) or not name.endswith(digest[:12] + '.png'):
        raise ValueError('原图与审查记录不一致')
    image = compact(raw)
    key = hashlib.sha256(image).hexdigest()
    cache = home / 'kernel/paperdesk/figures' / (key + '.png')
    if not cache.exists():
        store(cache, image)
    elif read(cache.parent.parent, key) != image:
        raise ValueError('简报原图缓存异常')
    caption = re.sub(r'^(?:图|Fig(?:ure)?\.?)\s*\d+\s*[.、:：-]?\s*', '', clean(desc).removesuffix(f'（原文第 {page} 页）'), flags=re.I)
    return dict(key=key, page=page, number=number, caption=caption[:120])


def read(base, key):
    if not re.fullmatch('[a-f0-9]{64}', key):
        raise ValueError('简报原图编号无效')
    path = base / 'figures' / (key + '.png')
    if path.resolve() != path or not path.is_file() or path.stat().st_size > LIMIT:
        raise ValueError('简报原图不可用')
    image = path.read_bytes()
    if not image.startswith(PNG) or hashlib.sha256(image).hexdigest() != key:
        raise ValueError('简报原图校验失败')
    return image


def cdn(url):
    if not isinstance(url, str) or not re.fullmatch(r'https?://mmbiz\.(?:qpic|qlogo)\.cn/[a-zA-Z0-9_./?%&=~+-]{1,768}', url):
        raise ValueError('微信未返回可信的正文图片地址')
    return 'https://' + url.split('://', 1)[1]


def render(row, base=None):
    # Only src differs between the portable local issue and the article sent to WeChat.
    def replace(m):
        key = m[1]
        if base is not None:
            value = 'data:image/png;base64,' + base64.b64encode(read(base, key)).decode()
        else:
            value = cdn(row.get('image_urls', {}).get(key))
        return 'src="' + html.escape(value) + '"'
    return SLOT.sub(replace, row['html'])
