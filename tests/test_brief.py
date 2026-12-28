"""Offline regression tests: cutoff, verified figures, archived preview and draft/add."""
import base64
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import re
import shutil
import unittest
from unittest.mock import Mock, patch

from kernel import papers
from paperdesk import desk, figures, report, wechat
from paperdesk.__main__ import action, view
from tests import test_paperdesk as ui

DAY = ui.NOW
LOCAL = DAY.date().isoformat() + '-local'
WX = DAY.date().isoformat() + '-wechat'
URL = 'http://mmbiz.qpic.cn/mmbiz_png/test/0?wx_fmt=png&x=1'


class Brief(unittest.TestCase):
    setUp = ui.DeskTests.setUp

    def card(self, slug, job=None, mode='local', raw=None):
        c = dict(slug=slug, title='AI 方法研究', ref='arXiv: test', mode=mode, lines=[('方法', '比较人工智能与两种基线的表现。')])
        if job:
            c['job'] = job['id']
        if raw:
            key = hashlib.sha256(raw).hexdigest()
            desk.store(self.d.base / 'figures' / (key + '.png'), raw)
            c['figure'] = dict(key=key, page='4', number='2', caption='对比 <img> & 结果')
        self.d.state['cards'][slug] = c
        return c

    def job(self, statuses, state='failed', mode='local'):
        job = dict(id=desk.uid(), mode=mode, state=state, created=DAY.strftime('%Y-%m-%d %H:%M'), label='读论文')
        items = [dict(status=status, note=f'papers/{slug}.md') for slug, status in statuses.items()]
        batch = papers.new_batch(self.home, 'read', 'test', items)
        desk.write(self.d.base / job['id'] / 'batch.json', {'id': batch['id']})
        self.d.state['jobs'].append(job)
        return job

    def finish(self, job):
        batch = self.d.batch(job)
        for i in batch['items']:
            if i['status'] == 'failed':
                self.card(Path(i['note']).stem, job, job['mode'])
                i['status'] = 'published'
        papers.write_json(papers.batch_file(self.home, batch['id']), batch)
        job.update(state='done')

    def test_wait_for_all_jobs_across_midnight_and_restart(self):
        self.card('a', self.job({'a':'published'}, 'done'))
        bad = self.job({'b':'failed', 'c':'duplicate'})
        self.card('d', mode='draft')
        self.d.settings.update(mode='draft', appid='wx', media='fixed', cover_mode='fixed')
        self.d.client = Mock()
        self.d.client.draft.return_value = 'receipt'
        self.d.tick(DAY)
        self.assertEqual(list(self.d.state['issues']), [WX])
        self.assertEqual(view(self.d)['waiting'][0]['jobs'], [bad['id']])
        self.assertNotIn(LOCAL, self.d.state['issues'])
        with self.assertRaisesRegex(ValueError, '未完成'):
            action(self.d, '/api/issue', dict(preview='local'))
        self.d = desk.Desk(self.home)
        bad = self.d.state['jobs'][1]
        self.card('later')
        tomorrow = DAY + timedelta(hours=10)
        for state in ('queued','reading','paused','done'):
            bad.update(state=state)
            self.d.tick(tomorrow)
            self.assertNotIn(LOCAL, self.d.state['issues'])  # batch still has a failure
        self.finish(bad)
        self.d.tick(tomorrow)
        self.assertEqual(self.d.state['issues'][LOCAL]['slugs'], ['a','b'])
        self.assertEqual([c['slug'] for c in self.d.pending('local')], ['later'])
        self.d.tick(DAY + timedelta(days=1))
        self.assertEqual(len(self.d.state['issues']), 3)
        self.assertFalse(self.d.pending('local'))

    def test_zero_success_does_not_lose_the_edition_or_leak_to_next_day(self):
        job = self.job({'a':'failed'})
        self.d.tick(DAY)
        self.assertFalse(self.d.state['issues'])
        self.assertIn(LOCAL, self.d.state['brief_wait'])
        self.card('b')
        self.d.tick(DAY + timedelta(days=1))
        self.assertEqual(next(iter(self.d.state['issues'].values()))['slugs'], ['b'])
        self.finish(job)
        self.d.tick(DAY + timedelta(days=1))
        self.assertEqual(self.d.state['issues'][LOCAL]['slugs'], ['a'])

    def test_ask_does_not_reopen_reading_and_duplicate_does_not_block(self):
        j = self.job({'a':'published','b':'duplicate'}, 'reading')
        self.card('a',j)
        self.d.state['threads'] = {j['id']:dict(ask='qa')}
        self.d.tick(DAY)
        self.assertEqual(self.d.state['issues'][LOCAL]['slugs'], ['a'])

    def test_report_source_url_and_wechat_content_source_url(self):
        card = self.card('a')
        card['links'] = {
            '论文原文': 'https://example.com/paper?a=1&b=2',
            'PDF 全文': 'https://example.com/paper.pdf',
        }
        row = report.issue('2026-12-18', [card])
        self.assertEqual(row['source_url'], 'https://example.com/paper?a=1&b=2')
        self.assertNotIn('<a href=', row['html'])
        self.assertIn('https://example.com/paper?a=1&amp;b=2', row['html'])
        self.assertIn('复制到浏览器打开', row['html'])

        wx = wechat.WeChat('wx', 'secret')
        with patch.object(wx, 'call', return_value={'media_id': 'draft'}) as call:
            wx.draft(row, 'cover')
        article = call.call_args[0][1]['articles'][0]
        self.assertEqual(article['content_source_url'], 'https://example.com/paper?a=1&b=2')
        self.assertEqual(article['thumb_media_id'], 'cover')

        no_links = self.card('b')
        self.assertEqual(report.issue('2026-12-18', [no_links])['source_url'], '')
        hidden = report.issue('2026-12-18', [card], {'show_links': False})
        self.assertEqual(hidden['source_url'], '')

    def test_no_disclosure_boilerplate_but_keep_research_subject(self):
        c = self.card('a')
        c['lines'] += [('速读','这些内容是由AI生成的。作者研究了 AI 生成图像的识别方法。'),
                       ('实验','本简报由人工智能辅助生成，仅供参考。'),('边界','AI 生成图像在低光场景的误检率较高。')]
        fields = wechat.article_fields(report.issue('2026-12-17',[c]))
        self.assertNotRegex(str(fields), '由AI生成|辅助生成|独立 AI 审查|仅供参考')
        for phrase in ('作者研究', 'AI 方法研究', '低光场景'):
            self.assertIn(phrase, fields['content'])

    @unittest.skipUnless(shutil.which('bwrap') and shutil.which('pdftoppm'), 'requires Linux sandbox and Poppler')
    def test_real_reviewed_crop_and_wechat_payload_differ_only_in_src(self):
        files = self.config['agent']['behaviors']['implementer']['write_files']
        files['note.md'] += '\n\n![图 1：方法架构](figure:1:1)\n'
        desk.write(self.d.config, self.config)
        pdf = ui.text_pdf(b'100 540 320 98 re S\nBT /F1 12 Tf 100 520 Td (Figure 1: Test diagram.) Tj ET\n'
                          b'BT /F1 12 Tf 100 480 Td (Unrelated paragraph.) Tj ET')
        self.d.settings.update(mode='draft', appid='wx')
        self.d.enqueue(dict(kind='pdf', text='', share=True, mode='draft',
                            files=[dict(name='test.pdf', data=base64.b64encode(pdf).decode())]), DAY)
        self.d.run_one()
        self.assertEqual(self.d.state['jobs'][0]['state'], 'done', self.d.state['jobs'])
        card, = self.d.pending('draft')
        self.assertEqual(card['figure']['caption'], '方法架构')
        image = figures.read(self.d.base, card['figure']['key'])
        self.assertLess(int.from_bytes(image[20:24], 'big'), 400)
        self.assertEqual(image, next((self.root/'vault/assets').rglob('*.png')).read_bytes())
        # Pending cards made by older installations get their crop back without another model call.
        card.pop('figure')
        self.d.save()
        self.d = desk.Desk(self.home)
        self.assertEqual(self.d.pending('draft')[0]['figure']['caption'], '方法架构')
        self.d.client = wechat.WeChat('wx','fake')
        with patch('paperdesk.wechat.build_opener') as opener, patch('paperdesk.__main__.datetime') as clock:
            clock.now.return_value = DAY
            request = opener.return_value.open
            request.return_value.__enter__.return_value.read.side_effect = [json.dumps(row).encode() for row in
                [dict(access_token='test'),dict(url=URL),dict(media_id='cover'),dict(media_id='draft')]]
            preview = action(self.d,'/api/issue',dict(preview='draft',wechat=True))
            request.assert_not_called()
            for _ in range(4):
                self.d.tick(DAY)
            self.assertEqual(request.call_count,4)
            auth, upload, cover, draft = [c.args[0] for c in request.call_args_list]
            self.assertIn('/media/uploadimg?',upload.full_url)
            self.assertNotIn('type=image',upload.full_url)
            self.assertIn(image,upload.data)
            self.assertIn('type=image',cover.full_url)
            sent = json.loads(draft.data)['articles'][0]
        self.assertIn('原文图 1　·　第 1 页　方法架构', preview['html'])
        self.assertIn('data:image/png;base64,', preview['html'])
        self.assertIn(preview['html'], (self.d.base/'reports'/(WX[:10]+'.html')).read_text())
        self.assertEqual(preview['html'], action(self.d, '/api/issue', {'id':WX})['html'])
        self.assertEqual(re.sub('src="[^"]+"','src="https://mmbiz.qpic.cn/mmbiz_png/test/0?wx_fmt=png&amp;x=1"', preview['html']),sent['content'])
        self.assertEqual(sent['digest'],preview['digest'])
        self.assertNotIn('mmbiz.qpic.cn', json.dumps(view(self.d)))
        self.assertNotIn('base64', self.d.path.read_text())

    def test_refused_or_bad_image_never_creates_text_only_draft(self):
        self.d.settings.update(mode='draft', appid='wx', media='fixed', cover_mode='fixed')
        self.card('a',mode='draft',raw=figures.PNG+b'a')
        self.card('b',mode='draft',raw=figures.PNG+b'b')
        api = self.d.client = Mock()
        api.upload_image.side_effect = [URL, wechat.Refused('无权限'), 'https://mmbiz.qpic.cn.evil.test/x', URL]
        api.draft.return_value = 'receipt'
        for _ in range(3):
            self.d.tick(DAY)
        self.assertEqual(self.d.state['issues'][WX]['state'],'blocked')
        self.d = desk.Desk(self.home)
        self.d.client = api
        self.d.retry(WX)
        self.d.tick(DAY)
        self.assertEqual(self.d.state['issues'][WX]['state'],'blocked')
        api.draft.assert_not_called()
        self.d.retry(WX)
        for _ in range(4):
            self.d.tick(DAY)
        self.assertEqual(api.upload_image.call_count,4)
        api.draft.assert_called_once()
        self.assertEqual(self.d.state['issues'][WX]['state'],'drafted')

    def test_reject_tampering_or_arbitrary_paths(self):
        c = self.card('a', raw=figures.PNG+b'test')
        key = c['figure']['key']
        desk.store(self.d.base/'figures'/(key+'.png'),figures.PNG+b'edited')
        for name in (key, '../state.json'):
            with self.assertRaises(ValueError):
                figures.read(self.d.base,name)
        self.assertIsNone(figures.select(self.home,{},self.root,'![图](https://example.org/a.png) ![图](assets/page.png)'))
        self.d.tick(DAY)
        self.assertIn('校验失败',view(self.d)['waiting'][0]['error'])
        self.assertNotIn(LOCAL,self.d.state['issues'])

    @unittest.skipUnless(shutil.which('gdk-pixbuf-thumbnailer'), 'requires local image renderer')
    def test_large_crop_is_scaled_as_a_whole(self):
        import random
        import struct
        import zlib
        def chunk(name, data):
            return struct.pack('>I',len(data)) + name + data + struct.pack('>I',zlib.crc32(name+data))
        rng = random.Random(17)
        data = b''.join(b'\0' + rng.randbytes(900*3) for _ in range(600))
        raw = figures.PNG + chunk(b'IHDR',struct.pack('>IIBBBBB',900,600,8,2,0,0,0))
        raw += chunk(b'IDAT',zlib.compress(data)) + chunk(b'IEND',b'')
        self.assertGreater(len(raw), figures.LIMIT)
        image = figures.compact(raw)
        self.assertLessEqual(len(image),figures.LIMIT)
        w,h = struct.unpack('>II',image[16:24])
        self.assertAlmostEqual(w/h,1.5,places=2)
        self.assertNotIn(b'file://',image)

    def historical(self, mode='draft'):
        key = WX if mode == 'draft' else LOCAL
        if mode == 'draft':
            self.d.settings.update(mode=mode, appid='wx', secret='saved', media='fixed', cover_mode='fixed')
        job = self.job({'a':'published', 'b':'published', 'c':'duplicate'}, 'done', mode)
        first = self.card('a', job, mode)
        self.card('b', job, mode)
        self.d.state['issues'][key] = dict(report.issue(key[:10],[first]),id=key, mode=mode,
            state='drafted' if mode=='draft' else 'local',owner=self.d.settings['appid'],draft_id='old')
        self.d.client = Mock()
        self.d.client.draft.return_value = 'new'
        return job

    def test_regenerate_complete_draft_once_and_preserve_original(self):
        self.historical()
        self.card('private',self.job({'private':'published'},'done'))
        other = self.job({'next':'published'},'done','draft')
        other['created'] = '2099-01-01 09:00'
        self.card('next',other,'draft')
        q = dict(day=WX[:10],mode='draft')
        v = action(self.d, '/api/issue', dict(rebuild=q, wechat=True))['rebuild']
        self.assertEqual((v['before'],v['count']),(1,2))
        self.assertEqual(len(self.d.state['issues']),1)
        payload = dict(q,token=v['token'],confirm=True)
        result = action(self.d,'/api/issue/rebuild',payload)
        self.assertEqual(result['id'], WX+'-v2')
        self.d.tick(DAY - timedelta(hours=9))
        rows = self.d.state['issues']
        self.assertEqual(rows[WX]['draft_id'],'old')
        self.assertEqual(rows[WX+'-v2']['draft_id'],'new')
        self.assertEqual(rows[WX+'-v2']['slugs'],['a','b'])
        self.assertEqual([c['slug'] for c in self.d.pending('draft')],['next'])
        self.d.client.draft.assert_called_once()
        self.d.client.submit.assert_not_called()
        with self.assertRaises(ValueError):
            action(desk.Desk(self.home),'/api/issue/rebuild',payload)
        self.assertEqual(len(rows),2)

    def test_regenerate_guardrails(self):
        job = self.historical()
        q = dict(day=WX[:10], mode='draft')
        def preview():
            return action(self.d,'/api/issue',dict(rebuild=q))['rebuild']
        token = preview()['token']
        for state in ('uncertain','ready','blocked','writing'):
            self.d.state['issues'][WX]['state'] = state
            with self.assertRaisesRegex(ValueError,'回执'):
                preview()
        self.d.state['issues'][WX]['state'] = 'drafted'
        job['state'] = 'partial'
        with self.assertRaisesRegex(ValueError,'补读'):
            preview()
        job['state'] = 'done'
        self.d.settings['appid'] = 'other'
        with self.assertRaisesRegex(ValueError,'不一致'):
            preview()
        self.d.settings.update(appid='wx',wx_revision='updated')
        with self.assertRaisesRegex(ValueError,'重新预览'):
            action(self.d,'/api/issue/rebuild',dict(q,token=token,confirm=True))
        with self.assertRaisesRegex(ValueError,'公开发表'):
            action(self.d,'/api/issue',dict(rebuild=dict(q,mode='publish')))
        self.d.state['cards']['b']['lines'] = [('方法','很长的正文'*6000)]
        with self.assertRaisesRegex(ValueError,'篇幅'):
            preview()
        self.assertEqual(len(self.d.state['issues']),1)

    def test_legacy_refill_auto_corrects_same_job_at_original_date(self):
        self.historical()
        self.d.save()
        self.d = desk.Desk(self.home)
        self.d.client = Mock()
        self.d.client.draft.return_value = 'new'
        for i in range(2):
            self.d.tick(DAY + timedelta(days=1))
        self.assertEqual(list(self.d.state['issues']),[WX,WX+'-v2'])
        self.assertFalse(self.d.pending('draft'))
        self.d.client.draft.assert_called_once()
        self.d.client.submit.assert_not_called()

    def test_reissue_local_and_first_edition_do_not_duplicate_at_cutoff(self):
        j = self.job({'a':'published'},'done')
        self.card('a',j)
        q = dict(day=LOCAL[:10],mode='local')
        for version in [1,2]:
            info = action(self.d,'/api/issue',dict(rebuild=q))['rebuild']
            self.assertEqual(info['version'],version)
            args = dict(q,token=info['token'],confirm=True)
            row = action(self.d,'/api/issue/rebuild',args)
            self.d.tick(DAY)
            self.assertEqual(row['state'],'local')
            self.assertEqual(len(self.d.state['issues']),version)
            self.assertTrue((self.d.base/'reports'/(row['id'][:10]+'.html')).is_file())
