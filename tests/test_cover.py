"""Exercise the real offline renderer, archives and simulated WeChat delivery."""
import base64
import json
import struct
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from paperdesk import cover, desk, wechat
from paperdesk.__main__ import action, view

DAY = datetime(2026, 12, 18, 20, tzinfo=desk.CST)


class CoverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.d = desk.Desk(self.home)
        self.api = Mock()
        self.api.cover.side_effect = ['daily-one', 'daily-two']
        self.api.draft.return_value = 'draft'
        self.d.client = self.api

    def add(self, slug, title='从注意力到长上下文推理'):
        self.d.state['cards'][slug] = dict(mode=self.d.settings['mode'], slug=slug, title=title,
                                          lines=[('方法', '摘要')], ref='')

    def png(self, raw):
        self.assertEqual(raw[:8], b'\x89PNG\r\n\x1a\n')
        self.assertEqual(struct.unpack('>II', raw[16:24]), (1410, 600))
        self.assertLessEqual(len(raw), 2 * 1024 * 1024)
        self.assertNotIn(b'/tmp/', raw)

    def test_artwork_is_repeatable_and_sensitive_to_date_and_papers(self):
        cards = [{'title': '机器学习 & <image href="file:///none"/> ' + 'Research ' * 50}]
        a = cover.render(cards)
        self.png(a)
        self.assertEqual(a, cover.render(cards))
        b = cover.render(cards, '2026-12-18')
        self.png(b)
        self.assertNotEqual(a, b)
        self.assertNotEqual(b, cover.render(cards, '2026-12-19'))
        self.assertNotEqual(a, cover.render([{'title': '注意力机制'}]))

    def test_only_fitted_papers_appear_and_preview_is_read_only(self):
        self.add('a')
        self.add('b', '下期研究')
        self.d.state['cards']['b']['lines'] = [('方法', '字' * 18500)]
        self.add('c')
        before = self.d.path.read_bytes()
        with patch('paperdesk.__main__.datetime') as clock:
            clock.now.return_value = DAY
            preview = action(self.d, '/api/issue', {'preview': 'local'})
        self.assertEqual(before, self.d.path.read_bytes())
        self.assertFalse((self.d.base / 'reports').exists())
        self.d.tick(DAY)
        image = (self.d.base / 'reports/2026-12-18-local.png').read_bytes()
        self.assertEqual(image, base64.b64decode(preview['cover']))
        self.assertEqual(image, cover.render([self.d.state['cards']['a']], '2026-12-18'))
        self.api.auth.assert_not_called()

    def test_daily_upload_does_not_reuse_account_or_previous_edition(self):
        self.d.settings.update(mode='draft', appid='wx', media='fixed-media')
        for i, media in enumerate(('daily-one', 'daily-two')):
            now = DAY + timedelta(days=i)
            self.add(str(i))
            self.d.tick(now)
            key = now.date().isoformat() + '-wechat'
            image = (self.d.base / 'reports' / (key + '.png')).read_bytes()
            self.api.cover.assert_called_with(image)
            self.d = desk.Desk(self.home)
            self.d.client = self.api
            self.d.tick(now)
            self.assertEqual(self.api.draft.call_args.args[1], media)
            self.assertNotIn(media, json.dumps(view(self.d)))
            self.assertEqual(self.d.settings['media'], 'fixed-media')
            self.d.tick(now)
        self.assertEqual(self.api.cover.call_count, 2)
        self.assertEqual(self.api.draft.call_count, 2)
        self.api.submit.assert_not_called()

    def test_fixed_option_still_creates_downloadable_local_image(self):
        self.d.settings.update(mode='draft', appid='wx', media='fixed', cover_mode='fixed')
        self.add('a')
        self.d.tick(DAY)
        data = action(self.d, '/api/issue', {'id': '2026-12-18-wechat'})
        self.png(base64.b64decode(data['cover']))
        self.assertTrue(data['fixed'])
        self.api.cover.assert_not_called()
        self.assertEqual(self.api.draft.call_args.args[1], 'fixed')

    def test_failed_local_generation_recovers_without_wrong_upload(self):
        self.d.settings.update(mode='draft', appid='wx', media='wrong')
        self.add('a')
        with patch('paperdesk.cover.render', side_effect=ValueError(cover.ERROR)):
            self.d.tick(DAY)
        self.d = desk.Desk(self.home)
        self.d.client = self.api
        self.d.tick(DAY)
        self.api.auth.assert_not_called()
        self.assertIn('封面', view(self.d)['fault'])
        data = action(self.d, '/api/issue', {'id': '2026-12-18-wechat'})
        self.assertIn('摘要', data['html'])
        self.assertIn('coverError', data)
        with patch('time.time', return_value=9999999999):
            self.d.tick(DAY)
        self.png(self.api.cover.call_args.args[0])
        self.assertFalse(view(self.d)['fault'])

    def test_interrupted_render_resumes_original_selection(self):
        self.add('a')
        with patch('paperdesk.cover.render', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.d.tick(DAY)
        self.d = desk.Desk(self.home)
        self.add('b')
        self.d.tick(DAY)
        row = action(self.d, '/api/issue', {'id': '2026-12-18-local'})
        self.assertEqual(base64.b64decode(row['cover']), cover.render([self.d.state['cards']['a']], '2026-12-18'))
        self.assertEqual([c['slug'] for c in self.d.pending('local')], ['b'])

    def test_upload_timeout_survives_restart_without_replay(self):
        self.d.settings.update(mode='draft', appid='wx')
        self.add('a')
        self.api.cover.side_effect = TimeoutError()
        self.d.tick(DAY)
        d = desk.Desk(self.home)
        d.client = self.api
        d.tick(DAY)
        self.assertEqual(view(d)['reports'][0]['state'], 'uncertain')
        self.api.cover.assert_called_once()
        self.api.draft.assert_not_called()

    def test_only_explicit_retry_replaces_invalid_edition_media(self):
        self.d.settings.update(mode='draft', appid='wx')
        self.add('a')
        self.api.draft.side_effect = [wechat.Refused('封面素材无效', 40007), 'draft']
        for _ in range(3):
            self.d.tick(DAY)
        self.api.cover.assert_called_once()
        self.d.retry('2026-12-18-wechat')
        self.d.tick(DAY)
        self.d.tick(DAY)
        self.assertEqual(self.api.draft.call_args.args[1], 'daily-two')
