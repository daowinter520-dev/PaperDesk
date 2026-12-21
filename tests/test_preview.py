"""Public preview payload vs. simulated WeChat writes and persisted editions."""
import base64
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from paperdesk import desk, wechat, wechat_center
from paperdesk.__main__ import action, view

DAY = datetime(2026, 12, 18, 20, tzinfo=desk.CST)
KEY = '2026-12-18-wechat'


class PreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = desk.Desk(Path(tmp.name))
        self.d.state['cards']['a'] = dict(mode='draft', slug='a', title='论文 A <img> & B', ref='DOI: example',
                                          lines=[('方法', '甲 < 乙')])
        self.d.save()
        network = patch('paperdesk.wechat.build_opener')
        self.request = network.start().return_value.open
        self.addCleanup(network.stop)
        self.request.return_value.__enter__.return_value.read.side_effect = [
            b'{"access_token":"access-test"}', b'{"media_id":"cover-media"}', b'{"media_id":"draft-receipt"}']

    def preview(self, **query):
        before = self.d.path.read_bytes(), json.dumps(self.d.state), self.request.call_count
        with patch('paperdesk.__main__.datetime') as clock:
            clock.now.return_value = DAY
            data = action(self.d, '/api/issue', dict(query, wechat=True))
        self.assertEqual(before, (self.d.path.read_bytes(), json.dumps(self.d.state), self.request.call_count))
        for hidden in ('draft_cover', 'access-test', 'cover-media', 'secret-file', 'draft-receipt', 'wx-example'):
            self.assertNotIn(hidden, json.dumps(data))
        return data

    def deliver(self):
        self.d.settings.update(mode='draft', appid='wx-example', secret='secret-file')
        self.d.client = wechat.WeChat('wx-example', 'fake')
        self.d.tick(DAY)
        self.d.tick(DAY)
        self.assertEqual(self.request.call_count, 3)
        return json.loads(self.request.call_args.args[0].data)['articles'][0]

    def test_pending_and_frozen_payload_match_actual_draft(self):
        self.d.state['cards']['b'] = dict(self.d.state['cards']['a'], slug='b', title='下一期', lines=[('方法', '字'*18500)])
        pending = self.preview(preview='draft')
        self.assertNotIn('下一期', pending['html'])
        self.assertFalse((self.d.base / 'reports').exists())
        sent = self.deliver()
        self.d.state['cards']['a']['title'] = '更新后的笔记'
        current = self.preview(id=KEY)
        self.assertEqual(current['state'], 'drafted')
        self.assertIn('&lt;img&gt;', current['html'])
        for field in ('title', 'digest', 'html'):
            self.assertEqual(current[field], pending[field])
            self.assertEqual(current[field], sent['content' if field == 'html' else field])
        self.assertEqual(current['cover'], pending['cover'])
        self.assertIn(base64.b64decode(current['cover']), self.request.call_args_list[1].args[0].data)

    def test_frozen_fixed_cover_after_account_change_and_restart(self):
        original = b'\xff\xd8\xfforiginal'
        name = 'cover-' + desk.uid()
        desk.store(self.d.base / name, original)
        self.d.settings.update(cover_mode='fixed', cover=name)
        self.assertEqual(base64.b64decode(self.preview(preview='draft')['cover']), original)
        self.deliver()
        self.d.settings.update(cover='cover-' + desk.uid(), media='')
        desk.store(self.d.base / self.d.settings['cover'], b'\xff\xd8\xffnew')
        self.d.save()
        self.d = desk.Desk(self.d.home)
        data = self.preview(id=KEY)
        self.assertEqual(data['coverType'], 'jpeg')
        self.assertEqual(base64.b64decode(data['cover']), original)
        self.assertNotIn(name, json.dumps([data, view(self.d)]))
        self.assertNotEqual(action(self.d, '/api/issue', {'id': KEY})['cover'], data['cover'])
        row = self.d.state['issues'][KEY]
        row.pop('draft_cover')
        for bad in (None, '../forbidden', 'secret-file', 'cover-' + desk.uid()):
            if bad:
                row['draft_cover'] = bad
            old = self.preview(id=KEY)
            self.assertIn('coverError', old)
            self.assertNotIn('cover', old)
            self.assertEqual(old['html'], data['html'])

    def test_test_article_and_local_archive_need_no_account(self):
        sample = self.preview(testDraft=True)
        self.assertEqual(sample['digest'], wechat_center.SAMPLE['digest'])
        self.assertEqual(sample['html'], wechat_center.SAMPLE['html'])
        self.assertIn('cover', sample)
        self.d.state['cards']['a']['mode'] = 'local'
        self.d.tick(DAY)
        key = '2026-12-18-local'
        local = self.preview(id=key)
        self.assertEqual(local['state'], 'local')
        self.assertIn('cover', local)
        row = self.d.state['issues'][key]
        row.pop('auto_cover')
        row.pop('digest')
        old = self.preview(id=key)
        self.assertEqual(old['digest'], local['digest'])
        self.assertNotIn('cover', old)
        self.request.assert_not_called()
