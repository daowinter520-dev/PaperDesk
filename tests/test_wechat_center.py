"""Offline tests only. No real account, model, or delivery."""
import base64
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from paperdesk import desk, wechat
from paperdesk.__main__ import action, view

APP = 'wx' + 'a' * 16
SECRET = 'example_only_' + 'x' * 19
COVER = base64.b64encode(b'\xff\xd8\xffsample').decode()
TOKEN = {'access_token': 'mock_access_token'}


class CenterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.d = desk.Desk(self.home)
        proxy = patch('paperdesk.wechat.build_opener')
        self.opener = proxy.start()
        self.addCleanup(proxy.stop)
        self.sender = self.opener.return_value.open
        self.read = self.sender.return_value.__enter__.return_value.read

    def respond(self, *results):
        self.read.side_effect = [x if isinstance(x, Exception) else json.dumps(x).encode() for x in results]

    def call(self, path, **fields):
        data = dict(revision=self.d.settings['wx_revision'], ticket=self.d.wx_ticket)
        return action(self.d, '/api/wechat/' + path, {**data, **fields})

    def bind(self, **opts):
        self.call('config', **dict(dict(appid=APP, secret=SECRET, mode='local'), **opts))

    def ready(self):
        self.bind(cover=COVER)
        self.respond(TOKEN)
        self.assertTrue(self.call('probe')['ok'])

    def test_private_local_setup_without_model_or_cover(self):
        self.bind(account_name='研究组')
        self.sender.assert_not_called()
        path = self.d.base / self.d.settings['secret']
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(SECRET, self.d.path.read_text())
        self.respond(TOKEN)
        self.call('probe')
        w = view(self.d)['wechat']
        self.assertTrue(w['bound'] and w['hasSecret'] and not w['hasCover'])
        self.assertEqual(self.opener.call_args.args[0].proxies, {})
        self.assertEqual(self.sender.call_args.args[0].full_url, 'https://api.weixin.qq.com/cgi-bin/stable_token')
        self.assertFalse(json.loads(self.sender.call_args.args[0].data)['force_refresh'])
        for value in (path.name, SECRET, TOKEN['access_token']):
            self.assertNotIn(value, json.dumps(view(self.d)))
        self.assertEqual(self.d.settings['mode'], 'local')
        with self.assertRaises(ValueError):
            self.call('draft', confirm=False)
        self.respond(TOKEN, {'media_id': 'sample-image'}, {'media_id': 'draft'})
        self.assertEqual(self.call('draft', confirm=True)['state'], 'drafted')
        self.assertIn(b'image/png', self.sender.call_args_list[-2].args[0].data)
        self.assertNotIn('sample-image', json.dumps(view(self.d)))
        self.assertFalse(self.d.settings['media'])
        with self.assertRaises(ValueError):
            self.bind(appid='wx'+'b'*16)
        self.bind(secret='', network='system')
        self.assertIsNone(view(self.d)['wechat']['probe'])
        self.assertEqual(self.d.settings['secret'], path.name)

    def test_auto_delivery_without_manual_image_and_fixed_migration(self):
        self.d.health = ''
        desk.write(self.d.config, {'agent': {'adapter': 'opencode'}})
        with self.assertRaises(ValueError):
            self.bind(mode='draft', agree=True, cover_mode='fixed')
        self.bind(mode='draft', agree=True)
        self.assertEqual(view(self.d)['wechat']['cover_mode'], 'auto')
        self.bind(mode='draft', agree=True, cover_mode='fixed', cover=COVER)
        self.d.settings.pop('cover_mode')
        self.d.save()
        self.d = desk.Desk(self.home)
        self.assertEqual(view(self.d)['wechat']['cover_mode'], 'fixed')
        self.bind(cover_mode='auto')
        self.assertTrue(view(self.d)['wechat']['hasCover'])
        self.assertEqual(view(self.d)['wechat']['cover_mode'], 'auto')

    def test_legacy_settings_preserve_proxy_and_binding(self):
        old = dict(desk.DEFAULTS, appid=APP, mode='draft', secret='saved', media='existing')
        desk.write(self.d.path, dict(self.d.state, settings=old))
        w = view(desk.Desk(self.home))['wechat']
        self.assertTrue(w['bound'] and w['media'])
        self.assertEqual(w['network'], 'system')

    def test_whitelist_only_on_explicit_refusal(self):
        self.bind()
        self.respond({'errcode': 40164, 'errmsg': 'invalid ip 8.8.4.4 ipv6 ::ffff:8.8.4.4 not in whitelist '+SECRET},
                     {'errcode': 40125, 'errmsg': 'invalid ip 8.8.4.4 '+SECRET}, TimeoutError(SECRET))
        self.assertEqual(self.call('probe')['ip'], '8.8.4.4')
        self.assertNotIn(SECRET, json.dumps(view(self.d)))
        self.assertFalse(self.call('probe')['ip'])
        self.assertFalse(self.call('probe')['ok'])
        self.assertNotIn(SECRET, json.dumps(view(self.d)))
        self.assertEqual(wechat.whitelist_ip('invalid ip ::ffff:8.8.8.8'), '8.8.8.8')
        for msg in ('invalid ip 10.0.0.2', 'invalid ip 127.0.0.1', 'rid 8.8.8.8',
                    'invalid ip 1.2.3.4<script>', 'invalid ip 999.1.1.1', 'invalid ip ::1'):
            self.assertFalse(wechat.whitelist_ip(msg))

    def test_one_shot_isolated_writes(self):
        self.ready()
        ticket = self.d.wx_ticket
        for fields in ({}, {'confirm': 1}, {'confirm': True, 'revision': 'old'}, {'confirm': True, 'ticket': 'old'}):
            with self.assertRaises(ValueError):
                self.call('draft', **fields)
        self.respond(TOKEN, {'media_id': 'img'}, {'media_id': 'example'})
        r = self.call('draft', confirm=True, html='ignored', mode='publish')
        self.assertEqual(r['state'], 'drafted')
        with self.assertRaises(ValueError):
            self.call('draft', confirm=True, ticket=ticket)
        self.respond(TOKEN, {'media_id': 'another'})
        self.call('draft', confirm=True)
        reqs = [c.args[0] for c in self.sender.call_args_list]
        self.assertEqual([x.full_url.split('/cgi-bin/')[1].split('?')[0] for x in reqs],
                         ['stable_token', 'stable_token', 'material/add_material', 'draft/add', 'stable_token', 'draft/add'])
        self.assertNotIn('ignored', reqs[-1].data.decode())
        self.assertFalse(self.d.state['issues'] or self.d.state['jobs'] or self.d.state['scheduled'])
        self.assertFalse(view(self.d)['wechat']['published'])
        self.assertTrue(view(self.d)['wechat']['drafted'])

    def test_uncertain_requires_reconciliation_across_restart_and_save(self):
        self.ready()
        self.respond(TOKEN, {'media_id': 'img'}, TimeoutError(SECRET))
        self.assertEqual(self.call('draft', confirm=True)['state'], 'uncertain')
        self.d = desk.Desk(self.home)
        self.bind(secret='')
        self.respond(TOKEN, TOKEN, {'media_id': 'confirmed'})
        self.call('probe')
        with self.assertRaises(ValueError):
            self.call('draft', confirm=True)
        self.assertEqual(self.call('draft', confirm=True, reconciled=True)['state'], 'drafted')
        self.d.state['wx_test']['state'] = 'writing'
        self.d.save()
        self.assertEqual(view(desk.Desk(self.home))['wechat']['test']['state'], 'uncertain')

    def test_refused_draft_keeps_cover(self):
        self.ready()
        self.respond(TOKEN, {'media_id': 'img'}, {'errcode': 48001, 'errmsg': SECRET})
        r = self.call('draft', confirm=True)
        self.assertEqual((r['state'], r['code'], r['operation']), ('blocked', 48001, 'draft'))
        self.assertNotIn(SECRET, json.dumps(view(self.d)))
        self.assertEqual(desk.Desk(self.home).settings['media'], 'img')

    def test_concurrent_operations(self):
        self.ready()
        entered, release = threading.Event(), threading.Event()
        def wait(*args):
            entered.set()
            release.wait(5)
            return b'{"errcode":40125}'
        self.read.side_effect = wait
        thread = threading.Thread(target=self.call, args=('draft',), kwargs={'confirm': True})
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            with self.d.lock:
                self.assertTrue(view(self.d)['wechat']['busy'])
                with self.assertRaises(ValueError):
                    self.call('draft', confirm=True)
                with self.assertRaises(ValueError):
                    self.bind()
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(self.d.wx_busy)

    def test_automatic_delivery_requires_consent(self):
        self.ready()
        with self.assertRaises(ValueError):
            self.bind(mode='draft', agree=True)
        self.d.health = ''
        desk.write(self.d.config, {'agent': {'adapter': 'fake'}})
        with self.assertRaises(ValueError):
            self.bind(mode='draft', agree=True)
        desk.write(self.d.config, {'agent': {'adapter': 'opencode'}})
        with self.assertRaises(ValueError):
            self.bind(mode='publish', agree=True)
        self.bind(mode='publish', agree=True, publishConfirm=True)
        schedule = dict(scheduleOnly=True, daily=True, topic='retrieval', start='08:00', cut='19:00', count=2,
                        revision=self.d.settings['wx_revision'])
        with self.assertRaises(ValueError):
            self.d.configure(schedule)
        self.d.configure(dict(schedule, agree=True, mode='local'))
        self.assertEqual(self.d.settings['mode'], 'publish')
        self.bind(secret='', mode='local')
        self.assertTrue(self.d.settings['daily'])
        with self.assertRaises(ValueError):
            self.d.configure(dict(schedule, agree=True))

    def test_change_before_binding_and_bad_cover(self):
        self.bind()
        old = self.d.settings.copy()
        with self.assertRaises(ValueError):
            self.bind(cover=base64.b64encode(b'<!DOCTYPE html>').decode())
        with self.assertRaises(ValueError):
            self.bind(account_name=SECRET)
        with self.assertRaises(ValueError):
            self.bind(appid='wx'+'c'*16, secret='')
        self.assertEqual(self.d.settings, old)
        self.bind(appid='wx'+'b'*16)
        self.assertEqual(view(self.d)['settings']['appid'], 'wx'+'b'*16)

    def test_cover_whitelist_and_malformed_receipt(self):
        self.ready()
        self.respond(TOKEN, {'errcode':40164, 'errmsg':'invalid ip 8.8.4.4 not in whitelist'})
        self.assertEqual(self.call('draft', confirm=True)['state'], 'blocked')
        self.assertEqual(view(self.d)['wechat']['probe']['ip'], '8.8.4.4')
        self.respond(TOKEN, TOKEN, {'media_id': []})
        self.call('probe')
        self.assertEqual(self.call('draft', confirm=True)['state'], 'uncertain')
        self.assertFalse(view(self.d)['wechat']['media'])
