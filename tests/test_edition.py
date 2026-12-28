import base64
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from kernel import papers
from paperdesk import desk, edition
from paperdesk.__main__ import view
from tests import test_paperdesk as fixtures


class EditionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / 'vault'
        desk.write(self.home / 'kernel/config.json', {'paper': {'vault': str(self.root)}})
        self.d = desk.Desk(self.home)
        self.archive = self.d.editions
        self.catalog = papers.store(self.home) / 'catalog.json'

    def add(self, slug, when, text='中文精读'):
        entry = dict(slug=slug, title='标题 '+slug, note='papers/'+slug+'.md', published_at=when,
                     arxiv='2005.11401', version='v4', source_dir='/private/never-export')
        p = self.root / entry['note']
        desk.store(p, text.encode())
        desk.write(self.catalog, {**papers.catalog(self.home), slug: entry})
        return p

    def test_cutoff_midnight_and_idempotence(self):
        t = datetime(2026, 12, 17, 16, tzinfo=timezone.utc).timestamp()
        a, b, c = 'a'*16, 'b'*16, 'c'*16
        self.add(a, t-3600)
        self.archive.sync()
        self.d.state['issues']['existing'] = dict(slugs=[a], state='local')
        self.d.state['cards'] = {a: dict(mode='local'), b: dict(mode='draft')}
        self.add(b, t-1)
        self.add(c, t)
        self.archive.sync()
        self.assertEqual([(r['day'],r['count']) for r in self.archive.public()], [('2026-12-18',1),('2026-12-17',2)])
        self.assertEqual(len(self.d.pending('draft')), 1)
        self.assertEqual(list(self.d.state['issues']), ['existing'])
        with patch.object(edition,'document',side_effect=AssertionError):
            self.archive.sync()
            edition.Archive(self.d).sync()
        self.assertIn('跨论文对照', self.archive.fetch('2026-12-17').decode())
        self.assertNotIn('标题 '+c, self.archive.fetch('2026-12-17').decode())

    def test_legacy_rebuild_failure_preserves_previous_copy(self):
        p = self.add('a'*16,None,'旧版本')
        os.utime(p,(1704067200,1704067200))
        self.archive.sync()
        day = '2024-01-01'
        p.write_text('新版本')
        self.archive.sync(force=day)
        raw = self.archive.fetch(day)
        self.assertIn('新版本',raw.decode())
        p.rename(p.with_suffix('.bak'))
        with self.assertRaises(ValueError):
            self.archive.sync(force=day)
        self.assertEqual(raw,self.archive.fetch(day))
        for value in ('../state', '2024-01-02', '', None, 12):
            with self.assertRaises(ValueError):
                self.archive.fetch(value)

    def test_crops_escaping_and_private_metadata(self):
        slug = 'c'*16
        img = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aA8sAAAAASUVORK5CYII=')
        filename = 'fig1-p2-'+hashlib.sha256(img).hexdigest()[:12]+'.png'
        assets = self.root/'assets'/slug
        desk.store(assets/filename,img)
        other = 'fig2-p2-000000000000.png'
        (assets/other).symlink_to(self.home/'kernel/config.json')
        self.add(slug,1704067200,f'''---
zotero_key: HIDDEN-VALUE
---
# </script><script>bad()</script>
## 一句话理解

这篇论文使用了一个简洁的数学公式 $x_i$。

![图1](../assets/{slug}/{filename})
![图2](../assets/{slug}/{other})
![图3](../assets/{slug}/page.png)
![外链](https://example.org/a.png)
''')
        self.archive.sync()
        self.assertEqual(self.archive.public()[0]['images'],1)
        self.assertEqual(self.archive.public()[0]['omitted'],2)
        raw = self.archive.fetch('2024-01-01').decode()
        for bad in ('HIDDEN-VALUE','<script>bad()', '/private/never-export', '<script src=', 'src="https://example.org'):
            self.assertNotIn(bad, raw)
        for val in ('data:image/png;base64,','https://arxiv.org/pdf/2005.11401v4','<details>', 'x_i'):
            self.assertIn(val,raw)
        self.assertIn('<script src="/edition.js">',self.archive.fetch('2024-01-01',True).decode())

    def test_corrupt_index_and_unrelated_entries_do_not_block_recovery(self):
        desk.write(self.archive.index, {'2024-01-01': {'slugs': None}})
        desk.write(self.catalog, {'c'*16: {'note': 'topics/question.md'}})
        self.add('d'*16, 1704067200, '## 研究问题与动机\n\n怎样在相同的时间内检索更多候选段落？第二句。')
        archive = edition.Archive(self.d)
        self.assertEqual(archive.public(), [])
        archive.sync()
        self.assertEqual(archive.public()[0]['count'], 1)
        page = archive.fetch('2024-01-01').decode()
        self.assertIn('<small>怎样在相同的时间内检索更多候选段落？</small>', page)
        self.assertNotIn('topics/question', page)

    def test_real_queue_duplicate_and_archive(self):
        sample=fixtures.DeskTests('test_input')
        sample.setUp()
        self.addCleanup(sample.doCleanups)
        d=sample.d
        payload=dict(kind='pdf',text='',files=[dict(name='demo.pdf',data=base64.b64encode(fixtures.text_pdf()).decode())])
        for _ in range(2):
            d.enqueue(payload,fixtures.NOW)
            d.run_one()
            d.editions.sync()
        rows=view(d)['editions']
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['count'],1)
        self.assertIn('42',d.editions.fetch(rows[0]['day']).decode())
        self.assertIn('published_at',next(iter(papers.catalog(d.home).values())))
        self.assertFalse(d.state['issues'])
